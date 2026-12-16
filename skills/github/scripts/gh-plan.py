#!/usr/bin/env python3
# /// script
# requires-python = ">=3.13"
# dependencies = [
#     "PyYAML==6.0.3",
#     "aiohttp==3.14.5",
#     "tree-sitter==0.26.1",
#     "tree-sitter-bash==0.25.1",
#     "tree-sitter-javascript==0.25.0",
#     "zstandard==0.25.0",
# ]
# ///
"""Compact GitHub issue planning helper for Codex skills."""

from __future__ import annotations

import argparse
import copy
import functools
from contextlib import ExitStack
from datetime import datetime, timedelta, timezone
import json
import os
import pathlib
import re
import shlex
import shutil
import subprocess
import sys
import time
import threading
import types
import urllib.parse
from dataclasses import replace
from typing import Any, NoReturn, Optional

import github_api as github_api_core
import github_read
import github_plan_graph
import github_work_graph
import github_plan_body
from github_plan_body import (
    PLAN_ORIGINAL_START as PLAN_ORIGINAL_START,
    PLAN_ORIGINAL_END as PLAN_ORIGINAL_END,
    PLAN_MANAGED_START,
    PLAN_MANAGED_END,
    PLAN_MANAGED_PROVENANCE_MARKER,
    PLAN_OWNERSHIP_MARKERS,
    PLAN_RESERVED_MARKERS,
    PLAN_MANAGED_NOTICE as PLAN_MANAGED_NOTICE,
)
import github_repository_scope as repository_scope
import github_close_attention
import director_question_gate
import github_comment as github_comment_core
import github_issue as github_issue_core
import github_milestone as github_milestone_core
import github_identity
import github_client
import github_direction_next
import github_next_queue
import github_next_pr
import github_next_reads
import github_next_inventory
import github_plan_claim
import github_plan_closure
import github_plan_lease
import github_plan_claim_log
import github_plan_wait
import github_plan_trigger
import github_plan_release
import github_plan_landing
import github_plan_status
from github_plan_status.discussion import CurrentStatus, current_status_record, section_ranges
from github_plan_status import events as github_plan_events
from github_plan_status import next_actor as github_plan_next_actor
from github_plan_status import questions as github_plan_questions
import github_agent
from github_direction_next import (
    normalize_labels,
    compact_list_issue,
    section_map,
    relationship_refs,
    next_milestone_context,
    next_plan_status,
    next_static_exclusion,
    evaluate_next_plan,
    rank_next_candidates,
)


SKILL_DIR = pathlib.Path(__file__).resolve().parents[1]
BOT_GH = SKILL_DIR.parent / "github/scripts/gh-with-env-token"
PEOPLE_RESOLVER = SKILL_DIR.parent / "people/scripts/resolve_person.py"
API_VERSION_ARGS = ["-H", f"X-GitHub-Api-Version: {github_api_core.DEFAULT_API_VERSION}"]
EXPECTED_ACTOR = github_identity.automation_login()
CURRENT_OPERATION = "github.plan.unknown"
DEPENDENCY_WORDS = re.compile(r"https://github\.com/\S+|[\w.-]*(?:/[\w.-]+)?#\d+"
                              r"|(?i:\b(?:it|the|this|that|a|an|issue|pr|pull request|canonical|complet\w*|merg\w*|land\w*|clos\w*|finish\w*|resolv\w*|done|of|on|to|be|for|when)\b)")
CURRENT_TRANSPORT = "helper"
CURRENT_BUCKET = "unknown"
CURRENT_IS_WRITE = False
CURRENT_RETRY_FIELDS: dict[str, Any] = {}
CURRENT_RETRY_SUMMARY: Optional[github_api_core.RetrySummary] = None
NEXT_READS: github_next_reads.NextReads | None = None
DECISION_DISCUSSIONS: dict[tuple[str, int], dict[str, Any]] = {}
RETRY_SUMMARY_LOCK = threading.Lock()
PLAN_SECTION_NAMES = frozenset(
    {
        "Objective",
        "Finish Line",
        "Current Status",
        "Scope",
        "Acceptance Criteria",
        "Relationships",
        "Validation",
        "Decisions",
        "Open Questions",
    }
)

PLAN_COMMAND_CONTEXT: dict[str, tuple[str, str, bool]] = {
    "index": ("composite", "mixed", False),
    "search": ("composite", "mixed", False),
    "show": ("composite", "mixed", False),
    "claim": ("composite", "mixed", True),
    "release-claim": ("composite", "mixed", True),
    "release": ("composite", "mixed", True),
    "wait": ("composite", "mixed", True),
    "create": ("composite", "mixed", True),
    "update-section": ("rest_api", "rest_core", True),
    "link": ("rest_api", "rest_core", True),
    "unlink": ("rest_api", "rest_core", True),
    "deps": ("rest_api", "rest_core", False),
    "next": ("composite", "mixed", False),
    "close": ("composite", "mixed", True),
    "reconcile-landing": ("composite", "mixed", True),
    "reconcile-status": ("composite", "rest_core", False),
    "project-add": ("gh_cli_graphql", "graphql", True),
    "project-set": ("gh_cli_graphql", "graphql", True),
    "project-list": ("gh_cli_graphql", "graphql", False),
    "ensure-labels": ("rest_api", "rest_core", True),
    "milestone-list": ("rest_api", "rest_core", False),
    "milestone-show": ("rest_api", "rest_core", False),
    "milestone-create": ("rest_api", "rest_core", True),
    "milestone-update": ("rest_api", "rest_core", True),
    "milestone-close": ("rest_api", "rest_core", True),
}

DEFAULT_CONFIG: dict[str, Any] = {
    "labels": {
        "audit": "audit",
        "own_project": "own-project",
    },
    "label_defs": {
        **github_agent.LABEL_DEFS,
        "audit": {"color": "d4c5f9", "description": "Question or completed work for the weekly direction audit"},
        "own-project": {"color": "c2e0c6", "description": "Own-project work in a mixed repository; counted as own by the weekly direction audit"},
    },
    "default_sections": [
        "Finish Line",
        "Current Status",
        "Relationships",
        "Acceptance Criteria",
        "Open Questions",
    ],
    "projects": {"enabled": True, "owner": None, "default_project": None},
    "workflow": {"default_manager": None, "repo_managers": {}},
    "project_fields": {
        "focus": "Focus",
        "manager": "Manager",
        "finish_line": "Finish Line",
    },
}

class PlanError(Exception):
    def __init__(
        self,
        message: str,
        *,
        failure: Optional[github_api_core.FailureDetail] = None,
        api_result: Optional[dict[str, Any]] = None,
        payload: Optional[dict[str, Any]] = None,
    ):
        super().__init__(github_api_core.redact_string(message))
        self.failure = failure
        self.api_result = github_api_core.redact_body(api_result) if api_result is not None else None
        self.payload = github_api_core.redact_body(payload or {})


class ClassifiedPlanError(PlanError):
    def __init__(
        self,
        code: str,
        message: str,
        *,
        retry_at: Optional[int] = None,
        failure: Optional[github_api_core.FailureDetail] = None,
        api_result: Optional[dict[str, Any]] = None,
        payload: Optional[dict[str, Any]] = None,
    ):
        super().__init__(message, failure=failure, api_result=api_result, payload=payload)
        self.code = code
        self.retry_at = retry_at


def plan_cancelled(exc: PlanError) -> bool:
    """A Ctrl-C that a retry wait turned into a result, not an exception."""
    return exc.failure is not None and exc.failure.cause == "cancelled"


def raise_if_cancelled(exc: PlanError) -> None:
    if plan_cancelled(exc):
        raise exc


def record_retry_fields(result: github_api_core.ApiResult) -> None:
    record_retry_summary(result.retry_summary)


def record_retry_summary(summary: Optional[github_api_core.RetrySummary]) -> None:
    global CURRENT_RETRY_FIELDS, CURRENT_RETRY_SUMMARY
    if summary is None:
        return
    with RETRY_SUMMARY_LOCK:
        CURRENT_RETRY_SUMMARY = github_api_core.aggregate_retry_summaries(
            [item for item in (CURRENT_RETRY_SUMMARY, summary) if item is not None]
        )
        CURRENT_RETRY_FIELDS = CURRENT_RETRY_SUMMARY.as_dict() if CURRENT_RETRY_SUMMARY else {}


def record_retry_metadata(result: dict[str, Any]) -> None:
    """Include the shared milestone backend's own transport receipt."""
    keys = ("attempts", "elapsed_wait", "retry_eligible", "last_actor", "last_bucket",
            "outcome_certainty", "reconciliation", "recommended_next_action", "effective_deadline")
    if all(key in result for key in keys):
        record_retry_summary(github_api_core.RetrySummary(**{key: result[key] for key in keys},
            exhausted_reason=result.get("retry_exhausted_reason"), wait_cause=result.get("wait_cause")))


def die(
    message: str,
    *,
    detail: str | None = None,
    code: int = 1,
    error_code: str | None = None,
    retry_at: int | None = None,
    failure: github_api_core.FailureDetail | None = None,
    api_result: dict[str, Any] | None = None,
    extra_payload: dict[str, Any] | None = None,
) -> NoReturn:
    if failure is None:
        failure = github_api_core.FailureDetail(
            cause=error_code or "plan_error",
            message=message,
            retryable=False,
            fallback_eligible=False,
            disposition="stop",
            write_outcome="not_started" if CURRENT_IS_WRITE else None,
        )
    payload: dict[str, Any] = dict(extra_payload or {})
    if detail:
        payload["detail"] = detail.strip()
    if api_result is not None:
        payload["api_result"] = api_result
    expected_actor = (
        api_result["expected_actor"]
        if api_result is not None and "expected_actor" in api_result
        else EXPECTED_ACTOR
    )
    envelope = github_api_core.terminal_failure(
        failure,
        operation=CURRENT_OPERATION,
        payload=payload,
        expected_actor=expected_actor,
        transport=CURRENT_TRANSPORT,
        bucket=CURRENT_BUCKET,
        exit_code=code,
        error=message,
        error_code=error_code,
    )
    if api_result is not None:
        for key in (
            "actor",
            "status",
            "request_id",
            "quota",
            "rate_limit",
            "retry_at",
            "retry_after",
            "graphql_operation",
            "completed_steps",
            "failed_step",
            *github_api_core.RETRY_TERMINAL_KEYS,
        ):
            if api_result.get(key) is not None:
                envelope[key] = api_result[key]
    if retry_at is not None:
        envelope["retry_at"] = retry_at
    if CURRENT_RETRY_FIELDS:
        envelope.update(CURRENT_RETRY_FIELDS)
    github_api_core.emit_terminal(envelope, stderr_message=f"error: {message}")
    raise SystemExit(code)


def emit(payload: Any) -> None:
    if isinstance(payload, dict) and CURRENT_RETRY_FIELDS:
        payload = {**payload, **CURRENT_RETRY_FIELDS}
    actor = payload.get("actor") if isinstance(payload, dict) else None
    expected_actor = payload.get("expected_actor", EXPECTED_ACTOR) if isinstance(payload, dict) else EXPECTED_ACTOR
    completed_steps = payload.get("completed_steps") if isinstance(payload, dict) else None
    github_api_core.emit_terminal(
        github_api_core.terminal_success(
            payload,
            operation=CURRENT_OPERATION,
            actor=actor,
            expected_actor=expected_actor,
            transport=CURRENT_TRANSPORT,
            bucket=CURRENT_BUCKET,
            completed_steps=completed_steps if isinstance(completed_steps, list) else None,
        )
    )


def get_runtime_home() -> pathlib.Path:
    if os.environ.get("CODE_HOME"):
        return pathlib.Path(os.environ["CODE_HOME"]).expanduser()
    if os.environ.get("CODEX_HOME"):
        return pathlib.Path(os.environ["CODEX_HOME"]).expanduser()
    code_home = pathlib.Path("~/.code").expanduser()
    if (code_home / "skills").is_dir():
        return code_home
    return pathlib.Path("~/.codex").expanduser()


def workspace_config_path() -> pathlib.Path:
    return get_runtime_home() / "github-planning.json"


def comment_route() -> tuple[str, str, Optional[str]]:
    """Resolve the same explicit actor route used by plan writes."""
    skip_bot = os.environ.get("GH_PLAN_SKIP_BOT") == "1"
    if BOT_GH.exists() and not skip_bot:
        return "automation-gh", str(BOT_GH), EXPECTED_ACTOR
    if skip_bot:
        return "active-gh-user", "gh", None

    failure = github_api_core.FailureDetail(
        cause="invalid_credentials",
        message="Automation GitHub helper is unavailable and active auth was not explicitly authorized",
        retryable=False,
        fallback_eligible=True,
        disposition="requires_authorization",
        write_outcome="not_started",
        failed_step="auth_selection",
    )
    result = github_api_core.ApiResult(
        ok=False,
        status=0,
        body=None,
        operation=CURRENT_OPERATION,
        expected_actor=EXPECTED_ACTOR,
        host=github_api_core.DEFAULT_HOST,
        transport="rest_api",
        bucket="rest_core",
        failure=failure,
        failed_step="auth_selection",
    )
    raise PlanError(failure.message, failure=failure, api_result=result.as_dict())


def merge_completed_steps(*groups: list[str] | None) -> list[str]:
    merged: list[str] = []
    for group in groups:
        for step in group or []:
            if step not in merged:
                merged.append(step)
    return merged


def plan_error_from_issue(
    exc: github_issue_core.IssueError,
    *,
    completed_steps: list[str] | None = None,
) -> PlanError:
    combined_steps = merge_completed_steps(completed_steps, exc.failure.completed_steps)
    exc.failure.completed_steps = combined_steps
    api_result = dict(exc.api_result or {})
    if api_result:
        api_result["completed_steps"] = combined_steps
        api_result["failed_step"] = api_result.get("failed_step") or exc.failure.failed_step
        nested_failure = api_result.get("failure")
        if isinstance(nested_failure, dict):
            api_result["failure"] = {**nested_failure, "completed_steps": combined_steps}
    return PlanError(
        str(exc),
        failure=exc.failure,
        api_result=api_result or None,
        payload=exc.payload,
    )


def plan_error_from_comment(
    exc: github_comment_core.CommentError,
    *,
    completed_steps: list[str] | None = None,
) -> PlanError:
    combined_steps = merge_completed_steps(completed_steps, exc.failure.completed_steps)
    exc.failure.completed_steps = combined_steps
    api_result = dict(exc.api_result or {})
    if api_result:
        api_result["completed_steps"] = combined_steps
        api_result["failed_step"] = api_result.get("failed_step") or exc.failure.failed_step
        nested_failure = api_result.get("failure")
        if isinstance(nested_failure, dict):
            api_result["failure"] = {**nested_failure, "completed_steps": combined_steps}
    return PlanError(
        str(exc),
        failure=exc.failure,
        api_result=api_result or None,
        payload=exc.payload,
    )


def plan_close_reason(value: str) -> str:
    normalized = value.strip().lower().replace("-", "_").replace(" ", "_")
    if normalized not in {"completed", "not_planned"}:
        raise PlanError("Close reason must be completed or not planned")
    return normalized


def run_raw(
    args: list[str],
    *,
    input_text: str | None = None,
    check: bool = True,
    prefer_active: bool = False,
    operation: str | None = None,
    is_write: bool | None = None,
    bucket: str | None = None,
    graphql_operation: github_api_core.GraphQLOperation | None = None,
    completed_steps: list[str] | None = None,
    failed_step: str = "gh_invocation",
    repository: str | None = None,
    include_archived: bool = False,
) -> tuple[str, str, str]:
    """Run gh through the configured actor without implicit identity fallback."""
    tried: list[tuple[str, subprocess.CompletedProcess[str]]] = []
    skip_bot = os.environ.get("GH_PLAN_SKIP_BOT") == "1"
    bot_enabled = BOT_GH.exists() and not skip_bot
    active_first = prefer_active and os.environ.get("GH_PLAN_ALLOW_ACTIVE_FIRST") == "1"
    commands: list[tuple[str, list[str]]] = []
    if active_first:
        commands.append(("active-gh-user", ["gh", *args]))
    elif bot_enabled:
        commands.append(("automation-gh", [str(BOT_GH), *repository_scope.include_archived_arguments(include_archived), *args]))
    elif skip_bot:
        commands.append(("active-gh-user", ["gh", *args]))
    else:
        inferred = github_api_core.infer_gh_command_context(args, input_text=input_text)
        resolved_is_write = inferred.is_write if is_write is None else is_write
        failure = github_api_core.FailureDetail(
            cause="invalid_credentials",
            message="Automation GitHub helper is unavailable and active auth was not explicitly authorized",
            retryable=False,
            fallback_eligible=True,
            disposition="requires_authorization",
            write_outcome="not_started" if resolved_is_write else None,
            completed_steps=list(completed_steps or []),
            failed_step="auth_selection",
        )
        auth_result = github_api_core.ApiResult(
            ok=False,
            status=0,
            body=None,
            operation=operation or CURRENT_OPERATION,
            expected_actor=EXPECTED_ACTOR,
            host=github_api_core.DEFAULT_HOST,
            transport=inferred.transport,
            bucket=bucket or inferred.bucket,
            graphql_operation=graphql_operation or inferred.graphql_operation,
            completed_steps=list(completed_steps or []),
            failure=failure,
            failed_step="auth_selection",
        )
        raise PlanError(failure.message, failure=failure, api_result=auth_result.as_dict())

    route_actor, command = commands[-1]
    inferred = github_api_core.infer_gh_command_context(args, input_text=input_text)
    resolved_is_write = inferred.is_write if is_write is None else is_write
    resolved_bucket = bucket or inferred.bucket
    resolved_graphql_operation = graphql_operation or inferred.graphql_operation
    resolved_operation = operation or CURRENT_OPERATION
    request_repository = repository if repository is not None else github_api_core.github_http_cache.repository_from_command(args)
    request_env = {**os.environ, "GH_REPO": repository} if repository is not None else None
    initial_retry_actor = route_actor if route_actor == "active-gh-user" else EXPECTED_ACTOR
    initial_expected_actor = None if route_actor == "active-gh-user" else EXPECTED_ACTOR
    retry_rule, _ = github_api_core.operation_retry_rule(resolved_operation)
    if route_actor != "active-gh-user":
        try:
            initial_retry_actor, initial_expected_actor, identity_prefix = github_api_core.request_identity(
                operation=resolved_operation, is_write=resolved_is_write or inferred.is_write,
                gh_cmd=command[0], gh_prefix_args=[], actor=initial_retry_actor,
                expected_actor=initial_expected_actor,
                repository=request_repository,
                preserve_identity=bool(prefer_active and retry_rule and
                                       retry_rule.actor_policy == "automation_required_with_explicit_project_override"),
            )
        except github_identity.GitHubAppError as error:
            result = github_api_core._identity_failure(
                error, operation=resolved_operation, is_write=resolved_is_write,
                actor=initial_retry_actor, expected_actor=initial_expected_actor, host=None, bucket=resolved_bucket,
            )
            raise PlanError(str(error), failure=result.failure, api_result=result.as_dict()) from error
        command = [command[0], *identity_prefix, *command[1:]]
    probe_allowed = bool(
        retry_rule and retry_rule.retry_eligibility in {"safe", "conditional"}
    )

    if not check:
        unchecked_timeout = github_api_core.remaining_retry_timeout_seconds()
        if unchecked_timeout <= 0:
            return route_actor, "", "GitHub command skipped because the retry deadline expired"
        try:
            unchecked = subprocess.run(
                command,
                input=input_text,
                text=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=request_env,
                timeout=unchecked_timeout,
            )
        except subprocess.TimeoutExpired:
            return route_actor, "", "GitHub command exceeded the effective retry deadline"
        return route_actor, unchecked.stdout, unchecked.stderr

    last_proc: subprocess.CompletedProcess[str] | None = None
    last_display_actor = route_actor

    def attempt(timeout_seconds: Optional[float] = None) -> github_api_core.ApiResult:
        nonlocal last_proc, last_display_actor
        attempt_started = time.monotonic()
        try:
            proc = subprocess.run(
                command,
                input=input_text,
                text=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=request_env,
                timeout=timeout_seconds,
            )
        except subprocess.TimeoutExpired as exc:
            partial_stderr = github_api_core.subprocess_output_text(exc.stderr).strip()
            timeout_message = "GitHub command exceeded the effective retry deadline"
            proc = subprocess.CompletedProcess(
                args=command,
                returncode=124,
                stdout="",
                stderr="\n".join(part for part in (partial_stderr, timeout_message) if part),
            )
            last_proc = proc
            tried.append((route_actor, proc))
            result = github_api_core.subprocess_timeout_result(
                operation=resolved_operation,
                is_write=resolved_is_write,
                actor=initial_retry_actor,
                expected_actor=initial_expected_actor,
                host=github_api_core.DEFAULT_HOST,
                transport=inferred.transport,
                bucket=resolved_bucket,
                graphql_operation=resolved_graphql_operation,
                completed_steps=completed_steps,
                failed_step=failed_step,
                stderr=exc.stderr,
            )
            last_display_actor = result.actor or route_actor
            return result
        last_proc = proc
        tried.append((route_actor, proc))
        reported_actor = github_api_core.actor_from_gh_stderr(proc.stderr)
        authorized_fallback = github_api_core.active_fallback_was_authorized(proc.stderr)
        actual_actor = reported_actor or initial_retry_actor
        if "--include" in args:
            status, headers, _ = github_api_core.parse_gh_include_output(proc.stdout)
            endpoint = next((item for item in args if re.match(
                r"^/?(?:repos/|repositories/|orgs/|users/|user(?:/|$)|app/|installation/|search/|graphql$|rate_limit$)", item
            )), "")
            method_flag = "-X" if "-X" in args else "--method" if "--method" in args else None
            method = args[args.index(method_flag) + 1] if method_flag else "GET"
            github_api_core.github_request_usage.record_response(
                method=method, path=endpoint, status=status, headers=headers,
                operation=resolved_operation, actor=actual_actor, bucket=resolved_bucket, host=github_api_core.DEFAULT_HOST,
            )
        expected_context_actor = None if authorized_fallback else initial_expected_actor
        last_display_actor = reported_actor or route_actor
        if proc.returncode == 0:
            return github_api_core.ApiResult(
                ok=True,
                status=0,
                body=None,
                operation=resolved_operation,
                actor=actual_actor,
                expected_actor=expected_context_actor,
                host=github_api_core.DEFAULT_HOST,
                transport=inferred.transport,
                bucket=resolved_bucket,
                graphql_operation=resolved_graphql_operation,
                completed_steps=list(completed_steps or []),
            )
        result = github_api_core.legacy_process_result(
            proc.returncode,
            proc.stdout,
            proc.stderr,
            operation=resolved_operation,
            is_write=resolved_is_write,
            actor=actual_actor,
            expected_actor=expected_context_actor,
            transport=inferred.transport,
            bucket=resolved_bucket,
            graphql_operation=resolved_graphql_operation,
            completed_steps=completed_steps,
            failed_step=failed_step,
        )
        if (
            probe_allowed
            and result.failure
            and result.failure.cause in github_api_core.PRIMARY_RATE_LIMIT_CAUSES
            and not result.failure.rate_limit
        ):
            probe_timeout = timeout_seconds
            if probe_timeout is not None:
                probe_timeout -= time.monotonic() - attempt_started
                if probe_timeout <= 0:
                    return result
            probe = github_api_core.rate_limit_probe(
                gh_cmd=command[0],
                actor=actual_actor,
                expected_actor=expected_context_actor,
                timeout_seconds=probe_timeout,
            )
            result = github_api_core.legacy_process_result(
                proc.returncode,
                proc.stdout,
                proc.stderr,
                operation=resolved_operation,
                is_write=resolved_is_write,
                actor=actual_actor,
                expected_actor=expected_context_actor,
                transport=inferred.transport,
                bucket=resolved_bucket,
                graphql_operation=resolved_graphql_operation,
                completed_steps=completed_steps,
                failed_step=failed_step,
                rate_limit_result=probe,
            )
        return result

    retried = github_api_core.run_with_retry(
        lambda: attempt(),
        operation=resolved_operation,
        is_write=resolved_is_write,
        actor=initial_retry_actor,
        expected_actor=initial_expected_actor,
        bucket=resolved_bucket,
        attempt_with_timeout=lambda timeout: attempt(timeout),
        repository=request_repository,
        retry_runtime=NEXT_READS.retry_runtime if NEXT_READS is not None and not resolved_is_write else None,
    )
    record_retry_fields(retried)
    if last_proc is None:
        raise PlanError("gh command did not execute", failure=retried.failure, api_result=retried.as_dict())
    if retried.ok:
        return last_display_actor, last_proc.stdout, last_proc.stderr
    detail = "\n".join(
        f"[{name}] exit={tried_proc.returncode}\n{tried_proc.stderr.strip()}"
        for name, tried_proc in tried
        if tried_proc.stderr.strip()
    )
    message = retried.failure.message if retried.failure else detail or last_proc.stdout or "gh command failed"
    raise PlanError(
        f"gh command failed: {message}",
        failure=retried.failure,
        api_result=retried.as_dict(),
    )


PROJECT_CACHE: dict[tuple[Any, ...], Any] = {}
GRAPHQL_PREFLIGHT_MINIMUM = 25
NEXT_PROJECT_ITEM_LIMIT = 1000
NEXT_RELATIONSHIP_LIMIT = 100
NEXT_PLAN_INVENTORY_LIMIT = 1000
NEXT_DEFAULT_SCAN_LIMIT = 500


def classify_project_error(message: str) -> str:
    lowered = message.lower()
    if "rate limit" in lowered or "graphql" in lowered or "secondary rate" in lowered:
        return "rate_limited"
    if (
        "resource not accessible" in lowered
        or "forbidden" in lowered
        or "permission denied" in lowered
        or "must have admin rights" in lowered
        or ("403" in lowered and "project" in lowered)
    ):
        return "project_auth_denied"
    if "not in project" in lowered:
        return "not_in_project"
    if "field not found" in lowered or "unknown option" in lowered or "no such field" in lowered:
        return "field_or_option_missing"
    if "could not resolve" in lowered or "not found" in lowered or "lookup" in lowered:
        return "lookup_stale"
    return "project_update_failed"


def project_error(
    message: str,
    *,
    retry_at: int | None = None,
    source: PlanError | None = None,
) -> ClassifiedPlanError:
    return ClassifiedPlanError(
        "cancelled" if source is not None and plan_cancelled(source) else classify_project_error(message),
        message,
        retry_at=retry_at,
        failure=source.failure if source else None,
        api_result=source.api_result if source else None,
    )


def project_failure_payload(
    exc: PlanError,
    *,
    owner: str | None = None,
    project: str | None = None,
    operation: str | None = None,
    non_blocking: bool = False,
) -> dict[str, Any]:
    payload: dict[str, Any] = {"error": str(exc), "error_code": classify_project_error(str(exc))}
    if isinstance(exc, ClassifiedPlanError):
        payload["error_code"] = exc.code
        if exc.retry_at is not None:
            payload["retry_at"] = exc.retry_at
    if exc.api_result is not None:
        payload["api_result"] = exc.api_result
    if owner or project:
        payload["target"] = {"owner": owner, "project": project}
    if operation:
        payload["operation"] = operation
    if non_blocking:
        payload["warning"] = True
        payload["blocking"] = False
        payload["message"] = "Issue operation completed; Project reconciliation needs follow-up."
        if payload.get("error_code") == "lookup_stale":
            payload["recommended_action"] = (
                "Check planning.projects owner/default_project config, disable Projects, "
                "create the Project, or verify auth can see it."
            )
            payload["recommended_actions"] = [
                "Check planning.projects owner/default_project config.",
                "Create or rename the configured Project if it is intentionally missing.",
                "Verify the acting GitHub identity can see the Project.",
                "Disable Project sync if this repo or workspace should not use Projects.",
            ]
        elif payload.get("error_code") == "project_auth_denied":
            payload["recommended_action"] = (
                "Grant the automation identity access to the Project, use Project-capable "
                "auth for this operation, disable Project sync, or fix stale Project config."
            )
            payload["recommended_actions"] = [
                "Grant the automation identity access to the Project.",
                "Use Project-capable auth for this operation.",
                "Disable Project sync if this repo or workspace should not use Projects.",
                "Fix planning.projects owner/default_project config if it is stale.",
            ]
    return payload


def ensure_graphql_budget(
    *,
    prefer_active: bool = False,
    recoverable: bool = False,
    minimum: int = GRAPHQL_PREFLIGHT_MINIMUM,
) -> None:
    def probe() -> github_api_core.ApiResult:
        try:
            actor, data = gh_json(
                ["api", *API_VERSION_ARGS, "rate_limit"],
                prefer_active=prefer_active,
            )
        except PlanError as exc:
            if isinstance(exc, ClassifiedPlanError):
                raise
            if recoverable:
                raise project_error(f"rate_limit preflight failed: {exc}", source=exc) from exc
            raise
        resources = data.get("resources") if isinstance(data, dict) else None
        graphql = resources.get("graphql") if isinstance(resources, dict) else None
        if not isinstance(graphql, dict):
            return github_api_core.ApiResult(
                ok=True,
                status=200,
                body=data,
                operation=CURRENT_OPERATION,
                actor=actor,
                host=github_api_core.DEFAULT_HOST,
                transport="rest_api",
                bucket="graphql",
            )
        remaining = graphql.get("remaining")
        reset = graphql.get("reset")
        rate_limit = github_api_core.RateLimitInfo(
            limit=graphql.get("limit") if isinstance(graphql.get("limit"), int) else None,
            remaining=remaining if isinstance(remaining, int) else None,
            reset=reset if isinstance(reset, int) else None,
            resource="graphql",
        )
        if not isinstance(remaining, int) or remaining >= minimum:
            return github_api_core.ApiResult(
                ok=True,
                status=200,
                body=data,
                operation=CURRENT_OPERATION,
                actor=actor,
                host=github_api_core.DEFAULT_HOST,
                transport="rest_api",
                bucket="graphql",
                rate_limit=rate_limit,
            )
        failure = github_api_core.FailureDetail(
            cause="graphql_primary_rate_limited",
            message=(
                f"GraphQL quota too low for Project operation: "
                f"remaining={remaining}, minimum={minimum}"
            ),
            retryable=True,
            fallback_eligible=False,
            disposition="retry",
            rate_limit=rate_limit.as_dict(),
        )
        return github_api_core.ApiResult(
            ok=False,
            status=200,
            body=data,
            operation=CURRENT_OPERATION,
            actor=actor,
            host=github_api_core.DEFAULT_HOST,
            transport="rest_api",
            bucket="graphql",
            rate_limit=rate_limit,
            failure=failure,
            failed_step="graphql_preflight",
        )

    attempts_before = CURRENT_RETRY_SUMMARY.attempts if CURRENT_RETRY_SUMMARY is not None else 0
    result = github_api_core.run_with_retry(
        probe,
        operation=CURRENT_OPERATION,
        is_write=False,
        bucket="graphql",
        retry_runtime=NEXT_READS.retry_runtime if NEXT_READS is not None else None,
    )
    attempts_after_nested = CURRENT_RETRY_SUMMARY.attempts if CURRENT_RETRY_SUMMARY is not None else 0
    nested_attempts = max(0, attempts_after_nested - attempts_before)
    summary = result.retry_summary
    if summary is not None:
        record_retry_summary(
            replace(summary, attempts=max(0, summary.attempts - nested_attempts))
        )
    if result.ok:
        return
    payload = result.as_dict()
    retry_at = payload.get("retry_at")
    raise ClassifiedPlanError(
        "cancelled" if result.failure and result.failure.cause == "cancelled" else "rate_limited",
        result.failure.message if result.failure else "GraphQL quota preflight failed",
        retry_at=int(retry_at) if isinstance(retry_at, (int, float)) else None,
        failure=result.failure,
        api_result=payload,
    )


def gh_json(
    args: list[str],
    *,
    input_text: str | None = None,
    prefer_active: bool = False,
    operation: str | None = None,
    is_write: bool | None = None,
    bucket: str | None = None,
    graphql_operation: github_api_core.GraphQLOperation | None = None,
) -> tuple[str, Any]:
    actor, stdout, _ = run_raw(
        args,
        input_text=input_text,
        prefer_active=prefer_active,
        operation=operation,
        is_write=is_write,
        bucket=bucket,
        graphql_operation=graphql_operation,
    )
    if not stdout.strip():
        return actor, None
    try:
        return actor, json.loads(stdout)
    except json.JSONDecodeError as exc:
        raise PlanError(f"Expected JSON from gh, got: {stdout[:300]}") from exc


def plan_read_error(exc: Exception) -> PlanError:
    if isinstance(exc, github_read.GitHubReadError):
        error = PlanError(str(exc), failure=exc.result.failure, api_result=exc.result.as_dict())
    elif isinstance(exc, github_next_reads.CancelledError):
        error = PlanError(
            "GitHub read cancelled",
            failure=github_api_core.FailureDetail(
                cause="cancelled", message="GitHub read cancelled", retryable=False, fallback_eligible=False, disposition="stop"
            ),
        )
    elif isinstance(exc, (github_read.GitHubReadShapeError, github_read.RepositoryInventoryUnavailable)):
        error = PlanError(
            str(exc),
            failure=github_api_core.FailureDetail(
                cause="invalid_response",
                message=str(exc),
                retryable=exc.retryable,
                fallback_eligible=False,
                disposition="retry" if exc.retryable else "stop",
            ),
        )
    else:
        error = PlanError(str(exc))
    error.__cause__ = exc
    return error


def api_json(method: str, path: str, payload: Any = None, **kwargs: Any) -> tuple[str, Any]:
    if NEXT_READS is not None and method.upper() == "GET" and payload is None:
        try:
            return NEXT_READS.observe(path, lambda: api_json_uncached(method, path, payload, **kwargs))
        except (github_next_reads.ReadDeadline, github_next_reads.CancelledError, github_read.GitHubReadError, github_read.GitHubReadShapeError) as exc:
            raise plan_read_error(exc) from exc
    return api_json_uncached(method, path, payload, **kwargs)


def api_json_uncached(
    method: str,
    path: str,
    payload: Any = None,
    *,
    operation: str | None = None,
    is_write: bool | None = None,
    bucket: str | None = None,
    graphql_operation: github_api_core.GraphQLOperation | None = None,
    completed_steps: list[str] | None = None,
    failed_step: str | None = None,
    repository: str | None = None,
    include_archived: bool = False,
) -> tuple[str, Any]:
    resolved_graphql_operation = graphql_operation
    if github_api_core.is_graphql_path(path) and resolved_graphql_operation is None:
        resolved_graphql_operation = github_api_core.infer_graphql_operation_type(payload)
    resolved_is_write = github_api_core.infer_is_write(
        method,
        path,
        payload,
        explicit_is_write=is_write,
        graphql_operation=resolved_graphql_operation,
    )
    resolved_bucket = bucket or ("graphql" if github_api_core.is_graphql_path(path) else "rest_core")
    # Mutation preflights/readbacks and explicitly selected active-auth routes
    # retain their existing uncached transport.
    if (
        method.upper() == "GET" and payload is None and resolved_bucket == "rest_core"
        and not resolved_is_write and not CURRENT_IS_WRITE
        and CURRENT_OPERATION in {"github.plan.show", "github.plan.index", "github.plan.next"}
        and BOT_GH.exists() and EXPECTED_ACTOR
        and os.environ.get("GH_PLAN_SKIP_BOT") != "1"
        and os.environ.get("GH_PLAN_ALLOW_ACTIVE_FIRST") != "1"
        and not github_identity.active_auth_fallback_allowed()
        and not github_identity.own_user_opted_in()
    ):
        read_deadline = time.time() + github_api_core.remaining_retry_timeout_seconds()
        if NEXT_READS is not None and NEXT_READS.deadline is not None:
            read_deadline = min(NEXT_READS.deadline, time.time() + github_api_core.default_retry_policy().max_wait_seconds)
        reader = github_read.GitHubReader(
            gh_cmd=str(BOT_GH), expected_actor=EXPECTED_ACTOR, actor=EXPECTED_ACTOR,
            operation=operation or CURRENT_OPERATION, strict_actor=True,
            cache_enabled=True, cache_revalidate=True,
            deadline_at=read_deadline,
            retry_runtime=NEXT_READS.retry_runtime if NEXT_READS is not None else None,
            # Transport selects the App from the request path, so a wait or
            # blocker in another owner's repository is checked against that
            # owner's App rather than the command repository's.
            repository=repository or github_api_core.github_http_cache.repository_from_path(path),
        )
        reader.completed_steps = list(completed_steps or [])
        try:
            result = reader.request("GET", path, step=failed_step or "gh_invocation")
        except github_read.GitHubReadError as exc:
            record_retry_fields(exc.result)
            raise PlanError(str(exc), failure=exc.result.failure, api_result=exc.result.as_dict()) from exc
        record_retry_fields(result)
        return "automation-gh", result.body
    args = [
        "api",
        *API_VERSION_ARGS,
        "-X",
        method.upper(),
        path.lstrip("/"),
        "--include",
    ]
    input_text = None
    if payload is not None or method.upper() in ("POST", "PUT", "PATCH"):
        args.extend(["--input", "-"])
        input_text = json.dumps(payload if payload is not None else {})
    actor, stdout, _ = run_raw(
        args,
        **({"include_archived": True} if include_archived else {}),
        input_text=input_text,
        operation=operation or CURRENT_OPERATION,
        is_write=resolved_is_write,
        bucket=resolved_bucket,
        graphql_operation=resolved_graphql_operation,
        completed_steps=completed_steps,
        failed_step=failed_step or "gh_invocation",
        repository=repository,
    )
    status, headers, body = github_api_core.parse_gh_include_output(stdout)
    if status == 0:
        status = 200
    rate_limit = github_api_core.RateLimitInfo.from_headers(headers)
    if not 200 <= status < 300 or (status == 200 and github_api_core.is_graphql_rate_limit_body(body)):
        failure = github_api_core.classify_error(status, headers, body, is_write=resolved_is_write)
        failure.completed_steps = completed_steps or []
        failure.failed_step = failed_step or f"http_{status}"
        result = github_api_core.ApiResult(
            ok=False,
            status=status,
            body=body,
            headers=headers,
            request_id=headers.get("x-github-request-id"),
            rate_limit=rate_limit if rate_limit.is_populated() else None,
            failure=failure,
            operation=operation or CURRENT_OPERATION,
            actor=actor,
            expected_actor=EXPECTED_ACTOR,
            host=github_api_core.DEFAULT_HOST,
            transport="graphql_api" if resolved_bucket == "graphql" else "rest_api",
            bucket=resolved_bucket,
            graphql_operation=resolved_graphql_operation,
            completed_steps=completed_steps or [],
            failed_step=failure.failed_step,
        )
        raise PlanError(failure.message, failure=failure, api_result=result.as_dict())
    return actor, body


def positive_limit(value: str) -> int:
    try:
        limit = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"invalid limit: {value}") from exc
    if limit <= 0:
        raise argparse.ArgumentTypeError(f"invalid limit: {value}")
    return limit


def path_with_query(path: str, params: dict[str, Any]) -> str:
    return f"{path}?{urllib.parse.urlencode(params)}"


def planning_read(repo: str | None, key: str, graph: Any, rest: Any, *, enabled: bool = True) -> Any:
    reader = next_graph_reader(repo) if enabled else None

    def read() -> Any:
        if reader is None:
            return rest()
        try:
            return graph(reader)
        except github_read.GitHubReadError as error:
            if error.rest_recovery_allowed:
                return rest()
            raise plan_read_error(error) from error
        except github_read.GitHubReadShapeError as error:
            if error.rest_recovery_allowed:
                return rest()
            raise plan_read_error(error) from error
        except (github_next_reads.ReadDeadline, KeyError, TypeError, ValueError) as error:
            raise plan_read_error(error) from error

    try:
        return NEXT_READS.observe(key, read, count_request=False) if NEXT_READS else read()
    except (
        github_read.GitHubReadError,
        github_read.GitHubReadShapeError,
        github_next_reads.ReadDeadline,
        github_next_reads.CancelledError,
    ) as observation_error:
        raise plan_read_error(observation_error) from observation_error


def claim_inventory(repo: str, number: int, *, cwd: pathlib.Path | None = None) -> dict[str, Any]:
    local = github_plan_claim.local_inventory(repo, number, cwd=cwd)
    branches = planning_read(
        repo,
        f"planning_branches:{repo.casefold()}",
        lambda reader: github_plan_graph.repository_names(reader, repo, "branches"),
        lambda: collect_paged_rest_items(
            f"/repos/{repo}/branches", query={}, bucket="rest_core", step_prefix="claim_remote_branches"
        )[1],
    )
    return {**local, "remote_branches": [branch["name"] for branch in branches]}


def read_planning_inventory(
    repo: str,
    *,
    kind: str = "issue",
    state: str = "open",
    sort: str = "created",
    direction: str = "desc",
    labels: list[str] | None = None,
    milestone: int | None = None,
    limit: int | None = None,
    metadata: dict[str, dict[str, Any]] | None = None,
) -> tuple[str, list[dict[str, Any]]]:
    def rest() -> tuple[str, list[dict[str, Any]]]:
        if metadata is not None:
            metadata.pop(repo, None)
        query = {
            "state": state,
            "sort": sort,
            "direction": direction,
            **({"labels": ",".join(labels)} if labels else {}),
            **({"milestone": milestone} if milestone is not None else {}),
        }
        return collect_paged_rest_items(
            f"/repos/{repo}/{'issues' if kind == 'issue' else 'pulls'}",
            query=query,
            bucket="rest_core",
            step_prefix="planning_inventory",
            limit=limit,
            issue_only=kind == "issue",
        )

    def graph(reader: github_read.GitHubReader) -> tuple[str, list[dict[str, Any]]]:
        rows = github_plan_graph.repository_records(
            reader,
            repo,
            kind=kind,
            state=state,
            sort=sort,
            direction=direction,
            labels=labels,
            milestone=milestone,
            limit=limit,
            metadata=metadata,
        )
        return reader.actor or "automation-gh", rows

    key = json.dumps(["planning_inventory", repo.casefold(), kind, state, sort, direction, labels, milestone, limit])
    return planning_read(repo, key, graph, rest)


def read_planning_connection(repo: str, number: int, field: str, *, limit: int | None = None) -> tuple[str, list[dict[str, Any]]]:
    endpoint = {"blockedBy": "dependencies/blocked_by", "blocking": "dependencies/blocking", "subIssues": "sub_issues"}.get(
        field, field
    )
    path = f"/repos/{repo}/issues/{number}/{endpoint}"

    def rest() -> tuple[str, list[dict[str, Any]]]:
        return collect_paged_rest_items(path, query={}, bucket="rest_core", step_prefix="planning_connection", limit=limit)

    if NEXT_READS is not None and NEXT_READS.observation(path_with_query(path, {"per_page": 100, "page": 1})) is not None:
        return rest()

    def graph(reader: github_read.GitHubReader) -> tuple[str, list[dict[str, Any]]]:
        rows = github_plan_graph.issue_connection(reader, repo, number, field, limit=limit)
        return reader.actor or "automation-gh", rows

    return planning_read(repo, f"planning_connection:{repo.casefold()}#{number}:{field}:{limit}", graph, rest)


def collect_paged_rest_items(
    path: str,
    *,
    query: dict[str, Any],
    bucket: str,
    step_prefix: str,
    limit: int | None = None,
    collection_key: str | None = None,
    issue_only: bool = False,
    completed_steps: list[str] | None = None,
    page_metadata: list[dict[str, Any]] | None = None,
    include_archived: bool = False,
) -> tuple[str, list[dict[str, Any]]]:
    actor = ""
    items: list[dict[str, Any]] = []
    steps = completed_steps if completed_steps is not None else []
    page = 1
    while limit is None or len(items) < limit:
        page_path = path_with_query(path, {**query, "per_page": 100, "page": page})
        page_actor, payload = api_json(
            "GET",
            page_path,
            bucket=bucket,
            completed_steps=steps,
            failed_step=f"{step_prefix}_page_{page}",
            **({"include_archived": True} if include_archived else {}),
        )
        if not actor:
            actor = page_actor
        if collection_key:
            page_items = payload.get(collection_key) if isinstance(payload, dict) else None
        else:
            page_items = payload
        if not isinstance(page_items, list):
            raise PlanError(f"GitHub {step_prefix} response did not contain a list")
        if page_metadata is not None and isinstance(payload, dict):
            page_metadata.append({key: value for key, value in payload.items() if key != collection_key})
        for item in page_items:
            if not isinstance(item, dict):
                raise PlanError(f"GitHub {step_prefix} response contained a non-object item")
            if issue_only and item.get("pull_request") is not None:
                continue
            items.append(item)
            if limit is not None and len(items) >= limit:
                break
        steps.append(f"{step_prefix}_page_{page}")
        if len(page_items) < 100:
            break
        page += 1
    return actor, items


def compact_dedupe_issue(issue: dict[str, Any]) -> dict[str, Any]:
    state = issue.get("state")
    return {
        "number": issue.get("number"),
        "title": issue.get("title"),
        "state": state.upper() if isinstance(state, str) else state,
        "url": issue.get("html_url") or issue.get("url"),
    }


def find_existing_plan_issues(
    repo: str,
    title: str,
    *,
    completed_steps: list[str],
) -> tuple[str, list[dict[str, Any]]]:
    escaped_title = title.replace("\\", "\\\\").replace('"', '\\"')
    actor, items = collect_paged_rest_items(
        "/search/issues",
        query={"q": repository_scope.search_query(f'"{escaped_title}" in:title repo:{repo} is:issue')},
        bucket="search",
        step_prefix="dedupe_plan_issues",
        limit=100,
        collection_key="items",
        issue_only=True,
        completed_steps=completed_steps,
    )
    exact = [compact_dedupe_issue(item) for item in items if item.get("title") == title]
    return actor, exact


def plan_error_status(error: PlanError) -> int | None:
    if not isinstance(error.api_result, dict):
        return None
    status = error.api_result.get("status")
    return status if isinstance(status, int) else None


def git_root(start: pathlib.Path | None = None) -> pathlib.Path | None:
    proc = subprocess.run(
        ["git", "rev-parse", "--show-toplevel"],
        cwd=start or pathlib.Path.cwd(),
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
    )
    if proc.returncode == 0:
        return pathlib.Path(proc.stdout.strip())
    return None


def repo_from_git(start: pathlib.Path | None = None) -> str | None:
    proc = subprocess.run(
        ["git", "remote", "get-url", "origin"],
        cwd=start or pathlib.Path.cwd(),
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
    )
    if proc.returncode != 0:
        return None
    try:
        return github_read.repo_from_remote_url(proc.stdout.strip())
    except ValueError:
        return None


def default_repo(explicit: str | None = None) -> str:
    if explicit:
        return explicit
    repo = repo_from_git()
    if repo:
        return repo
    actor, stdout, stderr = run_raw(["repo", "view", "--json", "nameWithOwner"], check=False)
    if not stdout.strip():
        raise PlanError("Could not resolve a GitHub repo; pass --repo OWNER/REPO")
    try:
        data = json.loads(stdout)
        return data["nameWithOwner"]
    except Exception as exc:  # pragma: no cover - defensive CLI UX
        raise PlanError("Could not resolve a GitHub repo; pass --repo OWNER/REPO") from exc


def deep_merge(base: dict[str, Any], incoming: dict[str, Any]) -> dict[str, Any]:
    merged = dict(base)
    for key, value in incoming.items():
        if isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key] = deep_merge(merged[key], value)
        else:
            merged[key] = value
    return merged


def repo_config_path(
    repo: str | None, *, checkout: str | pathlib.Path | None = None,
    discovery: dict[str, Any] | None = None,
) -> pathlib.Path | None:
    candidates: list[pathlib.Path] = [pathlib.Path(checkout).expanduser()] if checkout is not None else []
    root = git_root()
    if root:
        candidates.append(root)
    if repo:
        repo_name = repo.split("/", 1)[1]
        candidates.append(pathlib.Path.home() / "Developer" / repo_name)
    verified_checkout: pathlib.Path | None = None
    for candidate in candidates:
        if not candidate.exists():
            continue
        if repo and (repo_from_git(candidate) or "").casefold() != repo.casefold():
            continue
        verified_checkout = verified_checkout or candidate
        path = candidate / ".github/github.json"
        if path.exists():
            if discovery is not None:
                discovery.update({"repo": repo, "status": "discovered", "path": str(path)})
            return path
    if discovery is not None:
        discovery.update({
            "repo": repo,
            "status": "verified_defaults" if verified_checkout else "unavailable",
            "path": None,
        })
        if verified_checkout is None:
            discovery["next_action"] = "rerun_with_planning_checkout"
    return None


def load_config(
    repo: str | None = None, *, checkout: str | pathlib.Path | None = None,
    discovery: dict[str, Any] | None = None,
) -> dict[str, Any]:
    config = dict(DEFAULT_CONFIG)
    workspace_config = workspace_config_path()
    if workspace_config.exists():
        config = deep_merge(config, json.loads(workspace_config.read_text()))
    if discovery is not None:
        repo_config = repo_config_path(repo, checkout=checkout, discovery=discovery)
        discovery["workspace_config"] = str(workspace_config) if workspace_config.exists() else None
    else:
        repo_config = repo_config_path(repo, checkout=checkout) if checkout is not None else repo_config_path(repo)
    if repo_config and repo_config.exists():
        data = json.loads(repo_config.read_text())
        if isinstance(data.get("planning"), dict):
            config = deep_merge(config, data["planning"])
    for key in ("plan", "active", "blocked", "waiting", "stale", "done"):
        config["labels"].pop(key, None)
    return config


def resolve_manager_value(value: Any) -> str | None:
    if not value:
        return None
    raw_value = str(value).strip()
    if not raw_value:
        return None
    if raw_value.casefold().startswith("person:"):
        return resolve_person_for_project(raw_value)
    return raw_value


def resolve_required_manager_value(value: Any) -> str | None:
    raw_value = str(value).strip() if value else ""
    return resolve_manager_value(raw_value)


def resolve_person_for_project(value: str) -> str | None:
    if not PEOPLE_RESOLVER.exists():
        return None
    uv = shutil.which("uv")
    if not uv:
        return None
    try:
        command = [uv, "run", str(PEOPLE_RESOLVER), value, "--strict"]
        proc = subprocess.run(
            command,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=10,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    try:
        payload = json.loads(proc.stdout)
    except json.JSONDecodeError:
        return None
    match = payload.get("match") if isinstance(payload, dict) else None
    if not isinstance(match, dict):
        return None
    preferred = match.get("preferred_reference")
    if isinstance(preferred, str) and preferred.strip():
        return preferred.strip()
    display_name = match.get("display_name")
    if isinstance(display_name, str) and display_name.strip():
        return display_name.strip()
    return None


def issue_ref(ref: str, repo: str) -> tuple[str, int]:
    ref = ref.strip()
    url = re.search(r"github\.com/([^/]+/[^/]+)/issues/(\d+)", ref)
    if url:
        return url.group(1), int(url.group(2))
    full = re.fullmatch(r"([^/\s]+/[^#\s]+)#(\d+)", ref)
    if full:
        return full.group(1), int(full.group(2))
    if ref.startswith("#"):
        return repo, int(ref[1:])
    if ref.isdigit():
        return repo, int(ref)
    raise PlanError(f"Unsupported issue reference: {ref}")


def get_issue(ref: str, repo: str, *, graphql: bool = False) -> tuple[str, dict[str, Any]]:
    issue_repo, number = issue_ref(ref, repo)
    if graphql and next_graph_reader(issue_repo) is not None:
        path = f"/repos/{issue_repo}/issues/{number}"

        def graph(reader: github_read.GitHubReader) -> tuple[str, dict[str, Any]]:
            metadata = {}
            rows = github_plan_graph.planning_graph(
                reader, issue_repo, number=number, metadata=metadata, connection_fields=("labels",)
            )
            if issue_repo in metadata:
                rows[0]["_graph_repository"] = metadata[issue_repo]
            return reader.actor or "automation-gh", rows[0]

        def rest() -> tuple[str, Any]:
            read = lambda: api_json_uncached("GET", path, failed_step="get_issue")
            return NEXT_READS.request(read) if NEXT_READS is not None else read()

        actor, data = planning_read(issue_repo, path, graph, rest)
        data["repo"] = issue_repo
        return actor, data
    actor, data = api_json("GET", f"/repos/{issue_repo}/issues/{number}", failed_step="get_issue")
    data["repo"] = issue_repo
    return actor, data


def ensure_direction_label(repo: str) -> None:
    ensure_labels(repo, ["direction"], {"label_defs": {"direction": {
        "color": "5319e7", "description": "Work for the direction session"}}})


def label_direction_route(repo: str, number: int, actor: str | None, wait: dict[str, Any]) -> None:
    if not github_plan_next_actor.direction(actor, wait):
        return
    ensure_direction_label(repo)
    _, gh_cmd, expected = comment_route()
    try:
        github_issue_core.edit_issue(number, repo=repo, add_labels=["direction"],
                                     gh_cmd=gh_cmd, expected_actor=expected, operation=CURRENT_OPERATION)
    except github_issue_core.IssueError as exc:
        raise plan_error_from_issue(exc) from exc


def rest_edit_issue(
    repo: str,
    number: int,
    *,
    body: str | None = None,
    title: str | None = None,
    label_names: list[str] | None = None,
) -> tuple[str, dict[str, Any]]:
    if body is not None:
        status = section_map(body).get("Current Status", "")
        try:
            actor = github_plan_next_actor.read(status)
            wait = github_plan_wait.current({"body": body, "user": {"login": repo.split("/")[0]}}, [], {repo.split("/")[0]})
        except ValueError:
            actor, wait = None, {"waits": []}
        if github_plan_next_actor.direction(actor, wait):
            _, current = get_issue(str(number), repo)
            label_names = list(dict.fromkeys([*(label_names if label_names is not None else normalize_labels(current.get("labels"))), "direction"]))
            ensure_direction_label(repo)
    payload: dict[str, Any] = {}
    if body is not None:
        payload["body"] = body
    if title is not None:
        payload["title"] = title
    if label_names is not None:
        payload["labels"] = label_names
    if not payload:
        raise PlanError("No issue fields to update")
    actor, data = api_json(
        "PATCH",
        f"/repos/{repo}/issues/{number}",
        payload,
        failed_step="edit_issue",
    )
    if not isinstance(data, dict):
        raise PlanError("gh api issue edit returned no issue")
    data["repo"] = repo
    return actor, data


def compact_issue(issue: dict[str, Any]) -> dict[str, Any]:
    milestone = issue.get("milestone") or {}
    deps = issue.get("issue_dependencies_summary") or {}
    sub = issue.get("sub_issues_summary") or {}
    repo = issue.get("repo") or (issue.get("repository") or {}).get("full_name")
    return {
        "repo": repo,
        "number": issue.get("number"),
        "title": issue.get("title"),
        "state": issue.get("state"),
        "state_reason": issue.get("state_reason"),
        "updated_at": issue.get("updated_at") or issue.get("updatedAt"),
        "url": issue.get("html_url") or issue.get("url"),
        "labels": normalize_labels(issue.get("labels")),
        "milestone": milestone.get("title") if isinstance(milestone, dict) else None,
        "dependencies": {
            "blocked_by": deps.get("blocked_by"),
            "blocking": deps.get("blocking"),
        },
        "sub_issues": {
            "total": sub.get("total"),
            "completed": sub.get("completed"),
            "percent_completed": sub.get("percent_completed"),
        },
    }


def issue_repository_name(issue: dict[str, Any]) -> str | None:
    return github_work_graph.issue_repository_name(issue)


def compact_relationship_issue(issue: dict[str, Any], relationship: str) -> dict[str, Any]:
    try:
        return github_work_graph.compact_relationship_issue(issue, relationship)
    except ValueError as exc:
        raise PlanError(str(exc)) from exc


def read_handoff_history_child(event: dict[str, Any], source_repo: str) -> dict[str, Any]:
    """Resolve a REST timeline's omitted child through that exact event node."""
    child = event.get("sub_issue")
    if isinstance(child, dict):
        return child
    node_id = event.get("node_id")
    if child is not None or not isinstance(node_id, str) or not node_id.strip():
        raise ClassifiedPlanError("claim_child_history_invalid", "Native child history omitted its issue record")
    _, response = api_json(
        "POST", "/graphql", is_write=False, bucket="graphql", failed_step="claim_handoff_child_history_node",
        repository=source_repo,
        payload={"query": "query($id:ID!){node(id:$id){id __typename ... on SubIssueAddedEvent{subIssue{id number state title url repository{nameWithOwner}}}}}",
                 "variables": {"id": node_id}})
    data = response.get("data") if isinstance(response, dict) else None
    node = data.get("node") if isinstance(data, dict) else None
    if (not isinstance(node, dict) or response.get("errors") or node.get("id") != node_id
            or node.get("__typename") != "SubIssueAddedEvent"):
        raise ClassifiedPlanError("claim_child_history_invalid", "Native child history event could not be resolved")
    child = node.get("subIssue")
    repository = child.get("repository") if isinstance(child, dict) else None
    repo = repository.get("nameWithOwner") if isinstance(repository, dict) else None
    if (not isinstance(child, dict) or not isinstance(child.get("id"), str) or not child["id"].strip()
            or not isinstance(repo, str) or not re.fullmatch(r"[^/\s]+/[^/\s]+", repo)):
        raise ClassifiedPlanError("claim_child_history_invalid", "Native child history omitted its issue record")
    related = {"node_id": child["id"], "number": child.get("number"), "state": child.get("state"),
               "title": child.get("title"), "html_url": child.get("url"), "repository": {"full_name": repo}}
    compact_relationship_issue(related, "handoff history child")
    if related["html_url"] != f"https://github.com/{repo}/issues/{related['number']}":
        raise ClassifiedPlanError("claim_child_history_invalid", "Native child history returned an inconsistent issue identity")
    return related


def read_issue_relationships(
    issue_repo: str,
    number: int,
    *,
    include_blocking: bool,
) -> tuple[str, dict[str, list[dict[str, Any]]]]:
    relationships: dict[str, list[dict[str, Any]]] = {}
    actor = ""
    connections = [("blocked_by", "blockedBy"), *([("blocking", "blocking")] if include_blocking else []), ("sub_issues", "subIssues")]
    for relationship, field in connections:
        page_actor, items = read_planning_connection(issue_repo, number, field)
        actor = page_actor or actor
        relationships[relationship] = [
            compact_relationship_issue(item, relationship)
            for item in items
        ]
    return actor, relationships


def relationship_preflight_error(
    exc: PlanError,
    *,
    issue_repo: str,
    number: int,
) -> PlanError:
    if exc.failure is not None:
        failure = replace(
            exc.failure,
            write_outcome="not_started",
            completed_steps=[],
            failed_step="relationship_preflight",
        )
        result = "unavailable"
    else:
        failure = github_api_core.FailureDetail(
            cause="invalid_response",
            message=str(exc),
            retryable=False,
            fallback_eligible=False,
            disposition="stop",
            write_outcome="not_started",
            failed_step="relationship_preflight",
        )
        result = "ambiguous"
    api_result = dict(exc.api_result or {})
    if api_result:
        api_result["completed_steps"] = []
        api_result["failed_step"] = "relationship_preflight"
        api_result["failure"] = failure.as_dict()
    return PlanError(
        f"Cannot safely close {issue_repo}#{number}: relationship preflight {result}: {exc}",
        failure=failure,
        api_result=api_result or None,
        payload={
            **exc.payload,
            "relationship_preflight": {
                "result": result,
                "issue": {"repo": issue_repo, "number": number},
                "writes_started": False,
            },
        },
    )


def close_relationship_preflight(
    issue_repo: str,
    number: int,
    close_reason: str,
) -> tuple[str, dict[str, Any]]:
    try:
        actor, relationships = read_issue_relationships(
            issue_repo,
            number,
            include_blocking=False,
        )
    except PlanError as exc:
        raise relationship_preflight_error(exc, issue_repo=issue_repo, number=number) from exc
    blocked_by = relationships["blocked_by"]
    sub_issues = relationships["sub_issues"]
    open_blocked_by = [item for item in blocked_by if item["state"] == "open"]
    open_sub_issues = [item for item in sub_issues if item["state"] == "open"]
    preflight = {
        "result": "passed" if close_reason == "completed" else "not_planned_allowed",
        "policy": "require_closed" if close_reason == "completed" else "retain_and_report",
        "blocking_policy": "issues_blocked_by_this_plan_do_not_prevent_closure",
        "blocked_by": blocked_by,
        "sub_issues": sub_issues,
        "open_blocked_by": open_blocked_by,
        "open_sub_issues": open_sub_issues,
        "writes_started": False,
    }
    if close_reason == "completed" and (open_blocked_by or open_sub_issues):
        details: list[str] = []
        if open_blocked_by:
            details.append(f"open blockers: {', '.join(relationship_refs(open_blocked_by, issue_repo))}")
        if open_sub_issues:
            details.append(f"open sub-issues: {', '.join(relationship_refs(open_sub_issues, issue_repo))}")
        message = f"Cannot close {issue_repo}#{number} as completed; {'; '.join(details)}"
        failure = github_api_core.FailureDetail(
            cause="open_relationships",
            message=message,
            retryable=False,
            fallback_eligible=False,
            disposition="stop",
            write_outcome="not_started",
            failed_step="relationship_preflight",
        )
        preflight["result"] = "rejected"
        raise PlanError(
            message,
            failure=failure,
            payload={"relationship_preflight": preflight},
        )
    return actor, preflight


def section_machine_markers(text: str) -> dict[str, list[str]]:
    """Live helper records by kind, recognized as each kind's reader does; examples are not records."""
    found: dict[str, list[str]] = {}
    claims = github_plan_claim.live_lines(text)
    if claims:
        found["github-plan:claim"] = claims
    for _, line in github_plan_wait.live_lines(text, prefix="<!-- "):
        match = re.match(r"<!-- (github-plan:[\w-]+|github-skill-operation):?", line)
        if match and match.group(1) != "github-plan:claim" and line.strip() not in PLAN_RESERVED_MARKERS:
            found.setdefault(match.group(1), []).append(line)
    return found


def with_carried_markers(old_text: str, new_text: str) -> str:
    """Keep the section's wait, claim and other helper records unless the caller supplies that kind."""
    supplied = section_machine_markers(new_text)
    carried = [line for kind, lines in section_machine_markers(old_text).items()
               if kind not in supplied for line in lines]
    return "\n\n".join(part for part in (new_text.strip(), "\n".join(carried)) if part)


def replace_section(body: str, section: str, new_text: str) -> str:
    body = body or ""
    if any(marker in new_text for marker in PLAN_RESERVED_MARKERS):
        raise PlanError("Plan section content contains reserved GitHub plan ownership markers")
    replacement = f"## {section}\n\n{new_text.strip()}\n\n"
    spans = [span for name, span in section_ranges(body) if name == section]
    if spans:
        for span in reversed(spans):
            replacement = f"## {section}\n\n{with_carried_markers(body[span], new_text)}\n\n"
            body = body[:span.start] + replacement + body[span.stop:]
        return body.rstrip() + "\n"
    if body and not body.endswith("\n"):
        body += "\n"
    return f"{body}\n{replacement}".lstrip()


def issue_author_login(issue: dict[str, Any]) -> str | None:
    author = issue.get("user") or issue.get("author")
    if not isinstance(author, dict):
        return None
    login = author.get("login")
    return login.strip() if isinstance(login, str) and login.strip() else None


def has_managed_provenance(body: str) -> bool:
    count = body.count(PLAN_MANAGED_PROVENANCE_MARKER)
    if count == 0:
        return False
    if count != 1:
        raise PlanError("Issue body contains duplicate GitHub plan provenance markers")
    if re.search(rf"(?m)^{re.escape(PLAN_MANAGED_PROVENANCE_MARKER)}[ \t]*\r?$", body) is None:
        raise PlanError("GitHub plan provenance marker must occupy its own line")
    return True


def automation_author(author_login: str | None) -> bool:
    managed_authors = {
        login.casefold()
        for login in (
            *github_identity.configured_bot_logins(),
            *([EXPECTED_ACTOR] if EXPECTED_ACTOR else []),
        )
    }
    return bool(
        author_login
        and author_login.casefold() in managed_authors
    )


def issue_body_is_fully_managed(issue: dict[str, Any]) -> bool:
    body = issue.get("body") or ""
    has_managed_provenance(body)
    if contributor_plan_body(issue) is not None:
        return False
    return automation_author(issue_author_login(issue))


def marked_block(body: str, start_marker: str, end_marker: str) -> tuple[int, int, str] | None:
    try:
        return github_plan_body.marked_block(body, start_marker, end_marker)
    except github_plan_body.PlanBodyError as exc:
        raise PlanError(str(exc)) from exc


def contributor_plan_body(issue: dict[str, Any]) -> str | None:
    try:
        return github_plan_body.contributor_plan_body(issue)
    except github_plan_body.PlanBodyError as exc:
        raise PlanError(str(exc)) from exc


def require_automation_authored_body(issue: dict[str, Any]) -> None:
    if not issue_body_is_fully_managed(issue):
        raise PlanError("Only issue bodies authored by the automation identity are edited; "
                        "write plan status as a bot-authored comment")


def replace_issue_plan_section(issue: dict[str, Any], section: str, new_text: str) -> str:
    if any(marker in new_text for marker in PLAN_RESERVED_MARKERS):
        raise PlanError("Plan section content contains reserved GitHub plan ownership markers")
    require_automation_authored_body(issue)
    return replace_section(issue.get("body") or "", section, new_text)


def issue_plan_sections(issue: dict[str, Any]) -> dict[str, str]:
    if issue_body_is_fully_managed(issue):
        return section_map(issue.get("body") or "")
    return section_map(contributor_plan_body(issue) or "")


def read_plan_sections(issue: dict[str, Any]) -> tuple[dict[str, str], dict[str, Any]]:
    body = issue.get("body") or ""
    author_login = issue_author_login(issue)
    author_association = issue.get("author_association")
    if issue_body_is_fully_managed(issue):
        sections = section_map(body)
        ownership = "automation_managed"
        sections_source = "issue_body"
        section_updates_allowed = True
        unmarked_planning_headings: list[str] = []
    else:
        managed_body = contributor_plan_body(issue)
        if managed_body is not None:
            sections = section_map(managed_body)
            ownership = "contributor_envelope"
            sections_source = "managed_block"
            unmarked_planning_headings = []
        else:
            sections = section_map(body)
            ownership = "contributor_unmanaged"
            sections_source = "unmanaged_body"
            unmarked_planning_headings = sorted(PLAN_SECTION_NAMES.intersection(sections))
        section_updates_allowed = False
    provenance = {
        "ownership": ownership,
        "author": author_login,
        "author_association": author_association,
        "sections_source": sections_source,
        "section_updates_allowed": section_updates_allowed,
        "unmarked_planning_headings": unmarked_planning_headings,
    }
    return sections, provenance


def template_body(title: str) -> str:
    return f"""{PLAN_MANAGED_PROVENANCE_MARKER}

## Objective

{title}

## Finish Line

This work is done when the desired outcome is observable and the next re-entry
point is captured.

## Current Status

State: Active
Next actor: agent
Next action: Decide the first concrete implementation step.
Last verified: Not yet verified.

## Scope

- In:
- Out:

## Acceptance Criteria

- Outcome is defined.
- Validation is captured.

## Relationships

- None yet.

## Validation

- Not defined yet.

## Decisions

- None yet.

## Open Questions

- None yet.
"""


def ensure_managed_provenance(body: str) -> str:
    if any(marker in body for marker in PLAN_OWNERSHIP_MARKERS):
        raise PlanError("Fully managed plan body contains contributor ownership markers")
    if has_managed_provenance(body):
        return body
    return f"{PLAN_MANAGED_PROVENANCE_MARKER}\n\n{body.lstrip()}"


def read_body(args: argparse.Namespace, fallback: str = "") -> str:
    if getattr(args, "body", None) is not None:
        return args.body
    body_file = getattr(args, "body_file", None)
    if body_file:
        if body_file == "-":
            return sys.stdin.read()
        return pathlib.Path(body_file).read_text()
    return fallback


def validate_plan_references(body: object, repo: str) -> None:
    try:
        github_comment_core.validate_planning_references(body, repo)
    except ValueError as error:
        raise PlanError(str(error)) from error


def relationship_line(rel: str, target: dict[str, Any]) -> str:
    target_repo = target["repo"]
    target_number = int(target["number"])
    return f"- {rel}: {target_repo}#{target_number} - {target.get('html_url') or target.get('url')}"


def add_relationship_note(issue: dict[str, Any], rel: str, target: dict[str, Any]) -> str:
    require_automation_authored_body(issue)
    line = relationship_line(rel, target)
    sections = issue_plan_sections(issue)
    current = sections.get("Relationships", "")
    current_lines = [item.strip() for item in current.splitlines()]
    if line in current_lines:
        return issue.get("body") or ""
    if not current or current.strip() in {"- None yet.", "None yet.", "None."}:
        new_text = line
    else:
        new_text = current.rstrip() + "\n" + line
    return replace_issue_plan_section(issue, "Relationships", new_text)


def remove_relationship_note(issue: dict[str, Any], rel: str, target: dict[str, Any]) -> str:
    require_automation_authored_body(issue)
    line = relationship_line(rel, target)
    sections = issue_plan_sections(issue)
    current = sections.get("Relationships", "")
    current_lines = [item.strip() for item in current.splitlines()]
    if line not in current_lines:
        return issue.get("body") or ""
    kept = [item for item in current.splitlines() if item.strip() != line]
    new_text = "\n".join(kept).strip() or "- None yet."
    return replace_issue_plan_section(issue, "Relationships", new_text)


def ensure_labels(
    repo: str,
    wanted: list[str],
    config: dict[str, Any],
    *,
    create_unknown: bool = True,
    completed_steps: list[str] | None = None,
) -> tuple[str, list[str]]:
    steps = completed_steps if completed_steps is not None else []
    actor, existing = collect_paged_rest_items(
        f"/repos/{repo}/labels",
        query={},
        bucket="rest_core",
        step_prefix="list_labels",
        completed_steps=steps,
    )
    existing_names = {
        item["name"].casefold()
        for item in existing
        if isinstance(item.get("name"), str)
    }
    created: list[str] = []
    defs = config.get("label_defs", {})
    missing_without_defs: list[str] = []
    for name in wanted:
        normalized_name = name.casefold()
        if normalized_name in existing_names:
            continue
        info = defs.get(name)
        if info is None and not create_unknown:
            missing_without_defs.append(name)
            continue
        if info is None:
            info = {"color": "ededed", "description": "Planning label"}
        try:
            api_json(
                "POST",
                f"/repos/{repo}/labels",
                {
                    "name": name,
                    "color": info.get("color", "ededed"),
                    "description": info.get("description", "Planning label"),
                },
                completed_steps=steps,
                failed_step="create_label",
            )
        except PlanError as create_error:
            if plan_error_status(create_error) != 422:
                raise
            try:
                _, reconciled = api_json(
                    "GET",
                    f"/repos/{repo}/labels/{urllib.parse.quote(name, safe='')}",
                    completed_steps=steps,
                    failed_step="reconcile_label_create",
                )
            except PlanError:
                raise create_error
            reconciled_name = reconciled.get("name") if isinstance(reconciled, dict) else None
            if not isinstance(reconciled_name, str) or reconciled_name.casefold() != normalized_name:
                raise create_error
            existing_names.add(normalized_name)
            steps.append("reconcile_label_create")
            continue
        created.append(name)
        existing_names.add(normalized_name)
        steps.append("create_label")
    if missing_without_defs:
        missing = ", ".join(sorted(missing_without_defs))
        raise PlanError(
            f"Refusing to create undocumented label(s): {missing}. "
            "Create them intentionally first, or add planning.label_defs metadata."
        )
    return actor, created


def cmd_index(args: argparse.Namespace) -> None:
    repo = default_repo(args.repo)
    metadata = {}
    actor, data = read_planning_inventory(
        repo,
        state=args.state,
        labels=args.label.split(",") if args.label else None,
        sort="updated",
        limit=args.limit + 1,
        metadata=metadata,
    )
    truncated = len(data) > args.limit
    items = [compact_list_issue(repo, item) for item in data[:args.limit]]
    try:
        if metadata:
            repository = {"archived": metadata[repo].get("isArchived")}
        else:
            _, repository = api_json("GET", f"/repos/{repo}", bucket="rest_core", failed_step="inventory_repository")
        context = github_read.repository_disposition(repository)
    except PlanError as exc:
        next_source_error(exc)
        context = github_read.repository_disposition(None)
    if not repository_scope.includes_repository(context, include_archived=getattr(args, "include_archived", False)):
        items = []
        truncated = False
    emit({"ok": True, "actor": actor, "repo": repo, "repository": context,
          "truncated": truncated, "inventory_complete": not truncated,
          "count": len(items), "plans": [{**item, "repository": context} for item in items]})


def search_has_scope(query: str) -> bool:
    unquoted_query = re.sub(r'"(?:\\.|[^"\\])*"', '""', query)
    return bool(re.search(r"(?:^|[\s(])(?:repo|org|user):", unquoted_query, re.IGNORECASE))


def cmd_search(args: argparse.Namespace) -> None:
    query = args.query.strip()
    has_scope = search_has_scope(query)
    repo = args.repo or (repo_from_git() if has_scope else default_repo())
    query_parts = [query]
    if args.repo or not has_scope:
        query_parts.append(f"repo:{repo}")
    if args.state != "all":
        query_parts.append(f"is:{args.state}")
    page_metadata: list[dict[str, Any]] = []
    search_query = repository_scope.search_query(
        " ".join(part for part in query_parts if part), include_archived=getattr(args, "include_archived", False)
    )

    def rest() -> tuple[str, list[dict[str, Any]]]:
        return collect_paged_rest_items(
            "/search/issues",
            query={"q": search_query},
            bucket="search",
            step_prefix="search_plan_issues",
            include_archived=getattr(args, "include_archived", False),
            limit=args.limit,
            collection_key="items",
            page_metadata=page_metadata,
        )

    def graph(reader: github_read.GitHubReader) -> tuple[str, list[dict[str, Any]]]:
        rows, metadata = github_plan_graph.search_records(reader, search_query, limit=args.limit)
        page_metadata.append(metadata)
        return reader.actor or "automation-gh", rows

    actor, data = planning_read(repo, json.dumps(["planning_search", search_query, args.limit]), graph, rest)
    items = []
    for item in data:
        item_repo = issue_repository_name(item)
        if item_repo is None:
            raise PlanError("GitHub search response omitted the issue repository")
        items.append(
            {
                **compact_list_issue(item_repo, item),
                "record_type": "pull_request" if item.get("pull_request") is not None else "issue",
            }
        )
    totals: list[int] = []
    for page in page_metadata:
        value = page.get("total_count")
        if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
            totals.append(value)
    partial_flags = [page.get("incomplete_results") for page in page_metadata]
    total_count = max(totals) if totals and len(totals) == len(page_metadata) else None
    incomplete_results = (
        True if any(value is True for value in partial_flags)
        else False if partial_flags and all(value is False for value in partial_flags)
        else None
    )
    emit({"ok": True, "actor": actor, "repo": repo, "count": len(items), "issues": items,
          "total_count": total_count, "incomplete_results": incomplete_results, "limit": args.limit})


BATCH_READ_CONTEXT: dict[str, Any] = {}

def read_planning_graph(repo: str, **kwargs: Any) -> list[dict[str, Any]] | None:
    BATCH_READ_CONTEXT.clear()
    BATCH_READ_CONTEXT.update({"used": False, "fallback_reason": "explicit_identity_route"})
    reader = next_graph_reader(repo)
    if reader is None:
        return None
    try:
        rows = github_plan_graph.planning_graph(reader, repo, **kwargs)
        for row in rows:
            row["_graph_actor"] = reader.actor
        BATCH_READ_CONTEXT.update({"used": True, "fallback_reason": None})
        return rows
    except github_next_reads.ReadDeadline as error:
        raise plan_read_error(error) from error
    except (github_read.GitHubReadError, github_read.GitHubReadShapeError, KeyError, TypeError, ValueError, AttributeError) as error:
        if isinstance(error, github_read.GitHubReadError):
            # Ctrl-C in the graph's retry wait ends the command; it is not a REST fallback.
            raise_if_cancelled(PlanError(str(error), failure=error.result.failure, api_result=error.result.as_dict()))
        BATCH_READ_CONTEXT["fallback_reason"] = github_api_core.redact_string(str(error))
        # Discard the whole optional graph before recovering through REST.
        return None
    finally:
        BATCH_READ_CONTEXT["diagnostics"] = reader.diagnostics()
        BATCH_READ_CONTEXT["cost"] = sum((result.body.get("data") or {}).get("rateLimit", {}).get("cost", 0)
            for result in reader.results if isinstance(result.body, dict) and isinstance((result.body.get("data") or {}).get("rateLimit"), dict))


def cmd_show(args: argparse.Namespace) -> None:
    DECISION_DISCUSSIONS.clear()
    repo = default_repo(args.repo)
    issue_repo, number = issue_ref(args.issue, repo)
    config = load_config(issue_repo)
    graph = read_planning_graph(issue_repo, number=number)
    actor, issue = (graph[0]["_graph_actor"], graph[0]) if graph else get_issue(args.issue, repo, graphql=True)
    body = issue.get("body") or ""
    result = compact_issue(issue)
    if args.full:
        result["body"] = body
        try:
            _, provenance = read_plan_sections(issue)
        except PlanError:
            provenance = {
                "ownership": "unknown",
                "author": issue_author_login(issue),
                "author_association": issue.get("author_association"),
                "sections_source": "malformed_ownership_markers",
                "section_updates_allowed": False,
                "unmarked_planning_headings": [],
            }
    else:
        names = args.sections or config.get("default_sections") or []
        sections, provenance = read_plan_sections(issue)
        result["sections"] = {name: sections.get(name, "") for name in names}
    result["provenance"] = provenance
    if graph:
        comments = issue["_graph_comments"]
    else:
        _, comments = read_planning_connection(issue["repo"], issue["number"], "comments")
    result["comments"] = [
        {
            "id": comment.get("id"),
            "author": (comment.get("user") or {}).get("login"),
            "created_at": comment.get("created_at"),
            "updated_at": comment.get("updated_at"),
            "url": comment.get("html_url"),
            "body": comment.get("body") or "",
        }
        for comment in comments
    ]
    seed_decision_discussion(issue["repo"], issue["number"],
        github_direction_next.discussion_snapshot(issue, comments, complete=True))
    if not args.full and "Current Status" in result["sections"]:
        provenance["current_status_managed"] = provenance["section_updates_allowed"]
        if not issue_body_is_fully_managed(issue):
            record = claim_current_status_record(issue, issue_plan_sections(issue), comments, preserve_content=True)
            result["sections"]["Current Status"] = record.text.strip()
            provenance["current_status_managed"] = automation_author(record.author)
    try:
        wait = current_wait(issue, comments, issue["repo"])
    except (PlanError, ValueError) as exc:
        wait = {"version": 1, "state": "review", "evidence": str(exc), "waits": []}
    try:
        relationships = issue.get("_graph_relationships")
        if relationships is None:
            _, relationships = read_issue_relationships(issue["repo"], issue["number"], include_blocking=False)
        else:
            relationships = {key: [compact_relationship_issue(row, key) for row in rows]
                             for key, rows in relationships.items()}
        derived = github_plan_status.derive(issue, relationships, wait)
        derived["relationships_complete"] = True
    except (PlanError, ValueError, TypeError, KeyError) as exc:
        derived = {"status": "review", "blocked_by": [], "waits": wait["waits"],
                   "structured_wait": wait, "relationships_complete": False,
                   "error": {"message": str(exc), **getattr(exc, "payload", {})}}
    result["derived"] = derived
    result["recorded_labels"] = result["labels"]
    if not args.full and "Current Status" in result["sections"]:
        result["recorded_current_status"] = result["sections"]["Current Status"]
        result["sections"]["Current Status"] = github_plan_status.render_status(result["sections"]["Current Status"], derived)
    if getattr(args, "launch_check", False):
        if args.read_only and (args.resume_from or args.wait_resolved):
            raise PlanError("Read-only launch checks cannot resume execution custody or resolve waits")
        candidate = {**result, "discussion": github_direction_next.discussion_snapshot(issue, comments, complete=True)}
        candidate["discussion"]["body_recorded_at"] = next_status_body_time(candidate, wait_authors(issue["repo"]))
        observed = read_queue_ownership(issue["repo"])
        source_item, source_facts, resume_id = None, None, None
        if args.resume_from:
            if args.resume_from.isdecimal():
                resume_id = int(args.resume_from)
            else:
                target = github_plan_claim.admission_link_target(args.resume_from)
                if target is None or target[2] is None:
                    raise PlanError("Resume from needs an existing claim comment ID or issue-comment URL")
                if (target[0].casefold(), target[1]) != (issue["repo"].casefold(), issue["number"]):
                    source, _, source_comments, _ = claim_snapshot(str(target[1]), target[0], allow_closed=True)
                    source_item = {**source, "discussion": github_direction_next.discussion_snapshot(source, source_comments, complete=True)}
                    source_item["discussion"]["body_recorded_at"] = next_status_body_time(source_item, wait_authors(target[0]))
                    source_facts = github_next_queue.ownership_facts(source_item,
                        observed if target[0] == issue["repo"] else read_queue_ownership(target[0]), trusted=wait_authors(target[0]),
                        expired_sessions=github_plan_claim.expired_lease_sessions(source_comments), worker=getattr(args, "worker", None) or "")
                resume_id = target[2]
        facts = github_next_queue.ownership_facts(candidate, observed,
            trusted=wait_authors(issue["repo"]), resume_from=resume_id, resume_source=source_item,
            expired_sessions=github_plan_claim.expired_lease_sessions(comments), worker=getattr(args, "worker", None) or "", wait_resolved=args.wait_resolved)
        source_clear = (source_facts is None or (source_facts["complete"] and not source_facts.get("error")
                        and not source_facts["conflicts"]))
        claim_error = None
        milestone_admission = None
        live_claims = github_plan_lease.uses_live_claims(issue["repo"])
        launch_status = derived["status"]
        if live_claims and launch_status == "review" and wait["state"] == "review" and derived["relationships_complete"]:
            launch_status = "blocked" if derived["blocked_by"] else "active"
        if not args.read_only:
            try:
                validate_wait_resolution(args.wait_resolved, issue["repo"])
                if not (live_claims and wait["state"] == "review"):
                    check_claim_wait({**issue, "claim_wait": wait}, claim_current_status(issue, read_plan_sections(issue)[0], comments), config,
                                     wait_resolved=args.wait_resolved if wait["state"] != "review" else None)
                if args.wait_resolved and not live_claims and not facts.get("retained_handoff") and not facts.get("error"):
                    raise ClassifiedPlanError("claim_handoff_pr_required", "Launch wait evidence needs a verified retained-source handoff")
                admission, admission_links, _ = claim_admission_options(args)
                if admission == "milestone":
                    track = milestone_claim_track(issue, admission_links)
                    milestone_admission = {
                        "scope": github_direction_next.compact_list_issue(track["repo"], track),
                        "admission_arguments": ["--admission", admission,
                            *[token for link in admission_links for token in ("--admission-link", link)]],
                    }
            except PlanError as error:
                claim_error = {"code": getattr(error, "code", "claim_preflight_unavailable"),
                               "message": str(error), **(error.payload if isinstance(error.payload, dict) else {})}
        result["launch_check"] = {
            "allowed": (claim_error is None and derived["relationships_complete"] and facts["complete"] and not facts.get("error")
                        and (args.read_only or not facts["conflicts"]) and (args.read_only or not facts["artifacts"])
                        and source_clear and (args.read_only or launch_status == "active"
                                              or (bool(args.wait_resolved) and launch_status == "waiting"))),
            "status": derived["status"], "ownership": facts,
            **({"milestone_admission": milestone_admission} if milestone_admission else {}),
            **({"error": claim_error} if claim_error else {}),
            **({"resume_source": source_facts} if source_facts else {}),
        }
    emit({"ok": True, "actor": actor, "issue": result,
          **({"batch_read": BATCH_READ_CONTEXT} if getattr(args, "batch_read", False) else {})})


def wait_authors(repo: str) -> set[str]:
    """Use the same primary and historical automation identities as managed plans."""
    return github_plan_wait.authors(repo, expected_actor=EXPECTED_ACTOR)


def current_wait(issue: dict[str, Any], comments: list[dict[str, Any]], repo: str) -> dict[str, Any]:
    return github_plan_wait.current(issue, comments, wait_authors(repo))


def seed_decision_discussion(repo: str, number: int, discussion: dict[str, Any]) -> None:
    complete = discussion.get("complete")
    if isinstance(complete, bool) and complete:
        key = repo.casefold(), number
        if not DECISION_DISCUSSIONS.get(key, {}).get("complete"):
            DECISION_DISCUSSIONS[key] = discussion


def question_evidence_urls(wait: dict[str, Any]) -> list[str]:
    return list(dict.fromkeys(url for token in re.findall(r'https://[^\s<>"()]+', wait.get("evidence", ""))
        if github_plan_questions.COMMENT_URL.fullmatch(url := token.rstrip(".,;:]"))))


def read_decision_discussion(repo: str, number: int) -> dict[str, Any]:
    def read() -> dict[str, Any]:
        try:
            _, source = get_issue(str(number), repo, graphql=True)
            if source.get("_graph_comments_complete"):
                comments = source["_graph_comments"]
            else:
                _, comments = read_planning_connection(repo, number, "comments")
            return github_direction_next.discussion_snapshot(source, comments, complete=True)
        except PlanError as source_error:
            raise_if_cancelled(source_error)
            return {"complete": False, "error": str(source_error)}

    try:
        return NEXT_READS.observe(f"wait_decision:{repo.casefold()}#{number}", read) if NEXT_READS else read()
    except github_next_reads.ReadDeadline as budget_error:
        assert NEXT_READS is not None
        NEXT_READS.budget_stop("read_budget_exhausted", error=budget_error)
        return {"complete": False, "error": str(budget_error)}

def recorded_wait_decisions(wait: dict[str, Any], _repo: str) -> list[dict[str, Any]]:
    if wait.get("state") != "waiting":
        return []
    found = []
    for url in question_evidence_urls(wait):
        match = github_plan_questions.COMMENT_URL.fullmatch(url)
        assert match is not None
        repo, number = match[1], int(match[2])
        key = repo.casefold(), number
        if key not in DECISION_DISCUSSIONS:
            DECISION_DISCUSSIONS.setdefault(key, read_decision_discussion(repo, number))
        discussion = DECISION_DISCUSSIONS[key]
        comments = discussion.get("comments", [])
        if discussion.get("complete") is not True or any(
                not comment.get("author") or type(comment.get("id")) is not int for comment in comments):
            continue
        director = milestone_direction_repo(repo).split("/")[0]
        trusted = {name.casefold() for name in wait_authors(repo)} | {director.casefold()}
        sources = [comment for comment in comments if comment.get("url") == url and comment["id"] == int(match[3])]
        if len(sources) != 1 or sources[0]["author"].casefold() not in trusted:
            continue
        question_number = github_plan_questions.heading_id(sources[0]["body"])
        if question_number and sum(github_plan_questions.heading_id(comment.get("body", "")) == question_number
                                   for comment in comments) != 1:
            continue
        try:
            matched = [question for question in github_plan_questions.questions(comments, director, trusted, recorded_decisions_only=True)
                       if question["url"] == url and question["status"] == "answered"]
        except (KeyError, TypeError, ValueError):
            continue
        if len(matched) == 1:
            answer = matched[0]
            found.append({**answer, "decision_comments": [comment for comment in comments if comment.get("url") in answer["answers"]]})
    return found


def _release_evidence_comment(comments: list[dict[str, Any]], evidence_id: int) -> dict[str, Any] | None:
    """Return the cited comment's release fields, identical from GraphQL and REST recovery."""
    comment = next((c for c in comments if c.get("id") == evidence_id), None)
    if comment is None:
        return None
    match = github_plan_release.COMMENT_URL.fullmatch(comment.get("html_url") or "")
    bound = f"https://api.github.com/repos/{match[1]}/issues/{match[2]}" if match else None
    user = comment.get("user")
    return {**{key: comment.get(key) for key in ("id", "body", "created_at", "updated_at")},
            "issue_url": comment["issue_url"] if "issue_url" in comment else bound,
            "user": {"login": user.get("login")} if isinstance(user, dict) else user}


def _claim_release_evidence(repo: str, number: int, comments: list[dict[str, Any]]) -> Any:
    """Read each cited discussion once per phase; GraphQL has no comment lookup by numeric ID."""
    discussions = {(repo.casefold(), number): comments}

    def read(evidence_repo: str, evidence_number: int, evidence_id: int) -> dict[str, Any] | None:
        key = evidence_repo.casefold(), evidence_number
        if key not in discussions:
            try:
                _, discussions[key] = read_planning_connection(evidence_repo, evidence_number, "comments")
            except PlanError as error:
                cause = error.failure.cause if error.failure is not None else None
                if plan_error_status(error) not in {403, 404} and cause not in {"not_found", "permission_denied"}:
                    raise
                discussions[key] = []
        return _release_evidence_comment(discussions[key], evidence_id)

    return read


def claim_current_status_record(issue: dict[str, Any], sections: dict[str, str], comments: list[dict[str, Any]],
                                *, preserve_content: bool = False) -> CurrentStatus:
    discussion = github_direction_next.discussion_snapshot(issue, comments, complete=True)
    if "body" not in issue:
        discussion["body"] = "## Current Status\n" + sections.get("Current Status", "")
    trusted = wait_authors(issue["repo"])
    body_time = next_status_body_time({**issue, "discussion": discussion}, trusted)
    return current_status_record(discussion, trusted, body_recorded_at=body_time, preserve_content=preserve_content)


def claim_current_status(issue: dict[str, Any], sections: dict[str, str], comments: list[dict[str, Any]],
                         *, preserve_content: bool = False) -> str:
    return claim_current_status_record(issue, sections, comments, preserve_content=preserve_content).text.strip()


def comment_current_status(issue: dict[str, Any]) -> str:
    _, comments = read_planning_connection(issue["repo"], issue["number"], "comments")
    status = claim_current_status(issue, issue_plan_sections(issue), comments, preserve_content=True)
    markers = {line.strip() for lines in section_machine_markers(status).values() for line in lines}
    return "\n".join(line for line in status.splitlines() if line.strip() not in markers).strip()


def claim_snapshot(ref: str, repo: str, *, allow_closed: bool = False,
                   preserve_content: bool = False) -> tuple[dict[str, Any], str, list[dict[str, Any]], bool]:
    _, issue = get_issue(ref, repo, graphql=True)
    if issue.get("state") not in ({"open", "closed"} if allow_closed else {"open"}):
        raise PlanError("Claim requires an open issue or pull request")
    sections, provenance = read_plan_sections(issue)
    _, comments = read_planning_connection(issue['repo'], issue['number'], "comments")
    comments = github_plan_release.verified_comments(comments, _claim_release_evidence(issue["repo"], issue["number"], comments))
    seed_decision_discussion(issue["repo"], issue["number"],
        github_direction_next.discussion_snapshot(issue, comments, complete=True))
    can_update = "pull_request" not in issue and provenance["section_updates_allowed"]
    status = claim_current_status(issue, sections, comments, preserve_content=preserve_content)
    issue["claim_wait"] = current_wait(issue, comments, issue["repo"])
    return issue, status, comments, can_update


def cmd_release_claim(args: argparse.Namespace) -> None:
    """Release a closed session through the same maintained comment transport."""
    repo = default_repo(args.repo)
    args = claim_reference(args)
    actor, gh_cmd, expected_actor = comment_route()
    if not expected_actor or not args.confirm_session_ended:
        raise PlanError("Release requires configured automation auth and --confirm-session-ended after verifying closure")
    if not args.session or any(c in args.session for c in "\n\r"):
        raise PlanError("Releaser must name its native session ID")
    if pathlib.Path(gh_cmd).name == "gh-with-env-token" and github_identity.github_app_prefix(repo) == "GITHUB_CLIENT_APP":
        try:
            config = github_identity.github_app_config(repository=repo)
            assert config is not None
            _, selected_actor = github_identity.github_app_auth(config, repository=repo, require_installation=True)
        except github_identity.GitHubAppError as error:
            raise PlanError(str(error)) from error
        override = github_identity.configured_value("GH_WITH_ENV_TOKEN_EXPECTED_LOGIN")
        if override and override.casefold() != selected_actor.casefold():
            raise PlanError(f"Release would run as '{selected_actor}', expected '{override}'")
        expected_actor = selected_actor
    evidence_match = github_plan_release.COMMENT_URL.fullmatch(args.evidence_comment)
    if not evidence_match:
        raise PlanError("Evidence must be an exact GitHub issue or PR timeline-comment URL")
    evidence_repo, evidence_number, evidence_id = evidence_match.groups()
    def read_session_evidence() -> dict[str, Any]:
        _, discussion = read_planning_connection(evidence_repo, int(evidence_number), "comments")
        found = _release_evidence_comment(discussion, int(evidence_id))
        if found is None or found.get("issue_url") != f"https://api.github.com/repos/{evidence_repo}/issues/{evidence_number}":
            raise PlanError("Session-ended evidence is not on the cited issue")
        return found
    evidence = read_session_evidence()
    completed = []
    result = {}
    release_state = "not_started"
    def recovery_action():
        if release_state == "confirmed":
            return ("The source release is confirmed. Preserve its unchanged attestation. Inspect the failed related "
                    "record and transport reconciliation before retrying; after resolving any unknown outcome, "
                    "rerun the same command with unchanged arguments to reuse the source and deduplicate related releases.")
        if release_state == "not_started":
            return ("This invocation started no release write; earlier records may exist. Inspect the issue history and "
                    "preserve any confirmed release's unchanged attestation. Resolve the current preflight refusal "
                    "and inspect a fresh --dry-run before releasing.")
        if release_state == "pending_unconfirmed":
            return ("The initial pending POST is unconfirmed and release_comment may be empty. Inspect the transport "
                    "operation marker and reconciliation evidence to locate any posted pending record before recovery; "
                    "never replay an unknown write. A pending record grants no release authority. Resolve the refusal, "
                    "freshly verify closure and post a new --evidence-comment attestation before another --dry-run.")
        return ("Read the exact release_comment, cited evidence and transport reconciliation before recovery; "
                "never replay an unknown write. If confirmed, rerun with unchanged arguments to reuse it. "
                "A pending record does not release ownership: resolve the refusal, freshly verify closure and post a new "
                "--evidence-comment attestation before another --dry-run and release. Preserve other claims, retained artifacts and waits.")
    # Fresh-read before writing and again after posting. Native peer coverage
    # stays explicit; the caller attests closure for hosts without peer APIs.
    def preflight():
        source_issue, _status, source_comments, _can_update = claim_snapshot(args.issue, repo, allow_closed=True)
        source = next((c for c in source_comments if c.get("id") == args.claim_comment), None)
        if source is None:
            raise PlanError("Source claim is missing from the canonical issue")
        source_inventory = claim_inventory(source_issue["repo"], source_issue["number"])
        if read_session_evidence() != evidence:
            raise PlanError("Session-ended evidence changed during release")
        related_comments = []
        for related_id in args.related_claim_comment:
            related_comment = next((c for c in source_comments if c.get("id") == related_id), None)
            if related_comment is None or related_id == args.claim_comment:
                raise PlanError("Related ownership comment is missing or repeats the structured source")
            related_comments.append(related_comment)
        if expected_actor is None:
            raise PlanError("Release requires the configured source automation identity")
        facts = github_plan_release.parse_release(source, evidence, actor=expected_actor,
            role=args.role, releaser_session=args.session)
        source_branch = facts.record["branch"]
        github_plan_release.termination.verify_attestation(
            getattr(args, "termination_record", None), evidence.get("body") or "",
            facts.record["session"])
        # Check source identity, closure and native peers before a retained-PR
        # refusal can be classified as independent issue work.
        checked_paths = github_plan_release.validate_source_release(facts, source_comments, source_inventory,
            related=related_comments)
        issue_refusal = None
        _, open_pulls = collect_paged_rest_items(f"/repos/{source_issue['repo']}/pulls", query={"state": "open"},
            bucket="rest_core", step_prefix="release_source_branch_prs")
        branch_prs = [f"https://github.com/{source_issue['repo']}/pull/{p['number']}" for p in open_pulls
            if (p.get("head") or {}).get("ref") == source_branch]
        subject_pr = "pull_request" in source_issue
        subject_url = f"https://github.com/{source_issue['repo']}/pull/{source_issue['number']}"
        if subject_pr:
            # The claim's branch identifies source-session activity. A separate
            # Dependabot work-record branch may advance after that session ends.
            source_ref = None
            try:
                _, source_ref = api_json("GET",
                    f"/repos/{source_issue['repo']}/git/ref/heads/{urllib.parse.quote(source_branch, safe='')}",
                    bucket="rest_core", failed_step="release_claim_branch")
            except PlanError as branch_error:
                if (plan_error_status(branch_error) != 404
                        or source_branch in source_inventory["remote_branches"]):
                    raise
            if source_ref is not None:
                _, source_commit = api_json("GET",
                    f"/repos/{source_issue['repo']}/commits/{source_ref['object']['sha']}",
                    bucket="rest_core", failed_step="release_claim_branch_commit")
                if github_plan_release.stamp(source_commit["commit"]["committer"]["date"]) >= facts.cutoff:
                    raise PlanError("Claimed source branch has commit activity after the cited session-ended evidence")
        checked_prs = list(dict.fromkeys([*args.retained_pr, *branch_prs, *([subject_url] if subject_pr else [])]))
        retained_branches = set()
        for url in checked_prs:
            match = re.fullmatch(r"https://github\.com/([^/\s]+/[^/\s]+)/pull/([1-9]\d*)", url)
            if not match or match.group(1).casefold() != source_issue["repo"].casefold():
                raise PlanError("Retained PR must be an exact same-repository PR URL")
            _, pull = api_json("GET", f"/repos/{source_issue['repo']}/pulls/{match.group(2)}", bucket="rest_core", failed_step="release_retained_pr")
            retained_branches.add(pull["head"]["ref"])
            _, head_commit = api_json("GET", f"/repos/{source_issue['repo']}/commits/{pull['head']['sha']}", bucket="rest_core", failed_step="release_retained_head")
            try:
                github_plan_release.check_retained_pr(pull, head_commit, repo=source_issue["repo"],
                    number=source_issue["number"], actor=expected_actor, ended=facts.cutoff.isoformat(),
                    subject_pr=source_issue["number"] if subject_pr else None, source_branch=source_branch)
            except github_plan_release.IssueReleaseRefusal as retained_error:
                issue_refusal = retained_error
        github_plan_release.validate_retained_release(facts, source_inventory,
            retained_branches=retained_branches, checked_paths=checked_paths)
        release_body = github_plan_release.render_release(facts,
            evidence_url=args.evidence_comment, retained_prs=args.retained_pr,
            related=related_comments, checked_prs=checked_prs)
        if issue_refusal is not None:
            raise issue_refusal
        return source_issue, source_comments, source_inventory, release_body, related_comments
    try:
        issue, comments, inventory, body, related = preflight()
        completed.append("release_preflight")
        receipt = github_plan_release.receipt_for({"body": body})
        if receipt is None:
            raise PlanError("Prepared release has no valid receipt")
        existing = next((c for c in reversed(comments)
                         if (prior := github_plan_release.receipt_for(c)) is not None
                         and all(prior.get(k) == v for k, v in receipt.items() if k not in {"role", "releaser_session", "checked_prs"})
                         and (c.get("user") or {}).get("login") == expected_actor
                         and github_plan_claim.released_claim_id(c.get("body") or "") == args.claim_comment), None)
        def comment_result(comment):
            return {"comment": {"id": comment["id"], "url": comment.get("html_url")}}
        if existing is None:
            for comment in comments:
                if ((comment.get("user") or {}).get("login") != expected_actor
                        or (comment.get("body") or "").splitlines()[:1] != [f"Pending release of claim {args.claim_comment}"]):
                    continue
                prior = github_plan_release.pending_receipt_for(comment)
                if prior is None or (prior["evidence_url"] == receipt["evidence_url"]
                                     and prior["evidence_updated_at"] == receipt["evidence_updated_at"]):
                    result = comment_result(comment)
                    release_state = "pending"
                    raise PlanError("Prior pending attempt requires freshly verified closure and a refreshed --evidence-comment attestation")
        if args.dry_run:
            emit({"ok": True, "dry_run": True, "release_body": body, "related_ids": args.related_claim_comment,
                  "release_state": "confirmed" if existing is not None else "not_started",
                  "release_comment": comment_result(existing)["comment"] if existing is not None else {}, "completed_steps": completed})
            return
        if existing is not None:
            result = comment_result(existing)
            completed.append("reuse_confirmed_release")
        else:
            pending_body = github_plan_release.pending_body(body)
            release_state = "pending_unconfirmed"
            result = github_comment_core.comment("issue", issue["number"], pending_body, repo=issue["repo"],
                gh_cmd=gh_cmd, operation=CURRENT_OPERATION, expected_actor=expected_actor, completed_steps=completed, failed_step="post_release", dedupe_body=True)
            release_state = "pending"
            completed.append("post_release")
            issue, comments, inventory, fresh_body, related = preflight()
            release_id = result["comment"]["id"]
            pending = next((c for c in comments if c.get("id") == release_id), None)
            if pending is None or not (pending.get("body") or "").startswith(pending_body) or fresh_body != body:
                raise PlanError("Release readback changed; preserve records and inspect before any retry")
            completed.append("release_readback")
            # Publish authority only after full post-write preflight, through
            # the maintained guarded, single-attempt exact-comment PATCH.
            release_state = "confirmation_unconfirmed"
            result = github_comment_core.comment("issue", issue["number"], body, repo=issue["repo"],
                edit_comment=release_id, expected_body=pending["body"], expected_updated_at=pending["updated_at"],
                gh_cmd=gh_cmd, operation=CURRENT_OPERATION, expected_actor=expected_actor,
                completed_steps=completed, failed_step="confirm_release")
            completed.append("confirm_release")
        release_state = "confirmed"
        related_results = []
        for comment in related:
            related_results.append(github_comment_core.comment("issue", issue["number"],
                f"Released claim {comment['id']}\n\nOwnership follow-up of claim {args.claim_comment}; closed-session release {result['comment']['url']}.",
                repo=issue["repo"], gh_cmd=gh_cmd, operation=CURRENT_OPERATION, expected_actor=expected_actor,
                completed_steps=completed, failed_step="release_related_ownership", dedupe_body=True))
        emit({"ok": True, "release_comment": result["comment"], "related_releases": related_results,
              "release_state": release_state,
              "source_claim": args.claim_comment,
              "completed_steps": completed, "exclusive_lock": False})
    except PlanError as exc:
        exc.payload.update(completed_steps=completed, release_comment=result.get("comment", {}),
                           release_state=release_state, release_recovery_action=recovery_action())
        raise
    except github_comment_core.CommentError as exc:
        raise PlanError(str(exc), failure=exc.failure, api_result=exc.api_result,
            payload={**exc.payload, "completed_steps": completed, "release_comment": result.get("comment", {}),
                     "release_state": release_state, "release_recovery_action": recovery_action()}) from exc
    except (ValueError, KeyError, TypeError, OSError, subprocess.SubprocessError) as exc:
        raise PlanError(str(exc), payload={"completed_steps": completed, "release_comment": result.get("comment", {}),
            "release_state": release_state, "release_recovery_action": recovery_action(),
            "release_refusal_scope": github_plan_release.ISSUE_REFUSAL_SCOPE if isinstance(exc, github_plan_release.IssueReleaseRefusal) else "session_or_unknown"}) from exc


def release_inherited_prs(record: dict[str, str], current_claim: int) -> set[str]:
    try:
        return read_release_inherited_prs(record)
    except (ValueError, PlanError) as error:
        if isinstance(error, PlanError) and plan_error_status(error) != 404:
            raise
        raise ClassifiedPlanError("release_inherited_handoff_changed",
            "Inherited handoff cannot be verified. Preserve every artifact. The source author restores edited proof; "
            "deleted proof requires Supervisor recovery from native session evidence before release. --retained-pr does not override missing provenance.",
            payload={"retained_handoff": record.get("retained_handoff"), "resume_from": record.get("resume_from"),
                     "claim_comment": current_claim}) from error


def read_release_inherited_prs(record: dict[str, str]) -> set[str]:
    handoff_url = record.get("retained_handoff")
    if not handoff_url:
        return set()
    match = re.fullmatch(r"https://github\.com/([\w.-]+/[\w.-]+)/issues/([1-9]\d*)#issuecomment-([1-9]\d*)", handoff_url)
    if not match or not record.get("resume_from", "").isdecimal():
        raise github_plan_claim.ClaimProofError("release_inherited_handoff_changed", "Retained source lineage is malformed; preserve its ownership evidence")
    repo, number, handoff_id = match[1], int(match[2]), int(match[3])
    _, _, comments, _ = claim_snapshot(str(number), repo, allow_closed=True)
    source = github_plan_claim.released_source(comments, int(record["resume_from"]))
    candidates = [comment for comment in github_plan_claim.handoff_candidates(comments, source) if comment["id"] == handoff_id]
    if len(candidates) != 1:
        raise github_plan_claim.ClaimProofError("release_inherited_handoff_changed", "Inherited retained handoff changed; preserve its source")
    if record.get("retained_source_head"):
        if github_plan_claim.handoff_source_head(source, candidates[0]) != record["retained_source_head"]:
            raise github_plan_claim.ClaimProofError("release_inherited_handoff_changed", "Inherited local source proof changed; preserve its source")
        return set()
    text = candidates[0].get("body") or ""
    repos = {repo, *re.findall(r"https://github\.com/([\w.-]+/[\w.-]+)/pull/[1-9]\d*", text),
             *re.findall(r"(?<![\w/])([\w.-]+/[\w.-]+)#[1-9]\d*", text)}
    if not any(github_plan_claim.handoff_pr_numbers(text, issue_repo=repo, target_repo=target_repo) for target_repo in repos):
        raise github_plan_claim.ClaimProofError("release_inherited_handoff_changed", "Inherited handoff no longer names retained PRs")
    retained = set()
    for target_repo in sorted(repos):
        pulls = []
        for pr in sorted(github_plan_claim.handoff_pr_numbers(text, issue_repo=repo, target_repo=target_repo)):
            try:
                _, pull = api_json("GET", f"/repos/{target_repo}/pulls/{pr}", bucket="rest_core", failed_step="release_inherited_pr")
            except PlanError as error:
                if plan_error_status(error) == 404:
                    continue
                raise
            pulls.append(pull)
        handoff = github_plan_claim.retained_handoff(source, candidates, pulls, issue_repo=repo,
            issue_number=number, target_repo=target_repo)
        if handoff:
            retained.update(f"https://github.com/{target_repo}/pull/{pull['number']}"
                            for pull in handoff["qualified"] if pull.get("state") == "open")
    return retained


def release_retained_prs(issue: dict[str, Any], source: dict[str, Any], actor: str, *,
                         handoff: str, declared: set[str], excluded: set[str], ended_at: str | None = None) -> list[str]:
    repo, number = issue["repo"], issue["number"]
    record = github_plan_release.source_record(source)
    started = github_plan_release.stamp(source["created_at"])
    inherited = {url.casefold() for url in release_inherited_prs(record, source["id"])}
    declared = {url.casefold() for url in declared}
    excluded = {url.casefold() for url in excluded}
    _, pulls = collect_paged_rest_items(f"/repos/{repo}/pulls", query={"state": "open"},
                                      bucket="rest_core", step_prefix="release_retained_prs")
    _, timeline = collect_paged_rest_items(f"/repos/{repo}/issues/{number}/timeline", query={},
                                         bucket="rest_core", step_prefix="release_source_links")
    by_url = {f"https://api.github.com/repos/{repo}/pulls/{pull['number']}".casefold(): pull for pull in pulls}
    for event in timeline:
        if event.get("event") != "cross-referenced":
            continue
        linked = (event.get("source") or {}).get("issue") or {}
        url = (linked.get("pull_request") or {}).get("url", "")
        match = re.fullmatch(r"https://api\.github\.com/repos/([\w.-]+/[\w.-]+)/pulls/([1-9]\d*)", url)
        if not match:
            continue
        mentioned = int(match[2]) in github_plan_claim.handoff_pr_numbers(handoff, issue_repo=repo, target_repo=match[1])
        declared_link = f"https://github.com/{match[1]}/pull/{match[2]}".casefold() in declared | excluded
        if linked.get("state") == "closed" and not mentioned and not declared_link:
            continue
        if linked.get("created_at") and not mentioned and not declared_link and github_plan_release.stamp(linked["created_at"]) < started:
            continue
        url = url.casefold()
        if url not in by_url and (linked.get("user") or {}).get("login") == actor:
            try:
                _, by_url[url] = api_json("GET", url.removeprefix("https://api.github.com"),
                                         bucket="rest_core", failed_step="release_linked_pr")
            except PlanError as error:
                if plan_error_status(error) == 404:
                    continue
                raise
    retained = set(inherited)
    accounted = set(inherited)
    ambiguous = []
    for pull in by_url.values():
        if (pull.get("state") != "open" and not (pull.get("state") == "closed" and pull.get("merged_at"))
                or (pull.get("user") or {}).get("login") != actor):
            continue
        head_repo = ((pull.get("head") or {}).get("repo") or {}).get("full_name", "")
        base_repo = ((pull.get("base") or {}).get("repo") or {}).get("full_name", "")
        if not head_repo or head_repo.casefold() != base_repo.casefold():
            continue
        source_branch = head_repo.casefold() == repo.casefold() and (pull.get("head") or {}).get("ref") == record["branch"]
        subject = "pull_request" in issue and head_repo.casefold() == repo.casefold() and pull["number"] == number
        url = f"https://github.com/{head_repo}/pull/{pull['number']}".casefold()
        named = pull["number"] in github_plan_claim.handoff_pr_numbers(handoff, issue_repo=repo, target_repo=head_repo)
        linked_source = github_plan_claim.pr_issue_reference(
            pull, number, repo=repo, local_references=head_repo.casefold() == repo.casefold(),
            attestation=True, record_kind="pr" if "pull_request" in issue else "issue")
        if not source_branch and not subject and url not in inherited:
            if not linked_source or github_plan_claim.is_train_batch(pull):
                continue
            if not named and url not in declared | excluded and github_plan_release.stamp(pull.get("created_at")) < started:
                continue
            if (ended_at is not None and not named and url not in declared | excluded
                    and github_plan_release.stamp(pull.get("created_at")) > github_plan_release.stamp(ended_at)):
                continue
        accounted.add(url)
        if url in excluded:
            if source_branch or subject or url in inherited:
                raise ClassifiedPlanError("release_owned_pr_not_excludable",
                    "Cannot exclude a source branch, subject PR, or inherited retained handoff", payload={"pull_request": url})
            if named:
                raise ClassifiedPlanError("release_excluded_pr_mentioned",
                    "Handoff narrative still names an excluded PR. Remove that PR reference before release; the successor parser treats it as retained.",
                    payload={"excluded_pr": url})
            continue
        if source_branch or subject or url in inherited or url in declared:
            retained.add(url)
        else:
            ambiguous.append(url)
    if ambiguous:
        raise ClassifiedPlanError("release_pr_attribution_required",
            "Shared bot authorship and narrative mentions do not identify this session. Use --retained-pr URL for this session's work; "
            "use --exclude-pr URL for another session's work and remove its references from the handoff. Preserve all artifacts.",
            payload={"unclassified_prs": sorted(ambiguous)})
    if declared - accounted:
        raise ClassifiedPlanError("release_declared_pr_unverified", "Declared PR is not verified source-linked work or inherited custody",
                                  payload={"unverified_prs": sorted(declared - accounted)})
    if excluded - accounted:
        raise ClassifiedPlanError("release_excluded_pr_unverified", "Excluded PR is not verified source-linked work",
                                  payload={"unverified_prs": sorted(excluded - accounted)})
    return sorted(retained)


def cmd_release(args: argparse.Namespace) -> None:
    """Release this session's own claim with the exact directive its consumers read."""
    repo = default_repo(args.repo)
    args = claim_reference(args)
    actor, gh_cmd, expected_actor = comment_route()
    if not expected_actor:
        raise PlanError("Release requires configured automation auth, the claim's own identity")
    agent = github_agent.running_agent(getattr(args, "agent", None))
    native = github_agent.native_sessions(agent)
    if native and args.session not in native.values():
        found = ", ".join(f"{name}={value}" for name, value in native.items())
        raise ClassifiedPlanError("session_not_native",
            f"--session {args.session} is not this session's native ID ({found}); release only your own claim.",
            payload={"native_sessions": native, "running_agent": agent})
    handoff = read_body(argparse.Namespace(body_file=args.handoff_file)).strip() if args.handoff_file else ""
    validate_plan_references(handoff, repo)
    body = f"Released claim {args.claim_comment}" + (f"\n\n{handoff}" if handoff else "")
    # The handoff is narrative only: it can neither restate nor forge release authority.
    if (github_plan_claim.released_claim_id(body) != args.claim_comment
            or any(marker in body for marker in (github_plan_release.RELEASE_MARKER, github_plan_release.PENDING_MARKER,
                                                 github_plan_release.EXCLUSIONS_MARKER))
            or github_plan_claim.records(body)):
        raise PlanError("Handoff must be narrative; it cannot carry a release receipt or ownership record")
    completed = []

    def checked_exclusions(snapshot_state: dict[str, Any]) -> set[str]:
        try:
            return github_plan_release.excluded_prs(snapshot_state["comments"], snapshot_state["source"], issue_repo=repo)
        except ValueError as attribution_error:
            raise PlanError(str(attribution_error), payload={"source_claim": args.claim_comment,
                            "completed_steps": list(completed), "release_comment": posted_comment}) from attribution_error

    posted_comment = None

    def snapshot() -> dict[str, Any]:
        work_record, status, comments, can_update = claim_snapshot(args.issue, repo, allow_closed=True, preserve_content=True)
        source = next((c for c in comments if c.get("id") == args.claim_comment), None)
        records = github_plan_claim.records((source or {}).get("body") or "")
        if (source is None or (source.get("user") or {}).get("login") != expected_actor
                or len(records) != 1 or records[0]["session"] != args.session):
            raise PlanError("The claim comment is not this session's own structured claim on this record; "
                            "an ended session's claim uses release-claim")
        confirmed = next((c for c in comments if c.get("id") != source["id"]
                          and github_plan_release.exact_source_release(source["id"], c, comments)), None)
        return {"issue": work_record, "status": status, "can_update": can_update,
                "release": confirmed, "source": source, "comments": comments}

    preflight = snapshot()
    issue, existing = preflight["issue"], preflight["release"]
    completed.append("release_preflight")
    declared = set(getattr(args, "retained_pr", None) or [])
    excluded = set(getattr(args, "exclude_pr", None) or [])
    if existing is not None and not (declared or excluded):
        emit({"ok": True, "release_state": "already_released", "source_claim": args.claim_comment,
              "release_comment": {"id": existing["id"], "url": existing.get("html_url")}, "completed_steps": completed})
        return
    next_actor = None
    if existing is None:
        try:
            next_actor = github_plan_next_actor.resolve(handoff, getattr(args, "next_actor", None))
        except ValueError as exc:
            raise PlanError(str(exc)) from exc
        if not preflight["can_update"]:
            body = f"Released claim {args.claim_comment}\n\n## Current Status\n\n" + github_plan_next_actor.write(handoff, next_actor)
    if {url.casefold() for url in declared} & {url.casefold() for url in excluded} or any(not re.fullmatch(r"https://github\.com/[\w.-]+/[\w.-]+/pull/[1-9]\d*", url)
                                  for url in declared | excluded):
        raise PlanError("Retained and excluded PRs require distinct exact GitHub PR URLs")
    prior_excluded = set()
    candidates = []
    if existing is not None:
        prior_excluded = checked_exclusions(preflight)
        released = github_plan_claim.released_source(preflight["comments"], args.claim_comment)
        candidates = github_plan_claim.handoff_candidates(preflight["comments"], released)
        if {url.casefold() for url in excluded} <= prior_excluded:
            emit({"ok": True, "release_state": "already_released", "source_claim": args.claim_comment,
                  "release_comment": {"id": existing["id"], "url": existing.get("html_url")}, "completed_steps": completed})
            return
        record = github_plan_release.source_record(preflight["source"])
        body = (f"Handoff from {record['worker']}\n\nSource claim: {args.claim_comment}\nSession: {args.session}"
                + (f"\n\n{handoff}" if handoff else ""))
    else:
        body += f"\n\nSession: {args.session}"
    retained_prs = release_retained_prs(issue, preflight["source"], expected_actor,
        handoff=handoff, declared=declared, excluded=excluded, ended_at=existing["created_at"] if existing is not None else None)
    if retained_prs:
        body += "\n\nRetained PR handoff: " + ", ".join(retained_prs)
    if excluded:
        body += "\n\n" + github_plan_release.exclusion_marker(args.claim_comment, excluded)
    try:
        github_plan_release.require_exclusions_unmentioned([*candidates, {"body": body}], prior_excluded | excluded, issue_repo=repo)
    except ValueError as error:
        raise ClassifiedPlanError("release_excluded_pr_mentioned", str(error),
                                  payload={"completed_steps": list(completed)}) from error
    status_body = None
    if existing is None:
        assert next_actor is not None
        current = preflight if args.dry_run else snapshot()
        if current["release"] is not None:
            raise PlanError("Release changed during preflight; read the record before retrying")
        try:
            if current["can_update"]:
                status_text = github_plan_next_actor.write(current["status"], next_actor)
                status_body = replace_issue_plan_section(current["issue"], "Current Status", status_text)
        except ValueError as exc:
            raise PlanError(str(exc)) from exc
    if args.dry_run:
        emit({"ok": True, "dry_run": True, "release_body": body, "release_state": "not_started",
              "next_actor": next_actor, "status_body": status_body,
              "source_claim": args.claim_comment, "completed_steps": completed})
        return
    if status_body is not None:
        rest_edit_issue(issue["repo"], issue["number"], body=status_body)
        completed.append("update_current_status")
        if github_plan_next_actor.read(snapshot()["status"]) != next_actor:
            raise PlanError("Next actor was not visible on status readback; claim remains owned",
                            payload={"completed_steps": completed})
        completed.append("status_readback")
    label_direction_route(issue["repo"], issue["number"], next_actor, issue["claim_wait"])
    result = github_comment_core.comment("pr" if "pull_request" in issue else "issue", issue["number"], body,
        repo=issue["repo"], gh_cmd=gh_cmd, operation=CURRENT_OPERATION, expected_actor=expected_actor,
        completed_steps=completed, failed_step="post_release", dedupe_body=True)
    posted_comment = result["comment"]
    completed.append("post_release")
    observed = snapshot()
    if existing is not None:
        released = github_plan_claim.released_source(observed["comments"], args.claim_comment)
        handoffs = github_plan_claim.handoff_candidates(observed["comments"], released)
        verified = any(c["id"] == result["comment"]["id"] for c in handoffs)
        verified &= {url.casefold() for url in excluded} <= checked_exclusions(observed)
    else:
        existing = observed["release"]
        verified = existing is not None and existing["id"] == result["comment"]["id"]
        if verified and excluded:
            verified = {url.casefold() for url in excluded} <= checked_exclusions(observed)
    if not verified or existing is None:
        raise PlanError("Release readback is not an exact release of this claim; inspect the record before any retry",
                        payload={"release_comment": result["comment"], "completed_steps": completed})
    completed.append("release_readback")
    emit({"ok": True, "actor": actor, "release_state": "confirmed", "source_claim": args.claim_comment,
          "release_comment": {"id": existing["id"], "url": existing.get("html_url")},
          "handoff_comment": result["comment"], "completed_steps": completed})


def claim_reference(args: argparse.Namespace) -> argparse.Namespace:
    """Accept a canonical PR URL on claim/release without broadening issue commands."""
    match = re.fullmatch(r"https://github\.com/([\w.-]+/[\w.-]+)/pull/([1-9]\d*)", args.issue.strip())
    return argparse.Namespace(**{**vars(args), "issue": f"{match[1]}#{match[2]}"}) if match else args


def cmd_claim(args: argparse.Namespace) -> None:
    DECISION_DISCUSSIONS.clear()
    source = getattr(args, "resume_from", None)
    if isinstance(source, str):
        if source.isdecimal() and int(source) > 0:
            args.resume_from = int(source)
        else:
            match = re.fullmatch(r"https://github\.com/([\w.-]+/[\w.-]+)/issues/([1-9]\d*)#issuecomment-([1-9]\d*)", source)
            if not match:
                raise PlanError("--resume-from requires a positive claim comment ID or an exact source issue claim URL")
            args.resume_from = int(match[3])
            args.resume_issue = (match[1], int(match[2]))
    claim_once(claim_reference(args))


@functools.cache
def load_hook_keeping_request_caller(path: pathlib.Path) -> types.ModuleType:
    hook = types.ModuleType(path.stem)
    hook.__file__ = str(path)
    exec(compile(path.read_text(), str(path), "exec"), hook.__dict__)
    return hook


def milestone_direction_repo(issue_repo: str) -> str:
    hook = load_hook_keeping_request_caller(SKILL_DIR.parents[1] / "hooks/direction_check_hook.py")
    owner = hook.marker_account(hook.read_marker(hook.marker_path()))
    return f"{owner or issue_repo.split('/')[0]}/direction".casefold()


def milestone_claim_ancestry(
    issue: dict[str, Any], target: tuple[str, int] | None = None,
) -> github_plan_graph.NativeIssueGraph:
    def read_edges(repo: str, number: int) -> list[tuple[str, int]]:
        related: list[tuple[str, int]] = []
        try:
            _, parent = api_json("GET", f"/repos/{repo}/issues/{number}/parent", is_write=False,
                bucket="rest_core", failed_step="claim_milestone_parent")
        except PlanError as error:
            if (error.api_result or {}).get("status") != 404:
                raise
        else:
            related.append(github_plan_graph.native_issue_key(parent))
        _, edges = collect_paged_rest_items(f"/repos/{repo}/issues/{number}/dependencies/blocking",
            query={}, bucket="rest_core", step_prefix="claim_milestone_link")
        related.extend(github_plan_graph.native_issue_key(edge) for edge in edges)
        return related

    return github_plan_graph.walk_native_issues([(issue["repo"].casefold(), issue["number"])],
                                                read_edges=read_edges, target=target)


def milestone_claim_track(issue: dict[str, Any], links: list[str]) -> dict[str, Any]:
    direction_repo = milestone_direction_repo(issue["repo"])
    titles = direction_milestone_titles(load_direction(direction_repo) or "")
    targets = [target[1] for link in links if (target := github_plan_claim.admission_link_target(link))
               and target[0] == direction_repo]

    def valid_track(numbers: list[int]) -> dict[str, Any] | None:
        for number in dict.fromkeys(numbers):
            _, track = get_issue(str(number), direction_repo)
            milestone = track.get("milestone") or {}
            if ("pull_request" not in track and track.get("state") == "open"
                    and str(track.get("title", "")).startswith("Track:")
                    and milestone.get("state") == "open" and milestone.get("title") in titles):
                return track
        return None

    if track := valid_track(targets):
        return track
    if "pull_request" in issue:
        raise ClassifiedPlanError("claim_admission_unlinked",
            "PR-only milestone admission needs an open Track citation; use --admission-link URL.")
    ancestry = milestone_claim_ancestry(issue)
    if track := valid_track(sorted(number for repo, number in ancestry.nodes if repo == direction_repo)):
        return track
    milestone = issue.get("milestone") or {}
    if (ancestry.complete and not targets and milestone.get("state") == "open" and milestone.get("title") not in titles
            and milestone.get("title") in direction_milestone_titles(load_direction(issue["repo"]) or "")):
        return issue
    code = "claim_admission_unlinked" if ancestry.complete else "claim_milestone_graph_incomplete"
    raise ClassifiedPlanError(code,
        f"Milestone admission needs an open Track in {direction_repo} under a listed milestone, "
        f"or an open repository milestone listed in {issue['repo']}'s merged DIRECTION.md and absent from overall direction. "
        "A citation to the direction repository must name a valid Track; use --admission-link URL for that Track. "
        "Admission records the citation without changing the Track graph. Link the right milestone Track, "
        "or name another --admission kind with its decision link.")


def link_native_dependency(
    source: dict[str, Any], target: dict[str, Any], *,
    failed_step: str = "link_blocked_by",
) -> tuple[str, dict[str, Any]]:
    return api_json("POST", f"/repos/{source['repo']}/issues/{source['number']}/dependencies/blocked_by",
                    {"issue_id": target["id"]}, failed_step=failed_step)


def evaluate_claim_wait(waiting_issue: dict[str, Any], waiting_status: str, config: dict[str, Any], *,
                        wait_resolved: str | None = None, record_status: str | None = None) -> tuple[bool, ClassifiedPlanError | None]:
    wait = github_plan_wait.project_dates(waiting_issue["claim_wait"])
    status_state = next_plan_status(waiting_issue, config)
    has_wait = wait["state"] != "clear"
    if has_wait and not wait_resolved:
        waiting_repo, waiting_number = waiting_issue["repo"], waiting_issue["number"]
        waiting_record = {
            "repo": waiting_repo, "number": waiting_number,
            "record_kind": "pr" if "pull_request" in waiting_issue else "issue",
            "url": waiting_issue.get("html_url"), "plan_status": status_state,
            "current_status": record_status if record_status is not None else waiting_status,
        }
        error = ClassifiedPlanError("claim_wait_unresolved",
            f"Review claim admission on {waiting_repo}#{waiting_number} "
            f"(plan status: {status_state}, structured wait: {wait['state']}) with "
            f"gh-plan.py --repo {waiting_repo} wait {waiting_number}. For a missing legacy record, read the full "
            "issue/discussion once and record its waits or verified absence; --wait-resolved records existing resolution evidence.",
            payload={"structured_wait": wait, "previous_current_status": waiting_status,
                     "review_required": wait["state"] == "review", "waiting_record": waiting_record})
        return has_wait, error
    return has_wait, None


def check_claim_wait(waiting_issue: dict[str, Any], waiting_status: str, config: dict[str, Any], *,
                     wait_resolved: str | None = None, record_status: str | None = None) -> bool:
    has_wait, error = evaluate_claim_wait(waiting_issue, waiting_status, config,
                                          wait_resolved=wait_resolved, record_status=record_status)
    if error is not None:
        raise annotate_claim_wait_error(error)

    return has_wait


def annotate_claim_wait_error(error: ClassifiedPlanError) -> ClassifiedPlanError:
    decisions = recorded_wait_decisions(error.payload["structured_wait"], error.payload["waiting_record"]["repo"])
    if not decisions:
        return error
    return ClassifiedPlanError(error.code,
        f"Recorded decision requires agent reconciliation: {', '.join(url for decision in decisions for url in decision['answers'])}. "
        "Read every actual answer and preserve all other conditions; no wait has been cleared. " + str(error),
        payload={**error.payload, "recorded_decisions": decisions})

def claim_admission_options(args: argparse.Namespace) -> tuple[str | None, list[str], str | None]:
    admission = getattr(args, "admission", None)
    admission_links = list(dict.fromkeys(getattr(args, "admission_link", None) or []))
    admission_unlinked = getattr(args, "admission_unlinked", None)
    if admission is not None and admission not in github_plan_claim.ADMISSIONS:
        raise PlanError("Unknown claim admission; use --admission " + ", ".join(github_plan_claim.ADMISSIONS)
                        + " with its --admission-link evidence")
    if (admission_links or admission_unlinked is not None) and not admission:
        raise PlanError("--admission-link and --admission-unlinked require --admission")
    admission_targets = {link: github_plan_claim.admission_link_target(link) for link in admission_links}
    if None in admission_targets.values():
        raise PlanError("--admission-link must be https://github.com/OWNER/REPO/issues/N or "
                        "https://github.com/OWNER/REPO/pull/N, optionally followed by #issuecomment-ID "
                        "(N and ID are positive integers)" +
                        (". For qualifying native milestone scope, use --admission milestone without --admission-link; "
                         "otherwise cite a valid Track issue, not a milestone-page URL." if admission == "milestone" else ""))
    if admission_unlinked is not None and (admission != "milestone" or not admission_unlinked.strip()
                                           or any(c in admission_unlinked for c in "\n\r")):
        raise PlanError("--admission-unlinked records one nonempty line for milestone admission")
    # Spellings of one issue, PR or comment cite one occurrence; keep the first as written.
    first_spellings: dict[tuple[str, int, int | None], str] = {}
    for link, target in admission_targets.items():
        first_spellings.setdefault(target, link)
    admission_links = list(first_spellings.values())
    if admission == "client-request" and not admission_links:
        raise PlanError("Client-request admission needs the Client's own request: pass --admission-link")
    if admission == "repeat-stop" and len(admission_links) < 2:
        raise PlanError("Repeat-stop admission needs both occurrences: pass --admission-link once for each")
    return admission, admission_links, admission_unlinked


def validate_wait_resolution(evidence: str | None, repo: str) -> None:
    if evidence is not None and (not evidence.strip() or any(c in evidence for c in "\n\r")):
        raise PlanError("Wait resolution must record existing evidence on one line")
    validate_plan_references([evidence], repo)


def claim_once(args: argparse.Namespace) -> None:
    repo = default_repo(args.repo)
    issue_repo, number = issue_ref(args.issue, repo)
    validate_plan_references([args.next_action], issue_repo)
    validate_wait_resolution(args.wait_resolved, issue_repo)
    claim = {key: getattr(args, key) for key in ("worker", "session", "branch")}
    for key, value in claim.items():
        if not value or re.search(r"\s|[<>]", value):
            raise PlanError(f"Claim {key} must be a nonempty single-line token")
    if not args.next_action.strip() or any(c in args.next_action for c in "\n\r"):
        raise PlanError("Claim next action must be a nonempty single line")
    override_input: str | None = getattr(args, "agent_override", None)
    if override_input is not None and (not override_input.strip() or any(c in override_input for c in "\n\r")):
        raise PlanError("Agent override must record the Director decision on one nonempty line")
    if subprocess.run(["git", "check-ref-format", "--branch", args.branch],
                      capture_output=True).returncode:
        raise PlanError("Claim branch is not a valid Git branch")
    admission, admission_links, admission_unlinked = claim_admission_options(args)
    target_repo = issue_repo
    handoff_id = None
    retained_mode = False
    preserve_waits = bool(args.resume_from and args.wait_resolved)
    selection: dict[str, Any] | None = None
    claim["claimed_at"] = datetime.now().astimezone().isoformat(timespec="seconds")
    completed: list[str] = []
    claim_comment: dict[str, Any] = {}
    inventory: dict[str, Any] = {}
    previous_status = ""
    record_kind = "issue"
    retained_waits: dict[int, str] | None = None
    previous_wait = ""
    planned_wait = ""
    ended_owners: list[dict[str, Any]] = []
    resume_issue: tuple[str, int] | None = getattr(args, "resume_issue", None)
    resume_source_number: int | None = None
    if resume_issue is not None and (resume_issue[0].casefold(), resume_issue[1]) == (issue_repo.casefold(), number):
        resume_source_number, resume_issue = number, None
    retained_ended_sources: set[str] = set()
    expired_sources: set[str] = set()
    source_ownership = ExitStack()
    owned_sources: set[str] = set()
    planning_checkout = getattr(args, "planning_checkout", None)
    config = load_config(issue_repo, checkout=planning_checkout) if planning_checkout else load_config(issue_repo)
    phase_records = {}
    phase_peers = []
    phase_owners = set()
    phase_family_error = None
    phase = {}

    def recovery_requirement(kind: str, scope: str, **details: Any) -> dict[str, Any]:
        return {"kind": kind, "scope": scope, **details}

    def attach_recovery_requirements(
        recovery_error: PlanError | github_plan_claim.ClaimProofError, requirements: list[dict[str, Any]],
    ) -> PlanError | github_plan_claim.ClaimProofError:
        if not requirements:
            return recovery_error
        recovery_error.payload["recovery_requirements"] = {
            "coverage": "partial",
            "admission": "UNKNOWN",
            "requirements": requirements,
        }
        return recovery_error

    def branch_exclusion_requirement(branches: set[str], scope: str) -> dict[str, Any]:
        return recovery_requirement("branch_exclusion", scope, branches=sorted(branches))

    def wait_requirement(errors: list[ClassifiedPlanError]) -> dict[str, Any] | None:
        records = []
        for waiting_error in errors:
            record = waiting_error.payload["waiting_record"]
            waiting_repo, waiting_number = record["repo"], record["number"]
            records.append({**record, "structured_wait": waiting_error.payload["structured_wait"],
                            "review_required": waiting_error.payload["review_required"],
                            **({"recorded_decisions": waiting_error.payload["recorded_decisions"]}
                               if "recorded_decisions" in waiting_error.payload else {}),
                            "review_command": f"gh-plan.py --repo {waiting_repo} wait {waiting_number}"})
        if not records:
            return None
        return recovery_requirement("wait_review", "retained_pull_requests", records=records)

    def read_record(record_number, record_repo, *, allow_closed=False):
        key = (record_repo.casefold(), int(record_number))
        if key not in phase_records:
            phase_records[key] = claim_snapshot(str(record_number), record_repo, allow_closed=allow_closed, preserve_content=True)
        snapshot = phase_records[key]
        if snapshot[0].get("state") not in ({"open", "closed"} if allow_closed else {"open"}):
            raise PlanError("Claim requires an open issue or pull request")
        return snapshot

    def ended_ownership(owner_comments: list[dict[str, Any]], owner_inventory: dict[str, Any], *, takeover: bool = True) -> list[dict[str, Any]]:
        ended = github_plan_claim.ended_ownership(owner_comments, owner_inventory,
                                                  github_plan_claim.expired_lease_sessions(owner_comments) - {claim["session"]})
        retained_ended_sources.update(entry["session"] for entry in ended if entry["session"] != claim["session"])
        if takeover:
            expired_sources.update(entry["session"] for entry in ended
                                   if entry["session"] != claim["session"] and entry["evidence"] == "lease_expired")
        return ended

    def family_artifact_context(owner_inventory: dict[str, Any]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        ended: list[dict[str, Any]] = []
        family_comments: list[dict[str, Any]] = []
        checked: set[tuple[str, int]] = set()
        family_records = tuple(phase_peers)
        selected_source_number = resume_source_number
        if phase.get("source") is not None and selected_source_number is not None and selected_source_number != number:
            selected_snapshot = phase_records[(issue_repo.casefold(), selected_source_number)]
            family_records += ((issue_repo, selected_source_number, selected_snapshot[1], selected_snapshot[2]),)
        for peer_repo, peer_number, _, peer_comments in family_records:
            key = (peer_repo.casefold(), peer_number)
            if (key == (issue_repo.casefold(), number) or key in checked or key not in phase_owners
                    or not (key[0] == issue_repo.casefold() == target_repo.casefold())):
                continue
            checked.add(key)
            family_comments.extend(peer_comments)
            for entry in github_plan_claim.ended_ownership(peer_comments, owner_inventory):
                if entry["evidence"] == "authored_release":
                    ended.append({**entry, "work_record": f"https://github.com/{peer_repo}/issues/{peer_number}",
                                  "claim_url": github_plan_claim.handoff_url(peer_repo, peer_number, entry["claim_id"]),
                                  "release_url": github_plan_claim.handoff_url(peer_repo, peer_number, entry["release_id"])})
        return ended, family_comments

    def artifact_branches(ended: list[dict[str, Any]], owner_comments: list[dict[str, Any]],
                          artifact_pulls: list[dict[str, Any]], owner_inventory: dict[str, Any]) -> set[str]:
        family_ended, family_comments = family_artifact_context(owner_inventory)
        return github_plan_claim.ended_artifact_branches(
            [*ended, *family_ended], [*owner_comments, *family_comments], artifact_pulls)

    def ownership_snapshot(current_status: str, current_comments: list[dict[str, Any]]):
        nonlocal inventory, ended_owners
        inventory = phase["inventory"]
        ended_owners = ended_ownership(current_comments, inventory)
        branches = set(inventory["local_branches"]) | set(inventory["remote_branches"]) | {t["branch"] for t in inventory["worktrees"]}
        conflicts, owned = github_plan_claim.discussion_evidence(
            current_status, current_comments, claim, resume_from=args.resume_from,
            ended_claims={entry["claim_id"] for entry in ended_owners})
        current_branch_reused = any(entry["branch"] == claim["branch"] and entry["branch"] in branches
                                    and entry["claim_id"] != args.resume_from for entry in ended_owners)
        phase["branch_error"] = (ClassifiedPlanError("claim_ended_branch_reused",
            "Ended ownership requires a new task branch; preserve the retained source branch and worktree")
            if current_branch_reused else None)
        return conflicts, owned

    def check_wait(waiting_issue: dict[str, Any], waiting_status: str) -> bool:
        return check_claim_wait(waiting_issue, waiting_status, config, wait_resolved=args.wait_resolved)

    def check_issue_holds(checked_issue: dict[str, Any]) -> None:
        expected = previous_wait
        observed_holds = github_plan_wait.marker(checked_issue["claim_wait"])
        if observed_holds not in {expected, planned_wait}:
            raise PlanError("Structured wait changed during claim readback; verify the new record before recovery")
        if (retained_mode or preserve_waits) and observed_holds != expected:
            raise PlanError("Issue holds changed during retained-handoff readback; verify the new evidence before recovery")

    def resume_source(
        current_comments: list[dict[str, Any]], current_status: str,
    ) -> tuple[int, list[dict[str, Any]], str]:
        nonlocal resume_source_number
        explicit_issue = resume_issue
        if explicit_issue is not None:
            source_repo, source_number = explicit_issue
            if source_repo.casefold() != issue_repo.casefold() or source_number == number:
                raise PlanError("A source issue claim URL requires a different issue in that same repository")
            source, source_status, source_comments, _ = read_record(source_number, source_repo, allow_closed=True)
            if "pull_request" in source:
                raise PlanError("Resume source must be an issue")
            if record_kind == "issue":
                parent = read_next_parent(source_repo, source_number)
                if parent is None or parent["repo"].casefold() != issue_repo.casefold() or parent["number"] != number:
                    raise ClassifiedPlanError("claim_native_parent_required", "Explicit issue resume requires the source's native parent as the claim target")
                if source.get("state") != "closed":
                    raise ClassifiedPlanError("claim_resume_source_incomplete", "Canonical issue resume requires a closed source child")
            resume_source_number = source_number
            return source_number, source_comments, source_status
        if resume_source_number is None and any(c.get("id") == args.resume_from for c in current_comments):
            resume_source_number = number
        if resume_source_number == number or record_kind != "issue":
            return number, current_comments, current_status
        parent = read_next_parent(issue_repo, number)
        if (parent is None or parent["repo"].casefold() != issue_repo.casefold()
                or parent["number"] == number):
            raise ClassifiedPlanError("claim_native_parent_required", "Cross-record resume requires a native parent in the claimed issue's repository")
        if resume_source_number is not None and parent["number"] != resume_source_number:
            raise ClassifiedPlanError("claim_native_parent_changed", "Native resume parent changed during claim readback")
        source, source_status, source_comments, _ = read_record(
            str(parent["number"]), issue_repo, allow_closed=True)
        if "pull_request" in source:
            raise ClassifiedPlanError("claim_native_parent_invalid", "Native resume parent must be an issue")
        parent_number: int = parent["number"]
        resume_source_number = parent_number
        return parent_number, source_comments, source_status

    def check_peer_ownership(
        peer_repo: str, peer_number: int, peer_status: str, peer_comments: list[dict[str, Any]],
        source_inventory: dict[str, Any],
    ) -> None:
        ended = ended_ownership(peer_comments, source_inventory, takeover=False)
        peer_conflicts, peer_owned = github_plan_claim.discussion_evidence(
            peer_status, peer_comments, claim, ended_claims={entry["claim_id"] for entry in ended})
        competing = list(peer_conflicts)
        competing.extend({"source": "native_child_claim", "record": record} for record in peer_owned)
        if competing:
            refuse(competing, owner_comments=peer_comments, owner_repo=peer_repo, owner_number=peer_number)

    def unknown_admission_error(session: str, pending: Any) -> ClassifiedPlanError:
        message = "Original claim publication is unresolved; rerun its original gh-plan.py claim for readback without reposting"
        return ClassifiedPlanError("claim_mutation_reconciliation_required", message,
            failure=github_api_core.FailureDetail(cause="claim_mutation_reconciliation_required", message=message,
                retryable=False, fallback_eligible=False, disposition="stop", write_outcome="unknown",
                failed_step="reconcile_claim_admission"),
            payload={"source_session": session, "original_admission": pending,
                     "reconciliation": {"required_before_retry": True, "strategy": "read_original_claim_operation"}})

    def reconcile_source_admission(session: str) -> bool:
        nonlocal claim, claim_comment, comment_recorded
        if "claim_admission_unknown" not in github_plan_closure.lease_state(session):
            return False
        with github_plan_closure.ownership(session, create=True):
            state = github_plan_closure.lease_state(session)
            if "claim_admission_unknown" not in state:
                return False
            pending = state["claim_admission_unknown"]
            if not isinstance(pending, dict):
                raise unknown_admission_error(session, pending)
            if (isinstance(pending.get("repo"), str) and type(pending.get("number")) is int
                    and (pending["repo"] != issue_repo or pending["number"] != number)):
                if session in expired_sources:
                    raise unknown_admission_error(session, pending)
                return False
            marker = pending.get("operation_marker")
            original = pending.get("claim")
            if not isinstance(original, dict) or not isinstance(marker, dict):
                raise unknown_admission_error(session, pending)
            candidate = {**claim, "resume_from": str(args.resume_from) if args.resume_from else None,
                         "retained_handoff": original.get("retained_handoff")}
            if (not isinstance(pending.get("repo"), str) or type(pending.get("number")) is not int
                    or pending["number"] <= 0 or not isinstance(pending.get("actor"), str) or not pending["actor"]
                    or not all(isinstance(original.get(key), str) and original[key] for key in ("worker", "session", "branch", "claimed_at"))
                    or not isinstance(marker.get("operation_id"), str)
                    or not marker["operation_id"] or not isinstance(marker.get("value"), str) or not marker["value"]):
                raise unknown_admission_error(session, pending)
            started = github_comment_core.parse_timestamp(marker.get("started_at"))
            if started is None:
                raise unknown_admission_error(session, pending)
            try:
                _, _, operation_comments, _ = claim_snapshot(str(pending["number"]), pending["repo"], allow_closed=True)
            except PlanError:
                raise unknown_admission_error(session, pending)
            matched = []
            for operation_comment in operation_comments:
                if (type(operation_comment.get("id")) is not int or (operation_comment.get("user") or {}).get("login") != pending["actor"]
                        or not github_api_core.body_has_operation_marker(operation_comment.get("body"), marker["operation_id"])
                        or github_plan_claim.records(operation_comment.get("body") or "") != [original]):
                    continue
                operation_body = operation_comment.get("body") or ""
                suffix = operation_body[operation_body.rfind("<!-- github-skill-operation:"):]
                if not re.fullmatch(r"<!-- github-skill-operation:" + re.escape(str(marker["operation_id"])) + r"(?: [^<>\r\n]*)? -->\n", suffix):
                    continue
                prefix = operation_body.removesuffix(suffix)
                if not prefix.endswith("\n"):
                    continue
                body_with_separator = prefix[:-1]
                if not any(github_comment_core.comment_fingerprint(pending["repo"], pending["number"], pending["actor"], candidate_body) == marker["value"]
                           for candidate_body in (body_with_separator, body_with_separator.removesuffix("\n"))):
                    continue
                created = github_comment_core.parse_timestamp(operation_comment.get("created_at"))
                if created is not None and created >= started - timedelta(seconds=github_comment_core.RECONCILIATION_CLOCK_SKEW_SECONDS):
                    matched.append(operation_comment)
            if len(matched) != 1:
                raise unknown_admission_error(session, pending)
            state.pop("claim_admission_unknown")
            github_plan_closure.write_lease_state(session, state)
            if pending["repo"] == issue_repo and pending["number"] == number and github_plan_claim.same_owner(original, candidate):
                claim = dict(original)
                comment_recorded = True
                claim_comment = {"comment_action": "existing", "operation_marker": marker,
                                 "comment": {"id": matched[0]["id"], "url": matched[0].get("html_url")
                                             or github_plan_claim.handoff_url(issue_repo, number, matched[0]["id"])}}
                completed.append("reconcile_claim_admission")
            return True

    def reconcile_observed_admissions(current_comments: list[dict[str, Any]]) -> bool:
        sources = retained_ended_sources | {record["session"] for admission_comment in current_comments
                                            for record in github_plan_claim.records(admission_comment.get("body") or "")
                                            if record["session"] != claim["session"]}
        pending = {session for session in sources if "claim_admission_unknown" in github_plan_closure.lease_state(session)}
        if not pending:
            return False
        reconciled = False
        for session in sorted(pending):
            reconciled = reconcile_source_admission(session) or reconciled
        return reconciled

    def admit_observed_sources() -> None:
        try:
            for session in sorted(expired_sources - owned_sources):
                source_ownership.enter_context(github_plan_closure.ownership(session, create=True))
                owned_sources.add(session)
            for session in sorted(retained_ended_sources):
                reconcile_source_admission(session)
            if not comment_recorded and "post_claim" not in completed:
                resumed = {session for session in expired_sources if github_plan_lease.state(session) != github_plan_lease.EXPIRED}
                if resumed:
                    raise ClassifiedPlanError("claim_conflict",
                        "Source session resumed before successor admission; recheck current ownership before taking over",
                        payload={"resumed_sources": sorted(resumed)})
            github_plan_closure.admit_sources(retained_ended_sources)
        except (OSError, ValueError) as error:
            raise ClassifiedPlanError("claim_closure_unavailable",
                "Source ownership could not be committed; preserve it and retry this claim after the owning operation ends",
                payload={"closure_error": str(error)}) from error

    def check_handoff_successors(
        source_number: int, *,
        source_claim_id: int | None = None, source_handoff_url: str | None = None,
        source_comments: list[dict[str, Any]] | None = None,
        source_repo: str | None = None, source_issue: dict[str, Any] | None = None,
        source_status: str | None = None,
        traversal: dict[tuple[str, int], set[str]] | None = None,
        sibling_parent: int | None = None,
    ) -> None:
        """Released intermediates still connect the complete native handoff family."""
        source_repo = issue_repo if source_repo is None else source_repo
        if traversal is None:
            traversal = {}
            if source_claim_id is None:
                source_claim_id = args.resume_from
            if source_handoff_url is None and handoff_id is not None:
                source_handoff_url = github_plan_claim.handoff_url(source_repo, source_number, handoff_id)
        directions = traversal.setdefault((source_repo.casefold(), source_number), set())
        if "children" in directions and (sibling_parent is None or "siblings" in directions):
            return
        directions.add("children")
        if sibling_parent is not None:
            directions.add("siblings")
        if source_issue is None:
            source_issue, source_status, source_comments, _ = read_record(
                str(source_number), source_repo, allow_closed=True)
        check_inherited_sources(source_comments or [], source_status or "",
                                node_repo=source_repo, node_number=source_number, node_issue=source_issue,
                                traversal=traversal)
        _, children = read_planning_connection(source_repo, source_number, "subIssues")
        _, history = collect_paged_rest_items(
            f"/repos/{source_repo}/issues/{source_number}/timeline", query={},
            bucket="rest_core", step_prefix="claim_handoff_child_history")
        if sibling_parent is not None:
            _, siblings = read_planning_connection(source_repo, sibling_parent, "subIssues")
            _, sibling_history = collect_paged_rest_items(f"/repos/{source_repo}/issues/{sibling_parent}/timeline", query={},
                                                         bucket="rest_core", step_prefix="claim_handoff_sibling_history")
            children.extend(siblings)
            history.extend(sibling_history)
        for event in history:
            if event.get("event") != "sub_issue_added":
                continue
            children.append(read_handoff_history_child(event, source_repo))
        source_ids = ({str(source_claim_id)} if source_claim_id is not None else set()) | {
            str(comment["id"]) for comment in source_comments or []
            if type(comment.get("id")) is int and comment["id"] > 0
            and github_plan_claim.records(comment.get("body") or "")}
        parent_handoff = re.compile(
            rf"https://github\.com/{re.escape(source_repo)}/issues/{source_number}#issuecomment-[1-9]\d*", re.IGNORECASE)

        def uses_source(record: dict[str, Any]) -> bool:
            source_id, handoff_url = record.get("resume_from"), record.get("retained_handoff")
            if isinstance(source_id, str) and source_id in source_ids:
                return True
            if not isinstance(handoff_url, str):
                return False
            if handoff_url == source_handoff_url:
                return True
            return parent_handoff.fullmatch(handoff_url) is not None

        seen_children = set()
        for child in children:
            related = compact_relationship_issue(child, "handoff child")
            peer_repo, peer_number = related["repo"], related["number"]
            child_key = (peer_repo.casefold(), peer_number)
            if child_key in seen_children:
                continue
            seen_children.add(child_key)
            peer_issue, peer_status, peer_comments, _ = read_record(str(peer_number), peer_repo, allow_closed=True)
            peer_records = github_plan_claim.records(peer_status) + [
                record for c in peer_comments for record in github_plan_claim.records(c.get("body") or "")]
            claimed_node = child_key == (issue_repo.casefold(), number)
            # Taking this source will connect the claimed node after posting.
            # Inspect its existing descendants now, before any claim write.
            if not claimed_node and not any(uses_source(record) for record in peer_records):
                continue
            phase_owners.add(child_key)
            # Same-record resumes need not repeat the original handoff metadata,
            # and can move to a fresh branch. Once this issue holds the source,
            # its full ownership must end before a sibling can take the source.
            if not claimed_node:
                phase_peers.append((peer_repo, peer_number, peer_status, peer_comments))
            # The claimed record has independent ownership checks, but may itself
            # have successors that must remain visible through this ancestor.
            check_handoff_successors(peer_number, source_repo=peer_repo,
                                     source_issue=peer_issue, source_status=peer_status,
                                     source_comments=peer_comments, traversal=traversal)

    def check_inherited_sources(
        current_comments: list[dict[str, Any]], current_status: str, *,
        node_repo: str | None = None, node_number: int | None = None,
        node_issue: dict[str, Any] | None = None,
        traversal: dict[tuple[str, int], set[str]] | None = None,
    ) -> None:
        """Later work on a child cannot race a holder of its original source."""
        node_repo = issue_repo if node_repo is None else node_repo
        node_number = number if node_number is None else node_number
        node_issue = read_record(node_number, node_repo, allow_closed=True)[0] if node_issue is None else node_issue
        traversal = {} if traversal is None else traversal
        directions = traversal.setdefault((node_repo.casefold(), node_number), set())
        if "ancestors" in directions:
            return
        directions.add("ancestors")
        checked = set()
        for record in github_plan_claim.records(current_status) + [
                record for c in current_comments for record in github_plan_claim.records(c.get("body") or "")]:
            handoff_url = record.get("retained_handoff")
            if not handoff_url:
                continue
            match = (re.fullmatch(
                r"https://github\.com/([^/\s]+/[^/\s]+)/issues/([1-9]\d*)#issuecomment-([1-9]\d*)", handoff_url)
                if isinstance(handoff_url, str) else None)
            if not match:
                raise ClassifiedPlanError("claim_resume_lineage_invalid", "Retained source lineage is malformed; preserve its ownership evidence")
            parent_repo, parent_number = match.group(1), int(match.group(2))
            if parent_repo.casefold() == node_repo.casefold() and parent_number == node_number:
                continue  # Same-record metadata is not inherited-parent proof.
            if parent_repo.casefold() != node_repo.casefold() and (args.resume_from or handoff_id):
                current_id = node_issue.get("id")
                if type(current_id) is int and current_id > 0:
                    _, candidate = api_json("GET", f"/repos/{parent_repo}/issues/{parent_number}",
                                            bucket="rest_core", failed_step="claim_lineage_identity")
                    if type(candidate.get("id")) is int and candidate["id"] == current_id:
                        continue  # Renamed/transferred self-reference, proved by immutable issue ID.
            source_id = record.get("resume_from")
            if not isinstance(source_id, str) or not source_id.isdecimal() or int(source_id) <= 0:
                raise ClassifiedPlanError("claim_resume_lineage_invalid", "Retained source lineage is malformed; preserve its ownership evidence")
            if parent_repo.casefold() != issue_repo.casefold():
                if not args.resume_from and not handoff_id:
                    # Foreign historical handoffs cannot supply native lineage
                    # for independent fresh work. Explicit resume still refuses.
                    continue
                raise ClassifiedPlanError("claim_resume_lineage_invalid", "Retained source lineage must stay in the claimed issue's repository")
            key = (parent_number, source_id, handoff_url)
            if key in checked:
                continue
            checked.add(key)
            parent_issue, parent_status, parent_comments, _ = read_record(str(parent_number), parent_repo, allow_closed=True)
            phase_owners.add((parent_repo.casefold(), parent_number))
            if (parent_repo.casefold(), parent_number) != (issue_repo.casefold(), number):
                phase_peers.append((parent_repo, parent_number, parent_status, parent_comments))
            check_handoff_successors(parent_number, source_claim_id=int(source_id),
                                     source_handoff_url=handoff_url, source_comments=parent_comments,
                                     source_repo=parent_repo, source_issue=parent_issue, source_status=parent_status,
                                     traversal=traversal)

    def handoff_record(pull):
        key = (target_repo.casefold(), pull["number"])
        cached = phase_records.get(key)
        if cached is not None:
            target, _, target_comments, _ = cached
        else:
            _, target = get_issue(str(pull["number"]), target_repo)
        if target.get("state") != pull.get("state") or "pull_request" not in target:
            raise PlanError("Refresh handoff PR changed or closed during ownership preflight")
        sections, _ = read_plan_sections(target)
        if cached is None:
            _, target_comments = read_planning_connection(target_repo, pull['number'], "comments")
            target_comments = github_plan_release.verified_comments(
                target_comments, _claim_release_evidence(target_repo, pull["number"], target_comments))
            phase_records[key] = (target, sections.get("Current Status", ""), target_comments, False)
        phase_owners.add(key)
        return target, sections, target_comments

    def prepare_handoff(source_info, open_pulls):
        nonlocal selection, handoff_id, retained_mode
        if not args.resume_from:
            return None
        source_number, source_comments, source_status = source_info
        try:
            source = github_plan_claim.released_source(source_comments, args.resume_from)
            if getattr(args, "resume_issue", None):
                exact = source["exact_release"]
                if exact is None:
                    raise github_plan_claim.ClaimProofError("claim_resume_source_unreleased",
                        "Explicit source requires an exact authored, timestamp-proved release")
                source["release"] = exact
            # Canonical native releases are freshly validated again by the
            # observer's owner callback. Equivalent replacement receipts may
            # attest a later end; ordinary worker releases keep their exact ID.
            release_identity = source["release"]["id"]
            if ("_release_evidence" in source["release"] and any(
                    context.source_id == source["comment"]["id"]
                    for context in github_plan_release._released_source_contexts(source_comments))):
                release_identity = "canonical-native-release"
            projection = (issue_repo.casefold(), source_number, source["comment"]["id"],
                          source["author"], source["record"], release_identity)
            if selection is not None and projection != selection["source"]:
                raise github_plan_claim.ClaimProofError("claim_resume_source_changed",
                    "Selected released source changed during claim readback")
            phase["source"] = source
        except ValueError as error:
            phase["source_error"] = error
            return None
        if record_kind == "pr" and source_number == number:
            if selection is None:
                selection = {"source": projection, "mode": "plain", "handoff": None, "next_pr": None}
            return None
        candidates = github_plan_claim.handoff_candidates(source_comments, source)
        target_pulls = list(open_pulls)
        named = set().union(*(github_plan_claim.handoff_pr_numbers(
            candidate.get("body") or "", issue_repo=issue_repo, target_repo=target_repo) for candidate in candidates))
        # Fetch only named PRs absent from the open inventory, rather than the
        # repository's complete closed history. A non-PR issue reference is 404.
        for missing in sorted(named - {p["number"] for p in target_pulls}):
            try:
                _, retained_pull = api_json("GET", f"/repos/{target_repo}/pulls/{missing}",
                                            bucket="rest_core", failed_step="refresh_retained_pr")
            except PlanError as retained_error:
                if (retained_error.api_result or {}).get("status") != 404:
                    raise
                continue
            target_pulls.append(retained_pull)
        phase["artifact_pulls"] = target_pulls
        prepared = {"source": source_info, "pulls": target_pulls,
                    "permitted": set(), "error": None, "targets": {}}
        _, current_status, current_comments, _ = phase_records[(issue_repo.casefold(), number)]
        candidate_owners = {}
        def usable(candidate: dict[str, Any]) -> bool:
            if record_kind == "pr" and not any(pull["number"] == number for pull in candidate["qualified"]):
                return False
            raw_inventory = phase["inventory"]
            candidate_claim, own = candidate_owners[candidate["url"]]
            scopes = {(issue_repo.casefold(), number): (issue_repo, current_comments, current_status),
                      (issue_repo.casefold(), source_number): (issue_repo, source_comments, source_status)}
            scopes.update({(target_repo.casefold(), pull["number"]): (target_repo, [], "")
                           for pull in candidate["qualified"] if pull.get("state") == "open"})
            for (_, checked_number), (checked_repo, owner_comments, owner_status) in scopes.items():
                ended = github_plan_claim.ended_ownership(owner_comments, raw_inventory)
                conflicts = github_plan_claim.artifact_evidence(
                    raw_inventory, target_pulls, checked_number, candidate_claim, own_record=bool(own),
                    retained=source["record"]["branch"], retained_branches=candidate["permitted"],
                    retained_repo=target_repo, repo=checked_repo, inventory_repo=target_repo,
                    ended_branches=artifact_branches(ended, owner_comments, target_pulls, raw_inventory),
                    recorded_branches=github_plan_claim.recorded_claim_branches(owner_status, owner_comments))
                if any(conflict["source"] in {"local_branches", "remote_branches", "worktree", "open_pr",
                                               "closed_pr_artifacts"} for conflict in conflicts):
                    return False
            return True
        try:
            owned_ids = []
            if selection is None or selection["handoff"] is not None:
                for candidate in candidates:
                    url = github_plan_claim.handoff_url(issue_repo, source_number, candidate["id"])
                    candidate_claim = {**claim, "resume_from": str(args.resume_from), "retained_handoff": url}
                    _, own = github_plan_claim.discussion_evidence("", current_comments, candidate_claim)
                    candidate_owners[url] = (candidate_claim, own)
                    if any(record.get("_legacy") != "yes" for record in own):
                        owned_ids.append(candidate["id"])
            # A retry keeps its published lineage even if sibling cleanup makes
            # an older handoff usable. Ownership and admission still run below.
            selected_id = selection["handoff"] if selection else owned_ids[0] if len(owned_ids) == 1 else None
            handoff = (github_plan_claim.retained_handoff(source, candidates, target_pulls,
                issue_repo=issue_repo, issue_number=source_number, target_repo=target_repo,
                selected_id=selected_id, usable=usable,
                inventory=phase["inventory"] if source_number == number and record_kind == "issue"
                    and args.wait_resolved else None)
                if selection is None or selection["handoff"] is not None else None)
            source_head = handoff.get("source_head") if handoff else None
            if source_head:
                if (claim.get("retained_source_head", source_head) != source_head
                        or selection is not None and selection.get("source_head") != source_head):
                    raise github_plan_claim.ClaimProofError("claim_handoff_changed", "Retained local source head changed during claim readback")
                claim["retained_source_head"] = source_head
            elif claim.get("retained_source_head"):
                raise github_plan_claim.ClaimProofError("claim_handoff_changed", "Retained local source proof disappeared during claim readback")
            record = source["record"]
            source_open = any(pull.get("state") == "open" and (pull.get("head") or {}).get("ref") == record["branch"]
                              for pull in open_pulls)
            if selection is None:
                mode = ("retained" if handoff is not None and (source_number != number
                        or issue_repo.casefold() != target_repo.casefold() or claim["branch"] != record["branch"]
                        or any(pull.get("state") == "open" for pull in handoff["qualified"])) else "plain")
                next_pr = None
                if mode == "retained" and claim["branch"] in handoff["permitted"]:
                    matching = [pull for pull in handoff["qualified"] if pull.get("state") == "open"
                                and pull["head"]["ref"] == claim["branch"]]
                    bindings = github_agent.native_sessions(agent)
                    if (record["worker"] == claim["worker"] and record["session"] == claim["session"]
                            and bindings and set(bindings.values()) == {claim["session"]}
                            and claim["branch"] != record["branch"] and len(matching) == 1):
                        mode, next_pr = "next", matching[0]["number"]
                selection = {"source": projection, "mode": mode,
                             "handoff": handoff["comment"]["id"] if handoff is not None else None,
                             "next_pr": next_pr, "source_head": source_head}
            retained_mode = selection["mode"] != "plain"
            handoff_id = selection["handoff"]
            if not retained_mode:
                handoff_required = (source_number != number or issue_repo.casefold() != target_repo.casefold() or source_open
                    or args.wait_resolved)
                same_source_branch = claim["branch"] == record["branch"]
                if handoff_required:
                    handoff_error = github_plan_claim.ClaimProofError("claim_handoff_pr_required",
                        "Released work requires a qualified source-authored retained PR or exact unpublished local-source handoff. Scoped prerequisite evidence "
                        "cannot clear product waits. Restore the exact authored source proof before resuming retained work. "
                        "For independent work without retained-source custody, use an ordinary new-branch claim "
                        "without --resume-from or --wait-resolved.")
                    requirements = [recovery_requirement("retained_handoff", "released_source",
                                                        source_repo=issue_repo, source_number=source_number)]
                    if same_source_branch:
                        requirements.append(branch_exclusion_requirement({record["branch"]}, "released_source"))
                    raise attach_recovery_requirements(handoff_error, requirements)
                if same_source_branch:
                    source_branch_error = github_plan_claim.ClaimProofError("claim_ended_branch_reused",
                        "Ended ownership requires a new task branch; preserve the retained source branch and worktree")
                    raise attach_recovery_requirements(source_branch_error, [
                        branch_exclusion_requirement({record["branch"]}, "released_source")])
                return None
            if handoff is None:
                raise github_plan_claim.ClaimProofError("claim_handoff_pr_required", "Released retained work has no qualified handoff")
            if record_kind == "pr" and not any(pull["number"] == number for pull in handoff["qualified"]):
                raise github_plan_claim.ClaimProofError("claim_handoff_pr_required", "Source release must retain the claimed PR")
            if record_kind == "issue" and resume_issue:
                open_retained = [pull for pull in handoff["qualified"] if pull.get("state") == "open"]
                canonical_pulls = [pull for pull in open_retained
                                   if github_plan_claim.pr_issue_reference(pull, number, repo=issue_repo)]
                if not canonical_pulls or len(canonical_pulls) != len(open_retained):
                    raise github_plan_claim.ClaimProofError("claim_handoff_pr_required", "Every retained open PR must link the canonical issue")
                artifacts = sorted((pull["number"], pull["head"]["ref"], pull["head"].get("sha")) for pull in canonical_pulls)
                if any(not artifact[2] for artifact in artifacts):
                    raise github_plan_claim.ClaimProofError("claim_handoff_changed", "Canonical retained PR head is unavailable")
                if "canonical_pulls" in selection and selection["canonical_pulls"] != artifacts:
                    raise github_plan_claim.ClaimProofError("claim_handoff_changed", "Canonical retained PR changed during claim readback")
                selection["canonical_pulls"] = artifacts
            claim["resume_from"] = str(args.resume_from)
            claim["retained_handoff"] = handoff["url"]
            prepared.update(permitted=handoff["permitted"],
                            open_conflicts=handoff["open_conflicts"])
            if selection["mode"] == "next":
                matching = [pull for pull in handoff["qualified"] if pull.get("state") == "open"
                            and pull["head"]["ref"] == claim["branch"]]
                bindings = github_agent.native_sessions(agent)
                if (len(matching) != 1 or matching[0]["number"] != selection["next_pr"]
                        or not bindings or set(bindings.values()) != {claim["session"]}):
                    raise github_plan_claim.ClaimProofError("claim_next_pr_changed",
                        "Selected next branch requires its exact qualified open PR and native owner")
        except ValueError as error:
            # Keep the existing current-ownership decision ahead of local
            # handoff qualification. Unqualified PRs supply no source context.
            prepared["error"] = error
            return prepared
        phase["retained_pr_numbers"] = {pull["number"] for pull in handoff["qualified"]
                                        if pull.get("state") == "open"}
        for pull in target_pulls:
            if pull["number"] not in handoff["named"] or not github_plan_claim.is_retained_work(
                    pull, author=source["author"], issue_repo=issue_repo, issue_number=source_number,
                    target_repo=target_repo, include_closed_unmerged=True):
                continue
            target, sections, target_comments = handoff_record(pull)
            if "claim_wait" not in target:
                target["claim_wait"] = current_wait(target, target_comments, target_repo)
            prepared["targets"][pull["number"]] = (target, sections, target_comments)
        return prepared

    def read_canonical_issues(pull: dict[str, Any]) -> list[str]:
        canonical_issues = []
        reference_text = (pull.get("title") or "") + "\n" + (pull.get("body") or "")
        links = re.findall(r"https://github\.com/([\w.-]+/[\w.-]+)/issues/([1-9]\d*)|(?<![\w/])([\w.-]+/[\w.-]+)#([1-9]\d*)|(?<![\w/])#([1-9]\d*)", reference_text)
        for url_repo, url_number, qualified_repo, qualified_number, bare_number in links:
            linked_repo = url_repo or qualified_repo or issue_repo
            linked_number = int(url_number or qualified_number or bare_number)
            if linked_repo.casefold() == issue_repo.casefold() and linked_number == pull["number"]:
                continue
            if not github_plan_claim.pr_issue_reference(pull, linked_number, repo=linked_repo,
                                                        local_references=linked_repo.casefold() == issue_repo.casefold()):
                continue
            _, linked = get_issue(str(linked_number), linked_repo)
            if "pull_request" not in linked and linked.get("state") == "closed":
                linked, linked_status, linked_comments, _ = read_record(linked_number, linked_repo, allow_closed=True)
                phase_peers.append((linked_repo, linked_number, linked_status, linked_comments))
            if "pull_request" not in linked and linked.get("state") != "closed":
                canonical_url = f"https://github.com/{linked_repo}/issues/{linked_number}"
                if canonical_url.casefold() not in {url.casefold() for url in canonical_issues}:
                    canonical_issues.append(canonical_url)
        return canonical_issues

    def prepare_phase(snapshot):
        nonlocal phase_family_error
        phase_records.clear()
        phase_peers.clear()
        phase_owners.clear()
        phase.clear()
        phase["source_error"] = None
        phase_family_error = None
        phase_records[(issue_repo.casefold(), number)] = snapshot
        current_issue, current_status, current_comments, _ = snapshot
        source_info = resume_source(current_comments, current_status) if args.resume_from else (number, current_comments, current_status)
        phase_owners.update(((issue_repo.casefold(), number), (issue_repo.casefold(), source_info[0])))
        _, phase["open_pulls"] = read_planning_inventory(target_repo, kind="pullRequest")
        phase["inventory"] = claim_inventory(target_repo, number)
        inherited_source = any(record.get("retained_handoff") for text in [current_status, *(comment.get("body") or "" for comment in current_comments)]
                               for record in github_plan_claim.records(text))
        if record_kind == "issue" or resume_issue or inherited_source:
            traversal = {}
            try:
                check_inherited_sources(current_comments, current_status,
                                        node_issue=current_issue, traversal=traversal)
                if (handoff_id or args.resume_from) and (record_kind == "issue" or resume_issue):
                    source_number, source_comments, source_status = source_info
                    source_issue = read_record(source_number, issue_repo, allow_closed=True)[0]
                    check_handoff_successors(source_number, source_comments=source_comments,
                                             source_status=source_status, source_issue=source_issue, traversal=traversal,
                                             sibling_parent=number if record_kind == "issue" and resume_issue else None)
            except ClassifiedPlanError as error:
                if error.code not in {"claim_resume_lineage_invalid", "claim_child_history_invalid"}:
                    raise
                # Stop at the invalid edge. Already collected peer ownership
                # still has its original precedence over that local predicate.
                phase_family_error = error
        prepared = prepare_handoff(source_info, phase["open_pulls"])
        if retained_mode:
            phase["target_config"] = load_config(target_repo)
            if issue_repo.casefold() != target_repo.casefold():
                handoff_checkout = getattr(args, "planning_checkout", None)
                config_path = repo_config_path(issue_repo) if not handoff_checkout else None
                planning_path = pathlib.Path(handoff_checkout) if handoff_checkout else config_path.parent.parent if config_path else None
                if planning_path is None:
                    raise PlanError("Cross-repository refresh requires a verified planning checkout; pass --planning-checkout PATH")
                phase["planning_inventory"] = claim_inventory(issue_repo, number, cwd=planning_path)
                _, phase["planning_pulls"] = read_planning_inventory(issue_repo, kind="pullRequest")
        phase["blockers"] = []
        if record_kind != "pr":
            _, phase["blockers"] = read_planning_connection(issue_repo, number, "blockedBy")
        phase["canonical_issue"] = None
        phase["canonical_issues"] = []
        if record_kind == "pr":
            for subject in phase["open_pulls"]:
                if subject["number"] == number:
                    phase["canonical_issues"] = read_canonical_issues(subject)
                    break
        elif record_kind == "issue" and resume_issue:
            phase["canonical_issues"] = list(dict.fromkeys(url for pull in phase["open_pulls"]
                if pull["number"] in phase.get("retained_pr_numbers", ()) for url in read_canonical_issues(pull)))
        phase["canonical_issue"] = next(iter(phase["canonical_issues"]), None)
        return source_info, prepared

    def check_phase_peers(source_inventory):
        checked = set()
        for peer_repo, peer_number, peer_status, peer_comments in phase_peers:
            key = (peer_repo.casefold(), peer_number)
            if key not in checked:
                checked.add(key)
                check_peer_ownership(peer_repo, peer_number, peer_status, peer_comments, source_inventory)
        if phase_family_error is not None:
            raise phase_family_error

    def check_family_branch_use(permitted: set[str]) -> None:
        source: dict[str, Any] | None = phase.get("source")
        if claim["branch"] in permitted:
            return
        if source is not None and claim["branch"] == source["record"]["branch"]:
            return
        family_ended, _ = family_artifact_context(inventory)
        present = (claim["branch"] in inventory["local_branches"] or claim["branch"] in inventory["remote_branches"]
                   or any(tree["branch"] == claim["branch"] for tree in inventory["worktrees"]))
        if present and any(entry["branch"] == claim["branch"] for entry in family_ended):
            raise ClassifiedPlanError("claim_ended_branch_reused",
                "Ended ownership requires a new task branch; preserve the retained source branch and worktree")

    def handoff_preflight(current_comments: list[dict[str, Any]], current_status: str, prepared) -> set[str]:
        nonlocal retained_waits
        if phase["branch_error"] is not None:
            raise phase["branch_error"]
        if prepared is None:
            check_phase_peers(inventory)
            check_family_branch_use(set())
            return set()
        if prepared["error"] is not None:
            raise prepared["error"]
        source_number, source_comments, source_status = prepared["source"]
        target_pulls, permitted = prepared["pulls"], prepared["permitted"]
        evaluated_waits = {}
        known_wait_errors = []
        for pull_number, (target, sections, target_comments) in prepared["targets"].items():
            evaluation = evaluate_claim_wait(
                target, sections.get("Current Status", ""), phase["target_config"],
                wait_resolved=args.wait_resolved,
                record_status=claim_current_status(target, sections, target_comments))
            has_wait, target_wait_error = evaluation
            if target_wait_error is not None:
                target_wait_error = annotate_claim_wait_error(target_wait_error)
                known_wait_errors.append(target_wait_error)
            evaluated_waits[pull_number] = has_wait, target_wait_error
        aggregate_wait_requirement = wait_requirement(known_wait_errors)
        if claim["branch"] in permitted and selection["mode"] != "next":
            retained_branch_error = PlanError("Retained handoff requires a new task branch, separate from every retained PR/source branch")
            requirements = [branch_exclusion_requirement(set(permitted), "retained_handoff")]
            if aggregate_wait_requirement is not None:
                requirements.append(aggregate_wait_requirement)
            raise attach_recovery_requirements(retained_branch_error, requirements)
        if prepared["open_conflicts"]:
            refuse(prepared["open_conflicts"], owner_comments=source_comments, owner_number=source_number)
        observed_waits = {}
        released_target_sessions = set()
        for pull in target_pulls:
            if pull["number"] not in prepared["targets"]:
                continue
            target, sections, target_comments = prepared["targets"][pull["number"]]
            # PR status may name the canonical issue being claimed. Keep its
            # holder prose conservative rather than applying issue exclusions.
            target_status = claim_current_status(target, sections, target_comments, preserve_content=True)
            target_ended = ended_ownership(target_comments, inventory, takeover=False)
            competing, _ = github_plan_claim.discussion_evidence(target_status, target_comments, claim,
                ended_claims={entry["claim_id"] for entry in target_ended})
            if competing:
                refuse(competing, owner_comments=target_comments, owner_repo=target_repo, owner_number=pull["number"])
            released_target_sessions.update(record["session"] for _, record, _ in
                                            github_plan_claim.exact_released_sources(target_comments))
            target_wait = target["claim_wait"]
            has_wait, wait_error = evaluated_waits[pull["number"]]
            if wait_error is not None:
                requirements = [aggregate_wait_requirement] if aggregate_wait_requirement is not None else []
                raise attach_recovery_requirements(wait_error, requirements)
            if has_wait:
                observed_waits[pull["number"]] = github_plan_wait.marker(target_wait)
        if retained_waits is not None and observed_waits != retained_waits:
            raise PlanError("Retained PR waits changed during claim readback; verify the new evidence before recovery")
        retained_waits = observed_waits
        target_inventory = inventory
        source_ended = ended_ownership(source_comments, target_inventory, takeover=source_number == number)
        if source_number != number:
            # The parent's wait remains there; only its ownership is inherited.
            # Check its full discussion/status, not just the selected release.
            competing, _ = github_plan_claim.discussion_evidence(
                source_status, source_comments, claim, resume_from=args.resume_from,
                ended_claims={entry["claim_id"] for entry in source_ended})
            if competing:
                refuse(competing, owner_comments=source_comments, owner_number=source_number)
        released_target_sessions.update(record["session"] for _, record, _ in
                                         github_plan_claim.exact_released_sources(source_comments))
        retained_ended_sources.update(released_target_sessions - {claim["session"]})
        check_phase_peers(target_inventory)
        _, own_comments = github_plan_claim.discussion_evidence("", current_comments, claim)
        for checked_number, checked_repo in dict.fromkeys(((number, issue_repo), (source_number, issue_repo))):
            checked_comments, checked_status, checked_ended = [], "", []
            if checked_repo.casefold() == issue_repo.casefold():
                if checked_number == source_number:
                    checked_comments, checked_status, checked_ended = source_comments, source_status, source_ended
                elif checked_number == number:
                    checked_comments, checked_status, checked_ended = current_comments, current_status, ended_owners
            competing = github_plan_claim.artifact_evidence(
                target_inventory, target_pulls, checked_number, claim, own_record=bool(own_comments),
                retained_branches=permitted, retained_repo=target_repo, repo=checked_repo,
                ended_branches=artifact_branches(checked_ended, checked_comments, target_pulls, target_inventory),
                inventory_repo=target_repo,
                recorded_branches=github_plan_claim.recorded_claim_branches(checked_status, checked_comments),
            )
            if competing:
                refuse(competing, owner_comments=checked_comments, owner_repo=checked_repo, owner_number=checked_number)
        if issue_repo.casefold() != target_repo.casefold():
            planning_inventory = phase["planning_inventory"]
            check_phase_peers(planning_inventory)
            planning_pulls = phase["planning_pulls"]
            competing = github_plan_claim.artifact_evidence(
                planning_inventory, planning_pulls, number, claim, own_record=bool(own_comments), repo=issue_repo,
                recorded_branches=github_plan_claim.recorded_claim_branches(source_status, source_comments),
            )
            if competing:
                refuse(competing)
        check_family_branch_use(permitted)
        return permitted

    agent = github_agent.running_agent(getattr(args, "agent", None))
    override = (getattr(args, "agent_override", None) or "").strip()
    # release-claim can only release a session that exists; an unreadable ID stays permitted.
    native = github_agent.native_sessions(agent)
    if native and claim["session"] not in native.values():
        found = ", ".join(f"{name}={value}" for name, value in native.items())
        raise ClassifiedPlanError("session_not_native",
            f"--session {claim['session']} is not this session's native ID ({found}). Claim with that native ID; "
            "release-claim can never release a claim made under an invented label.",
            payload={"native_sessions": native, "running_agent": agent})
    root_session = native.get("CODEX_SESSION_ID")
    if root_session and claim["session"] != root_session:
        raise ClassifiedPlanError("session_not_root",
            f"--session {claim['session']} is a Codex child thread. Claim under its root session {root_session} "
            "(CODEX_SESSION_ID): child hooks renew the root's lease, and the root's closeout check covers its claims.",
            payload={"native_sessions": native, "running_agent": agent})
    github_plan_lease.renew(claim["session"], minutes=github_plan_lease.lease_minutes())

    def check_agent(assigned_issue: dict[str, Any]) -> None:
        mismatch = github_agent.exclusion(assigned_issue, agent)
        if mismatch and not override:
            names = ", ".join(mismatch["agent_labels"])
            raise ClassifiedPlanError("agent_assignment_mismatch",
                f"Issue carries {names}; running agent is {agent or 'unknown'}. Stop and use the assigned family, or --agent FAMILY to identify this harness. Only an explicit Director override permits --agent-override REASON.",
                payload={"agent_labels": mismatch["agent_labels"], "running_agent": agent})

    def claim_recovery() -> dict[str, Any]:
        recovery = {}
        comment_id = (claim_comment.get("comment") or {}).get("id")
        if ("post_claim" in completed or "reconcile_claim_admission" in completed) and comment_id:
            recovery = {"release_own_claim": {"comment_id": comment_id,
                                             "body": f"Released claim {comment_id}"},
                        "then": "Post this exact release through the same bot, preserve competing ownership, and recheck before any retry"}
        return recovery

    def refuse(competing_claims: list[dict[str, Any]], *, owner_comments: list[dict[str, Any]] | None = None,
               owner_repo: str | None = None, owner_number: int | None = None,
               coordination: list[dict[str, Any]] | None = None) -> None:
        raise ClassifiedPlanError(
            "claim_conflict", "Another worker or ambiguous ownership evidence holds this issue; preserve it for owner review",
            payload={"competing_evidence": competing_claims, "claim_recovery": claim_recovery(),
                     "coordination": coordination if coordination is not None else github_plan_claim.coordination(
                         competing_claims, comments if owner_comments is None else owner_comments,
                         owner_repo or issue_repo, number if owner_number is None else owner_number)},
        )

    def admission_line() -> str:
        if not admission:
            return ""
        record = github_plan_claim.admission_text(admission, admission_links, unlinked=admission_unlinked)
        return record + "\n\n"

    def refuse_or_route(competing_claims: list[dict[str, Any]], route_comments: list[dict[str, Any]]) -> None:
        """Refuse; before any write, name a released handoff's successor route for cmd_claim to verify."""
        route = None
        if not args.resume_from and not completed:
            route = github_plan_claim.released_successor_route(competing_claims, route_comments, issue_repo=issue_repo)
        raise ClassifiedPlanError(
            "claim_conflict", "Another worker or ambiguous ownership evidence holds this issue; preserve it for owner review",
            payload={"competing_evidence": competing_claims, "claim_recovery": claim_recovery(),
                     "coordination": github_plan_claim.coordination(competing_claims, route_comments, issue_repo, number),
                     **({"successor_route": {"resume_from": route}} if route else {})},
        )

    def check_native_blockers() -> None:
        if any(blocker.get("state") != "closed" for blocker in phase["blockers"]):
            raise ClassifiedPlanError("claim_native_blockers_unresolved", "Claim requires resolved native blockers; preserve blocked planning state")

    def check_pr_artifacts(status_to_check: str, current_comments: list[dict[str, Any]]) -> None:
        fresh_inventory = inventory
        fresh_pulls = phase["open_pulls"]
        permitted_issues = {f"https://github.com/{issue_repo}/issues/{number}".casefold()} if record_kind == "issue" else set()
        if retained_mode and record_kind == "pr":
            permitted_issues.add(f"https://github.com/{issue_repo}/issues/{resume_source_number}".casefold())
        other_canonical = [url for url in phase["canonical_issues"] if url.casefold() not in permitted_issues]
        if other_canonical:
            raise ClassifiedPlanError("claim_issue_record_required",
                "PR has a canonical implementation issue; claim that issue instead",
                payload={"canonical_issue": other_canonical[0], "canonical_issues": phase["canonical_issues"]})
        _, own = github_plan_claim.discussion_evidence("", current_comments, claim)
        ended_branches = artifact_branches(ended_owners, current_comments, fresh_pulls, fresh_inventory)
        recorded_branches = github_plan_claim.recorded_claim_branches(status_to_check, current_comments)
        scopes = dict.fromkeys(((number, issue_repo), *((n, target_repo)
                               for n in sorted(phase.get("retained_pr_numbers", ())))))
        for checked_number, checked_repo in scopes:
            canonical = checked_repo.casefold() == issue_repo.casefold() and checked_number == number
            conflicts = github_plan_claim.artifact_evidence(
                fresh_inventory, fresh_pulls, checked_number, claim, own_record=bool(own), repo=checked_repo,
                subject_pr=number if record_kind == "pr" else None, retained=retained,
                retained_branches=retained_branches, retained_repo=target_repo if retained_mode else None,
                inventory_repo=target_repo,
                ended_branches=ended_branches if canonical else set(),
                recorded_branches=recorded_branches if canonical else set(),
            )
            if conflicts:
                if canonical:
                    refuse(conflicts)
                refuse(conflicts, owner_comments=[], owner_repo=checked_repo, owner_number=checked_number)

    def other_live_holders(current_comments: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return [holder for holder in github_plan_claim.live_claims(current_comments) if holder["session"] != claim["session"]]

    def refuse_live_holders(holders: list[dict[str, Any]]) -> None:
        raise ClassifiedPlanError(
            "claim_conflict", "A live session is working this record; it frees itself when that session ends or goes quiet",
            payload={"competing_evidence": holders, "claim_recovery": claim_recovery()})

    def refuse_issue_in_progress() -> None:
        _, open_pulls = read_planning_inventory(issue_repo, kind="pullRequest")
        implementing = github_plan_claim.implementing_pulls(open_pulls, number, repo=issue_repo)
        if implementing:
            raise ClassifiedPlanError(
                "claim_conflict", "An open pull request implements this issue; claim that pull request to continue it",
                payload={"competing_evidence": implementing})
        _, blockers = read_planning_connection(issue_repo, number, "blockedBy")
        if any(blocker.get("state") != "closed" for blocker in blockers):
            raise ClassifiedPlanError("claim_native_blockers_unresolved",
                                      "Claim requires resolved native blockers; preserve blocked planning state")

    def live_claim_text(kind: str) -> str:
        return (
            f"Claimed by {claim['worker']}\n\n"
            f"Session: {claim['session']}\nBranch: {claim['branch']}\n"
            f"Claimed at: {claim['claimed_at']}\nNext action: {args.next_action}\n\n"
            + (f"Agent override (Director-authorized): {override}\n\n" if override else "")
            + admission_line()
            + github_plan_claim.marker(claim)
            + ("\n" + github_plan_wait.marker(github_plan_wait.reviewed(evidence=args.wait_resolved))
               + f"\n\nWait resolution: {args.wait_resolved}" if args.wait_resolved else "")
            + f"\n\n[Work record](https://github.com/{issue_repo}/{'pull' if kind == 'pr' else 'issues'}/{number})"
        )

    def refuse_unassigned_or_waiting(checked_issue: dict[str, Any], checked_status: str) -> None:
        check_agent(checked_issue)
        if github_plan_wait.project_dates(checked_issue["claim_wait"])["state"] == "waiting":
            check_claim_wait(checked_issue, checked_status, config, wait_resolved=args.wait_resolved)

    def claim_while_live() -> None:
        nonlocal claim_comment
        live_issue, live_status, live_comments, _ = claim_snapshot(args.issue, repo, preserve_content=True)
        kind = "pr" if "pull_request" in live_issue else "issue"
        refuse_unassigned_or_waiting(live_issue, live_status)
        if holders := other_live_holders(live_comments):
            refuse_live_holders(holders)
        if kind == "issue":
            refuse_issue_in_progress()
        if admission == "milestone":
            milestone_claim_track(live_issue, admission_links)
        completed.append("ownership_preflight")
        writer, writer_command, writer_login = comment_route()

        def post(comment_text: str, step: str) -> dict[str, Any]:
            return github_comment_core.comment(
                kind, number, comment_text, repo=issue_repo, gh_cmd=writer_command, expected_actor=writer_login,
                operation=CURRENT_OPERATION, completed_steps=completed, failed_step=step, dedupe_body=True)

        claim_comment = post(live_claim_text(kind), "post_claim")
        completed.append("post_claim")
        posted_id = claim_comment["comment"]["id"]
        seen_issue, seen_status, seen_comments, _ = claim_snapshot(args.issue, repo, preserve_content=True)
        if not any(holder["claim_id"] == posted_id for holder in github_plan_claim.live_claims(seen_comments)):
            raise PlanError("Claim was not visible on readback; do not create a worktree")
        refuse_unassigned_or_waiting(seen_issue, seen_status)
        if earlier := [holder for holder in other_live_holders(seen_comments) if holder["claim_id"] < posted_id]:
            post(f"Released claim {posted_id}\n\nAn earlier live claim holds this record.", "withdraw_claim")
            refuse_live_holders(earlier)
        completed.append("claim_readback")
        emit({
            "ok": True, "actor": writer, "record_kind": kind, "claim": claim, "claim_comment": claim_comment,
            "release_command": github_plan_claim_log.release_command(
                pathlib.Path(__file__).resolve(), issue_repo, number, posted_id, claim["session"]),
            "issue": compact_issue(live_issue), "current_status_location": "claim_comment",
            "previous_current_status": live_status, "retained_artifacts": [],
            "lease_minutes": github_plan_lease.lease_minutes(), "exclusive_lock": False, "completed_steps": completed,
        })

    try:
        if github_plan_lease.uses_live_claims(issue_repo):
            claim_while_live()
            return
        issue, status, comments, can_update = claim_snapshot(args.issue, repo, allow_closed=True, preserve_content=True)
        record_kind = "pr" if "pull_request" in issue else "issue"
        if reconcile_observed_admissions(comments):
            issue, status, comments, can_update = claim_snapshot(args.issue, repo, allow_closed=True, preserve_content=True)
        if issue.get("state") != "open":
            raise PlanError("Claim requires an open issue or pull request")
        if record_kind == "issue" and args.resume_from:
            target_repo = repo
        previous_status = status
        previous_wait = github_plan_wait.marker(issue["claim_wait"])
        check_agent(issue)
        source_info, prepared_handoff = prepare_phase((issue, status, comments, can_update))
        conflicts, owned = ownership_snapshot(status, comments)
        if conflicts:
            refuse_or_route(conflicts, comments)
        check_wait(issue, status)
        planned_wait = previous_wait if retained_mode or preserve_waits else github_plan_wait.marker(
            github_plan_wait.reviewed(evidence=args.wait_resolved or issue["claim_wait"]["evidence"]))
        if owned:
            claim = {key: owned[0][key] for key in claim}
        if phase["source_error"] is not None:
            raise phase["source_error"]
        retained = phase["source"]["record"]["branch"] if args.resume_from else None
        check_native_blockers()
        retained_branches = handoff_preflight(comments, status, prepared_handoff)
        pulls = phase.get("artifact_pulls", phase["open_pulls"])
        conflicts = github_plan_claim.artifact_evidence(inventory, pulls, number, claim,
                                                       subject_pr=number if record_kind == "pr" else None,
                                                       own_record=bool(owned), retained=retained, repo=issue_repo,
                                                       retained_branches=retained_branches,
                                                       retained_repo=target_repo if retained_mode else None,
                                                       inventory_repo=target_repo,
                                                       ended_branches=artifact_branches(ended_owners, comments, pulls, inventory),
                                                       recorded_branches=github_plan_claim.recorded_claim_branches(status, comments))
        if conflicts:
            refuse_or_route(conflicts, comments)
        check_pr_artifacts(status, comments)
        _, comment_owners = github_plan_claim.discussion_evidence("", comments, claim)
        comment_recorded = any(record.get("_legacy") != "yes" for record in comment_owners)
        admission_record = "" if comment_recorded else admission_line()
        actor, gh_cmd, expected_actor = comment_route()
        milestone_links = admission_links if admission == "milestone" else None
        recorded_kind = None
        for comment in reversed(comments):
            if issue_author_login(comment) != expected_actor:
                continue
            if not any(record in comment_owners and github_plan_claim.same_owner(record, claim)
                       for record in github_plan_claim.records(comment.get("body") or "")):
                continue
            recorded = re.search(r"(?m)^Admission: ([\w-]+)\b[^\n]*", comment.get("body") or "")
            if recorded:
                recorded_kind = recorded[1]
                milestone_links = ([match[0] for match in github_plan_claim.ISSUE_URL.finditer(recorded[0])]
                                   + admission_links if recorded[1] == "milestone" else None)
                break
        if comment_recorded and admission is not None and admission != recorded_kind:
            raise ClassifiedPlanError("claim_admission_changed",
                "This claim already records another admission kind; release it before choosing a different kind.")
        if milestone_links is not None:
            milestone_claim_track(issue, milestone_links)
        completed.append("ownership_preflight")
        wait_receipt = ("\n\nRetained PR waits verified for this step:\n" + "\n".join(
            f"PR #{pr}:\n" + "\n".join("> " + line for line in wait.splitlines())
            for pr, wait in sorted(retained_waits.items())) if retained_waits else "")
        text = (
            f"Claimed by {claim['worker']}\n\n"
            + (f"## Current Status\n\nNext actor: agent:{claim['session']}\n" if not can_update else "")
            + f"Session: {claim['session']}\nBranch: {claim['branch']}\n"
            f"Claimed at: {claim['claimed_at']}\nNext action: {args.next_action}\n\n"
            + (f"Agent override (Director-authorized): {override}\n\n" if override else "")
            + admission_record
            + github_plan_claim.lease_takeovers(ended_owners)
            + github_plan_claim.marker(claim)
            + "\n" + planned_wait
            + (f"\n\nRetained-work handoff: released claim {args.resume_from}; handoff comment {handoff_id}. This successor claim preserves retained source and its product holds." if retained_mode else "")
            + ("\n\nRetained PR waits verified for this step: " + ", ".join(
                f"https://github.com/{target_repo}/pull/{pr}" for pr in sorted(retained_waits)
            ) if retained_waits else "")
            + (f"\n\nWait resolution: {args.wait_resolved}" if args.wait_resolved else "")
            + f"\n\n[Work record](https://github.com/{issue_repo}/"
              f"{'pull' if record_kind == 'pr' else 'issues'}/{number})"
        )
        if not can_update and status:
            text += "\n\n### Previous Current Status\n\n" + "\n".join("> " + line for line in status.splitlines())
        # Freeze the source before any external claim write. If publication
        # fails, the closed source stays frozen for supported claim recovery.
        github_plan_claim_log.record(claim["session"], issue_repo, number)
        admit_observed_sources()
        if not comment_recorded:
            prepared_admission = None

            def before_create(intent: dict[str, Any]) -> None:
                nonlocal prepared_admission
                prepared_admission = {**intent, "claim": dict(claim)}
                for preparing_session in sorted(owned_sources):
                    preparing_state = github_plan_closure.lease_state(preparing_session)
                    preparing_state["claim_admission_unknown"] = prepared_admission
                    github_plan_closure.write_lease_state(preparing_session, preparing_state)

            try:
                claim_comment = github_comment_core.comment(
                    record_kind, number, text, repo=issue_repo, gh_cmd=gh_cmd,
                    expected_actor=expected_actor, operation=CURRENT_OPERATION,
                    completed_steps=completed, failed_step="post_claim", dedupe_body=True, before_create=before_create,
                )
            except github_comment_core.CommentError as error:
                if error.failure.write_outcome in {"rejected", "not_started"} and prepared_admission is not None:
                    for source_session in sorted(owned_sources):
                        source_state = github_plan_closure.lease_state(source_session)
                        if source_state.get("claim_admission_unknown") == prepared_admission:
                            source_state.pop("claim_admission_unknown")
                            github_plan_closure.write_lease_state(source_session, source_state)
                raise
            completed.append("post_claim")
        # Check the discussion again before touching status or labels.
        issue, status, comments, can_update = claim_snapshot(args.issue, repo, allow_closed=True, preserve_content=True)
        reconcile_observed_admissions(comments)
        if issue.get("state") != "open":
            raise PlanError("Claim requires an open issue or pull request")
        check_agent(issue)
        _, prepared_handoff = prepare_phase((issue, status, comments, can_update))
        conflicts, observed = ownership_snapshot(status, comments)
        if conflicts:
            refuse(conflicts)
        if phase["source_error"] is not None:
            raise phase["source_error"]
        check_pr_artifacts(status, comments)
        check_wait(issue, status)
        check_issue_holds(issue)
        check_native_blockers()
        handoff_preflight(comments, status, prepared_handoff)
        if not any(github_plan_claim.same_owner(record, claim) for record in observed):
            raise PlanError("Claim was not visible on readback; do not create a worktree")
        admit_observed_sources()
        completed.append("claim_readback")
        status_text = (
            f"State: Active; owned by {claim['worker']}.\nSession: {claim['session']}\n"
            f"Next actor: agent:{claim['session']}\n"
            f"Branch: {claim['branch']}\nNext action: {args.next_action}\n"
            + f"Last verified: {claim['claimed_at']}\n\n"
            + (f"Wait resolution: {args.wait_resolved}\n\n" if (retained_mode or preserve_waits) and args.wait_resolved else "")
            + github_plan_claim.marker(claim)
            + "\n" + planned_wait
            + wait_receipt
        )
        if can_update:
            if retained_mode or preserve_waits:
                _, pre_write_issue = get_issue(args.issue, repo)
                if pre_write_issue.get("body") != issue.get("body"):
                    raise PlanError("Issue body changed before retained-handoff status write; preserve the new hold and verify before recovery")
            # Creation may place its record after later sections. The authored
            # claim record replaces it; examples remain unchanged.
            record_body = issue.get("body") or ""
            managed_block = marked_block(record_body, PLAN_MANAGED_START, PLAN_MANAGED_END)
            if managed_block is not None:
                start, end, managed_text = managed_block
                record_body = record_body[:start] + github_plan_wait.without_records(managed_text) + record_body[end:]
            else:
                record_body = github_plan_wait.without_records(record_body)
            status_issue = {**issue, "body": record_body}
            body = replace_issue_plan_section(status_issue, "Current Status", status_text)
            rest_edit_issue(issue_repo, number, body=body)
            completed.append("update_current_status")
        final, final_status, final_comments, _ = claim_snapshot(args.issue, repo, preserve_content=True)
        comments = final_comments
        check_agent(final)
        _, prepared_handoff = prepare_phase((final, final_status, final_comments, can_update))
        conflicts, observed = ownership_snapshot(final_status, final_comments)
        if conflicts:
            refuse(conflicts)
        if phase["source_error"] is not None:
            raise phase["source_error"]
        check_pr_artifacts(final_status, final_comments)
        check_wait(final, final_status)
        check_issue_holds(final)
        check_native_blockers()
        handoff_preflight(final_comments, final_status, prepared_handoff)
        if not observed:
            raise PlanError("Claim metadata was not visible on final readback")
        if can_update and not any(github_plan_claim.same_owner(record, claim)
                                  for record in github_plan_claim.records(final_status)):
            raise PlanError("Current Status claim changed during readback")
        admit_observed_sources()
        if milestone_links is not None:
            milestone_claim_track(final, milestone_links)
        completed.append("metadata_readback")
    except github_comment_core.CommentError as exc:
        error = plan_error_from_comment(exc, completed_steps=completed)
        error.payload.update({"claim": claim, "claim_comment": claim_comment, "previous_current_status": previous_status,
                              "claim_recovery": claim_recovery()})
        raise error from exc
    except github_issue_core.IssueError as exc:
        error = plan_error_from_issue(exc, completed_steps=completed)
        error.payload.update({"claim": claim, "claim_comment": claim_comment, "previous_current_status": previous_status,
                              "claim_recovery": claim_recovery()})
        raise error from exc
    except (ValueError, OSError, subprocess.SubprocessError) as exc:
        payload = {"completed_steps": completed, "claim": claim,
                   "previous_current_status": previous_status, "claim_recovery": claim_recovery(),
                   "claim_comment": claim_comment}
        if isinstance(exc, github_plan_claim.ClaimProofError):
            raise ClassifiedPlanError(exc.code, str(exc), payload={**exc.payload, **payload}) from exc
        raise PlanError(str(exc), payload=payload) from exc
    except PlanError as exc:
        exc.payload.update({"completed_steps": completed, "claim": claim, "claim_comment": claim_comment,
                            "previous_current_status": previous_status,
                            "claim_recovery": claim_recovery()})
        if exc.failure is not None:
            exc.failure.completed_steps = merge_completed_steps(completed, exc.failure.completed_steps)
        elif completed:
            exc.failure = github_api_core.FailureDetail(
                cause=getattr(exc, "code", "claim_incomplete"), message=str(exc),
                retryable=False, fallback_eligible=False, disposition="stop",
                write_outcome="unknown", completed_steps=completed,
            )
        raise
    finally:
        source_ownership.close()
    claim_id = (claim_comment.get("comment") or {}).get("id")
    # Name the supported release here so a finishing worker never hand-writes the directive.
    release_route = (
        {
            "release_command": github_plan_claim_log.release_command(
                pathlib.Path(__file__).resolve(), issue_repo, number, claim_id, claim["session"]
            )
        }
        if claim_id
        else {}
    )
    reported_family_ended, _ = family_artifact_context(inventory)
    reported_artifacts = [*ended_owners, *reported_family_ended]
    for reported_artifact in reported_artifacts:
        reported_artifact["pull_requests"] = [f"https://github.com/{target_repo}/pull/{pull['number']}"
                                              for pull in phase.get("artifact_pulls", phase["open_pulls"])
                                              if (pull.get("head") or {}).get("ref") == reported_artifact["branch"]]
    emit(
        {
            "ok": True,
            "actor": actor,
            "record_kind": record_kind,
            "claim": claim,
            "claim_comment": claim_comment,
            **release_route,
            "issue": compact_issue(final),
            "current_status_location": "issue_body" if can_update else "claim_comment",
            "previous_current_status": previous_status,
            "retained_artifacts": [
                entry
                for entry in reported_artifacts
                if entry.get("worktrees")
                or entry.get("pull_requests")
                or entry["branch"] in inventory["local_branches"]
                or entry["branch"] in inventory["remote_branches"]
            ],
            "lease_minutes": github_plan_lease.lease_minutes(),
            "exclusive_lock": False,
            "completed_steps": completed,
        }
    )


def automatic_planning_writes_allowed() -> bool:
    """An exact personal command approval never authorizes discovered targets."""
    return not (os.environ.get("GH_PLAN_SKIP_BOT") == "1"
                or os.environ.get("GH_PLAN_ALLOW_ACTIVE_FIRST") == "1"
                or github_identity.active_auth_fallback_allowed()
                or github_identity.own_user_opted_in())


def refresh_planning_targets(targets: list[tuple[str, int]], *, apply: bool = True,
                             include_dependents: bool = False, required: bool = True,
                             planning_checkout: str | None = None) -> dict[str, Any]:
    """A confirmed fact write and its label projection have separate receipts."""
    tasks = [{"repo": repo, "number": number, "role": "related", "required": required}
             for repo, number in dict.fromkeys(targets)]
    if include_dependents:
        for repo, number in targets:
            for target_repo, target_number in github_plan_landing.neighborhood(
                    argparse.Namespace(**globals()), repo, [(repo, number)]):
                if (target_repo, target_number) in targets:
                    continue
                entry = {"repo": target_repo, "number": target_number, "role": "related", "automatic": True}
                if target_repo.split("/")[0].casefold() != repo.split("/")[0].casefold():
                    entry["status"] = "review_cross_repository"
                if not any(item["repo"] == target_repo and item["number"] == target_number for item in tasks):
                    tasks.append(entry)
    if planning_checkout:
        root_repositories = {repo.casefold() for repo, _ in targets}
        for entry in tasks:
            if entry["repo"].casefold() in root_repositories:
                entry["planning_checkout"] = planning_checkout
    return github_plan_landing.run_reconciliation_tasks(argparse.Namespace(**globals()), tasks, apply=apply)


def status_recovery(repo: str, number: int) -> dict[str, Any]:
    return {"issue": {"repo": repo, "number": number},
            "next_action": f"gh-plan.py --repo {repo} reconcile-status {number} --apply",
            "scope": "Retry only the projection after resolving its reported review or failure; preserve the committed fact"}


def cmd_reconcile_status(args: argparse.Namespace) -> None:
    repo, number = issue_ref(args.issue, default_repo(args.repo))
    recovery = status_recovery(repo, number)
    planning_checkout = getattr(args, "planning_checkout", None)
    if planning_checkout:
        checkout_path = pathlib.Path(planning_checkout).expanduser()
        if not checkout_path.is_dir() or (repo_from_git(checkout_path) or "").casefold() != repo.casefold():
            raise PlanError("--planning-checkout must name a checkout of the resolved target repository")
    if args.include_dependents:
        recovery["next_action"] = f"gh-plan.py --repo {repo} reconcile-status {number} --include-dependents --apply"
    if planning_checkout:
        recovery["next_action"] += " " + shlex.quote("--planning-checkout=" + planning_checkout)
    try:
        result = refresh_planning_targets([(repo, number)], apply=args.apply,
            include_dependents=args.include_dependents, required=True,
            **({"planning_checkout": planning_checkout} if planning_checkout else {}))
    except PlanError as error:
        error.payload["recovery"] = recovery
        raise
    except (ValueError, KeyError, TypeError, OSError) as error:
        raise PlanError(str(error), payload={"recovery": recovery}) from error
    result["recovery"] = recovery
    if not result["ok"]:
        raise PlanError("Planning status evidence is incomplete", payload=result)
    emit(result)


def cmd_wait(args: argparse.Namespace) -> None:
    try:
        wait_once(args)
    except github_comment_core.CommentError as exc:
        raise plan_error_from_comment(exc) from exc
    except (ValueError, OSError) as exc:
        raise PlanError(str(exc)) from exc


def wait_summary(wait: dict[str, Any]) -> str:
    lines = []
    for entry in wait["waits"]:
        line = f"Waiting for {entry['waiting_for']}. This ends when {entry['ends_when']}."
        if "release" in entry:
            release = entry["release"]
            line += f" {github_plan_wait.release_event_hint(release['product'], release['source_commit'])}. {release['next_action']}"
        if "recheck" in entry:
            line += f" An agent rechecks it on {entry['recheck']}."
        if "ask_url" in entry:
            line += f" Asked in {entry['ask_url']}."
        lines.append(line)
    summary = "\n\n".join(lines) or "Nothing here is waiting on a person or event."
    if mentions := github_comment_core.live_mentions(summary):
        raise PlanError(f"A wait record must not notify the people it names ({', '.join(mentions)}); "
                        "write each as <code>@login</code> or drop the @")
    return summary


def reviewed_wait(args: argparse.Namespace) -> dict[str, Any]:
    try:
        wait = github_plan_wait.reviewed(evidence=args.evidence or "", waiting_for=args.waiting_for,
                                        ends_when=args.ends_when,
                                        release_product=getattr(args, "release_product", None),
                                        release_commit=getattr(args, "release_commit", None),
                                        release_next_action=getattr(args, "release_next_action", None),
                                        not_before=getattr(args, "not_before", None),
                                        event=json.loads(args.event) if getattr(args, "event", None) else None,
                                        recheck=getattr(args, "recheck", None))
        repo = issue_ref(args.issue, default_repo(args.repo))[0]
        github_comment_core.validate_planning_references(wait, repo)
        director_question_gate.attach_asks(repo.split("/")[0], wait, getattr(args, "ask_url", None) or [])
    except ValueError as exc:
        raise PlanError(str(exc)) from exc
    return wait


def dependency_references(issue: dict[str, Any], entry: dict[str, Any]) -> list[dict[str, Any]]:
    if (github_plan_wait.machine_checked(entry)
            or director_question_gate.asked_person(issue["repo"].split("/")[0], entry["waiting_for"])):
        return []
    named = github_direction_next.issue_references(github_plan_wait.first_step(entry["waiting_for"]), repo=issue["repo"])
    return [ref for ref in named if (ref["repo"].casefold(), ref["number"]) != (issue["repo"].casefold(), issue["number"])]


def names_nothing_but_dependencies(entry: dict[str, Any]) -> bool:
    remainder = DEPENDENCY_WORDS.sub(" ", f"{github_plan_wait.first_step(entry['waiting_for'])} {entry['ends_when']}")
    return not re.sub(r"[\W_]+", "", remainder)


def refuse_mixed_dependency(issue: dict[str, Any], entry: dict[str, Any], reference: dict[str, Any]) -> None:
    raise PlanError(f'"{entry["waiting_for"]}" names {reference["url"]} and more than that finishing. If only that is in the way, '
                    f'run gh-plan.py --repo {issue["repo"]} link {issue["number"]} blocked-by {reference["url"]}, then clear this wait. '
                    "If something else is also in the way, name that condition without the reference.")


def native_blocker(issue: dict[str, Any], ref: dict[str, Any]) -> dict[str, Any]:
    _, target = get_issue(str(ref["number"]), ref["repo"])
    if target.get("state") != "open":
        raise PlanError(f"{target['html_url']} is already closed, so there is nothing to wait for. "
                        "Clear the wait, or name what is still in the way.")
    if "pull_request" in target:
        raise PlanError(f"GitHub refuses a pull request as a native blocker ({target['html_url']}). Record the merge as the event: "
                        f'--event \'{{"version": 1, "kind": "pr_merged", "url": "{target["html_url"]}", "evidence": "..."}}\', '
                        "or link blocked-by the issue that PR closes when that issue is the real dependency.")
    _, blocking = collect_paged_rest_items(f"/repos/{target['repo']}/issues/{target['number']}/dependencies/blocking",
                                           query={}, bucket="rest_core", step_prefix="wait_dependency")
    own_url = f"https://github.com/{issue['repo']}/issues/{issue['number']}".casefold()
    holders = [edge for edge in blocking
               if edge.get("state") == "open" and str(edge.get("html_url")).casefold() != own_url
               and not str(edge.get("title", "")).startswith("Track:")]
    if holders:
        first = min(holders, key=lambda edge: edge["number"])
        raise PlanError(f"{first['html_url']} already records {target['html_url']} as its blocker, so a second wait for it is "
                        f"refused. Run gh-plan.py --repo {issue['repo']} link {issue['number']} blocked-by {first['html_url']}, "
                        "or close this issue as a duplicate of it.")
    return target


def split_dependency_waits(issue: dict[str, Any], wait: dict[str, Any]) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    kept, targets = [], []
    for entry in wait["waits"]:
        references = dependency_references(issue, entry)
        if not references:
            kept.append(entry)
            continue
        if not names_nothing_but_dependencies(entry):
            refuse_mixed_dependency(issue, entry, references[0])
        targets.extend(native_blocker(issue, reference) for reference in references)
    if not targets:
        return wait, []
    links = ", ".join(target["html_url"] for target in targets)
    return {**wait, "state": "waiting" if kept else "clear", "waits": kept,
            "evidence": f"{wait['evidence']}\nNative blocked-by: {links}"}, targets


def record_native_blockers(issue: dict[str, Any], targets: list[dict[str, Any]]) -> None:
    if not targets:
        return
    _, existing = collect_paged_rest_items(f"/repos/{issue['repo']}/issues/{issue['number']}/dependencies/blocked_by",
                                           query={}, bucket="rest_core", step_prefix="wait_dependency")
    linked = {edge.get("id") for edge in existing}
    for target in targets:
        if target["id"] not in linked:
            link_native_dependency(issue, target, failed_step="wait_link_blocked_by")


def merge_event_urls(wait: dict[str, Any]) -> set[str]:
    return {entry["event"]["url"].casefold() for entry in wait["waits"]
            if entry.get("event", {}).get("kind") == "pr_merged"}


def merge_wait_holders(issue: dict[str, Any], urls: set[str]) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Read who already waits on these merges from current wait records; what stayed unread is UNKNOWN."""
    unread: list[str] = []

    def pages(path: str, **query: str) -> list[dict[str, Any]] | None:
        try:
            return collect_paged_rest_items(path, query=query, bucket="rest_core", step_prefix="merge_wait_inventory")[1]
        except PlanError as error:
            raise_if_cancelled(error)
            unread.append(f"{path}: {error}")
            return None

    pulls = [match for url in sorted(urls) if (match := github_plan_events.TARGET.fullmatch(url))]
    repositories = {repo.casefold(): repo for repo in (issue["repo"], *(pull[1] for pull in pulls))}
    candidates: dict[tuple[str, int], dict[str, Any]] = {}
    read_repositories, issues_read = [], 0
    for repo in repositories.values():
        listing = pages(f"/repos/{repo}/issues", state="open")
        if listing is None:
            continue
        read_repositories.append(repo)
        for item in listing:
            if "pull_request" not in item:
                candidates[repo.casefold(), item["number"]] = {**item, "repo": repo}
    for pull in pulls:
        for event in pages(f"/repos/{pull[1]}/issues/{pull[3]}/timeline") or []:
            source = ((event.get("source") or {}).get("issue") or {}) if event.get("event") == "cross-referenced" else {}
            if source.get("state") == "open" and "pull_request" not in source and source.get("repository"):
                repo = source["repository"]["full_name"]
                candidates.setdefault((repo.casefold(), source["number"]), {**source, "repo": repo})
    holders = []
    for item in candidates.values():
        if str(item.get("title", "")).startswith("Track:"):
            continue
        comments = pages(f"/repos/{item['repo']}/issues/{item['number']}/comments")
        if comments is None:
            continue
        try:
            record = current_wait(item, comments, item["repo"])
        except ValueError as exc:
            unread.append(f"{item.get('html_url')}: {exc}")
            continue
        issues_read += 1
        if merge_event_urls(record) & urls:
            holders.append(item)
    return holders, {"pull_requests": sorted(urls), "read_repositories": sorted(read_repositories),
                     "issues_read": issues_read, "unread": unread,
                     "other_repositories": "UNKNOWN beyond open issues that reference the pull request"}


def require_first_merge_wait(issue: dict[str, Any], wait: dict[str, Any], *,
                             held: dict[str, Any] | None = None) -> dict[str, Any] | None:
    """GitHub has no native edge to a pull request, so a second wait on one is found by reading the first."""
    urls = merge_event_urls(wait) - (merge_event_urls(held) if held else set())
    if not urls or "pull_request" in issue or str(issue.get("title", "")).startswith("Track:"):
        return None
    holders, coverage = merge_wait_holders(issue, urls)
    if not holders:
        return coverage
    first = min(holders, key=lambda item: (item["repo"].casefold() != issue["repo"].casefold(), item["number"]))
    link = (f"run gh-plan.py --repo {issue['repo']} link {issue['number']} blocked-by {first['html_url']}" if issue["number"]
            else f"create this issue without that wait, then link it blocked-by {first['html_url']}")
    raise PlanError(f"{first['html_url']} already waits for {', '.join(sorted(urls))} to merge, so a second wait for it is "
                    f"refused. To follow it, {link}, or close this issue as a duplicate of it. "
                    "If something beyond that merge holds this issue, name that condition without the pull request.")


def require_recheck_dates(repo: str, wait: dict[str, Any]) -> None:
    asked = set(director_question_gate.waits_on_director(repo.split("/")[0], wait))
    unchecked = [entry["waiting_for"] for entry in wait["waits"]
                 if not github_plan_wait.machine_checked(entry) and "recheck" not in entry and entry["waiting_for"] not in asked]
    if unchecked:
        raise PlanError(f"Nothing checks when this wait ends: {'; '.join(unchecked)}. Add --recheck YYYY-MM-DD "
                        "for when an agent looks again, or --event with a checked kind")


def readable_comment(path: str) -> dict[str, Any] | None:
    try:
        return api_json("GET", path)[1]
    except PlanError as exc:
        raise_if_cancelled(exc)
        return None


def require_asked_wait(repo: str, wait: dict[str, Any], *, creating: bool = False) -> None:
    try:
        gap = director_question_gate.ask_gap(
            repo, wait, read_comment=readable_comment,
            read_pages=lambda path: collect_paged_rest_items(path, query={}, bucket="rest_core",
                                                             step_prefix="director_question")[1])
    except ValueError as exc:
        raise PlanError(str(exc)) from exc
    if gap and creating:
        gap += (" A new issue has no ask yet: create it without --waiting-for, post the ask (and register a Director "
                "question) on it, then run gh-plan.py wait.")
    if gap:
        raise PlanError(gap, failure=github_api_core.FailureDetail(
            cause="director_question_missing", message=gap, retryable=False, fallback_eligible=False,
            disposition="stop", write_outcome="not_started", failed_step="director_question"))


def wait_once(args: argparse.Namespace) -> None:
    """Review a legacy record once, or explicitly maintain a structured wait."""
    repo = default_repo(args.repo)
    if args.all:
        if (args.issue or args.clear or args.waiting_for or args.ends_when or args.evidence
                or any(getattr(args, field, None) for field in ("release_product", "release_commit", "release_next_action", "not_before", "event", "recheck"))):
            raise PlanError("--all is a read-only inventory; choose a single issue to record a review")
        issues = read_planning_graph(repo, limit=NEXT_PLAN_INVENTORY_LIMIT + 1)
        if issues is None or len(issues) > NEXT_PLAN_INVENTORY_LIMIT:
            _, issues = collect_paged_rest_items(f"/repos/{repo}/issues", query={"state": "open"},
                                                bucket="rest_core", step_prefix="wait_inventory")
        review = []
        checked = 0
        for issue in issues:
            if "pull_request" in issue:
                continue
            comments = issue["_graph_comments"] if "_graph_comments" in issue else read_planning_connection(repo, issue["number"], "comments")[1]
            checked += 1
            try:
                wait = current_wait(issue, comments, repo)
                reason = "No reviewed structured record" if wait["state"] == "review" else "; ".join(
                    github_plan_next_actor.migration(claim_current_status(issue, issue_plan_sections(issue), comments), wait)) or None
            except (ValueError, PlanError) as exc:
                reason = str(exc)
            if reason:
                review.append({"repo": repo, "number": issue["number"], "url": issue.get("html_url"),
                               "reason": reason, "next_action": f"gh-plan.py --repo {repo} wait {issue['number']}"})
        emit({"ok": True, "repo": repo, "checked": checked, "review_required": review,
              "writes": [], "next_action": "Review each listed record once before its next claim; no prose-only wait or owner was cleared"})
        return
    if not args.issue:
        raise PlanError("Choose an issue or --all for the read-only legacy review inventory")
    recorded = reviewed_wait(args) if args.clear or args.waiting_for else None
    args = claim_reference(args)
    issue, status, comments, _ = claim_snapshot(args.issue, repo, allow_closed=True)
    current = issue["claim_wait"]
    if recorded is None:
        if (args.ends_when or args.evidence or any(getattr(args, field, None)
                for field in ("release_product", "release_commit", "release_next_action", "not_before", "event", "recheck"))):
            raise PlanError("Choose --clear or --waiting-for with --ends-when and --evidence")
        emit({"ok": True, "review_required": current["state"] == "review", "structured_wait": current,
              "issue": compact_issue(issue), "review_evidence": {
                  "body": issue.get("body") or "", "comments": comments},
              "next_action": "Read the full evidence once; record each actual person/event hold with "
                             "--waiting-for and --ends-when, or --clear after verifying absence. "
                             "A prose-only current owner is a Next actor, not a wait."})
        return
    wait, native_targets = split_dependency_waits(issue, recorded)
    require_asked_wait(issue["repo"], wait)
    require_recheck_dates(issue["repo"], wait)
    merge_coverage = require_first_merge_wait(issue, wait, held=current)
    summary = wait_summary(wait)
    if native_targets:
        summary += "\n\nBlocked natively by " + ", ".join(target["html_url"] for target in native_targets) + "."
    # A dedicated authored comment works for PRs and contributor issues without
    # replacing anyone's prose. Later status edits do not erase the record.
    actor, gh_cmd, expected_actor = comment_route()
    kind = "pr" if "pull_request" in issue else "issue"
    latest_issue, _, latest_comments, _ = claim_snapshot(args.issue, repo, allow_closed=True)
    if latest_issue["claim_wait"] != current or latest_issue.get("body") != issue.get("body") or latest_comments != comments:
        raise PlanError("Wait evidence changed before the review write; read the new record and discussion")
    try:
        next_actor = github_plan_next_actor.read(status)
    except ValueError:
        next_actor = None
    label_direction_route(issue["repo"], issue["number"], next_actor, wait)
    record_native_blockers(issue, native_targets)
    result = github_comment_core.comment(kind, issue["number"],
        summary + "\n\n" + github_plan_wait.marker(wait), repo=issue["repo"],
        gh_cmd=gh_cmd, expected_actor=expected_actor, operation=CURRENT_OPERATION, dedupe_body=True)
    try:
        observed, _, _, _ = claim_snapshot(args.issue, repo, allow_closed=True)
        if observed["claim_wait"] != wait:
            raise PlanError("Structured wait changed or was not visible on readback; preserve the newer record")
    except (PlanError, ValueError, OSError) as exc:
        failure = github_api_core.FailureDetail(cause="wait_readback_failed", message=str(exc),
            retryable=False, fallback_eligible=False, disposition="stop",
            completed_steps=["post_wait"], failed_step="wait_record_readback")
        raise PlanError(str(exc), failure=failure, payload={"structured_wait": wait, "comment": result,
                        "completed_steps": ["post_wait"],
                        "recovery": "Read the published comment and latest wait before any retry"}) from exc
    emit({"ok": True, "actor": actor, "structured_wait": wait, "comment": result,
          "issue": compact_issue(observed), "completed_steps": ["post_wait", "wait_record_readback"],
          **({"merge_wait_coverage": merge_coverage} if merge_coverage else {})})


def cmd_create(args: argparse.Namespace) -> None:
    repo = default_repo(args.repo)
    config = load_config(repo)
    title = (args.title_flag or args.title or "").strip()
    if not title:
        raise PlanError("Issue title is required (pass as positional argument or --title)")
    authored_body = read_body(args)
    validate_plan_references([authored_body, args.finish_line], repo)
    body = authored_body if args.body is not None or args.body_file else template_body(title)
    if args.finish_line:
        body = replace_section(body, "Finish Line", args.finish_line)
    wait = None
    if getattr(args, "wait_clear", False) or getattr(args, "waiting_for", None):
        try:
            wait = github_plan_wait.reviewed(evidence=args.wait_evidence or "",
                                             waiting_for=args.waiting_for, ends_when=args.ends_when,
                                             release_product=getattr(args, "release_product", None),
                                             release_commit=getattr(args, "release_commit", None),
                                             release_next_action=getattr(args, "release_next_action", None),
                                        not_before=getattr(args, "not_before", None),
                                        event=json.loads(args.event) if getattr(args, "event", None) else None,
                                        recheck=getattr(args, "recheck", None))
            github_comment_core.validate_planning_references(wait, repo)
            director_question_gate.attach_asks(repo.split("/")[0], wait, getattr(args, "ask_url", None) or [])
        except ValueError as exc:
            raise PlanError(str(exc)) from exc
        if any(dependency_references({"repo": repo, "number": 0}, entry) for entry in wait["waits"]):
            raise PlanError("A wait on another issue or PR is a native blocker: create this issue without that "
                            "--waiting-for, then run gh-plan.py wait or link on it.")
        require_recheck_dates(repo, wait)
    elif (getattr(args, "ends_when", None) or getattr(args, "wait_evidence", None)
          or any(getattr(args, field, None) for field in ("release_product", "release_commit", "release_next_action", "not_before", "event", "recheck"))):
        raise PlanError("Choose --wait-clear or --waiting-for with --ends-when and --wait-evidence")
    merge_coverage = None
    if wait is not None:
        require_asked_wait(repo, wait, creating=True)
        merge_coverage = require_first_merge_wait({"repo": repo, "number": 0, "title": title}, wait)
    release_summary = wait_summary(wait) if wait and any("release" in entry or "recheck" in entry for entry in wait["waits"]) else ""
    completed_steps: list[str] = []
    actor, exact = find_existing_plan_issues(repo, title, completed_steps=completed_steps)
    if exact and not args.force:
        emit({
            "ok": True,
            "actor": actor,
            "deduped": True,
            "repo": repo,
            "existing": exact[0],
            "completed_steps": completed_steps,
        })
        return

    try:
        extra_labels = github_agent.creation_labels(args.label or [], getattr(args, "agent", None))
    except ValueError as exc:
        raise PlanError(str(exc)) from exc
    try:
        routed_actor = github_plan_next_actor.read(section_map(body).get("Current Status", ""))
    except ValueError as exc:
        raise PlanError(str(exc)) from exc
    if github_plan_next_actor.direction(routed_actor, wait or {"waits": []}):
        ensure_direction_label(repo)
        extra_labels.append("direction")
    wanted_labels = list(dict.fromkeys(extra_labels))
    created_extra_labels: list[str] = []
    if extra_labels:
        _, created_extra_labels = ensure_labels(
            repo,
            extra_labels,
            config,
            create_unknown=False,
            completed_steps=completed_steps,
        )
    created_labels = created_extra_labels

    body = ensure_managed_provenance(body)
    if wait is not None:
        body = github_plan_wait.without_records(body)
        if release_summary:
            body = PLAN_MANAGED_PROVENANCE_MARKER + "\n\n" + release_summary + "\n\n" + body.replace(PLAN_MANAGED_PROVENANCE_MARKER, "", 1).lstrip()
        body += "\n\n" + github_plan_wait.marker(wait)
    project_config = config.get("projects") or {}
    project = args.project
    if project is None and project_config.get("enabled", True):
        project = project_config.get("default_project")
    route_actor, gh_cmd, expected_actor = comment_route()
    try:
        issue = github_issue_core.create_issue(
            title,
            body,
            repo=repo,
            labels=wanted_labels,
            milestone=args.milestone,
            gh_cmd=gh_cmd,
            expected_actor=expected_actor,
            operation=CURRENT_OPERATION,
        )
    except github_issue_core.IssueError as exc:
        raise plan_error_from_issue(exc, completed_steps=completed_steps) from exc
    actor = issue.get("actor") or route_actor
    issue_steps = issue.get("completed_steps")
    if isinstance(issue_steps, list):
        completed_steps.extend(str(step) for step in issue_steps)
    else:
        completed_steps.append("reconcile_create" if issue.get("reconciled") else "create_issue")
    issue_url = issue.get("url")
    if not isinstance(issue_url, str):
        raise PlanError("Shared issue create returned no issue URL")
    project_fields_set: dict[str, Any] = {}
    if project:
        project_steps: list[str] = []
        try:
            owner = project_config.get("owner") or repo.split("/", 1)[0]
            _, number, _ = resolve_project(owner, project, recoverable=True)
            project_steps.append("resolve_project")
            ensure_graphql_budget(prefer_active=True, recoverable=True)
            _, added_stdout, _ = run_raw(["project", "item-add", str(number), "--owner", owner, "--url", issue_url, "--format", "json"], prefer_active=True)
            project_steps.append("add_project_item")
            added_item = json.loads(added_stdout) if added_stdout.strip() else {}
            added_item_id = added_item.get("id") if isinstance(added_item, dict) else None
            if args.focus or args.manager:
                project_fields_set = set_project_fields(
                    owner=owner,
                    project_ref=project,
                    issue_url=issue_url,
                    config=config,
                    focus=args.focus,
                    manager=resolve_required_manager_value(args.manager),
                    item_id=added_item_id,
                    recoverable=True,
                )
        except PlanError as exc:
            completed_steps.extend(project_steps)
            owner = project_config.get("owner") or repo.split("/", 1)[0]
            project_fields_set = project_failure_payload(
                exc,
                owner=owner,
                project=project,
                operation="create_project_sync",
                non_blocking=True,
            )
        else:
            completed_steps.append("sync_project")
    result: dict[str, Any] = {
        "ok": True,
        "actor": actor,
        "expected_actor": issue.get("expected_actor", expected_actor),
        "created_labels": created_labels,
        "project_fields": project_fields_set,
        "issue": compact_issue(issue),
        "completed_steps": completed_steps,
        **({"merge_wait_coverage": merge_coverage} if merge_coverage else {}),
    }
    for key in ("operation_marker", "reconciled", "reconciliation"):
        if key in issue:
            result[key] = issue[key]
    emit(result)


def cmd_update_section(args: argparse.Namespace) -> None:
    repo = default_repo(args.repo)
    issue_repo, number = issue_ref(args.issue, repo)
    _, issue = get_issue(args.issue, repo)
    if "pull_request" in issue:
        message = (
            f"{issue_repo}#{number} is a pull request; update-section only updates planning issues. "
            "Select the intended issue reference, or use gh-plan.py --repo OWNER/REPO update-section "
            "with a bare issue number. "
            f"For an intended PR body edit, use gh-pr.py --repo {issue_repo} edit {number} --body-file FILE."
        )
        failure = github_api_core.FailureDetail(
            cause="validation_error",
            message=message,
            retryable=False,
            fallback_eligible=False,
            disposition="stop",
            write_outcome="not_started",
            failed_step="validate_object_kind",
        )
        raise PlanError(message, failure=failure)
    preparation_step = "read_body"
    body_is_ours = issue_body_is_fully_managed(issue)
    status_update = args.section.casefold() == "current status"
    previous_status = ""
    if status_update:
        previous_status = (issue_plan_sections(issue).get("Current Status", "") if body_is_ours
                           else comment_current_status(issue))
    try:
        actor_only = (status_update and getattr(args, "next_actor", None) is not None
                      and args.body is None and not args.body_file)
        if actor_only:
            new_text = previous_status
        elif args.body is None and not args.body_file:
            raise ValueError(
                "Section text requires --body TEXT or --body-file FILE; use --body-file - for stdin. "
                "To intentionally clear the section, pass --body ''."
            )
        else:
            new_text = read_body(args)
        preparation_step = "input_validation"
        if status_update:
            unchanged_actor = ([value for _, value in github_plan_next_actor.fields(new_text)] ==
                               [value for _, value in github_plan_next_actor.fields(previous_status)])
            if actor_only:
                next_actor = github_plan_next_actor.validate(args.next_actor)
            elif getattr(args, "next_actor", None) is None and unchanged_actor:
                next_actor = None
            elif getattr(args, "next_actor", None) is not None or github_plan_next_actor.read(new_text) is not None:
                next_actor = github_plan_next_actor.resolve(new_text, getattr(args, "next_actor", None))
            else:
                try:
                    next_actor = github_plan_next_actor.read(previous_status)
                except ValueError:
                    next_actor = None
            if next_actor is not None:
                new_text = github_plan_next_actor.write(new_text, next_actor)
        elif getattr(args, "next_actor", None) is not None:
            raise ValueError("--next-actor applies only to Current Status")
        preparation_step = "section_replacement"
        if body_is_ours:
            updated = replace_issue_plan_section(issue, args.section, new_text)
            before, after = (
                {kind: lines for kind, lines in section_machine_markers(body).items() if kind.startswith("github-plan:")}
                for body in (issue.get("body") or "", updated)
            )
            if before != after:
                raise ValueError("Section corrections preserve planning records; use wait, claim or release to change them")
            preserved = {line for lines in before.values() for line in lines}
            authored = "\n".join(line for line in new_text.splitlines() if line not in preserved)
        else:
            if "<!-- github-plan:" in new_text or any(marker in new_text for marker in PLAN_RESERVED_MARKERS):
                raise ValueError("Status comments cannot carry planning records; use wait, claim or release to change them")
            updated = f"## {args.section}\n\n{new_text.strip()}"
            authored = new_text
        preparation_step = "input_validation"
        github_comment_core.validate_planning_references(args.next_actor if actor_only else authored, issue_repo)
    except (OSError, ValueError, re.error) as exc:
        message = f"Cannot prepare plan section update: {exc}"
        failure = github_api_core.FailureDetail(
            cause="validation_error",
            message=message,
            retryable=False,
            fallback_eligible=False,
            disposition="stop",
            write_outcome="not_started",
            failed_step=preparation_step,
        )
        raise PlanError(message, failure=failure) from exc
    if not body_is_ours:
        actor, gh_cmd, expected_actor = comment_route()
        posted = github_comment_core.comment("issue", number, updated, repo=issue_repo, gh_cmd=gh_cmd,
            operation=CURRENT_OPERATION, expected_actor=expected_actor, failed_step="post_status_comment")
        emit({"ok": True, "actor": actor, "updated_section": args.section, "status_location": "comment",
              "comment": posted["comment"], "issue": compact_issue(issue)})
        return
    actor, refreshed = rest_edit_issue(issue_repo, number, body=updated)
    if refreshed.get("body") != updated:
        returned = "the unchanged issue body" if refreshed.get("body") == issue.get("body") else "a different issue body"
        message = f"GitHub accepted the {args.section} update but returned {returned}; read the issue back and do not replay this write"
        CURRENT_RETRY_FIELDS.update(outcome_certainty="unknown", recommended_next_action="follow_operation_reconciliation_strategy")
        failure = github_api_core.FailureDetail(cause="section_update_unconfirmed", message=message, retryable=False,
                                                fallback_eligible=False, disposition="stop", write_outcome="unknown",
                                                failed_step="verify_returned_body")
        raise PlanError(message, failure=failure, payload={"updated_section": args.section, "issue": compact_issue(refreshed)})
    emit({"ok": True, "actor": actor, "updated_section": args.section, "status_location": "issue_body",
          "issue": compact_issue(refreshed)})


def cmd_link(args: argparse.Namespace) -> None:
    repo = default_repo(args.repo)
    actor_a, source = get_issue(args.issue, repo)
    _, target = get_issue(args.target, repo)
    source_repo = source["repo"]
    source_number = int(source["number"])
    rel = args.relationship
    if rel == "blocked-by":
        actor, _ = link_native_dependency(source, target)
    elif rel == "blocks":
        actor, _ = link_native_dependency(target, source, failed_step="link_blocks")
    elif rel == "subissue":
        actor, _ = api_json(
            "POST",
            f"/repos/{source_repo}/issues/{source_number}/sub_issues",
            {"sub_issue_id": target["id"]},
            failed_step="link_subissue",
        )
    elif rel == "related":
        updated = add_relationship_note(source, "related", target)
        actor, source = rest_edit_issue(source_repo, source_number, body=updated)
    else:
        raise PlanError(f"Unsupported relationship: {rel}")

    emit({
        "ok": True,
        "actor": actor,
        "relationship": rel,
        "source": compact_issue(source),
        "target": compact_issue(target),
    })


def cmd_unlink(args: argparse.Namespace) -> None:
    repo = default_repo(args.repo)
    _, source = get_issue(args.issue, repo)
    _, target = get_issue(args.target, repo)
    source_repo = source["repo"]
    target_repo = target["repo"]
    source_number = int(source["number"])
    target_number = int(target["number"])
    rel = args.relationship
    if rel == "blocked-by":
        actor, _ = api_json(
            "DELETE",
            f"/repos/{source_repo}/issues/{source_number}/dependencies/blocked_by/{target['id']}",
            failed_step="unlink_blocked_by",
        )
    elif rel == "blocks":
        actor, _ = api_json(
            "DELETE",
            f"/repos/{target_repo}/issues/{target_number}/dependencies/blocked_by/{source['id']}",
            failed_step="unlink_blocks",
        )
    elif rel == "subissue":
        actor, _ = api_json(
            "DELETE",
            f"/repos/{source_repo}/issues/{source_number}/sub_issue",
            {"sub_issue_id": target["id"]},
            failed_step="unlink_subissue",
        )
    elif rel == "related":
        updated = remove_relationship_note(source, "related", target)
        actor, _ = rest_edit_issue(source_repo, source_number, body=updated)
    else:
        raise PlanError(f"Unlink supports blocked-by, blocks, subissue, and related; got {rel}")
    emit({"ok": True, "actor": actor, "relationship_removed": rel})


def cmd_deps(args: argparse.Namespace) -> None:
    repo = default_repo(args.repo)
    _, issue = get_issue(args.issue, repo)
    issue_repo = issue["repo"]
    number = int(issue["number"])
    actor, relationships = read_issue_relationships(
        issue_repo,
        number,
        include_blocking=True,
    )
    emit({"ok": True, "actor": actor, "issue": compact_issue(issue), **relationships})


def project_item_field_value(item: dict[str, Any], field_name: str) -> str | None:
    wanted = re.sub(r"[^a-z0-9]+", "", field_name.casefold())
    for key, value in item.items():
        normalized_key = re.sub(r"[^a-z0-9]+", "", key.casefold())
        if normalized_key == wanted and isinstance(value, str) and value.strip():
            return value.strip()
    return None


def next_focus_context(
    repo: str,
    config: dict[str, Any],
) -> tuple[str | None, dict[str, str], dict[str, Any]]:
    project_config = config.get("projects") or {}
    owner = project_config.get("owner")
    project_ref = project_config.get("default_project")
    if not project_config.get("enabled") or not owner or not project_ref:
        return None, {}, {"available": False, "reason": "project_not_configured"}
    try:
        actor, project_number, project = project_meta(
            str(owner),
            str(project_ref),
            recoverable=True,
        )
        items = project_items(
            str(owner),
            project_number,
            query=f"repo:{repo}",
            limit=NEXT_PROJECT_ITEM_LIMIT + 1,
            recoverable=True,
        )
    except PlanError as exc:
        raise_if_cancelled(exc)
        failure = project_failure_payload(
            exc,
            owner=str(owner),
            project=str(project_ref),
            operation="next_focus_context",
        )
        failure.update({
            "available": False,
            "reason": "project_focus_unavailable",
        })
        failure["error"] = github_api_core.redact_string(str(exc))
        return None, {}, failure
    truncated = len(items) > NEXT_PROJECT_ITEM_LIMIT
    items = items[:NEXT_PROJECT_ITEM_LIMIT]
    focus_field = (config.get("project_fields") or {}).get("focus", "Focus")
    focus_by_url: dict[str, str] = {}
    for item in items:
        content = item.get("content") or {}
        url = content.get("url") if isinstance(content, dict) else None
        focus = project_item_field_value(item, str(focus_field))
        if isinstance(url, str) and focus:
            focus_by_url[url] = focus
    return actor, focus_by_url, {
        "available": True,
        "owner": owner,
        "project": project.get("title") or project_ref,
        "project_number": project_number,
        "matched_items": len(focus_by_url),
        "item_limit": NEXT_PROJECT_ITEM_LIMIT,
        "truncated": truncated,
    }


def read_next_issue_relationships(
    issue_repo: str, number: int, issue: dict[str, Any] | None = None, *, limit: int = NEXT_RELATIONSHIP_LIMIT,
    fields: tuple[str, ...] = ("blocked_by", "blocking", "sub_issues"),
) -> tuple[str, dict[str, list[dict[str, Any]]], list[str]]:
    actor = (issue or {}).get("_graph_actor", "")

    def read(path: str, bound: int) -> tuple[list[dict[str, Any]], bool]:
        nonlocal actor
        field = {"blocked_by": "blockedBy", "blocking": "blocking", "sub_issues": "subIssues"}[path.rsplit("/", 1)[-1]]
        page_actor, rows = read_planning_connection(issue_repo, number, field, limit=bound + 1)
        actor = page_actor or actor
        return rows[:bound], len(rows) > bound

    try:
        relations, truncated = github_work_graph.read_relationships(issue_repo, number, issue or {}, read, limit=limit, fields=fields)
    except ValueError as exc:
        raise PlanError(str(exc)) from exc
    return actor, relations, truncated


def read_next_inbound_blockers(
    repo: str, *, scan_limit: int, observed_inventory: tuple[str, list[dict[str, Any]]] | None = None
) -> tuple[str, list[dict[str, Any]], dict[str, Any]]:
    """Separate bounded visibility scan; never consumes ranked plan slots."""
    actor, inventory = (
        observed_inventory
        if observed_inventory is not None
        else read_planning_inventory(repo, direction="asc", limit=NEXT_PLAN_INVENTORY_LIMIT + 1)
    )
    inventory_truncated = len(inventory) > NEXT_PLAN_INVENTORY_LIMIT
    gates = [issue for issue in inventory[:NEXT_PLAN_INVENTORY_LIMIT]
             if (issue.get("issue_dependencies_summary") or {}).get("blocking") != 0]
    report: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []
    for issue in gates[:scan_limit]:
        try:
            relation_actor, relations, truncated = read_next_issue_relationships(repo, issue["number"], issue, fields=("blocking",))
            actor = relation_actor or actor
            if truncated:
                errors.append({"number": issue["number"], "error": "blocking_relationships_truncated"})
            targets = relations["blocking"]
        except PlanError as exc:
            errors.append({"number": issue["number"], "error": next_source_error(exc)})
            continue
        source_repo = issue_repository_name(issue) or repo
        downstream = [item for item in targets if item["state"] == "open" and item["repo"].casefold() != source_repo.casefold()]
        if downstream:
            report.append({**compact_list_issue(repo, issue), "blocking": downstream,
                           "selection": "visibility_only_review_recorded_waits_and_ownership_before_starting"})
    return actor, report, {
        "complete": not (inventory_truncated or len(gates) > scan_limit or errors),
        "inventory_count": min(len(inventory), NEXT_PLAN_INVENTORY_LIMIT),
        "inventory_truncated": inventory_truncated,
        "gate_count": len(gates), "evaluated": min(len(gates), scan_limit),
        "scan_limit": scan_limit, "errors": errors,
        "scope": "repository_open_cross_repository_dependencies",
        "unevaluated": [{"number": issue["number"]} for issue in gates[scan_limit:]],
    }


def read_next_train_enrollment(repo: str) -> dict[str, Any]:
    """Reuse Launchplane's bounded, public-safe policy projection."""
    helper = SKILL_DIR.parent / "launchplane/scripts/launchplane-write-action.py"
    try:
        timeout = min(30, github_api_core.remaining_retry_timeout_seconds())
        if timeout <= 0:
            return {"source": "launchplane", "status": "unknown", "reason": "read_deadline"}
        result = subprocess.run(
            [str(SKILL_DIR / "scripts/github-python"), str(helper), "merge-train-policy-read", "--repo", repo],
            capture_output=True, text=True, timeout=timeout,
        )
        payload = json.loads(result.stdout)
        summary = payload.get("result", {})
        if (result.returncode == 0 and payload.get("status") == "available"
                and summary.get("source") == "launchplane"
                and summary.get("status") in {"enrolled", "not_enrolled"}):
            return summary
    except (OSError, subprocess.TimeoutExpired, ValueError, AttributeError):
        pass
    # Never expose subprocess diagnostics: they can contain private config.
    return {"source": "launchplane", "status": "unknown"}


def next_dependabot_work(
    sources: list[dict[str, Any]], *, scan_limit: int | None, limit: int,
    now: datetime | None = None, inventory_complete: bool = True, comment_limit: int | None = 100,
    pull_inventory: dict[str, list[dict[str, Any]]] | None = None,
) -> dict[str, Any]:
    """List old PR facts separately from ranked issues and ownership judgments."""
    observed_at = now or datetime.now(timezone.utc)
    candidates: list[dict[str, Any]] = []
    unverified: list[dict[str, Any]] = []
    followthrough: list[dict[str, Any]] = []
    pull_inventory_complete = inventory_complete
    coverage: dict[str, Any] = {
        "complete": inventory_complete, "repositories": [],
        "pull_request_limit_per_repository": scan_limit,
        "observed_at": observed_at.isoformat(),
    }
    seen: set[str] = set()
    enrollment_unavailable = False
    for source in sources:
        repo = source.get("repo")
        if not isinstance(repo, str) or repo.casefold() in seen:
            continue
        seen.add(repo.casefold())
        if source.get("exclusion") in {"other_owner", "archived_or_disabled", "frozen", "invalid_repository_inventory_entry", "empty_without_open_issues"}:
            continue
        context: dict[str, Any] = {"repo": repo}
        coverage["repositories"].append(context)
        if source.get("hold"):
            context.update(exclusion="repository_held", hold=source["hold"])
            continue
        try:
            if pull_inventory is not None:
                if repo.casefold() not in pull_inventory:
                    raise PlanError("Repository PR inventory unavailable")
                pulls = [row for row in pull_inventory[repo.casefold()] if row.get("pull_request")]
            else:
                _, pulls = read_planning_inventory(repo, kind="pullRequest", direction="asc", limit=scan_limit + 1 if scan_limit is not None else None)
        except PlanError as exc:
            context.update(complete=False, error=next_source_error(exc))
            coverage["complete"] = False
            pull_inventory_complete = False
            continue
        context.update(complete=scan_limit is None or len(pulls) <= scan_limit,
                       truncated=scan_limit is not None and len(pulls) > scan_limit, pull_request_count=len(pulls[:scan_limit]))
        coverage["complete"] &= context["complete"]
        pull_inventory_complete &= context["complete"]
        ordinary = [pull for pull in pulls[:scan_limit] if pull.get("state") == "open"
                    and (pull.get("user") or {}).get("login") not in {"dependabot[bot]", "renovate[bot]"}]
        repository_name = str(repo)
        trusted = {name.casefold() for name in wait_authors(repo)} if ordinary else set()

        def project_pull(pull: dict[str, Any]) -> dict[str, Any]:
            if pull.get("draft") or github_plan_claim.is_train_batch(pull):
                return github_next_pr.project(repository_name, pull, [], trusted=trusted, complete=True)
            try:
                if "_graph_comments" in pull:
                    comments = pull["_graph_comments"]
                else:
                    _, comments = read_planning_connection(repository_name, pull['number'], "comments", limit=comment_limit + 1 if comment_limit is not None else None)
                return github_next_pr.project(repository_name, pull, comments[:comment_limit],
                    trusted=trusted, complete=comment_limit is None or len(comments) <= comment_limit,
                    acceptance_reader=next_pr_acceptance)
            except PlanError as read_error:
                return {"repo": repo, "number": pull["number"], "url": pull["html_url"],
                    "head_sha": (pull.get("head") or {}).get("sha"), "state": "unknown",
                    "reason": "pr_discussion_unavailable", "detail": next_source_error(read_error)}

        followthrough.extend(NEXT_READS.map(project_pull, ordinary) if NEXT_READS is not None else map(project_pull, ordinary))
        observations: list[dict[str, Any]] = []
        for pull in pulls[:scan_limit]:
            author = (pull.get("user") or {}).get("login")
            if pull.get("state") != "open":
                continue
            if author not in {"dependabot[bot]", "renovate[bot]"}:
                continue
            try:
                created = datetime.fromisoformat(pull["created_at"].replace("Z", "+00:00"))
                age = (observed_at - created).total_seconds()
            except (KeyError, ValueError, TypeError, AttributeError):
                context["complete"] = coverage["complete"] = False
                context["invalid_created_at"] = True
                continue
            if age <= 24 * 60 * 60:
                continue
            observations.append({
                "repo": repo, "number": pull["number"], "url": pull["html_url"],
                "title": pull["title"], "record_type": "pull_request",
                "created_at": pull["created_at"], "age_hours": round(age / 3600, 1),
                "age": f"{age / 3600:.1f} hours", "head_sha": (pull.get("head") or {}).get("sha"),
                "base_branch": (pull.get("base") or {}).get("ref"),
                "reasons": [f"{author.removesuffix('[bot]')}_open_more_than_one_day"],
                "next_action": "Review the PR discussion, changelog, compatibility and current ownership before taking work.",
                "ownership": "not_checked",
            })
        if not observations:
            context["enrollment"] = {"source": "launchplane", "status": "not_read", "reason": "no_old_dependabot_prs"}
            continue
        enrollment: dict[str, Any] = ({"source": "launchplane", "status": "unknown",
                                      "reason": "earlier_enrollment_read_unavailable"}
                                     if enrollment_unavailable else read_next_train_enrollment(repo))
        status = enrollment["status"]
        context["enrollment"] = enrollment
        if status == "not_enrolled":
            continue
        if status == "unknown":
            enrollment_unavailable = True
            context["complete"] = coverage["complete"] = False
        branches = {target["baseBranch"] for target in enrollment.get("targets", [])}
        for observation in observations:
            if status == "enrolled" and observation["base_branch"] not in branches:
                continue
            observation["enrollment"] = status
            (candidates if status == "enrolled" else unverified).append(observation)
    for items in (candidates, unverified):
        items.sort(key=lambda entry: (datetime.fromisoformat(entry["created_at"].replace("Z", "+00:00")), entry["repo"].casefold(), entry["number"]))
    coverage["result_truncated"] = len(candidates) > limit or len(unverified) > limit
    followthrough.sort(key=lambda entry: (entry.get("created_at") or "", entry["repo"].casefold(), entry["number"]))
    return {
        "pr_followthrough": followthrough[:limit], "pr_followthrough_count": len(followthrough),
        "pr_followthrough_context": {"complete": pull_inventory_complete and all(
            row.get("discussion_complete") is True and row.get("state") != "unknown" for row in followthrough),
            "result_truncated": len(followthrough) > limit},
        "dependabot_candidates": candidates[:limit], "dependabot_candidate_count": len(candidates),
        "dependabot_unverified_candidates": unverified[:limit],
        "dependabot_unverified_candidate_count": len(unverified), "dependabot_context": coverage,
    }


def next_output(payload: dict[str, Any], args: argparse.Namespace) -> dict[str, Any]:
    full = getattr(args, "full_output", False)
    return {**(payload if full else github_next_queue.compact_output(payload)),
            "output_detail": "full" if full else "compact"}


def read_next_repository(repo: str) -> dict[str, Any]:
    try:
        return api_json("GET", f"/repos/{repo}", bucket="rest_core", failed_step="next_repository_scope")[1]
    except PlanError as exc:
        next_source_error(exc)
        return {}


def next_repository_exclusion(repository: dict[str, Any], *, include_archived: bool) -> str | None:
    if repository.get("disabled") or not repository_scope.includes_repository(repository, include_archived=include_archived):
        return "archived_or_disabled"
    return "frozen" if repository_scope.is_frozen(repository) else None


def cmd_next(args: argparse.Namespace) -> None:
    DECISION_DISCUSSIONS.clear()
    repo = default_repo(args.repo)
    if github_direction_next.is_direction_repository(repo):
        if getattr(args, "batch_read", False):
            raise PlanError("--batch-read is repository-local; global next already uses its complete repository graph")
        cmd_direction_next(args, repo)
        return
    if any(getattr(args, name, None) is not None for name in ("repo_limit", "repository_issue_limit")):
        raise PlanError("Global discovery options require an OWNER/direction repository")
    args.scan_limit = getattr(args, "scan_limit", None) or NEXT_DEFAULT_SCAN_LIMIT
    config = load_config(repo)
    actor: str | None = None
    milestone_scope: dict[str, Any] | None = None
    issue_query: dict[str, Any] = {
        "state": "open",
        "sort": "created",
        "direction": "asc",
    }
    direction_milestones: list[str] | None = None
    direction_order_source = "explicit_scope" if args.milestone else "milestone_created_at"
    direction_note: str | None = None
    direction_error: str | None = None
    if not args.milestone:
        try:
            direction_text = load_direction(repo)
        except PlanError as exc:
            raise_if_cancelled(exc)
            direction_note = "direction_unavailable"
            direction_error = github_api_core.redact_string(str(exc))
        else:
            if direction_text is not None:
                parsed_titles = direction_milestone_titles(direction_text)
                if parsed_titles:
                    direction_milestones = parsed_titles
                    direction_order_source = f"{repo}:{DIRECTION_FILE}"
                else:
                    direction_note = "direction_milestones_unparsed"
    if args.milestone:
        gh_cmd, expected_actor = milestone_route()
        milestone_result = github_milestone_core.show_milestone(
            repo,
            args.milestone,
            operation=CURRENT_OPERATION,
            actor=None,
            expected_actor=expected_actor,
            gh_cmd=gh_cmd,
        )
        actor = milestone_result.get("actor")
        milestone_scope = milestone_result["milestone"]
        issue_query["milestone"] = milestone_scope["number"]

    repository_metadata = {}
    graph = read_planning_graph(repo, milestone=issue_query.get("milestone"), limit=NEXT_PLAN_INVENTORY_LIMIT + 1, metadata=repository_metadata)
    if graph is not None:
        page_actor, issues = BATCH_READ_CONTEXT["diagnostics"]["actor"], graph
    else:
        page_actor, issues = collect_paged_rest_items(
            f"/repos/{repo}/issues",
            query=issue_query,
            bucket="rest_core",
            step_prefix="next_plan_issues",
            limit=NEXT_PLAN_INVENTORY_LIMIT + 1,
            issue_only=True,
        )
    actor = page_actor or actor
    repository = repository_metadata.get(repo, {})
    if "topics" not in repository:
        repository = read_next_repository(repo) or repository
    if repository:
        repository_metadata[repo] = repository
    exclusion = next_repository_exclusion(repository, include_archived=getattr(args, "include_archived", False))
    source = {"repo": repo, **({"exclusion": exclusion, "complete": True} if exclusion else {})}
    inbound_inventory = (page_actor, issues) if not args.milestone else None
    inventory_truncated = len(issues) > NEXT_PLAN_INVENTORY_LIMIT
    issues = issues[:NEXT_PLAN_INVENTORY_LIMIT]
    if exclusion == "frozen" and inventory_truncated:
        _, incidents = read_planning_inventory(repo, direction="asc", labels=[github_direction_next.LIVE_BREAKAGE_LABEL],
            milestone=issue_query.get("milestone"), limit=NEXT_PLAN_INVENTORY_LIMIT + 1)
        source["complete"] = len(incidents) <= NEXT_PLAN_INVENTORY_LIMIT
        issues = list({item["number"]: item for item in [*issues, *incidents[:NEXT_PLAN_INVENTORY_LIMIT]]}.values())
    inventory_count = len(issues)
    inventory_issues = list(issues)
    agent = github_agent.running_agent(getattr(args, "agent", None))
    eligible_issues: list[dict[str, Any]] = []
    routed_issues: list[dict[str, Any]] = []
    routing_excluded: list[dict[str, Any]] = []
    for issue in issues:
        issue["repo"] = repo
        if exclusion == "archived_or_disabled" or (exclusion == "frozen" and not github_direction_next.is_live_breakage(issue)):
            continue
        eligible_issues.append(issue)
        mismatch = github_agent.exclusion(compact_list_issue(repo, issue), agent)
        if mismatch:
            routing_excluded.append(mismatch)
        else:
            routed_issues.append(issue)
    issues = routed_issues
    rank_next_candidates(issues, direction_milestones=direction_milestones)
    scan_truncated = exclusion != "frozen" and len(issues) > args.scan_limit
    if exclusion != "frozen":
        issues = issues[: args.scan_limit]

    project_actor, focus_by_url, focus_context = next_focus_context(repo, config)
    actor = actor or project_actor
    candidates: list[dict[str, Any]] = []
    excluded: list[dict[str, Any]] = routing_excluded
    dependency_degraded_count = 0
    structured_waits: dict[tuple[str, int], dict[str, Any] | None] = {}
    for issue in issues:
        issue_url = issue.get("html_url") or issue.get("url")
        focus = focus_by_url.get(issue_url) if isinstance(issue_url, str) else None
        static_exclusion = next_static_exclusion(issue, config=config, focus=focus)
        if static_exclusion is not None:
            excluded.append(static_exclusion)
            continue
        relationship_error = None
        relationships = None
        wait = {"version": 1, "state": "review", "evidence": "", "waits": []}
        truncated_relationships: list[str] = []
        try:
            relation_actor, relationships, truncated_relationships = read_next_issue_relationships(
                repo,
                int(issue["number"]),
                issue,
            )
            actor = relation_actor or actor
        except PlanError as exc:
            relationship_error = next_source_error(exc)
        wait_error = None
        comment_limit: int | None = getattr(args, "comment_limit", None)
        comments: list[dict[str, Any]] = []
        discussion_complete = False
        recorded = False
        try:
            if "_graph_comments" in issue:
                comments = issue["_graph_comments"]
            else:
                _, comments = read_planning_connection(repo, issue['number'], "comments", limit=comment_limit + 1 if comment_limit is not None else None)
            discussion_complete = comment_limit is None or len(comments) <= comment_limit
            if not discussion_complete:
                wait_error = "Discussion exceeded the comment read bound"
            else:
                wait, recorded = github_plan_wait.resolve(issue, comments, wait_authors(repo))
        except (ValueError, PlanError) as exc:
            wait_error = next_source_error(exc) if isinstance(exc, PlanError) else str(exc)
        if wait_error is not None:
            wait = {"version": 1, "state": "review", "evidence": wait_error, "waits": []}
        if truncated_relationships:
            relationship_error = (
                f"dependency relationship reads exceeded the per-relationship limit "
                f"of {NEXT_RELATIONSHIP_LIMIT}"
            )
            relationships = None
        structured_waits[(repo.casefold(), int(issue["number"]))] = wait if wait_error is not None or recorded else None
        disposition, evaluated = evaluate_next_plan(
            issue,
            config=config,
            focus=focus,
            relationships=relationships,
            relationship_error=relationship_error,
            structured_wait=wait,
        )
        evaluated["discussion"] = github_direction_next.discussion_snapshot(issue, comments, complete=discussion_complete)
        if wait_error is not None:
            evaluated.update(wait_error=wait_error, wait_evidence_complete=False)
        if relationship_error is not None:
            dependency_degraded_count += 1
            if truncated_relationships:
                evaluated["truncated_relationships"] = truncated_relationships
        triage = evaluated.get("exclusion") == "wait_review_required" and wait_error is None
        (candidates if disposition == "candidate" or triage else excluded).append(evaluated)

    wait_context = next_wait_context(
        inventory_issues if exclusion else issues,
        scan_limit=None if exclusion else args.scan_limit,
        inventory_complete=not inventory_truncated and not scan_truncated,
        structured_waits=structured_waits,
        reference_records=inventory_issues,
        repository_metadata=repository_metadata,
    )
    exclude_landed_candidates(candidates, excluded, wait_context)
    rank_next_candidates(candidates, direction_milestones=direction_milestones)
    if direction_milestones is not None:
        listed = set(direction_milestones)
        for candidate in candidates:
            milestone = candidate.get("milestone")
            if (
                isinstance(milestone, dict)
                and milestone.get("state") == "open"
                and milestone.get("title") not in listed
            ):
                candidate.setdefault("notes", []).append("milestone_unlisted_from_direction")
    try:
        if exclusion == "archived_or_disabled":
            blocking_work_elsewhere, inbound_context = [], {"complete": True, "exclusion": exclusion}
        else:
            inbound_actor, blocking_work_elsewhere, inbound_context = read_next_inbound_blockers(
                repo, scan_limit=args.scan_limit,
                observed_inventory=(page_actor, eligible_issues) if exclusion == "frozen" else inbound_inventory,
            )
            actor = inbound_actor or actor
    except PlanError as exc:
        blocking_work_elsewhere = []
        inbound_context = {"complete": False, "error": next_source_error(exc)}
    notes = [
        "native_blocked_by_relationships_are_authoritative",
        "milestones_are_the_execution_order",
        "closed_plans_are_excluded_by_the_open_issue_source_query",
    ]
    if direction_note:
        notes.append(direction_note)
    if inventory_truncated:
        notes.append("plan_inventory_truncated")
    if scan_truncated:
        notes.append("scan_limit_truncated_prioritized_plans")
        notes.append(f"Checked {len(issues)} of {len(routed_issues)} inventoried plans eligible for this agent. Evaluation stopped early; raise --scan-limit to check more.")
    if not focus_context.get("available"):
        notes.append("project_focus_unavailable")
    if focus_context.get("truncated"):
        notes.append("project_focus_truncated")
    if dependency_degraded_count:
        notes.append("dependency_reads_degraded")
    dependabot = next_dependabot_work([source], scan_limit=args.scan_limit, limit=args.limit, comment_limit=getattr(args, "comment_limit", None))
    queue_context = annotate_next_queue([*candidates, *decision_wait_items(excluded)], args)
    queue_result = project_local_queue(candidates, excluded)
    emit(next_output({
        "ok": True,
        "actor": actor,
        "repo": repo,
        "scope": {
            "kind": "milestone" if milestone_scope else "repository",
            "milestone": milestone_scope,
        },
        "milestone_order": {
            "source": direction_order_source,
            "titles": direction_milestones,
            "fallback_reason": direction_note,
            "error": direction_error,
        },
        "focus_context": focus_context,
        **({"batch_read": BATCH_READ_CONTEXT} if getattr(args, "batch_read", False) else {}),
        "dependency_context": {
            "complete": dependency_degraded_count == 0,
            "degraded_count": dependency_degraded_count,
            "relationship_limit": NEXT_RELATIONSHIP_LIMIT,
        },
        "blocking_work_elsewhere": blocking_work_elsewhere,
        "blocking_work_elsewhere_count": len(blocking_work_elsewhere),
        "blocking_work_elsewhere_context": inbound_context,
        "evaluated": len(issues),
        "truncated": inventory_truncated or scan_truncated,
        "inventory_count": inventory_count,
        "inventory_limit": NEXT_PLAN_INVENTORY_LIMIT,
        **({"discovery_context": {"complete": source["complete"], "repositories": [source]}} if exclusion else {}),
        **queue_result,
        "candidates": queue_result["candidates"][:args.limit],
        "available_candidates": queue_result["available_candidates"][:args.limit],
        "queue_context": queue_context,
        "selection_coverage": github_next_queue.coverage(eligible_issues, [*issues, *routing_excluded], queue_result),
        "stale_wait_report": {key: value for key, value in wait_context.items() if key != "references"},
        "running_agent": agent,
        "notes": notes,
        **dependabot,
    }, args))


def next_pr_acceptance(repo: str, number: int, head: str) -> bool:
    def read() -> bool:
        return github_next_pr.read_acceptance(repo, number, head)
    try:
        return NEXT_READS.observe(f"client_acceptance:{repo.casefold()}#{number}:{head}", read) if NEXT_READS else read()
    except (github_next_reads.ReadDeadline, github_next_reads.CancelledError) as exc:
        if NEXT_READS is not None:
            NEXT_READS.budget_stop("read_budget_exhausted", error=exc)
        raise ValueError("client_acceptance_unavailable") from exc


def next_status_body_time(item: dict[str, Any], trusted: set[str]) -> str | None:
    def read_edit() -> Any:
        owner, name = item["repo"].split("/")
        def read() -> tuple[str, Any]:
            return api_json("POST", "/graphql", bucket="graphql", failed_step="next_status_body_edit",
                payload={"query": github_work_graph.STATUS_BODY_TIME_QUERY,
                         "variables": {"owner": owner, "name": name, "number": item["number"]}},
                is_write=False, repository=item["repo"])
        _, edited = (NEXT_READS.observe(f"graphql:status_body_edit:{item['repo']}#{item['number']}", read)
                     if NEXT_READS is not None else read())
        return edited

    try:
        return github_work_graph.status_body_time(item.get("discussion") or {}, trusted, read_edit)
    except (ValueError, github_next_reads.ReadDeadline) as exc:
        raise PlanError(str(exc)) from exc


def read_queue_ownership(repo: str) -> dict[str, Any]:
    observed: dict[str, Any] = {"complete": False, "coverage": {}}
    try:
        bound = None if NEXT_READS is not None else NEXT_PLAN_INVENTORY_LIMIT
        inventory = NEXT_READS.inventory.get(repo.casefold()) if NEXT_READS is not None else None
        pulls = [row for row in inventory if row.get("pull_request")] if inventory is not None else None

        def graph(reader: github_read.GitHubReader) -> dict[str, Any]:
            return github_work_graph.ownership_inventory(collect_paged_rest_items, repo, limit=bound, reader=reader, pulls=pulls)

        def rest() -> dict[str, Any]:
            return github_work_graph.ownership_inventory(collect_paged_rest_items, repo, limit=bound, pulls=pulls)

        observed.update(planning_read(repo, f"ownership_inventory:{repo.casefold()}", graph, rest))
        if NEXT_READS is not None:
            observed["records"] = [row for rows in NEXT_READS.inventory.values() for row in rows]
        target = pathlib.Path.home() / "Developer" / repo.split("/")[1]
        if target.is_dir() and not (NEXT_READS and NEXT_READS.expired):
            try:
                local = github_plan_claim.local_inventory(repo, 0, cwd=target,
                    **({"deadline_at": NEXT_READS.deadline} if NEXT_READS else {}))
                observed["inventory"].update(local)
                observed["coverage"].update(local_artifacts="read")
            except (ValueError, OSError, subprocess.SubprocessError) as exc:
                observed["coverage"]["local_error"] = str(exc)
    except (github_read.GitHubReadError, github_read.GitHubReadShapeError, github_next_reads.ReadDeadline, ValueError) as exc:
        observed["coverage"]["error"] = next_source_error(plan_read_error(exc))
    except PlanError as exc:
        observed["coverage"]["error"] = next_source_error(exc)
    return observed


def annotate_next_queue(items: list[dict[str, Any]], args: argparse.Namespace, *, parallel: bool = True) -> dict[str, Any]:
    """Read ownership once per repository; project every evaluated current step."""
    if parallel and NEXT_READS is not None and NEXT_READS.workers > 1:
        for item in items:
            seed_decision_discussion(item["repo"], item["number"], item.get("discussion") or {})
        groups: dict[str, list[dict[str, Any]]] = {}
        for item in items:
            groups.setdefault(item["repo"], []).append(item)
        results = NEXT_READS.map(lambda group: annotate_next_queue(group, args, parallel=False), list(groups.values()))
        return {"source": "issue_discussion_and_current_claim_pr_branch_reads", "claim_required": True,
                "all_active_sessions_searched": False,
                "repositories": {repo: value for result in results for repo, value in result["repositories"].items()}}
    evidence: dict[str, dict[str, Any]] = {}
    comment_limit = getattr(args, "comment_limit", None)
    # Prepare canonical discussions before batching one native observation per
    # repository. Only this invocation shares it; the next read starts afresh.
    for item in items:
        if item.get("queue") or item.get("discussion"):
            continue
        try:
            _, raw = get_issue(str(item["number"]), item["repo"], graphql=True)
            if raw.get("_graph_comments_complete"):
                comments = raw["_graph_comments"][: comment_limit + 1 if comment_limit is not None else None]
            else:
                _, comments = read_planning_connection(item['repo'], item['number'], "comments", limit=comment_limit + 1 if comment_limit is not None else None)
            item["discussion"] = github_direction_next.discussion_snapshot(raw, comments[:comment_limit], complete=comment_limit is None or len(comments) <= comment_limit)
        except PlanError as exc:
            item["queue"] = {"state": "review", "reason": "incomplete_discussion", "detail": next_source_error(exc)}
    for item in items:
        seed_decision_discussion(item["repo"], item["number"], item.get("discussion") or {})
    for item in items:
        if item.get("queue"):
            continue
        repo = item["repo"]
        trusted = {login.casefold() for login in wait_authors(repo)}
        if repo not in evidence:
            evidence[repo] = read_queue_ownership(repo)
        complete = (item.get("discussion") or {}).get("complete")
        if isinstance(complete, bool) and complete:
            try:
                body_time = next_status_body_time(item, trusted)
                if body_time is not None:
                    item["discussion"]["body_recorded_at"] = body_time
            except PlanError as exc:
                detail = next_source_error(exc)
                item["queue"] = {**github_next_queue.classify(item, evidence[repo], trusted=trusted, status_known=False, acceptance_reader=next_pr_acceptance),
                                 "detail": detail}
                continue
        item["queue"] = github_next_queue.classify(item, evidence[repo], trusted=trusted, acceptance_reader=next_pr_acceptance,
                                                  decision_reader=recorded_wait_decisions)
    return {"source": "issue_discussion_and_current_claim_pr_branch_reads", "claim_required": True,
            "all_active_sessions_searched": False,
            "repositories": {repo: {"complete": value["complete"], **value["coverage"]} for repo, value in evidence.items()}}


def decision_wait_items(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [item for item in items if str(item.get("state", "")).casefold() == "open"
            and question_evidence_urls(item.get("structured_wait") or (item.get("derived") or {}).get("structured_wait") or {})]


def session_actor_items(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    selected = []
    for item in items:
        if str(item.get("state", "")).casefold() != "open":
            continue
        discussion = item.get("discussion") or {}
        trusted = {login.casefold() for login in wait_authors(item["repo"])}
        status = github_next_queue.current_status(discussion, trusted, body_recorded_at=discussion.get("body_recorded_at"))
        try:
            actor = github_plan_next_actor.read(status) or ""
        except ValueError:
            continue
        if actor.startswith("agent:") and github_plan_claim.NATIVE_SESSION_ID.fullmatch(actor[6:]):
            selected.append(item)
    return selected


def project_local_queue(candidates: list[dict[str, Any]], excluded: list[dict[str, Any]]) -> dict[str, Any]:
    reconciliations = [item for item in excluded if (item.get("queue") or {}).get("reason") == "recorded_decision_requires_reconciliation"]
    candidates = [*candidates, *reconciliations]
    excluded = [item for item in excluded if item not in reconciliations]
    groups: dict[str, Any] = {"candidates": [], "available_candidates": [], "underway": [], "verification_only": [], "scope_review": [], "needs_status": [], "waiting": [], "excluded": list(excluded)}
    for item in candidates:
        state = (item.get("queue") or {}).get("state", "review")
        if state == "needs_status" or (state == "review" and (item.get("queue") or {}).get("wait_review_required")):
            groups["needs_status"].append(item)
        elif state == "underway":
            groups[state].append(item)
        elif state == "waiting":
            if item["queue"].get("reason") == "recorded_next_actor":
                groups["waiting"].append(github_direction_next.actor_wait_record(item))
            else:
                groups["excluded"].append({**item, "exclusion": "recorded_wait"})
        else:
            row = {**item, "availability": "available" if state == "available" else "needs_review"}
            groups["candidates"].append(row)
            if row["availability"] == "available":
                groups["available_candidates"].append(row)
    for field, count in (("candidates", "candidate_count"), ("available_candidates", "available_candidate_count"),
                         ("underway", "underway_count"), ("verification_only", "verification_only_count"), ("scope_review", "scope_review_count"), ("needs_status", "needs_status_count"), ("waiting", "waiting_count")):
        groups[count] = len(groups[field])
    groups["review_required_count"] = len(groups["candidates"]) - len(groups["available_candidates"])
    return groups


def next_source_error(exc: PlanError) -> str:
    # An App-installation refusal is unread coverage, just like a denied or
    # missing record. Never switch actor to complete an optional selection read.
    # Credential rejection, quota and provider failures retain their stop policy.
    if isinstance(exc, ClassifiedPlanError):
        raise exc
    metadata = exc.api_result or {}
    effective_deadline = metadata.get("effective_deadline")
    budget_refusal = (NEXT_READS is not None and exc.failure and exc.failure.cause == "deadline_exceeded" and (
        NEXT_READS.expired or (metadata.get("retry_exhausted_reason") == "deadline_exceeded"
            and type(effective_deadline) in {int, float} and NEXT_READS.deadline is not None
            and effective_deadline == NEXT_READS.deadline)))
    if NEXT_READS is not None and (isinstance(exc.__cause__, github_next_reads.ReadDeadline) or budget_refusal):
        NEXT_READS.budget_stop(exc.failure.cause if exc.failure else "read_budget_exhausted",
                              error=exc.__cause__ or exc, retry_at=metadata.get("retry_at"))
        return "global next read deadline prevents this evidence read"
    if isinstance(exc.__cause__, github_read.GitHubReadShapeError):
        return github_api_core.redact_string(str(exc))
    if exc.failure is not None and exc.failure.cause not in {"permission_denied", "not_found", "identity_refused"}:
        raise exc
    return github_api_core.redact_string(str(exc))


def read_next_parent(repo: str, number: int) -> dict[str, Any] | None:
    if NEXT_READS is not None:
        path = github_work_graph.issue_path(repo, number)
        pending = NEXT_READS.observation(path)
        if pending is not None and pending.done() and not pending.cancelled() and pending.exception() is None:
            _, observed = api_json("GET", path, bucket="rest_core", failed_step="next_parent_observation")
            if "parent" in observed:
                return observed["parent"]

    def rest() -> dict[str, Any] | None:
        try:
            return api_json("GET", f"/repos/{repo}/issues/{number}/parent", bucket="rest_core", failed_step="next_parent_issue")[1]
        except PlanError as exc:
            if (exc.api_result or {}).get("status") == 404:
                return None
            raise

    def graph(reader: github_read.GitHubReader) -> dict[str, Any] | None:
        rows = github_plan_graph.issue_connection(reader, repo, number, "parent")
        return rows[0] if rows else None

    parent = planning_read(repo, f"planning_parent:{repo.casefold()}#{number}", graph, rest)
    if parent is None:
        return None
    ref = compact_relationship_issue(parent, "parent")
    return {**parent, "repo": ref["repo"]}


def discover_direction_work(
    repo: str, args: argparse.Namespace,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Inventory the current actor's owner repositories, including non-plan issues.

    No name/label heuristic can decide product vs tooling or override an owner
    hold. Return merged direction and explicit source coverage for that review.
    """
    repo_limit = getattr(args, "repo_limit", None)
    issue_limit = getattr(args, "repository_issue_limit", None)
    coverage: dict[str, Any] = {
        "owner": repo.split("/")[0], "repository_limit": repo_limit,
        "issue_limit_per_repository": issue_limit, "repositories": [],
        "complete": True, "inventory_truncated": False,
        "scope": "repositories accessible to the configured actor; owner repositories only",
        "outside_scope": ["repositories not accessible to this actor", "closed records", "active session inventory"],
    }
    try:
        repositories, repository_coverage = github_work_graph.repository_inventory(collect_paged_rest_items,
            installed=github_identity.github_app_config() is not None, limit=repo_limit)
    except PlanError as inventory_error:
        coverage.update(complete=False, error=next_source_error(inventory_error), inventory_count=None)
        return [], coverage
    coverage.update(repository_coverage)

    def read_repository(repository: dict[str, Any]) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        name = repository.get("full_name")
        source: dict[str, Any] = {"repo": name, "complete": True}
        if not isinstance(name, str) or not re.fullmatch(r"[\w.-]+/[\w.-]+", name):
            return {**source, "complete": False, "exclusion": "invalid_repository_inventory_entry"}, []
        if name.split("/")[0].casefold() != coverage["owner"].casefold():
            return {**source, "exclusion": "other_owner"}, []
        exclusion = next_repository_exclusion(repository, include_archived=getattr(args, "include_archived", False))
        if exclusion == "archived_or_disabled":
            return {**source, "exclusion": exclusion}, []
        issue_label = None
        if exclusion == "frozen":
            source["exclusion"] = exclusion
            issue_label = github_direction_next.LIVE_BREAKAGE_LABEL
        try:
            if not issue_label:
                source["direction"] = load_direction(name)
            reader = next_graph_reader(name)
            if reader is not None:
                listed = github_next_inventory.read_repository(reader, name, issue_label=issue_label)
            else:
                listed = []
                if repository.get("has_issues") is not False:
                    _, listed = collect_paged_rest_items(f"/repos/{name}/issues",
                        query={"state": "open", "sort": "created", "direction": "asc", **({"labels": issue_label} if issue_label else {})},
                        bucket="rest_core", step_prefix="next_discovered_issues", issue_only=bool(issue_label))
                if not issue_label and (any(item.get("pull_request") for item in listed) or repository.get("has_issues") is False):
                    _, pulls = collect_paged_rest_items(f"/repos/{name}/pulls",
                        query={"state": "open", "sort": "created", "direction": "asc"},
                        bucket="rest_core", step_prefix="next_discovered_pulls")
                    listed = [item for item in listed if not item.get("pull_request")]
                    listed.extend({**pull, "pull_request": {"url": pull["html_url"]}} for pull in pulls)
                for record in listed:
                    _, record_comments = collect_paged_rest_items(f"/repos/{name}/issues/{record['number']}/comments",
                        query={}, bucket="rest_core", step_prefix="next_inventory_comments")
                    record.update(_graph_comments=record_comments, _graph_comments_complete=True)
            issues = [item for item in listed if not item.get("pull_request")]
            pulls = [item for item in listed if item.get("pull_request")]
            truncated = issue_limit is not None and len(issues) > issue_limit
            limited_issues = sorted(issues, key=lambda item: str(item.get("updated_at") or ""), reverse=True)[:issue_limit] if issue_limit is not None else issues
            issues = list({item["number"]: item for item in [*limited_issues,
                *(item for item in issues if github_direction_next.is_live_breakage(item))]}.values())
            listed = [{**item, "repo": name} for item in [*issues, *pulls]]
            source.update(issue_count=len(issues), pull_request_count=len(pulls), truncated=truncated, complete=not truncated)
            if NEXT_READS is not None:
                NEXT_READS.inventory[name.casefold()] = listed
                for item in listed:
                    github_work_graph.publish_issue_pages(NEXT_READS, item, EXPECTED_ACTOR)
                    NEXT_READS.publish(github_work_graph.issue_path(name, int(item["number"])), (EXPECTED_ACTOR, item))
                query = {"state": "open", "sort": "created", "direction": "asc"}
                for offset in range(0, len(pulls) + 1, 100):
                    path = path_with_query(f"/repos/{name}/pulls", {**query, "per_page": 100, "page": offset // 100 + 1})
                    NEXT_READS.publish(path, (EXPECTED_ACTOR, pulls[offset:offset + 100]))
            return source, listed
        except (PlanError, github_read.GitHubReadError, github_read.GitHubReadShapeError,
                github_next_reads.ReadDeadline, ValueError, KeyError, TypeError, AttributeError) as exc:
            error = exc if isinstance(exc, PlanError) else plan_read_error(exc)
            return {**source, "complete": False, "error": next_source_error(error)}, []

    ordered_repositories = sorted(repositories, key=lambda item: str(item.get("full_name", "")).casefold())
    results = NEXT_READS.map(read_repository, ordered_repositories) if NEXT_READS else list(map(read_repository, ordered_repositories))
    ordered = []
    for source_context, repository_records in results:
        coverage["repositories"].append(source_context)
        coverage["complete"] &= source_context["complete"]
        ordered.extend(repository_records)
    coverage.update(issue_inventory_count=sum(not item.get("pull_request") for item in ordered),
                    pull_request_inventory_count=sum(bool(item.get("pull_request")) for item in ordered))
    return ordered, coverage


def repository_direction_milestones(source: dict[str, Any]) -> list[str] | None:
    """Keep absent/empty waypoints distinct from an unread or unparsed source."""
    if source.get("error") or "direction" not in source:
        return None
    text = source.get("direction")
    if text is None:
        return []
    titles = direction_milestone_titles(text)
    if not re.search(r"(?m)^##\s+Milestones\s*$", text):
        return None
    if not titles and section_map(text).get("Milestones", "").strip():
        return None
    return titles


def exclude_landed_candidates(candidates: list[dict[str, Any]], excluded: list[dict[str, Any]],
                              report: dict[str, Any]) -> None:
    checked = {(row["repo"].casefold(), row["number"]) for row in report["checked_issues"]}
    unread = {(row["repo"].casefold(), row["number"]) for row in report["unavailable"]}
    active = {(row["repo"].casefold(), row["number"]): row for row in report["items"]
              if "completion_proven" in row}
    for entry in list(candidates):
        key = (entry["repo"].casefold(), entry["number"])
        entry.pop("post_merge_evidence_complete", None)
        if key in unread or key not in checked:
            entry["post_merge_evidence_complete"] = False
        evidence = active.get(key)
        if evidence:
            entry["post_merge_evidence"] = evidence
        if evidence and evidence.get("selection_exclusion"):
            candidates.remove(entry)
            excluded.append({**entry, "exclusion": "landed_status_needs_reconciliation",
                             "post_merge_evidence": evidence})


def next_wait_context(
    issues: list[dict[str, Any]],
    *,
    scan_limit: int | None,
    inventory_complete: bool,
    reference_repositories: set[str] | None = None,
    structured_waits: dict[tuple[str, int], dict[str, Any] | None] | None = None,
    reference_records: list[dict[str, Any]] | None = None,
    repository_metadata: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Reuse the direction audit's stale report within the already-read scope."""
    root = str(pathlib.Path(__file__).resolve().parents[3])
    if root not in sys.path:
        sys.path.insert(0, root)
    from skills.direction.scripts import direction_audit

    cache: dict[str, Any] = {}

    def remember(row: dict[str, Any]) -> None:
        if "body" not in row or "labels" not in row:
            return
        base = github_work_graph.issue_path(row["repo"], row["number"])
        cache[base] = copy.deepcopy(row)
        if row.get("pull_request") and "merged_at" in row and "base" in row:
            cache[base.replace("/issues/", "/pulls/")] = cache[base]
        cache.update(github_work_graph.complete_issue_pages(row))
        if "topics" in (row.get("_graph_repository") or {}):
            cache[github_next_reads.observation_key(f"/repos/{row['repo']}")] = row["_graph_repository"]

    for record in reference_records or []:
        remember(record)
    for name, metadata in (repository_metadata or {}).items():
        cache[github_next_reads.observation_key(f"/repos/{name}")] = metadata
    read_paths: set[str] = set()
    fetch_lock = threading.Lock()
    unavailable: list[dict[str, Any]] = []
    unresolved: list[dict[str, Any]] = []
    failures: dict[str, direction_audit.AuditError] = {}
    budget = max(1, scan_limit) * 5 if scan_limit is not None else None

    def fetch(argv: list[str]) -> Any:
        path = github_next_reads.observation_key("/" + argv[1].lstrip("/"))
        with fetch_lock:
            if path not in read_paths:
                if budget is not None and len(read_paths) >= budget:
                    raise direction_audit.AuditError("wait read limit reached")
                read_paths.add(path)
        if path not in cache:
            try:
                match = re.fullmatch(r"/repos/([\w.-]+/[\w.-]+)/(?:issues|pulls)/([1-9]\d*)", path)
                parsed = urllib.parse.urlsplit(path)
                connection = re.fullmatch(
                    r"/repos/([\w.-]+/[\w.-]+)/issues/([1-9]\d*)/(comments|sub_issues|dependencies/(?:blocked_by|blocking))",
                    parsed.path,
                )
                query = urllib.parse.parse_qs(parsed.query, keep_blank_values=True)
                try:
                    page, size = int(query.get("page", ["1"])[0]), int(query.get("per_page", ["100"])[0])
                    supported_page = (
                        page > 0
                        and 0 < size <= 100
                        and set(query) <= {"page", "per_page"}
                        and all(len(values) == 1 for values in query.values())
                    )
                except ValueError:
                    page, size, supported_page = 0, 0, False
                if match and next_graph_reader(match[1]) is not None:
                    _, row = get_issue(match[2], match[1], graphql=True)
                    remember(row)
                    cache[path] = row
                elif connection and supported_page and next_graph_reader(connection[1]) is not None:
                    connection_field = {
                        "comments": "comments",
                        "sub_issues": "subIssues",
                        "dependencies/blocked_by": "blockedBy",
                        "dependencies/blocking": "blocking",
                    }[connection[3]]
                    _, rows = read_planning_connection(connection[1], int(connection[2]), connection_field, limit=page * size)
                    cache[path] = rows[(page - 1) * size : page * size]
                else:
                    _, cache[path] = api_json("GET", path, bucket="rest_core", failed_step="next_wait_evidence")
            except PlanError as exc:
                # Unavailable records, including App-installation refusals,
                # degrade coverage through the same policy as other next reads.
                detail = next_source_error(exc)
                missing = exc.failure is not None and exc.failure.cause == "not_found"
                cache[path] = (direction_audit.ReferenceNotFound if missing else direction_audit.AuditError)(detail)
        if isinstance(cache[path], direction_audit.AuditError):
            raise cache[path]
        return cache[path]

    known_repos = {item["repo"] for item in issues} | (reference_repositories or set())
    known_waits = structured_waits or {}
    unique = {(item["repo"].casefold(), item["number"]): {
        **item, **({"structured_wait": known_waits[(item["repo"].casefold(), item["number"])]}
                  if (item["repo"].casefold(), item["number"]) in known_waits else {})}
        for item in issues}
    groups: dict[str, list[dict[str, Any]]] = {}
    selected = list(unique.values())[:scan_limit]
    for item in selected:
        groups.setdefault(item["repo"], []).append(item)
    reports: list[dict[str, Any]] = []
    asks: list[dict[str, Any]] = []
    complete = inventory_complete and (scan_limit is None or len(unique) <= scan_limit)
    references: dict[str, dict[str, Any]] = {}
    checked = 0
    repositories = {}
    frozen_issues = []
    checked_issue_refs = []
    def read_report(group: tuple[str, list[dict[str, Any]]]) -> tuple[str, dict[str, Any]]:
        repo, items = group
        return repo, direction_audit.stale_wait_report(items, repo, fetch=fetch, inventory_complete=complete, read_waits=True)
    if (NEXT_READS and NEXT_READS.workers > 1
            and all(len(items) <= direction_audit.MAX_PAGES * 100 for items in groups.values())):
        # One large repository must not serialize the whole wait-evidence pass.
        # Keep the existing report/classifier and its shared bounded fetch cache.
        group_reports: dict[str, dict[str, Any]] = {}
        individual = [(repo, [item]) for repo, items in groups.items() for item in items]
        for repo, report in NEXT_READS.map(read_report, individual):
            if repo not in group_reports:
                group_reports[repo] = report
                continue
            combined = group_reports[repo]
            combined["complete"] &= report["complete"]
            combined["checked"] += report["checked"]
            for field in ("items", "asks", "checked_issues", "frozen_issues"):
                combined[field].extend(report[field])
            for field in ("unavailable", "unresolved_references"):
                for error in report[field]:
                    if error not in combined[field]:
                        combined[field].append(error)
    else:
        group_reports = dict(read_report(group) for group in groups.items())
    reference_paths = list(dict.fromkeys(
        f"repos/{reference['repo']}/issues/{reference['number']}"
        for repo, items in groups.items()
        for item in items if str(item.get("state", "")).casefold() == "open"
        and not github_direction_next.is_frozen_work(item, group_reports[repo]["repository"])
        for row in github_direction_next.waiting_records(
            {**compact_list_issue(repo, item), "plan_status": next_plan_status(item, {}),
             **({"structured_wait": known_waits[(repo.casefold(), item["number"])]}
                if (repo.casefold(), item["number"]) in known_waits else {})},
            section_map(item.get("body") or "").get("Current Status", ""), reference_repositories=known_repos)
        for reference in row["references"]))
    def read_reference(path: str) -> None:
        try:
            fetch(["api", path])
        except direction_audit.AuditError:
            pass  # The normal projection below retains each unread reference.
    if NEXT_READS:
        NEXT_READS.map(read_reference, reference_paths)
    for repo, items in groups.items():
        report = group_reports[repo]
        reports.extend({**row, "repo": repo} for row in report["items"])
        asks.extend({**ask, "repo": repo} for ask in report["asks"])
        for row in report["unavailable"]:
            if row["source"] == "repository":
                unavailable.extend({**row, "repo": repo, "number": item["number"]} for item in items)
            else:
                unavailable.append({**row, "repo": repo})
        unresolved.extend({**row, "repo": repo} for row in report["unresolved_references"])
        checked += report["checked"]
        checked_issue_refs.extend({"repo": repo, "number": number} for number in report["checked_issues"])
        complete &= report["complete"]
        repositories[repo] = report["repository"]
        frozen_issues.extend({**row, "repo": repo} for row in report["frozen_issues"])
        for item in items:
            if str(item.get("state", "")).casefold() != "open" or github_direction_next.is_frozen_work(item, report["repository"]):
                continue
            status = section_map(item.get("body") or "").get("Current Status", "")
            own = {**compact_list_issue(repo, item), "plan_status": next_plan_status(item, {})}
            wait = (structured_waits or {}).get((repo.casefold(), item["number"]))
            if wait is not None:
                own["structured_wait"] = wait
            for row in github_direction_next.waiting_records(own, status, reference_repositories=known_repos):
                for reference in row["references"]:
                    url = reference["url"]
                    stored = {key: value for key, value in reference.items() if key != "bare"}
                    if url not in references:
                        try:
                            target = fetch(["api", f"repos/{reference['repo']}/issues/{reference['number']}"])
                            state = target.get("state") if isinstance(target, dict) else None
                            if state not in {"open", "closed"}:
                                raise direction_audit.AuditError("unknown wait reference state")
                            references[url] = {**stored, "state": state, "closed_at": target.get("closed_at"),
                                               "state_reason": target.get("state_reason")}
                        except direction_audit.AuditError as exc:
                            references[url] = {**stored, "state": "unknown"}
                            failures[url] = exc
                    if url not in failures:
                        continue
                    # The read is shared; whether it leaves this issue unread depends on how it was written.
                    if direction_audit.bare_reference_missing(failures[url], not reference.get("bare")):
                        # Absent here, so read; the wait stays pending on its unknown state.
                        gap = {"repo": repo, "number": item["number"], "source": "wait_reference",
                               "reason": "unresolved_reference", "reference": f"#{reference['number']}"}
                        if gap not in unresolved:
                            unresolved.append(gap)
                        continue
                    gap = {"repo": repo, "number": item["number"], "source": "wait_reference", "url": url, "reason": "unavailable"}
                    if gap not in unavailable:
                        unavailable.append(gap)
                    complete = False
    return {"read_only": True, "complete": complete, "checked": checked, "items": reports,
            "repositories": repositories, "frozen_issues": frozen_issues,
            "asks": asks, "unavailable": unavailable, "unresolved_references": unresolved, "references": references,
            "inventory_complete": inventory_complete, "scope": "evaluated_global_next_issues",
            "read_limit": budget, "read_count": len(read_paths),
            "checked_issues": checked_issue_refs}


def cmd_direction_next(args: argparse.Namespace, repo: str) -> None:
    global NEXT_READS
    try:
        with github_next_reads.NextReads(workers=getattr(args, "read_workers", 1),
                                         seconds=getattr(args, "time_budget", 0)) as reads:
            NEXT_READS = reads
            direction_next(args, repo)
    finally:
        NEXT_READS = None


class PlanningGraphReader(github_read.GitHubReader):
    def graphql_json(self, query: str, variables: dict[str, Any], *, step: str, **kwargs: Any) -> github_api_core.ApiResult:
        if NEXT_READS is None:
            result = super().graphql_json(query, variables, step=step, **kwargs)
            record_retry_fields(result)
            return result
        read = super().graphql_json
        policy = kwargs.get("retry_policy") or github_api_core.default_retry_policy()
        bounded = replace(policy, max_wait_seconds=min(30, policy.max_wait_seconds))
        deadline = min(self.deadline_at or float("inf"), kwargs.get("deadline_at") or float("inf"),
                       time.time() + bounded.max_wait_seconds)
        if NEXT_READS is not None and NEXT_READS.deadline is not None:
            reserved = NEXT_READS.deadline - NEXT_READS.final_evidence_reserve
            if time.time() >= reserved:
                raise github_next_reads.ReadDeadline("Global next reserved its remaining evidence budget")
            deadline = min(deadline, reserved)

        def fetch() -> github_api_core.ApiResult:
            result = read(query, variables, step=step, **{**kwargs, "retry_policy": bounded, "deadline_at": deadline})
            record_retry_fields(result)
            if (
                result.failure is not None
                and result.failure.cause == "deadline_exceeded"
                and (not github_read.graphql_rest_recovery_allowed(result) or NEXT_READS is not None and NEXT_READS.expired)
            ):
                raise github_next_reads.ReadDeadline("Work graph read reached its bounded deadline")
            return result

        return NEXT_READS.request(fetch) if NEXT_READS is not None else fetch()


def next_graph_reader(repo: str | None) -> github_read.GitHubReader | None:
    if (not EXPECTED_ACTOR or not BOT_GH.exists() or os.environ.get("GH_PLAN_SKIP_BOT") == "1"
            or os.environ.get("GH_PLAN_ALLOW_ACTIVE_FIRST") == "1" or github_identity.active_auth_fallback_allowed()
            or github_identity.own_user_opted_in()):
        return None
    return PlanningGraphReader(gh_cmd=str(BOT_GH), expected_actor=EXPECTED_ACTOR, actor=EXPECTED_ACTOR,
        operation=CURRENT_OPERATION, strict_actor=True, repository=repo,
        deadline_at=NEXT_READS.deadline if NEXT_READS else time.time() + github_api_core.remaining_retry_timeout_seconds(),
        retry_runtime=NEXT_READS.retry_runtime if NEXT_READS else None)


def next_live_breakage(repo: str, args: argparse.Namespace,
                      reader: github_read.GitHubReader | None = None) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    def read(*values: Any, **kwargs: Any) -> tuple[str, list[dict[str, Any]]]:
        try:
            return collect_paged_rest_items(*values, **kwargs)
        except PlanError as exc:
            raise ValueError(next_source_error(exc)) from exc

    try:
        return github_work_graph.live_breakage_inventory(read, owner=repo.split("/", 1)[0],
            installed=github_identity.github_app_config() is not None,
            repo_limit=getattr(args, "repo_limit", None) or 100, issue_limit=NEXT_PLAN_INVENTORY_LIMIT,
            include_archived=getattr(args, "include_archived", False), map_reads=NEXT_READS.map if NEXT_READS else None,
            reader=reader)
    except (github_read.GitHubReadError, github_read.GitHubReadShapeError, github_next_reads.ReadDeadline) as exc:
        return [], {"complete": False, "error": next_source_error(plan_read_error(exc))}


def direction_next(args: argparse.Namespace, repo: str) -> None:
    assert NEXT_READS is not None
    NEXT_READS.start_phase("direction_context")
    direction_text = load_direction(repo)
    titles = direction_milestone_titles(direction_text or "")
    if direction_text is None or not re.search(r"(?m)^##\s+Milestones\s*$", direction_text):
        raise PlanError(f"Global next needs the ordered milestones in {repo}/{DIRECTION_FILE}")
    if not titles and section_map(direction_text).get("Milestones", "").strip():
        raise PlanError(f"Could not parse the nonempty Milestones section in {repo}/{DIRECTION_FILE}")
    gh_cmd, expected_actor = milestone_route()
    milestone_result = github_milestone_core.list_milestones(
        repo, state="all", limit=NEXT_PLAN_INVENTORY_LIMIT + 1,
        operation=CURRENT_OPERATION, actor=None, expected_actor=expected_actor, gh_cmd=gh_cmd,
    )
    record_retry_metadata(milestone_result)
    milestone_inventory = milestone_result["milestones"]
    milestones_truncated = len(milestone_inventory) > NEXT_PLAN_INVENTORY_LIMIT
    completed_titles = [
        milestone["title"] for milestone in milestone_inventory[:NEXT_PLAN_INVENTORY_LIMIT]
        if milestone.get("state") == "closed"
    ]
    scope = None
    wait_titles = list(titles)
    if args.milestone:
        result = github_milestone_core.show_milestone(
            repo, args.milestone, operation=CURRENT_OPERATION,
            actor=None, expected_actor=expected_actor, gh_cmd=gh_cmd,
        )
        record_retry_metadata(result)
        scope = result["milestone"]
        if scope["title"] not in titles:
            raise PlanError("The selected milestone is not listed in the owner's direction")
        titles = [scope["title"]]
    load_config(repo)
    graph_readers: dict[str, github_read.GitHubReader | None] = {}

    def graph_reader(issue_repo: str) -> github_read.GitHubReader | None:
        if issue_repo not in graph_readers:
            graph_readers[issue_repo] = next_graph_reader(issue_repo)
        return graph_readers[issue_repo]

    def unread(code: str, message: str, *, action: str = "review_partial_coverage",
               track_sources: dict[str, list[dict[str, Any]]] | None = None, **read_context: Any) -> NoReturn:
        summary = github_direction_next.milestone_summary(titles, completed=completed_titles,
            candidates=[], graph_waits=[], track_next_actions=track_sources or {}, graph_complete=False)
        if CURRENT_RETRY_FIELDS.get("recommended_next_action") in {None, "none", "inspect_last_failure"}:
            CURRENT_RETRY_FIELDS["recommended_next_action"] = action
        raise ClassifiedPlanError(code, message, payload={"milestone_summary": summary,
            "recommended_next_action": CURRENT_RETRY_FIELDS["recommended_next_action"], **read_context})

    NEXT_READS.start_phase("repository_inventory")
    complete_inventory, inventory_context = discover_direction_work(repo, args) if scope is None else (
        [], {"complete": False, "exclusion": "explicit_milestone_scope"})
    frozen_repositories = {source["repo"].casefold(): source.get("exclusion") == "frozen"
                           for source in inventory_context.get("repositories", []) if isinstance(source.get("repo"), str)}
    NEXT_READS.start_phase("live_breakage_inventory")
    if NEXT_READS.inventory:
        incident_inventory = [item for item in complete_inventory if not item.get("pull_request") and github_direction_next.is_live_breakage(item)]
        live_breakage_context = {"complete": inventory_context["complete"], "source": "complete_repository_inventory",
                                 "repositories": inventory_context.get("repositories", [])}
    else:
        incident_inventory, live_breakage_context = next_live_breakage(repo, args, graph_reader(repo)) if scope is None else (
            [], {"complete": True, "exclusion": "explicit_milestone_scope"})
    if not live_breakage_context["complete"] and not NEXT_READS.inventory:
        unread("live_breakage_unread", "Live-breakage inventory is unread or partial; priority cannot be established",
               action=live_breakage_context.get("recommended_next_action", "review_partial_coverage"),
               live_breakage_context=live_breakage_context)
    NEXT_READS.start_phase("track_inventory")
    scope_number = (scope or {}).get("number")
    try:
        if repo.casefold() in NEXT_READS.inventory:
            root_issues = [item for item in NEXT_READS.inventory[repo.casefold()] if not item.get("pull_request")
                           and (scope_number is None or (item.get("milestone") or {}).get("number") == scope_number)]
            root_inventory = github_work_graph.TrackInventory(EXPECTED_ACTOR, root_issues,
                {(item["repo"].casefold(), item["number"]): item for item in complete_inventory if not item.get("pull_request")}, next((source.get("complete") is True for source in inventory_context.get("repositories", []) if source.get("repo", "").casefold() == repo.casefold()), False))
        else:
            root_inventory = github_work_graph.track_inventory(graph_reader(repo), collect_paged_rest_items, repo,
                limit=NEXT_PLAN_INVENTORY_LIMIT, milestone=scope_number)
    except (github_read.GitHubReadError, github_read.GitHubReadShapeError, github_next_reads.ReadDeadline,
            ValueError, KeyError, TypeError, AttributeError) as exc:
        detail = next_source_error(plan_read_error(exc))
        unread("work_graph_unread", "Track inventory is unread; milestones are unknown", detail=detail)
    actor, issues, seeds = root_inventory.actor, root_inventory.issues, root_inventory.seeds
    inventory_truncated = not root_inventory.complete
    graph_inventory_complete = root_inventory.complete
    if NEXT_READS.expired and repo.casefold() not in NEXT_READS.inventory:
        unread("work_graph_unread", "Track graph is unread within the deadline; milestones are unknown")
    for item in incident_inventory:
        if "body" in item and "labels" in item:
            seeds.setdefault((item["repo"].casefold(), item["number"]), item)
    client_records: dict[str, dict[str, Any]] = {}
    client_bot_logins = github_identity.configured_bot_logins()
    contexts: dict[str, tuple[dict[str, Any], dict[str, str]]] = {}
    focus_contexts: dict[str, dict[str, Any]] = {}
    nodes: dict[tuple[str, int], dict[str, Any]] = {}
    structured_waits: dict[tuple[str, int], dict[str, Any] | None] = {}
    parents: dict[tuple[str, int], dict[str, Any] | None] = {}
    context_lock = threading.Lock()
    context_locks: dict[str, Any] = {}
    graph_read_ahead: set[tuple[str, int]] = set()

    def graph_comments(issue_repo: str, number: int, rows_to_read: int | None) -> tuple[list[dict[str, Any]], bool]:
        rows = read_planning_connection(issue_repo, number, "comments", limit=rows_to_read)[1]
        return rows, rows_to_read is None or len(rows) < rows_to_read

    def graph_relationships(issue_repo: str, number: int, raw: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
        nonlocal actor
        relation_actor, relations, truncated = read_next_issue_relationships(issue_repo, number, raw)
        actor = relation_actor or actor
        return relations, truncated

    def graph_wait(raw: dict[str, Any], comments: list[dict[str, Any]], issue_repo: str) -> dict[str, Any] | None:
        try:
            wait, recorded = github_plan_wait.resolve(raw, comments, wait_authors(issue_repo))
            structured_waits[(issue_repo.casefold(), int(raw["number"]))] = wait if recorded else None
            return wait
        except PlanError as exc:
            if exc.failure is not None:
                raise
            return None

    def load_node(issue_repo: str, number: int) -> dict[str, Any]:
        nonlocal actor
        key = (issue_repo.casefold(), number)
        if key in nodes:
            return nodes[key]
        raw_issue = seeds.get(key)
        try:
            path = github_work_graph.issue_path(issue_repo, number)
            if NEXT_READS.observation(path) is not None:
                issue_actor, raw_issue = api_json("GET", path, bucket="rest_core", failed_step="next_issue_observation")
                actor = issue_actor or actor
            elif raw_issue is None or "body" not in raw_issue or "labels" not in raw_issue:
                issue_actor, raw_issue = get_issue(str(number), issue_repo, graphql=True)
                actor = issue_actor or actor
            source_issue: dict[str, Any] = {**raw_issue, "repo": issue_repo}
            seeds[key] = source_issue
            context_key = issue_repo.casefold()
            with context_lock:
                repo_lock = context_locks.setdefault(context_key, threading.Lock())
            with repo_lock:
                if context_key not in contexts:
                    target_config = load_config(issue_repo)
                    focus_actor, focus_values, focus_context = next_focus_context(issue_repo, target_config)
                    actor = focus_actor or actor
                    contexts[context_key] = (target_config, focus_values)
                    focus_contexts[issue_repo] = focus_context
            target_config, focus_values = contexts[context_key]
            focus = focus_values.get(source_issue.get("html_url") or source_issue.get("url") or "")
            return github_work_graph.read_direction_node(source_issue, config=target_config, focus=focus,
                comment_limit=getattr(args, "comment_limit", None),
                read_comments=lambda count: graph_comments(issue_repo, number, count),
                read_relationships=lambda: graph_relationships(issue_repo, number, source_issue),
                resolve_wait=lambda comments: graph_wait(source_issue, comments, issue_repo))
        except PlanError as exc:
            # Inaccessible cross-owner nodes are unknown, not unblocked. Quota,
            # auth and provider failures retain the shared helper's stop policy.
            return {"item": {
                "repo": issue_repo, "number": number,
                "url": f"https://github.com/{issue_repo}/issues/{number}",
                "exclusion": "unknown_dependencies", "detail": next_source_error(exc),
            }}

    def parent_observation(key: tuple[str, int]) -> dict[str, Any] | PlanError | None:
        try:
            return read_next_parent(*key)
        except PlanError as exc:
            next_source_error(exc)
            return exc

    def prefetch_parent(key: tuple[str, int], future: Any) -> None:
        node = future.result()
        item = node["item"]
        reason = item.get("exclusion")
        if reason not in {"completed", "pull_request"}:
            if "parent" not in seeds.get(key, {}):
                parent_observation(key)

    def prefetch_nodes(refs: list[dict[str, Any]], *, ancestry: bool = False) -> None:
        selected = [ref for ref in refs[:NEXT_READS.workers]
                    if seeds.get((ref["repo"].casefold(), ref["number"]), {}).get("pull_request") is None]
        github_work_graph.prefetch_issues(graph_reader, selected, NEXT_READS)
        for ref in refs[:NEXT_READS.workers]:
            key = (ref["repo"].casefold(), ref["number"])
            issue_repo, number = ref["repo"], ref["number"]
            future = NEXT_READS.submit(("node", *key), lambda issue_repo=issue_repo, number=number: load_node(issue_repo, number))
            if ancestry:
                NEXT_READS.submit(("prefetch_parent", *key), lambda key=key, future=future: prefetch_parent(key, future))

    def read_node(issue_repo: str, number: int) -> dict[str, Any]:
        key = (issue_repo.casefold(), number)
        if key not in nodes:
            if NEXT_READS.workers > 1:
                nodes[key] = NEXT_READS.submit(("node", *key), lambda: load_node(issue_repo, number)).result()
            else:
                nodes[key] = load_node(issue_repo, number)
        return nodes[key]

    def prefetch_graph(refs: list[dict[str, Any]]) -> None:
        selected: list[dict[str, Any]] = []
        for ref in refs:
            key = ref["repo"].casefold(), ref["number"]
            if key in nodes or key in graph_read_ahead:
                continue
            if len(graph_read_ahead.difference(nodes)) >= NEXT_READS.workers:
                break
            graph_read_ahead.add(key)
            selected.append(ref)
        if selected:
            prefetch_nodes(selected)

    unused_errors: set[BaseException] = set()
    def unused_failure(exc: BaseException) -> None:
        source = exc.__cause__ or exc
        if isinstance(exc, (github_read.GitHubReadError, github_read.GitHubReadShapeError, github_next_reads.ReadDeadline)):
            exc = plan_read_error(exc)
        if isinstance(exc, github_next_reads.CancelledError):
            return
        if isinstance(source, github_next_reads.ReadDeadline):
            next_source_error(exc)
            return
        if isinstance(source, github_read.GitHubReadShapeError):
            if source not in unused_errors:
                unused_errors.add(source)
                cause = "invalid_response_shape"
                NEXT_READS.read_ahead_failures[cause] = NEXT_READS.read_ahead_failures.get(cause, 0) + 1
            return
        if (isinstance(exc, PlanError) and not isinstance(exc, ClassifiedPlanError) and exc.failure
                and exc.failure.cause in {"network_provider_failure", "provider_failure"}):
            if source in unused_errors:
                return
            unused_errors.add(source)
            cause = exc.failure.cause
            NEXT_READS.read_ahead_failures[cause] = NEXT_READS.read_ahead_failures.get(cause, 0) + 1
            return
        raise exc

    def with_ancestry(leaf_item: dict[str, Any]) -> dict[str, Any]:
        assert NEXT_READS is not None
        ancestors: list[dict[str, Any]] = []
        key = (leaf_item["repo"].casefold(), leaf_item["number"])
        visited = {key}
        complete = False
        detail = "parent ancestry exceeded the limit of 10 or contains a cycle"
        # GitHub ancestry is separate from the downward graph. Bound it even
        # when a provider returns a cycle or an unexpectedly deep chain.
        for _ in range(10):
            try:
                if key not in parents:
                    raw_parent = seeds.get(key, {})
                    parent = raw_parent["parent"] if "parent" in raw_parent else (NEXT_READS.submit(("parent", *key), lambda parent_key=key: parent_observation(parent_key)).result()
                              if NEXT_READS.workers > 1 else parent_observation(key))
                    if isinstance(parent, PlanError):
                        raise parent
                    parents[key] = parent
                parent = parents[key]
                if parent is None:
                    complete = True
                    break
                key = (parent["repo"].casefold(), parent["number"])
                if key in visited:
                    break
                visited.add(key)
                if "body" in parent and "labels" in parent:
                    seeds.setdefault(key, parent)
                classified = read_node(parent["repo"], parent["number"])["item"]
                ancestors.append(classified)
                if classified.get("exclusion") == "unknown_dependencies":
                    break
            except PlanError as exc:
                detail = next_source_error(exc)
                break
        annotated_item = github_direction_next.include_parent_context(
            leaf_item, ancestors, complete=complete, tracking_roots=ranked["tracking_roots"],
        )
        if not complete:
            annotated_item["detail"] = detail
        return annotated_item

    NEXT_READS.start_phase("live_breakage_paths")
    early_incidents = github_direction_next.incident_work_paths(
        [compact_list_issue(row["repo"], row) for row in incident_inventory], read_node=read_node,
        scan_limit=args.scan_limit, prefetch_nodes=prefetch_nodes if NEXT_READS.workers > 1 else None)
    if not early_incidents["context"]["complete"]:
        unread("live_breakage_unread", "Live-breakage priority is incomplete: cyclic or unavailable native paths, or the --scan-limit bound was reached",
               action="increase_scan_limit" if early_incidents["context"]["truncated"] else "review_live_breakage_paths",
               live_breakage_context=live_breakage_context, incident_context=early_incidents["context"])
    NEXT_READS.start_phase("milestone_graph")

    def read_milestone_node(issue_repo: str, number: int) -> dict[str, Any]:
        repo_key = issue_repo.casefold()
        milestone_node = read_node(issue_repo, number)
        raw = seeds.get((repo_key, number), milestone_node["item"])
        if repo_key not in frozen_repositories:
            metadata = raw.get("_graph_repository") or {}
            if "topics" not in metadata:
                metadata = read_next_repository(issue_repo)
            frozen_repositories[repo_key] = repository_scope.is_frozen(metadata)
        if frozen_repositories[repo_key] and not github_direction_next.is_live_breakage(milestone_node["item"]):
            return {"item": {**compact_list_issue(issue_repo, raw), "exclusion": "frozen"}}
        return milestone_node

    roots = [{
        **compact_list_issue(repo, item), "milestone": next_milestone_context(item),
    } for item in issues]
    ranked = github_direction_next.rank_direction_work(
        roots, milestone_titles=titles, read_node=read_milestone_node,
        scan_limit=args.scan_limit, completed_milestone_titles=completed_titles,
        agent=github_agent.running_agent(getattr(args, "agent", None)),
        wait_milestone_titles=wait_titles,
        prefetch_nodes=prefetch_graph if NEXT_READS.workers > 1 else None,
        decision_authors=wait_authors(repo),
    )
    NEXT_READS.read_ahead_unevaluated = len(graph_read_ahead.difference(nodes))
    # Settle the bounded graph look-ahead before taking inventory snapshots.
    for key in graph_read_ahead:
        try:
            NEXT_READS.tasks[("node", *key)].result()
        except BaseException as exc:
            unused_failure(exc)
    ranked["dependency_context"]["relationship_limit"] = NEXT_RELATIONSHIP_LIMIT
    graph_evaluation_note = ("Milestone graph evaluation stopped early. Raise --scan-limit to check more linked issues."
                             if ranked["truncated"] else None)
    if inventory_truncated or milestones_truncated:
        ranked["truncated"] = True
        ranked["dependency_context"]["complete"] = False
    ranked["dependency_context"]["milestone_inventory_truncated"] = milestones_truncated
    graph_coverage = {"complete": ranked["dependency_context"]["complete"], "evaluated": ranked["evaluated"],
                      "truncated": ranked["truncated"], "evaluation_note": graph_evaluation_note}
    tracking_keys = [(row["repo"].casefold(), row["number"]) for row in ranked["tracking_roots"]]
    if tracking_keys and not any(key in seeds and "body" in seeds[key] and "labels" in seeds[key] for key in tracking_keys):
        unread("work_graph_unread", "Track graph nodes are unread; milestones are unknown", graph_context=graph_coverage,
               track_sources=ranked["track_next_actions"])
    # Establish useful native-frontier evidence before optional portfolio work.
    NEXT_READS.start_phase("milestone_ownership")
    graph_queue_context = annotate_next_queue(ranked["candidates"], args)

    def evidence_complete(queue: dict[str, Any], waits: dict[str, Any], focuses: list[dict[str, Any]]) -> bool:
        return bool(waits.get("complete") and all(item.get("complete") is True
            for item in queue.get("repositories", {}).values())
            and all(not (item.get("error") or item.get("truncated")) for item in focuses))

    NEXT_READS.start_phase("repository_inventory")
    discoveries: list[dict[str, Any]] = []
    inventory: list[dict[str, Any]] = []
    unevaluated_milestones: list[dict[str, Any]] = []
    discovery: dict[str, Any] = {"complete": False, "exclusion": "explicit_milestone_scope"}
    if scope is None:
        inventory = [item for item in complete_inventory if not item.get("pull_request")]
        discovery = inventory_context
        seen = {(item["repo"].casefold(), item["number"]) for item in [*ranked["candidates"], *ranked["excluded"]] if item.get("exclusion") != "outside_direction_tracks"}
        inventory = [item for item in inventory if (item["repo"].casefold(), item["number"]) not in seen]
        waypoints = {source["repo"]: repository_direction_milestones(source)
                     for source in discovery.get("repositories", []) if isinstance(source.get("repo"), str)}
        # Already-inventoried Client requests are milestone evidence even when
        # the scan budget leaves them unevaluated. Resolve each eligible repo once.
        for item in inventory:
            name = item["repo"]
            native = any(entry["repo"].casefold() == name.casefold() and entry.get("via")
                         for entry in [*ranked["candidates"], *ranked["excluded"]])
            if not native and not set(waypoints.get(name) or []).intersection(titles):
                continue
            author = (item.get("user") or {}).get("login")
            if (author and (item.get("user") or {}).get("type") != "Bot"
                    and author.casefold() not in {login.casefold() for login in client_bot_logins}
                    and name.casefold() not in client_records):
                client_records[name.casefold()] = github_client.recorded_client(name)
        inventory = [github_direction_next.with_client_milestone(
            item, ranked, milestone_titles=titles, repository_clients=client_records,
            repository_waypoints=waypoints, director_owner=repo.split("/")[0], bot_logins=client_bot_logins,
        ) for item in inventory]
        scanned = github_direction_next.discovery_scan(
            inventory, args.scan_limit,
        )
        scanned_keys = {(item["repo"].casefold(), item["number"]) for item in scanned}
        skipped_counts: dict[str, int] = {}
        unevaluated = len(inventory) - len(scanned)
        for item in inventory:
            if (item["repo"].casefold(), item["number"]) not in scanned_keys:
                # Inventory already identifies title-matched milestone work;
                # an ordinary scan bound must not erase that known frontier.
                if (item.get("milestone") or {}).get("title") in titles or item.get("client_request"):
                    unevaluated_milestones.append(compact_list_issue(item["repo"], item))
                skipped_counts[item["repo"]] = skipped_counts.get(item["repo"], 0) + 1
        discovery.update(
            evaluated=len(scanned), scan_limit=args.scan_limit,
            live_breakage_evaluated=sum(github_direction_next.is_live_breakage(item) for item in scanned),
            unevaluated_count=sum(skipped_counts.values()),
            unevaluated_milestone_issues=unevaluated_milestones,
            evaluation_note=(f"Checked {len(scanned)} of {len(inventory)} discovered open issues outside the evaluated milestone graph. "
                             "Evaluation stopped early; raise --scan-limit to check more."
                             if unevaluated else None),
            unevaluated_repositories=[{"repo": name, "issue_count": count} for name, count in sorted(skipped_counts.items())],
        )
        discovery["parent_limit_per_issue"] = 10
        discovery["complete"] &= not discovery["unevaluated_count"]
        NEXT_READS.start_phase("discovery_evaluation")
        # All current inventory seeds exist before concurrent node observations.
        seeds.update({(raw["repo"].casefold(), raw["number"]): raw for raw in scanned})
        evaluated_discoveries = []
        for offset, raw in enumerate(scanned):
            # Leave time to qualify the rows already read. Spending the entire
            # budget on more discussions would leave ownership unread for all
            # discoveries, even when independent source work is available.
            final_evidence_reserve = NEXT_READS.final_evidence_reserve
            if NEXT_READS.expired or NEXT_READS.remaining_seconds < final_evidence_reserve:
                break
            if NEXT_READS.workers > 1 and offset % NEXT_READS.workers == 0:
                prefetch_nodes(scanned[offset:offset + NEXT_READS.workers], ancestry=True)
            ranked["excluded"] = [item for item in ranked["excluded"] if not (item.get("exclusion") == "outside_direction_tracks" and item["repo"].casefold() == raw["repo"].casefold() and item["number"] == raw["number"])]
            seeds[(raw["repo"].casefold(), raw["number"])] = raw
            node = read_node(raw["repo"], raw["number"])
            evaluated_discoveries.append(raw)
            item: dict[str, Any] = {**node["item"], "source": "repository_discovery"}
            original_exclusion = item.get("exclusion")
            ordinary_discussion_complete = bool((item.get("discussion") or {}).get("complete"))
            wait_evidence = github_direction_next.milestone_wait_evidence(item, node.get("status_text") or "", titles)
            if item.get("exclusion") not in {"completed", "pull_request"}:
                exclusion = item.get("exclusion")
                item = with_ancestry(item)
                preserve_ancestry = exclusion in {"waiting", "wait_review_required"} and (
                    item.get("exclusion") == "parent_waiting"
                    or (item.get("exclusion") == "unknown_ancestry" and not wait_evidence["valid"])
                )
                if exclusion and not preserve_ancestry:
                    item["exclusion"] = exclusion
                    if exclusion != "parent_waiting":
                        item.pop("waiting_on_parent", None)
            if not (item.get("discussion") or {}).get("complete"):
                if not original_exclusion or not ordinary_discussion_complete:
                    discovery["complete"] = False
            if item.get("exclusion"):
                ranked["excluded"].append(item)
                reports = node.get("waiting") or []
                ranked["waiting"].extend(reports)
                if item["exclusion"] in {"waiting", "wait_review_required", "parent_waiting"} and not reports:
                    ranked["waiting"].append({
                        "repo": item["repo"], "number": item["number"], "url": item["url"],
                        **({"source": "legacy_wait_review"} if item["exclusion"] == "wait_review_required" else {}),
                        "milestone": item.get("milestone"),
                        "waiting_for": item.get("waiting_on_parent") or node.get("status_text") or "Waiting party or condition not recorded",
                        "reported_by": item["url"], "reported_at": item.get("updated_at"),
                    })
                if item["exclusion"] in {"unknown_dependencies", "unknown_ancestry"}:
                    if (original_exclusion not in {"waiting", "wait_review_required"} or not ordinary_discussion_complete
                            or (item.get("milestone") or {}).get("title") in titles):
                        discovery["complete"] = False
            else:
                discoveries.append(item)
        if len(evaluated_discoveries) < len(scanned):
            omitted = scanned[len(evaluated_discoveries):]
            for raw in omitted:
                skipped_counts[raw["repo"]] = skipped_counts.get(raw["repo"], 0) + 1
                if (raw.get("milestone") or {}).get("title") in titles or raw.get("client_request"):
                    unevaluated_milestones.append(compact_list_issue(raw["repo"], raw))
            discovery.update(complete=False, time_budget_limited=True, evaluated=len(evaluated_discoveries),
                unevaluated_count=sum(skipped_counts.values()),
                unevaluated_repositories=[{"repo": name, "issue_count": count} for name, count in sorted(skipped_counts.items())],
                evaluation_note="Global next reserved its remaining time for wait/ownership evidence; raise --time-budget to inspect remaining discoveries.")
    # Marked incidents can be decomposed outside both the ordinary scan and
    # the milestone graph. Their native leaves retain the marker's provenance.
    incident_roots = [compact_list_issue(raw["repo"], raw) for raw in [*list(seeds.values()), *inventory]
                      if not raw.get("pull_request") and github_direction_next.is_live_breakage(raw)] if scope is None else []
    def read_incident_node(issue_repo: str, number: int) -> dict[str, Any]:
        incident_node = read_node(issue_repo, number)
        incident_item = incident_node["item"]
        exclusion = incident_item.get("exclusion")
        if exclusion not in {"completed", "pull_request"}:
            incident_item = with_ancestry(incident_item)
            if exclusion and exclusion not in {"blocked_by_open_dependency", "delegated_to_open_sub_issues"}:
                incident_item["exclusion"] = exclusion
        return {**incident_node, "item": incident_item}
    incidents = github_direction_next.incident_work_paths(
        incident_roots, read_node=read_incident_node, scan_limit=args.scan_limit,
        prefetch_nodes=prefetch_nodes if NEXT_READS.workers > 1 else None,
    )
    incident_paths = {(item["repo"].casefold(), item["number"]): item["incident_via"] for item in incidents["items"]}
    ranked["excluded"] = [item for item in ranked["excluded"] if not (
        item.get("exclusion") in {"outside_direction_tracks", "frozen"}
        and (item["repo"].casefold(), item["number"]) in incident_paths)]
    existing = {(item["repo"].casefold(), item["number"]): item
                for item in [*ranked["candidates"], *ranked["excluded"], *discoveries]}
    for item in incidents["items"]:
        if not (item.get("discussion") or {}).get("complete"):
            discovery["complete"] = False
        incident_key = (item["repo"].casefold(), item["number"])
        if incident_key in existing:
            existing[incident_key]["incident_via"] = item["incident_via"]
        elif item.get("exclusion"):
            ranked["excluded"].append(item)
            ranked["waiting"].extend(nodes.get(incident_key, {}).get("waiting", []))
        else:
            discoveries.append({**item, "source": "incident_native_graph"})
    discovery["incident_context"] = incidents["context"]
    if not incidents["context"]["complete"]:
        discovery["complete"] = False
    incomplete_milestone_sources = [
        source["repo"] for source in discovery.get("repositories", [])
        if set(direction_milestone_titles(source.get("direction") or "")).intersection(titles)
        and (source.get("truncated") or source.get("error"))
    ]
    discovery["incomplete_milestone_repositories"] = incomplete_milestone_sources
    candidate_coverage_complete = bool(graph_coverage["complete"] and live_breakage_context["complete"] and (scope is not None or discovery.get("complete")))
    priority_keys = [(entry["repo"].casefold(), entry["number"]) for entry in [*ranked["candidates"], *discoveries]]
    evidence_keys = dict.fromkeys([*priority_keys, *nodes])
    pull_items = []
    for raw in complete_inventory:
        if scope is not None or not raw.get("pull_request"):
            continue
        item = {**compact_list_issue(raw["repo"], raw), "record_type": "pull_request", "source": "repository_discovery",
                "head_sha": (raw.get("head") or {}).get("sha"), "milestone": next_milestone_context(raw)}
        if "_graph_comments" in raw:
            item["discussion"] = github_direction_next.discussion_snapshot(raw, raw["_graph_comments"], complete=True)
        pull_items.append(item)
    discoveries.extend(pull_items)
    NEXT_READS.start_phase("ownership")
    queue_context = annotate_next_queue(list({(entry["repo"].casefold(), entry["number"]): entry
        for entry in [*ranked["candidates"], *discoveries, *decision_wait_items(ranked["excluded"]),
                      *session_actor_items(ranked["excluded"])]}.values()), args)
    for item in pull_items:
        discussion = item.get("discussion") or {}
        discussion.update(ancestry_complete=True, parents=[])
        item["discussion"] = discussion
    for name, observed in graph_queue_context.get("repositories", {}).items():
        queue_context.setdefault("repositories", {}).setdefault(name, observed)
    NEXT_READS.start_phase("wait_evidence")
    pull_sources = {(raw["repo"].casefold(), raw["number"]): raw for raw in complete_inventory if raw.get("pull_request")}
    pull_waits: list[dict[str, Any]] = [{**pull_sources[(item["repo"].casefold(), item["number"])], "structured_wait": item["queue"]["wait"]}
                                        for item in pull_items if (item.get("queue") or {}).get("wait")]
    wait_context = next_wait_context(
        [*({**seeds[key], "incident_via": incident_paths.get(key)} for key in evidence_keys if key in seeds), *pull_waits],
        scan_limit=args.scan_limit * 2 if args.scan_limit is not None else None,
        inventory_complete=candidate_coverage_complete,
        reference_repositories={item["repo"] for item in discovery.get("repositories", [])},
        reference_records=[row for row in seeds.values() if "body" in row and "labels" in row],
        structured_waits={key: structured_waits[key] if key in structured_waits else node["item"]["structured_wait"]
                          for key, node in nodes.items() if key in structured_waits or "structured_wait" in node["item"]},
    )
    stale = {(row["repo"].casefold(), row["number"]): row for row in wait_context["items"] if not row.get("keeps_wait")}
    checked_waits = {(row["repo"].casefold(), row["number"]) for row in wait_context["checked_issues"]}
    unread_waits = {(row["repo"].casefold(), row["number"]) for row in wait_context["unavailable"]}
    reported_entries = [*ranked["candidates"], *ranked["excluded"], *discoveries]
    reported_parents = [parent for entry in reported_entries for parent in (entry.get("discussion") or {}).get("parents", [])]
    for entry in [*reported_entries, *reported_parents]:
        wait_key = (entry["repo"].casefold(), entry["number"])
        entry["wait_evidence_complete"] = (bool((entry.get("discussion") or {}).get("complete"))
            and (entry.get("queue") or {}).get("wait_review_required") is False) if entry.get("record_type") == "pull_request" else (
                wait_key in checked_waits and wait_key not in unread_waits)
        evidence = stale.get(wait_key)
        if evidence:
            key = "post_merge_evidence" if "completion_proven" in evidence else "stale_wait_evidence"
            entry[key] = evidence
    exclude_landed_candidates(ranked["candidates"], ranked["excluded"], wait_context)
    exclude_landed_candidates(discoveries, ranked["excluded"], wait_context)
    queue_items = list({(entry["repo"].casefold(), entry["number"]): entry
                        for entry in [*ranked["candidates"], *discoveries]}.values())
    NEXT_READS.start_phase("ranking")
    from skills.direction.scripts import direction_audit
    try:
        own_projects = direction_audit.own_project_patterns(direction_text)
        own_project_context = {"complete": True, "source": f"{repo}:{DIRECTION_FILE}:Order", "patterns": own_projects}
    except direction_audit.AuditError as exc:
        own_projects = []
        own_project_context = {"complete": False, "error": str(exc)}
    for entry in queue_items:
        if github_next_queue.own_project(entry["repo"], own_projects, repo.split("/")[0]):
            entry["direction_category"] = "own_project"
    portfolio = github_direction_next.rank_portfolio_work(
        ranked, discoveries, milestone_titles=titles,
        coverage_complete=scope is None and graph_inventory_complete and graph_coverage["complete"] and discovery.get("complete") is True,
        repository_clients=client_records, director_owner=repo.split("/")[0], bot_logins=client_bot_logins,
        reference_repositories={entry["repo"] for entry in list(seeds.values())} | {entry["repo"] for entry in discovery.get("repositories", [])},
        repository_milestones={source["repo"]: direction_milestone_titles(source["direction"]) if source.get("direction") else None for source in discovery.get("repositories", []) if isinstance(source.get("repo"), str)},
        repository_waypoints={source["repo"]: repository_direction_milestones(source) for source in discovery.get("repositories", []) if isinstance(source.get("repo"), str)},
    )
    graph_waits = list(ranked["waiting"])
    track_next_actions = ranked.pop("track_next_actions", {})
    ranked.update(portfolio)
    ranked["queue_context"] = queue_context
    ranked["own_project_context"] = own_project_context
    ranked["selection_coverage"] = github_next_queue.coverage(
        [*list(seeds.values()), *inventory], [seeds[key] for key in nodes if key in seeds], portfolio)
    for entry in [*ranked["candidates"], *ranked["excluded"], *ranked["underway"]]:
        entry.pop("wait_evidence_complete", None)
    ranked["stale_wait_report"] = {key: value for key, value in wait_context.items() if key != "references"}
    for row in [*ranked["waiting"], *ranked["recorded_waits"], *ranked["stale_waits"]]:
        row["references"] = [wait_context["references"].get(ref["url"], {**ref, "state": "unknown"}) for ref in row["references"]]
        row["closed_references"] = [ref for ref in row["references"] if ref["state"] == "closed"]
        evidence = stale.get((row["repo"].casefold(), row["number"]))
        row["stale_wait_evidence"] = evidence if evidence and "completion_proven" not in evidence else None
        row["review_required"] = True
    asks = {(ask["repo"].casefold(), ask["number"], ask["waiting_for"]): ask for ask in wait_context["asks"]}
    for row in [*ranked["waiting"], *ranked["recorded_waits"], *ranked["stale_waits"], *graph_waits]:
        if ask := asks.get((row["repo"].casefold(), row["number"], row.get("waiting_for"))):
            row["ask"] = ask
    ranked["client_context"] = {key: {field: value for field, value in record.items() if field != "login"} for key, record in client_records.items()}
    github_agent.filter_selection(ranked, github_agent.running_agent(getattr(args, "agent", None)))
    ranked["milestone_summary"] = github_direction_next.milestone_summary(
        titles, completed=ranked.get("completed_milestones", []), candidates=ranked["candidates"],
        graph_waits=[*graph_waits, *ranked["waiting"], *ranked["recorded_waits"]], track_next_actions=track_next_actions,
        underway=ranked["underway"], needs_status=ranked["needs_status"],
        graph_complete=graph_inventory_complete and (not ranked["tracking_roots"] or graph_coverage["complete"]),
    )
    ranked["candidates"] = ranked["candidates"][:args.limit]
    ranked["available_candidates"] = ranked["available_candidates"][:args.limit]
    ranked["graph_context"] = graph_coverage
    ranked["discovery_context"] = discovery
    milestone_ranking_complete = bool(graph_coverage["complete"] and graph_inventory_complete
                                      and not unevaluated_milestones and not incomplete_milestone_sources)
    candidate_coverage_complete &= (not NEXT_READS.expired and incidents["context"]["complete"]
        and evidence_complete(queue_context, wait_context, list(focus_contexts.values())))
    if not incidents["context"]["complete"]:
        coverage_warning = ("Incident-path coverage is partial: a native path was truncated, cyclic or unavailable. "
                            "Unseen incident work may outrank milestone and other candidates.")
    elif not live_breakage_context["complete"]:
        coverage_warning = "Repository inventory is partial; unread sources may contain higher-priority incidents or work."
    elif candidate_coverage_complete:
        coverage_warning = None
    elif milestone_ranking_complete:
        coverage_warning = ("Milestone graph ranking is complete; discovery or availability evidence remains partial. "
                            "milestone_summary names each milestone's work or waits.")
    else:
        coverage_warning = ("Milestone ranking is partial: the milestone graph or a milestone repository was not "
                            "fully read, so unseen work may outrank these candidates.")
    ranked["candidate_coverage"] = {
        "scope": "milestone" if scope is not None else "portfolio",
        "complete": candidate_coverage_complete,
        "milestone_ranking_complete": milestone_ranking_complete,
        "warning": coverage_warning,
        "unevaluated_discovery_count": discovery.get("unevaluated_count", 0),
        "unevaluated_repositories": discovery.get("unevaluated_repositories", []),
    }
    ranked["truncated"] |= bool(discovery.get("inventory_truncated") or discovery.get("unevaluated_count") or any(source.get("truncated") and not source.get("hold") for source in discovery.get("repositories", [])))
    sections = section_map(direction_text or "")
    dependabot = next_dependabot_work(discovery.get("repositories", []), scan_limit=None, limit=args.limit,
        comment_limit=getattr(args, "comment_limit", None), inventory_complete=inventory_context.get("complete") is True and not inventory_context.get("inventory_truncated"),
        pull_inventory=NEXT_READS.inventory) if scope is None else {
            "dependabot_context": {"complete": False, "exclusion": "explicit_milestone_scope"}}
    pull_queues = {(item["repo"].casefold(), item["number"]): item.get("queue", {}) for item in pull_items}
    for field in ("pr_followthrough", "dependabot_candidates", "dependabot_unverified_candidates"):
        for item in dependabot.get(field, []):
            item["queue"] = pull_queues.get((item["repo"].casefold(), item["number"]), {})
    # Account for every speculative read before emitting the terminal receipt.
    NEXT_READS.drain(unused_failure=unused_failure)
    payload = {
        "ok": True, "actor": actor, "repo": repo,
        "scope": {"kind": "direction", "owner": repo.split("/")[0], "milestone": scope},
        "milestone_order": {"source": f"{repo}:{DIRECTION_FILE}", "titles": titles, "fallback_reason": None, "error": None},
        "direction_context": {name: sections[name] for name in ("Order", "Capacity") if name in sections},
        "focus_context": {"repositories": focus_contexts},
        "inventory_count": len(issues), "inventory_limit": NEXT_PLAN_INVENTORY_LIMIT,
        "performance": NEXT_READS.receipt(),
        "live_breakage_context": live_breakage_context,
        **ranked,
        **dependabot,
        "notes": [
            "native_blocked_by_relationships_are_authoritative",
            "tracking_wait_labels_do_not_hide_linked_work",
            "waiting_reports_are_current_status_evidence_not_dependency_edges",
            "live_breakage_and_repeated_tooling_stops_require_direction_context",
            "weekly_own_project_share_is_audit_context_not_a_per_call_quota",
            "candidates_are_possible_work_until_direction_discussion_and_ownership_review",
            "graph_coverage_is_not_portfolio_or_active_session_coverage",
        ],
    }
    with NEXT_READS.lock:
        issue_observations = [future for path, future in NEXT_READS.observations.items()
            if re.fullmatch(r"/repos/[^/]+/[^/]+/issues/\d+", path)]
    payload["work_graph_context"] = {"source": "github",
        "observed_nodes": sum(future.done() and not future.cancelled() and future.exception() is None for future in issue_observations),
        "unread_nodes": sum(future.done() and not future.cancelled() and future.exception() is not None for future in issue_observations),
        "batch_requests": sum(len(reader.results) for reader in graph_readers.values() if reader is not None)}
    recommendation = CURRENT_RETRY_FIELDS.get("recommended_next_action")
    if recommendation in {None, "none", "inspect_last_failure"}:
        recommendation = "none" if candidate_coverage_complete else "review_partial_coverage"
        CURRENT_RETRY_FIELDS["recommended_next_action"] = recommendation
    payload["recommended_next_action"] = recommendation
    payload = next_output(payload, args)
    if not incidents["context"]["complete"]:
        raise ClassifiedPlanError("live_breakage_unread", "Live-breakage native paths or ancestry are incomplete; priority remains unknown", payload=payload)
    emit(payload)


def resolve_project(owner: str, title_or_number: str, *, recoverable: bool = False) -> tuple[str, int, dict[str, Any] | None]:
    if title_or_number.isdigit():
        return "unknown", int(title_or_number), None
    cache_key = ("project", owner, title_or_number)
    if cache_key in PROJECT_CACHE:
        return PROJECT_CACHE[cache_key]
    ensure_graphql_budget(prefer_active=True, recoverable=recoverable)
    actor, data = gh_json(
        ["project", "list", "--owner", owner, "--format", "json", "--limit", "100"],
        prefer_active=True,
    )
    projects = data.get("projects", data) if isinstance(data, dict) else data
    for item in projects or []:
        if item.get("title") == title_or_number:
            result = (actor, int(item.get("number")), item)
            PROJECT_CACHE[cache_key] = result
            PROJECT_CACHE[("project", owner, str(result[1]))] = result
            return result
    raise project_error(f"Project not found for {owner}: {title_or_number}")


def project_meta(owner: str, title_or_number: str, *, recoverable: bool = False) -> tuple[str, int, dict[str, Any]]:
    actor, number, project_data = resolve_project(owner, title_or_number, recoverable=recoverable)
    if project_data:
        return actor, number, project_data
    cache_key = ("project", owner, str(number))
    if cache_key in PROJECT_CACHE and PROJECT_CACHE[cache_key][2]:
        return PROJECT_CACHE[cache_key]
    ensure_graphql_budget(prefer_active=True, recoverable=recoverable)
    actor, data = gh_json(["project", "view", str(number), "--owner", owner, "--format", "json"], prefer_active=True)
    PROJECT_CACHE[cache_key] = (actor, number, data)
    return actor, number, data


def project_fields(owner: str, project_number: int, *, recoverable: bool = False) -> dict[str, dict[str, Any]]:
    cache_key = ("fields", owner, project_number)
    if cache_key in PROJECT_CACHE:
        return PROJECT_CACHE[cache_key]
    ensure_graphql_budget(prefer_active=True, recoverable=recoverable)
    _, data = gh_json(["project", "field-list", str(project_number), "--owner", owner, "--format", "json"], prefer_active=True)
    fields = {item["name"]: item for item in data.get("fields", [])}
    PROJECT_CACHE[cache_key] = fields
    return fields


def project_items(
    owner: str,
    project_number: int,
    *,
    query: str | None = None,
    limit: int = 1000,
    recoverable: bool = False,
) -> list[dict[str, Any]]:
    cache_key = ("items", owner, project_number, query, limit)
    if cache_key in PROJECT_CACHE:
        return PROJECT_CACHE[cache_key]
    ensure_graphql_budget(prefer_active=True, recoverable=recoverable)
    args = [
        "project",
        "item-list",
        str(project_number),
        "--owner",
        owner,
        "--format",
        "json",
        "--limit",
        str(limit),
    ]
    if query:
        args.extend(["--query", query])
    _, data = gh_json(args, prefer_active=True)
    items = data.get("items", [])
    PROJECT_CACHE[cache_key] = items
    return items


def find_project_item(
    owner: str,
    project_number: int,
    issue_url: str,
    *,
    item_id: str | None = None,
    recoverable: bool = False,
    attempts: int = 3,
) -> dict[str, Any]:
    if item_id:
        return {"id": item_id}
    issue_number = issue_url.rstrip("/").rsplit("/", 1)[-1]
    for attempt in range(attempts):
        try:
            items = project_items(
                owner,
                project_number,
                query=f"#{issue_number}",
                limit=50,
                recoverable=recoverable,
            )
        except PlanError:
            items = project_items(owner, project_number, recoverable=recoverable)
        for item in items:
            content = item.get("content") or {}
            if content.get("url") == issue_url:
                return item
        if items:
            for item in project_items(owner, project_number, recoverable=recoverable):
                content = item.get("content") or {}
                if content.get("url") == issue_url:
                    return item
        if attempt + 1 < attempts:
            for key in list(PROJECT_CACHE):
                if len(key) >= 3 and key[:3] == ("items", owner, project_number):
                    PROJECT_CACHE.pop(key, None)
            time.sleep(1)
    raise project_error(f"Issue is not in project {owner}/{project_number}: {issue_url}")


def set_project_field(
    *,
    project: dict[str, Any],
    item: dict[str, Any],
    field: dict[str, Any],
    value: str,
) -> str:
    args = [
        "project",
        "item-edit",
        "--id",
        item["id"],
        "--project-id",
        project["id"],
        "--field-id",
        field["id"],
        "--format",
        "json",
    ]
    if field.get("type") == "ProjectV2SingleSelectField":
        option = next((opt for opt in field.get("options", []) if opt.get("name") == value), None)
        if not option:
            raise project_error(f"Unknown option for {field['name']}: {value}")
        args.extend(["--single-select-option-id", option["id"]])
    else:
        args.extend(["--text", value])
    try:
        actor, _, _ = run_raw(args, prefer_active=True)
        return actor
    except PlanError as exc:
        if isinstance(exc, ClassifiedPlanError):
            raise
        raise project_error(str(exc)) from exc


def set_project_fields(
    *,
    owner: str,
    project_ref: str,
    issue_url: str,
    config: dict[str, Any],
    focus: str | None = None,
    manager: str | None = None,
    finish_line: str | None = None,
    item_id: str | None = None,
    recoverable: bool = False,
) -> dict[str, Any]:
    if not any((focus, manager, finish_line)):
        return {"updated": {}}
    actor, project_number, project = project_meta(owner, project_ref, recoverable=recoverable)
    fields = project_fields(owner, project_number, recoverable=recoverable)
    item = find_project_item(owner, project_number, issue_url, item_id=item_id, recoverable=recoverable)
    field_names = config.get("project_fields") or {}
    updates = {
        field_names.get("focus", "Focus"): focus,
        field_names.get("manager", "Manager"): manager,
        field_names.get("finish_line", "Finish Line"): finish_line,
    }
    updated: dict[str, str] = {}
    for field_name, value in updates.items():
        if not value:
            continue
        field = fields.get(field_name)
        if not field:
            raise project_error(f"Project field not found: {field_name}")
        actor = set_project_field(project=project, item=item, field=field, value=value)
        updated[field_name] = value
    return {"actor": actor, "project": project.get("title"), "updated": updated}


def cmd_project_add(args: argparse.Namespace) -> None:
    repo = default_repo(args.repo)
    config = load_config(repo)
    _, issue = get_issue(args.issue, repo)
    issue_repo = issue["repo"]
    owner = args.owner or (config.get("projects") or {}).get("owner") or issue_repo.split("/", 1)[0]
    project = args.project or (config.get("projects") or {}).get("default_project")
    if not project:
        raise PlanError("Pass --project or set planning.projects.default_project")
    _, number, project_data = resolve_project(owner, project, recoverable=True)
    ensure_graphql_budget(prefer_active=True, recoverable=True)
    actor, data = gh_json([
        "project", "item-add", str(number), "--owner", owner, "--url", issue["html_url"], "--format", "json"
    ], prefer_active=True)
    emit({"ok": True, "actor": actor, "owner": owner, "project": project_data or {"number": number}, "item": data})


def cmd_project_set(args: argparse.Namespace) -> None:
    repo = default_repo(args.repo)
    config = load_config(repo)
    _, issue = get_issue(args.issue, repo)
    if not any((args.focus, args.manager, args.finish_line)):
        emit({"ok": True, "updated": {}})
        return
    project_config = config.get("projects") or {}
    owner = args.owner or project_config.get("owner") or issue["repo"].split("/", 1)[0]
    project = args.project or project_config.get("default_project")
    if not project:
        raise PlanError("Pass --project or set planning.projects.default_project")
    result = set_project_fields(
        owner=owner,
        project_ref=project,
        issue_url=issue["html_url"],
        config=config,
        focus=args.focus,
        manager=resolve_required_manager_value(args.manager),
        finish_line=args.finish_line,
        item_id=args.item_id,
        recoverable=True,
    )
    emit({"ok": True, **result})


def normalized_close_reason(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    return value.strip().casefold().replace("-", "_").replace(" ", "_")


def issue_matches_close_reason(issue: dict[str, Any], close_reason: str) -> bool:
    state = issue.get("state")
    return (
        isinstance(state, str)
        and state.casefold() == "closed"
        and normalized_close_reason(issue.get("state_reason")) == close_reason
    )


def close_error_with_recovery(
    exc: PlanError,
    *,
    issue_repo: str,
    number: int,
    close_reason: str,
    relationship_preflight: dict[str, Any],
    project_result: dict[str, Any],
    issue_closed: bool | None,
    metadata_state: str,
    planning_config: dict[str, Any],
) -> PlanError:
    if not project_result:
        project_state = "not_configured"
    elif project_result.get("warning"):
        project_state = "warning"
    else:
        project_state = "synchronized_before_close"
    authority_denied = exc.failure and exc.failure.cause in {
        "permission_denied", "not_installed", "repository_access_denied"}
    return PlanError(
        str(exc),
        failure=exc.failure,
        api_result=exc.api_result,
        payload={
            **exc.payload,
            "relationship_preflight": relationship_preflight,
            "project": project_result or None,
            "planning_config": planning_config,
            "recovery": {
                "commit_point": "issue_closed_with_requested_reason",
                "issue": {"repo": issue_repo, "number": number},
                "close_reason": close_reason,
                "issue_closed": issue_closed,
                "completion_metadata": metadata_state,
                "project_state": project_state,
                "retry_safe": not bool(authority_denied),
                "next_action": "existing_authorized_target_session" if authority_denied else "rerun_same_close_command",
                "projection_command": f"gh-plan.py --repo {issue_repo} reconcile-status {number} --include-dependents --apply",
            },
        },
    )


def close_attention_preflight(
    issue_repo: str, number: int, issue: dict[str, Any], decision_url: str | None, gh_cmd: str, close_comment: str = "",
) -> dict[str, Any]:
    try:
        return github_close_attention.check(issue_repo, number, issue=issue, decision_url=decision_url,
                                            close_comment=close_comment, gh_cmd=gh_cmd)
    except github_close_attention.CloseAttentionError as exc:
        raise PlanError(
            str(exc),
            failure=github_api_core.FailureDetail(
                cause=exc.cause,
                message=("closure needs each missing body reference corrected"
                         if exc.cause == "missing_references"
                         else "closure needs every outside comment answered, or the Director's decision"),
                retryable=False,
                fallback_eligible=False,
                disposition="stop",
                write_outcome="not_started",
                failed_step="close_attention_preflight",
            ),
            payload={"close_attention": exc.payload},
        ) from exc


def cmd_close(args: argparse.Namespace) -> None:
    trigger = None
    if getattr(args, "reopen_trigger", None) is not None:
        try:
            trigger = json.loads(args.reopen_trigger)
            github_plan_trigger.validate(trigger)
        except ValueError as exc:
            raise PlanError(f"Invalid --reopen-trigger: {exc}") from exc
    if getattr(args, "clear_reopen_trigger", None) is not None:
        trigger = github_plan_trigger.clear(args.clear_reopen_trigger)
        try:
            github_plan_trigger.validate(trigger)
        except ValueError as exc:
            raise PlanError(str(exc)) from exc
    repo = default_repo(args.repo)
    issue_repo, number = issue_ref(args.issue, repo)
    planning_checkout = getattr(args, "planning_checkout", None)
    if planning_checkout:
        checkout_path = pathlib.Path(planning_checkout).expanduser()
        if not checkout_path.is_dir() or (repo_from_git(checkout_path) or "").casefold() != issue_repo.casefold():
            raise PlanError("--planning-checkout must name a checkout of the resolved target repository")
    planning_config: dict[str, Any] = {}
    config = load_config(issue_repo, checkout=planning_checkout, discovery=planning_config)
    close_reason = plan_close_reason(args.reason or "completed")
    issue_actor, issue = get_issue(args.issue, repo)
    if trigger is not None and args.reason is None and issue.get("state") == "closed":
        close_reason = plan_close_reason(issue.get("state_reason") or "completed")
    if getattr(args, "only_closed", False) and not issue_matches_close_reason(issue, close_reason):
        raise PlanError("Landing reconciliation only repairs already-closed issues")
    _, relationship_preflight = close_relationship_preflight(issue_repo, number, close_reason)
    close_comment = read_body(args) if args.body is not None or args.body_file else ""
    owner_decision: dict[str, Any] | None = None
    if close_reason == "not_planned" and not issue_matches_close_reason(issue, close_reason):
        owner_decision = check_owner_decides_not_planned(issue_repo, number, issue, scope_cut_reason=close_comment)
    validate_plan_references(close_comment, issue_repo)
    route_actor, gh_cmd, expected_actor = comment_route()
    close_attention = close_attention_preflight(issue_repo, number, issue, getattr(args, "unanswered_decision", None),
                                                gh_cmd, close_comment)
    actor = issue_actor
    completed_steps: list[str] = []
    comment_result: dict[str, Any] = {}
    answers_comments = bool(close_attention.get("answered_by_close_comment"))
    if trigger is not None:
        # Persist and read back the trigger before closing: failed publication
        # must never leave a closed issue whose reopen event was lost.
        if github_plan_wait.live_lines(close_comment, prefix=github_plan_trigger.PREFIX):
            raise PlanError("Use only --reopen-trigger to supply the close comment's trigger")
        trigger_comment = (close_comment + "\n\nReopen trigger: " + github_plan_trigger.describe(trigger) +
                           "\n\n" + github_plan_trigger.marker(trigger)).strip()
        _, prior_comments = read_planning_connection(issue_repo, number, "comments")
        try:
            prior_trigger = github_plan_trigger.current(issue, prior_comments, wait_authors(issue_repo))
        except ValueError as exc:
            raise PlanError(f"Existing reopen trigger needs review before closure: {exc}") from exc
        try:
            comment_result = github_comment_core.comment(
                "issue", number, trigger_comment, repo=issue_repo, gh_cmd=gh_cmd,
                expected_actor=expected_actor, operation=CURRENT_OPERATION,
                completed_steps=completed_steps, failed_step="post_reopen_trigger",
                dedupe_body=prior_trigger == trigger and not answers_comments)
        except github_comment_core.CommentError as exc:
            raise plan_error_from_comment(exc, completed_steps=completed_steps) from exc
        completed_steps.append("post_reopen_trigger")
        try:
            _, latest_issue = get_issue(args.issue, repo)
            _, latest_comments = read_planning_connection(issue_repo, number, "comments")
            if github_plan_trigger.current(latest_issue, latest_comments, wait_authors(issue_repo)) != trigger:
                raise PlanError("Published reopen trigger differs from the current authoritative record")
        except (PlanError, ValueError) as exc:
            raise PlanError(f"Reopen trigger readback failed; issue not closed: {exc}",
                            payload={"comment": comment_result, "completed_steps": completed_steps,
                                     "recovery": "Read the current trigger before retrying close"}) from exc
        completed_steps.append("reopen_trigger_readback")
        # This label is only a discovery view; the JSON record owns the event.
        # Index before closure so an interrupted close never hides a trigger.
        index_label = github_plan_trigger.INDEX_LABEL
        indexed = trigger.get("state") != "clear" and trigger.get("kind") != "recurrence"
        if indexed:
            ensure_labels(issue_repo, [index_label], {"label_defs": {index_label: {
                "color": "c5def5", "description": "Helper-managed view of structured reopen-trigger records"}}},
                completed_steps=completed_steps)
        if indexed or index_label.casefold() in {name.casefold() for name in normalize_labels(latest_issue.get("labels"))}:
            try:
                github_issue_core.edit_issue(number, repo=issue_repo,
                    add_labels=[index_label] if indexed else None,
                    remove_labels=None if indexed else [index_label],
                    gh_cmd=gh_cmd, expected_actor=expected_actor, operation=CURRENT_OPERATION)
            except github_issue_core.IssueError as exc:
                raise plan_error_from_issue(exc, completed_steps=completed_steps) from exc
        completed_steps.append("index_reopen_trigger")
        close_comment = ""

    if close_comment and owner_decision and owner_decision.get("reason") == "agent_attested_scope_cut":
        try:
            comment_result = github_comment_core.comment(
                "issue", number, close_comment, repo=issue_repo, gh_cmd=gh_cmd,
                expected_actor=expected_actor, operation=CURRENT_OPERATION, completed_steps=completed_steps,
                failed_step="post_scope_cut_reason", dedupe_body=not answers_comments)
            comment_id = comment_result["comment"]["id"]
            _, published = api_json("GET", f"/repos/{issue_repo}/issues/comments/{comment_id}",
                                    failed_step="read_scope_cut_reason", repository=issue_repo)
            if (github_comment_core.canonical_comment_body(published.get("body")) != close_comment.rstrip()
                    or published.get("id") != comment_id
                    or issue_author_login(published) != (expected_actor or comment_result.get("actor"))
                    or published.get("issue_url") != f"https://api.github.com/repos/{issue_repo}/issues/{number}"):
                raise PlanError("Scope-cut reason readback differs; issue not closed")
        except github_comment_core.CommentError as exc:
            raise plan_error_from_comment(exc, completed_steps=completed_steps) from exc
        completed_steps.append("scope_cut_reason_readback")
        close_comment = ""

    if close_comment and answers_comments:
        try:
            comment_result = github_comment_core.comment(
                "issue", number, close_comment, repo=issue_repo, gh_cmd=gh_cmd, expected_actor=expected_actor,
                operation=CURRENT_OPERATION, completed_steps=completed_steps, failed_step="post_close_reply")
        except github_comment_core.CommentError as exc:
            raise plan_error_from_comment(exc, completed_steps=completed_steps) from exc
        completed_steps.append("post_close_reply")
        close_comment = ""

    project_result: dict[str, Any] = {}
    project_config = config.get("projects") or {}
    project = args.project or project_config.get("default_project")
    owner = args.owner or project_config.get("owner") or issue_repo.split("/", 1)[0]
    if project:
        project_steps: list[str] = []
        try:
            _, project_number, project_data = project_meta(owner, project, recoverable=True)
            fields = project_fields(owner, project_number, recoverable=True)
            item = find_project_item(owner, project_number, issue["html_url"], recoverable=True)
            updated: dict[str, str | None] = {}
            status_field = fields.get("Status")
            if status_field:
                set_project_field(
                    project=project_data,
                    item=item,
                    field=status_field,
                    value="Done",
                )
                updated["Status"] = "Done"
                project_steps.append("set_project_status")
            project_result = {"project": project_data.get("title"), "updated": updated}
        except PlanError as exc:
            completed_steps.extend(project_steps)
            project_result = project_failure_payload(
                exc,
                owner=owner,
                project=project,
                operation="close_project_sync",
                non_blocking=True,
            )
            project_result["message"] = (
                "Project synchronization needs follow-up; inspect issue and recovery state separately."
            )
        else:
            completed_steps.append("sync_project")

    close_result: dict[str, Any] = {}
    if issue_matches_close_reason(issue, close_reason):
        close_result = {"actor": actor, "expected_actor": expected_actor}
        completed_steps.append("close_issue_already_complete")
    else:
        try:
            close_result = github_issue_core.set_issue_state(
                number,
                state="closed",
                state_reason=close_reason,
                repo=issue_repo,
                gh_cmd=gh_cmd,
                expected_actor=expected_actor,
                operation=CURRENT_OPERATION,
            )
        except github_issue_core.IssueError as exc:
            close_error = plan_error_from_issue(exc, completed_steps=completed_steps)
            close_failure = close_error.failure
            observed_closed: bool | None = (
                str(issue.get("state") or "").casefold() == "closed"
            )
            if close_failure and close_failure.write_outcome == "unknown":
                try:
                    observed_actor, observed_issue = get_issue(f"{issue_repo}#{number}", issue_repo)
                except PlanError as read_exc:
                    observed_closed = None
                    close_error = PlanError(
                        str(close_error),
                        failure=close_error.failure,
                        api_result=close_error.api_result,
                        payload={
                            **close_error.payload,
                            "close_reconciliation": {
                                "strategy": "read_issue_and_compare_state",
                                "result": "unavailable",
                                "failure": read_exc.api_result or {
                                    "cause": read_exc.failure.cause if read_exc.failure else "read_failed"
                                },
                            },
                        },
                    )
                else:
                    observed_state = observed_issue.get("state")
                    observed_closed = (
                        isinstance(observed_state, str)
                        and observed_state.casefold() == "closed"
                    )
                    if issue_matches_close_reason(observed_issue, close_reason):
                        issue = observed_issue
                        actor = (
                            (close_error.api_result or {}).get("actor")
                            or observed_actor
                            or actor
                        )
                        close_result = {
                            "actor": actor,
                            "expected_actor": expected_actor,
                            "reconciled": True,
                            "reconciliation": {
                                "strategy": "read_issue_and_compare_state",
                                "result": "matched",
                            },
                        }
                        completed_steps = merge_completed_steps(
                            close_failure.completed_steps,
                            ["reconcile_close_issue"],
                        )
                    else:
                        close_error = PlanError(
                            str(close_error),
                            failure=close_error.failure,
                            api_result=close_error.api_result,
                            payload={
                                **close_error.payload,
                                "close_reconciliation": {
                                    "strategy": "read_issue_and_compare_state",
                                    "result": "no_match",
                                    "observed": compact_issue(observed_issue),
                                },
                            },
                        )
            if not close_result:
                raise close_error_with_recovery(
                    close_error,
                    issue_repo=issue_repo,
                    number=number,
                    close_reason=close_reason,
                    relationship_preflight=relationship_preflight,
                    project_result=project_result,
                    issue_closed=observed_closed,
                    metadata_state="not_started",
                    planning_config=planning_config,
                ) from exc
        else:
            actor = close_result.get("actor") or actor
            completed_steps.append("close_issue")

    source_error: PlanError | None = None
    denied_repositories: dict[str, Any] = {}
    stopped_reason: dict[str, Any] | None = None
    source_projection: dict[str, Any] = {"repo": issue_repo, "number": number}

    def record_source_error(error: PlanError, metadata_state: str, *, writes_started: bool) -> None:
        nonlocal source_error, stopped_reason
        wrapped = close_error_with_recovery(error, issue_repo=issue_repo, number=number, close_reason=close_reason,
            relationship_preflight=relationship_preflight, project_result=project_result, issue_closed=True,
            metadata_state=metadata_state, planning_config=planning_config)
        if planning_checkout:
            wrapped.payload["recovery"]["projection_command"] += " " + shlex.quote("--planning-checkout=" + planning_checkout)
        if close_comment:
            resume = ["gh-plan.py", "--repo", issue_repo, "close", str(number),
                      "--reason", close_reason, "--comment=" + close_comment]
            for flag, value in (("--project", args.project), ("--owner", args.owner),
                                ("--planning-checkout", planning_checkout)):
                if value:
                    resume.append(flag + "=" + str(value))
            comment_outcome = "not_attempted"
            if metadata_state == "comment_incomplete":
                comment_outcome = (error.failure.write_outcome if error.failure else None) or "unknown"
            wrapped.payload["recovery"]["pending_comment"] = {
                "resume_argv": resume,
                "write_outcome": comment_outcome,
                "next_action": "An existing authorized owning session reads current state and discussion before resuming these arguments; "
                               "the confirmed close and exact-body comment are read-reconciled and deduplicated first. "
                               "Observe an unknown comment outcome before resuming. Metadata-only projection does not post this note. "
                               "Do not replay a denied write in this session or switch identity."}
        if source_error is None:
            source_error = wrapped
        source_projection["writes_started"] = writes_started
        denied, stop = github_plan_landing.reconciliation_error(source_projection, wrapped)
        reason = {"repo": issue_repo, "number": number, "error": source_projection["error"]}
        if denied:
            denied_repositories[issue_repo.casefold()] = reason
        if stop:
            stopped_reason = reason

    try:
        _, wait_comments = read_planning_connection(issue_repo, number, "comments")
        close_wait = current_wait(issue, wait_comments, issue_repo)
    except (PlanError, ValueError) as error:
        try:
            close_wait = github_plan_landing.unread_wait(error)
        except PlanError as denied_error:
            record_source_error(denied_error, "wait_read_incomplete", writes_started=False)
            close_wait = {"version": 1, "state": "review", "evidence": str(denied_error), "waits": []}
    try:
        closed_projection = github_plan_status.derive(
            {**issue, "state": "closed"},
            {"blocked_by": relationship_preflight.get("blocked_by", [])}, close_wait)
    except (PlanError, ValueError, KeyError, TypeError) as error:
        error = error if isinstance(error, PlanError) else PlanError(str(error))
        raise close_error_with_recovery(error, issue_repo=issue_repo, number=number, close_reason=close_reason,
            relationship_preflight=relationship_preflight, project_result=project_result, issue_closed=True,
            metadata_state="wait_read_incomplete", planning_config=planning_config) from error
    source_projection["derived"] = closed_projection
    if source_error is None:
        source_projection.update(status="review_wait_record" if closed_projection["wait_review_required"] else "unchanged",
                                 verified=not closed_projection["wait_review_required"])
    if closed_projection["wait_review_required"] and source_error is None:
        source_projection["next_action"] = f"gh-plan.py --repo {issue_repo} wait {number}"

    if close_comment and source_error is None:
        try:
            comment_result = github_comment_core.comment(
                "issue",
                number,
                close_comment,
                repo=issue_repo,
                gh_cmd=gh_cmd,
                expected_actor=expected_actor,
                operation=CURRENT_OPERATION,
                completed_steps=completed_steps,
                failed_step="post_close_comment",
                dedupe_body=True,
            )
            actor = comment_result.get("actor") or route_actor
            completed_steps = merge_completed_steps(
                completed_steps,
                comment_result.get("completed_steps"),
            )
        except github_comment_core.CommentError as exc:
            record_source_error(plan_error_from_comment(exc, completed_steps=completed_steps),
                                "comment_incomplete", writes_started=True)

    public_comment = {key: value for key, value in comment_result.items() if key != "completed_steps"}
    output_expected_actor = (
        comment_result["expected_actor"]
        if "expected_actor" in comment_result
        else close_result.get("expected_actor", expected_actor)
    )

    closed_result: dict[str, Any] = {
        "repo": issue_repo,
        "number": number,
        "reason": close_reason,
        "url": issue["html_url"],
    }
    if close_result.get("reconciled"):
        closed_result["reconciled"] = True
        closed_result["reconciliation"] = close_result.get("reconciliation")
    if "close_issue_already_complete" in completed_steps:
        closed_result["already_complete"] = True
    if owner_decision is not None:
        closed_result["owner_decision"] = owner_decision

    try:
        dependents = (github_plan_landing.reconcile_dependents(
                          argparse.Namespace(**globals()), issue_repo, number, apply=True,
                          denied_repositories=denied_repositories, stopped_reason=stopped_reason,
                          **({"planning_checkout": planning_checkout} if planning_checkout else {}))
                      if getattr(args, "reconcile_dependents", True) else {"ok": True, "issues": []})
    except (PlanError, ValueError, KeyError, TypeError, OSError, subprocess.SubprocessError) as exc:
        dependents = github_plan_landing.discovery_failure(argparse.Namespace(**globals()),
            issue_repo, number, exc, planning_checkout=planning_checkout)
    if source_error is not None:
        source_error.payload.update(closed=closed_result, source_projection=source_projection,
                                    dependents=dependents, completed_steps=completed_steps,
                                    comment=public_comment or None)
        raise source_error
    if not dependents["ok"]:
        raise PlanError("Issue is closed; dependent planning reconciliation is incomplete", payload={
            "closed": closed_result, "source_projection": source_projection,
            "dependents": dependents, "completed_steps": completed_steps,
            "recovery": {"next_action": f"gh-plan.py --repo {issue_repo} reconcile-status {number} --include-dependents --apply" + (" " + shlex.quote("--planning-checkout=" + planning_checkout) if planning_checkout else ""),
                         "scope": "Repair only metadata after resolving the reported problem; preserve the confirmed close"}})
    emit({
        "ok": True,
        "actor": actor,
        "expected_actor": output_expected_actor,
        "closed": closed_result,
        "dependents": dependents,
        "source_projection": source_projection,
        "coverage": "partial" if closed_projection["wait_review_required"] or dependents.get("coverage") == "partial" else "complete",
        "review_required": closed_projection["wait_review_required"] or dependents.get("review_required", False),
        "comment": public_comment or None,
        "project": project_result,
        "relationship_preflight": relationship_preflight,
        "close_attention": close_attention,
        "planning_config": planning_config,
        "completed_steps": completed_steps,
    })


def cmd_reconcile_landing(args: argparse.Namespace) -> None:
    repo = default_repo(args.repo)
    reader = github_read.GitHubReader(operation="github.plan.reconcile_landing")
    try:
        result = github_plan_landing.reconcile(sys.modules[__name__], reader, repo, args.pr, apply=args.apply)
    except (ValueError, TypeError, subprocess.TimeoutExpired, OSError) as exc:
        raise PlanError(str(exc)) from exc
    if not result["ok"]:
        failure = github_api_core.FailureDetail(
            cause="planning_reconciliation_incomplete", message="Planning reconciliation needs owning-agent review",
            retryable=False, fallback_eligible=False, disposition="stop",
            write_outcome="unknown" if any(item.get("writes_started") for item in result["issues"]) else "not_started",
        )
        raise PlanError(failure.message, payload=result, failure=failure)
    emit(result)


def cmd_project_list(args: argparse.Namespace) -> None:
    owner = args.owner
    ensure_graphql_budget(prefer_active=True, recoverable=True)
    cmd = ["project", "list", "--owner", owner, "--format", "json", "--limit", str(args.limit)]
    if args.closed:
        cmd.append("--closed")
    actor, data = gh_json(
        cmd,
        prefer_active=True,
    )
    emit({"ok": True, "actor": actor, "owner": owner, "projects": data})


def cmd_ensure_labels(args: argparse.Namespace) -> None:
    repo = default_repo(args.repo)
    config = load_config(repo)
    wanted = list(dict.fromkeys([*config["labels"].values(), *github_agent.LABEL_DEFS]))
    actor, created = ensure_labels(repo, wanted, config)
    emit({"ok": True, "actor": actor, "repo": repo, "ensured": wanted, "created": created})


def milestone_description(args: argparse.Namespace) -> str | None:
    if args.description is not None and args.description_file:
        raise PlanError("--description and --description-file are mutually exclusive")
    if args.description is not None:
        return args.description
    if args.description_file:
        if args.description_file == "-":
            return sys.stdin.read()
        return pathlib.Path(args.description_file).read_text()
    return None


def milestone_route() -> tuple[str, str | None]:
    _, gh_cmd, expected_actor = comment_route()
    return gh_cmd, expected_actor


def cmd_milestone_list(args: argparse.Namespace) -> None:
    repo = default_repo(args.repo)
    gh_cmd, expected_actor = milestone_route()
    emit(
        github_milestone_core.list_milestones(
            repo,
            state=args.state,
            limit=args.limit,
            operation=CURRENT_OPERATION,
            actor=None,
            expected_actor=expected_actor,
            gh_cmd=gh_cmd,
        )
    )


def cmd_milestone_show(args: argparse.Namespace) -> None:
    repo = default_repo(args.repo)
    gh_cmd, expected_actor = milestone_route()
    emit(
        github_milestone_core.show_milestone(
            repo,
            args.milestone,
            operation=CURRENT_OPERATION,
            actor=None,
            expected_actor=expected_actor,
            gh_cmd=gh_cmd,
        )
    )


DIRECTION_FILE = "DIRECTION.md"
DIRECTION_MILESTONE_LINE = re.compile(r"^\s*[-*]\s+`([^`]+)`")
DIRECTION_HEADING = re.compile(r"^##\s+(.+?)\s*$")


def direction_milestone_titles(text: str) -> list[str]:
    """Exact milestone titles listed under `## Milestones` in a DIRECTION.md body."""
    titles: list[str] = []
    current: str | None = None
    for line in text.splitlines():
        heading = DIRECTION_HEADING.match(line)
        if heading:
            current = heading.group(1)
            continue
        if current == "Milestones":
            item = DIRECTION_MILESTONE_LINE.match(line)
            if item:
                titles.append(item.group(1).strip())
    return titles


def load_direction(repo: str) -> str | None:
    """Read the target repository's merged direction, preserving missing versus unknown."""

    def rest() -> str | None:
        try:
            _, body = api_json(
                "GET",
                f"/repos/{repo}/contents/{DIRECTION_FILE}",
                operation="github.plan.direction_read",
                is_write=False,
                bucket="rest_core",
                failed_step="read_direction",
            )
        except PlanError as exc:
            status = (exc.api_result or {}).get("status")
            if status == 404:
                return None
            raise PlanError(
                f"could not read {DIRECTION_FILE} from {repo}: {github_api_core.redact_string(str(exc))}",
                failure=exc.failure,
                api_result=exc.api_result,
            ) from exc
        if isinstance(body, dict) and isinstance(body.get("content"), str):
            import base64

            return base64.b64decode(body["content"]).decode()
        raise PlanError(
            f"could not read {DIRECTION_FILE} from {repo}: response did not contain file content",
            failure=github_api_core.FailureDetail(
                cause="read_failure",
                message="direction file response did not contain content",
                retryable=False,
                fallback_eligible=False,
                disposition="stop",
                failed_step="read_direction",
            ),
        )

    def graph(reader: github_read.GitHubReader) -> str | None:
        owner, name = repo.split("/", 1)
        data = github_plan_graph.query_data(
            reader,
            f"query {{ repository(owner:{json.dumps(owner)},name:{json.dumps(name)}) {{ "
            f'object(expression:"HEAD:{DIRECTION_FILE}") {{ ... on Blob {{ text isBinary isTruncated }} }} }} rateLimit {{ cost remaining resetAt }} }}',
            step="read_direction",
            operation="github.plan.direction_read",
        )
        repository = data.get("repository")
        if not isinstance(repository, dict) or "object" not in repository:
            raise github_read.GitHubReadShapeError("Direction repository unavailable")
        blob = repository["object"]
        if blob is None:
            return None
        if (
            not isinstance(blob, dict)
            or not isinstance(blob.get("text"), str)
            or blob.get("isBinary") is not False
            or blob.get("isTruncated") is not False
        ):
            raise github_read.GitHubReadShapeError("Direction file content unavailable or truncated")
        return blob["text"]

    return planning_read(repo, f"direction:{repo.casefold()}", graph, rest, enabled=not CURRENT_IS_WRITE)

def check_direction_lists_milestone(title: str, direction_text: str | None, *, repo: str) -> dict[str, Any]:
    """Refuse a milestone the repository's merged direction file does not name.

    No file means the repository has not adopted one, and the write proceeds as
    before. Once the file exists it is the only source of milestone titles, so
    an agent cannot add, rename to, or reopen a waypoint the owner never approved.
    """
    if direction_text is None:
        return {"direction": "not_adopted"}
    listed = direction_milestone_titles(direction_text)
    if title in listed:
        return {"direction": "listed", "direction_source": f"{repo}:{DIRECTION_FILE}"}
    raise PlanError(
        f"milestone title is not listed under '## Milestones' in {repo}:{DIRECTION_FILE}: {title!r}. "
        "List the title in DIRECTION.md first: a direction session drafts that pull request; "
        "executing agents escalate under the direction skill.",
        failure=github_api_core.FailureDetail(
            cause="validation_error",
            message="milestone not listed in DIRECTION.md",
            retryable=False,
            fallback_eligible=False,
            disposition="stop",
            write_outcome="not_started",
            failed_step="check_direction",
        ),
    )


def cmd_milestone_create(args: argparse.Namespace) -> None:
    repo = default_repo(args.repo)
    direction = check_direction_lists_milestone(args.title, load_direction(repo), repo=repo)
    gh_cmd, expected_actor = milestone_route()
    emit(
        direction
        | github_milestone_core.create_milestone(
            repo,
            args.title,
            description=milestone_description(args),
            due_on=args.due_on,
            state=args.state,
            operation=CURRENT_OPERATION,
            actor=None,
            expected_actor=expected_actor,
            gh_cmd=gh_cmd,
        )
    )


def cmd_milestone_update(args: argparse.Namespace) -> None:
    repo = default_repo(args.repo)
    gh_cmd, expected_actor = milestone_route()
    direction: dict[str, Any] = {}
    if args.title is not None or args.state == "open":
        # A rename is a create by another name, and reopening a retired milestone
        # is a create by yet another; the effective title must be listed.
        effective = args.title
        if effective is None:
            shown = github_milestone_core.show_milestone(
                repo,
                args.milestone,
                operation=CURRENT_OPERATION,
                actor=None,
                expected_actor=expected_actor,
                gh_cmd=gh_cmd,
            )
            effective = str(shown["milestone"]["title"])
        direction = check_direction_lists_milestone(effective, load_direction(repo), repo=repo)
    description = milestone_description(args)
    updates: dict[str, Any] = {}
    if description is not None:
        updates["description"] = description
    if args.title is not None:
        updates["title"] = args.title
    if args.due_on is not None:
        updates["due_on"] = args.due_on
    if args.clear_due_on:
        updates["clear_due_on"] = True
    if args.state is not None:
        updates["state"] = args.state
    emit(
        direction
        | github_milestone_core.update_milestone(
            repo,
            args.milestone,
            **updates,
            operation=CURRENT_OPERATION,
            actor=None,
            expected_actor=expected_actor,
            gh_cmd=gh_cmd,
        )
    )


ISSUE_LAST_EDITED_QUERY = """
query($owner: String!, $name: String!, $number: Int!) {
  repository(owner: $owner, name: $name) {
    issue(number: $number) { lastEditedAt }
  }
}
"""


def owner_decision_refusal(message: str, *, cause: str = "validation_error") -> PlanError:
    return PlanError(
        message,
        failure=github_api_core.FailureDetail(
            cause=cause,
            message="not-planned close needs scope-cut evidence or the Director's decision",
            retryable=False,
            fallback_eligible=False,
            disposition="stop",
            write_outcome="not_started",
            failed_step="check_owner_decision",
        ),
    )


OWNER_DECISION_COMMENT_QUERY = """
query($id: ID!) {
  node(id: $id) {
    ... on IssueComment { databaseId body createdAt lastEditedAt }
  }
}
"""


def unedited_owner_decision(comment: dict[str, Any], *, repository: str) -> bool:
    """Require explicit edit-history evidence matching the recorded comment."""
    node_id = comment.get("node_id")
    if not isinstance(node_id, str) or not node_id:
        return False
    _, data = api_json(
        "POST", "/graphql",
        {"query": OWNER_DECISION_COMMENT_QUERY, "variables": {"id": node_id}},
        is_write=False, failed_step="read_owner_decision_edit_history", repository=repository,
    )
    node = (data.get("data") or {}).get("node")
    if data.get("errors") or not isinstance(node, dict) or "lastEditedAt" not in node:
        raise PlanError("Director decision edit history is unavailable")
    return (
        node["lastEditedAt"] is None
        and node.get("databaseId") == comment.get("id")
        and node.get("body") == comment.get("body")
        and node.get("createdAt") == comment.get("created_at")
    )


def owner_reaction_decision(
    issue_repo: str, number: int, comment: dict[str, Any], status_updated_at: str,
) -> dict[str, Any] | None:
    # An exact first line binds the reaction to this issue and this action.
    body = comment.get("body")
    if not isinstance(body, str) or not re.fullmatch(
        rf"(?:Director|Owner) decision: Close (?i:{re.escape(issue_repo)})?#{number} as not planned\.",
        body.splitlines()[0] if body else "",
    ):
        return None
    comment_id = comment.get("id")
    if not isinstance(comment_id, int) or isinstance(comment_id, bool):
        return None
    if not unedited_owner_decision(comment, repository=issue_repo):
        return None
    _, reactions = collect_paged_rest_items(
        f"/repos/{issue_repo}/issues/comments/{comment_id}/reactions",
        query={}, bucket="rest_core", step_prefix="owner_decision_reactions",
    )
    for reaction in reactions:
        login = (reaction.get("user") or {}).get("login")
        reacted_at = reaction.get("created_at")
        created_at = comment.get("created_at")
        try:
            times = [datetime.fromisoformat(value.replace("Z", "+00:00")) for value in
                     (reacted_at, created_at, status_updated_at)]
            if any(value.tzinfo is None for value in times):
                continue
        except (ValueError, TypeError, AttributeError):
            continue
        if (
            reaction.get("content") == "+1"
            and isinstance(login, str) and login.casefold() == issue_repo.split("/", 1)[0].casefold()
            and isinstance(reacted_at, str) and isinstance(created_at, str)
            and times[0] > times[2] and times[0] >= times[1]
            and unedited_owner_decision(comment, repository=issue_repo)
        ):
            return {
                "approval": "owner_reaction", "comment_url": comment.get("html_url"),
                "reaction_id": reaction.get("id"), "reacted_at": reacted_at,
            }
    return None


SCOPE_CUT_EDITS_QUERY = """
query($owner: String!, $name: String!, $number: Int!, $cursor: String) {
  repository(owner: $owner, name: $name) {
    issue(number: $number) {
      userContentEdits(first: 100, after: $cursor) {
        nodes { editor { login __typename } }
        pageInfo { hasNextPage endCursor }
      }
    }
  }
}
"""


PROTECTED_SCOPE = re.compile(r"^(?:(?:Director|Owner) decision\b|Track:)", re.IGNORECASE | re.MULTILINE)
PROTECTED_SCOPE_LABEL = re.compile(
    r"\b(?:client|customer|security|vulnerability|incident|outage|production|live[- ]site|outside[- ]user)\b",
    re.IGNORECASE,
)


# https://github.com/cbusillo/direction/issues/152

def scope_cut_admission_rejection(
    issue_repo: str, number: int, issue: dict[str, Any], comments: list[dict[str, Any]],
) -> str | None:
    if not issue_body_is_fully_managed(issue):
        return "issue author is not a known managed agent"
    text = str(issue.get("title") or "") + "\n" + str(issue.get("body") or "")
    if PROTECTED_SCOPE.search(text) or any(PROTECTED_SCOPE_LABEL.search(label) for label in normalize_labels(issue.get("labels"))):
        return "issue records a protected request, classification or decision"
    owner = issue_repo.split("/", 1)[0].casefold()
    agents = {login.casefold() for login in wait_authors(issue_repo)} - {owner}
    for comment in comments:
        author = issue_author_login(comment)
        if not author or author.casefold() not in agents or PROTECTED_SCOPE.search(str(comment.get("body") or "")):
            return "discussion includes a human, unknown author or protected decision"
    _, events = collect_paged_rest_items(
        f"/repos/{issue_repo}/issues/{number}/timeline", query={}, bucket="rest_core",
        step_prefix="scope_cut_timeline",
    )
    if not any(event.get("event") == "milestoned" for event in events):
        return "milestone assignment history is missing"
    for event in events:
        actor = (event.get("actor") or event.get("user") or {}).get("login")
        if not isinstance(actor, str) or actor.casefold() not in agents:
            return "timeline includes a human or unknown actor"
    editor_rejection = scope_cut_editor_rejection(issue_repo, number, agents)
    if editor_rejection:
        return editor_rejection
    reaction_paths = [f"/repos/{issue_repo}/issues/{number}/reactions"]
    for comment in comments:
        if not isinstance(comment.get("id"), int):
            return "comment identity is missing for reaction evidence"
        reaction_paths.append(f"/repos/{issue_repo}/issues/comments/{comment['id']}/reactions")
    for path in reaction_paths:
        _, reactions = collect_paged_rest_items(path, query={}, bucket="rest_core", step_prefix="scope_cut_reactions")
        if any(str((reaction.get("user") or {}).get("login") or "").casefold() not in agents for reaction in reactions):
            return "issue or comment reactions include a human or unknown actor"
    return None


def scope_cut_editor_rejection(issue_repo: str, number: int, agents: set[str]) -> str | None:
    repo_owner, repo_name = issue_repo.split("/", 1)
    cursor = None
    seen: set[str] = set()
    while True:
        _, data = api_json("POST", "/graphql", {"query": SCOPE_CUT_EDITS_QUERY,
            "variables": {"owner": repo_owner, "name": repo_name, "number": number, "cursor": cursor}},
            is_write=False, failed_step="scope_cut_editors", repository=issue_repo)
        if data.get("errors"):
            raise PlanError("Body edit history is unavailable")
        edits = data["data"]["repository"]["issue"]["userContentEdits"]
        for edit in edits["nodes"]:
            editor = edit.get("editor") or {}
            login = editor.get("login")
            if editor.get("__typename") == "Bot" and isinstance(login, str):
                login += "[bot]"
            if not isinstance(login, str) or login.casefold() not in agents:
                return "body edit history includes a human or unknown editor"
        page = edits["pageInfo"]
        if page["hasNextPage"] is False:
            return None
        cursor = page.get("endCursor")
        if page["hasNextPage"] is not True or not isinstance(cursor, str) or not cursor or cursor in seen:
            raise PlanError("Body edit history pagination is incomplete")
        seen.add(cursor)


def check_owner_decides_not_planned(
    issue_repo: str, number: int, issue: dict[str, Any], *, scope_cut_reason: str = "",
) -> dict[str, Any]:
    milestone = issue.get("milestone")
    title = milestone.get("title") if isinstance(milestone, dict) else None
    if not isinstance(title, str):
        return {"required": False, "reason": "no_milestone"}
    direction_text = load_direction(issue_repo)
    if direction_text is None or title not in direction_milestone_titles(direction_text):
        return {"required": False, "reason": "milestone_not_listed_in_direction"}

    repo_owner, repo_name = issue_repo.split("/", 1)
    try:
        _, data = api_json(
            "POST",
            "/graphql",
            {
                "query": ISSUE_LAST_EDITED_QUERY,
                "variables": {"owner": repo_owner, "name": repo_name, "number": number},
            },
            is_write=False,
            failed_step="read_issue_last_edited",
            repository=issue_repo,
        )
        last_edited = data["data"]["repository"]["issue"]["lastEditedAt"]
    except (PlanError, KeyError, TypeError) as exc:
        raise owner_decision_refusal(
            f"Cannot close {issue_repo}#{number} as not planned: could not read when its "
            f"Current Status was last updated ({github_api_core.redact_string(str(exc))}).",
            cause="read_failure",
        ) from exc
    status_updated_at = last_edited or issue.get("created_at")
    if not isinstance(status_updated_at, str):
        raise owner_decision_refusal(
            f"Cannot close {issue_repo}#{number} as not planned: the issue has no creation or edit time.",
            cause="read_failure",
        )

    _, comments = read_planning_connection(issue_repo, number, "comments")
    for comment in comments:
        author = (comment.get("user") or {}).get("login")
        created_at = comment.get("created_at")
        if (
            isinstance(author, str)
            and author.casefold() == repo_owner.casefold()
            and isinstance(created_at, str)
            and created_at > status_updated_at
            and re.fullmatch(rf"(?:(?:Director|Owner) decision: )?Close (?i:{re.escape(issue_repo)})?#{number} as not planned\.",
                             str(comment.get("body") or "").splitlines()[0].rstrip() if comment.get("body") else "") is not None
        ):
            return {
                "required": True,
                "milestone": title,
                "status_updated_at": status_updated_at,
                "comment_url": comment.get("html_url"),
            }
    try:
        for comment in comments:
            decision = owner_reaction_decision(issue_repo, number, comment, status_updated_at)
            if decision is not None:
                return {"required": True, "milestone": title, "status_updated_at": status_updated_at} | decision
    except (PlanError, KeyError, TypeError, AttributeError) as exc:
        raise owner_decision_refusal(
            f"Cannot close {issue_repo}#{number} as not planned: could not verify the owner's "
            "reaction and the decision's edit history.", cause="read_failure",
        ) from exc
    scope_rejection = "scope-cut reason is missing"
    try:
        if scope_cut_reason.strip():
            scope_rejection = scope_cut_admission_rejection(issue_repo, number, issue, comments)
    except (PlanError, KeyError, TypeError, AttributeError) as exc:
        raise owner_decision_refusal(
            f"Cannot close {issue_repo}#{number} as not planned: scope-cut admission evidence is unavailable "
            f"({github_api_core.redact_string(str(exc))}). Recover the read before retrying.",
            cause="read_failure",
        ) from exc
    if scope_rejection is None:
        return {"required": False, "reason": "agent_attested_scope_cut", "milestone": title,
                "scope_cut_reason": scope_cut_reason.strip()}
    raise owner_decision_refusal(
        f"Cannot close {issue_repo}#{number} as not planned: {scope_rejection}. It is in milestone {title!r} listed in "
        f"{issue_repo}:{DIRECTION_FILE}, and no comment by the repository owner {repo_owner!r} after the "
        f"last Current Status update ({status_updated_at}) records the decision. Review and correct missing scope-cut evidence "
        "through this helper first. On a scope cut, --comment or --comment-file attests that the requirement is "
        "agent-added beyond the agreed outcome. For Director-admitted work, the Director can post a comment starting with "
        f'"Close {issue_repo}#{number} as not planned.", or react with thumbs-up to an unedited comment whose first line is '
        f"\"Director decision: Close {issue_repo}#{number} as not planned.\", then rerun; do not close it another way."
    )


def cmd_milestone_close(args: argparse.Namespace) -> None:
    repo = default_repo(args.repo)
    gh_cmd, expected_actor = milestone_route()
    emit(
        github_milestone_core.close_milestone(
            repo,
            args.milestone,
            operation=CURRENT_OPERATION,
            actor=None,
            expected_actor=expected_actor,
            gh_cmd=gh_cmd,
        )
    )


def build_parser() -> argparse.ArgumentParser:
    parser = github_api_core.TerminalArgumentParser(description="Compact GitHub issue planning helper")
    parser.add_argument("--repo", help="Default OWNER/REPO for issue refs")
    sub = parser.add_subparsers(
        dest="command",
        required=True,
        parser_class=github_api_core.TerminalArgumentParser,
    )

    p = sub.add_parser("index", help="Compact issue index, no bodies")
    repository_scope.add_include_archived_argument(p)
    p.add_argument("--state", default="open", choices=["open", "closed", "all"])
    p.add_argument("--limit", type=positive_limit, default=20)
    p.add_argument("--label")
    p.set_defaults(func=cmd_index)

    p = sub.add_parser("search", help="Compact issue and pull request search, no bodies")
    repository_scope.add_include_archived_argument(p)
    p.add_argument("query")
    p.add_argument("--state", default="all", choices=["open", "closed", "all"])
    p.add_argument("--limit", type=positive_limit, default=20)
    p.set_defaults(func=cmd_search)

    p = sub.add_parser("show", help="Show issue sections and all comments")
    p.add_argument("--batch-read", action="store_true", help="Compatibility option; complete GraphQL reads are the default")
    p.add_argument("issue")
    p.add_argument("--full", action="store_true", help="Include the entire body instead of selected sections")
    p.add_argument("--launch-check", action="store_true", help="Read current ownership and delivery holds for a new execution worker; never claim")
    p.add_argument("--worker", help="Intended execution worker for named-recipient routing; does not claim or waive custody checks")
    p.add_argument("--admission", help="Admission the execution worker will claim")
    p.add_argument("--admission-link", action="append", default=[], metavar="URL", help="Exact claim admission evidence; repeat for each occurrence")
    p.add_argument("--read-only", action="store_true", help="Allow a launch check to answer waits without claiming or changing held work")
    p.add_argument("--resume-from", help="Existing source claim comment ID or URL for a retained-delivery launch check")
    p.add_argument("--wait-resolved", help="Existing scoped prerequisite evidence for a retained-source launch; preserves product waits")
    p.add_argument("--sections", nargs="+")
    p.set_defaults(func=cmd_show)

    p = sub.add_parser("release-claim", help="Release an abandoned automation claim with verified closed-session evidence")
    p.add_argument("issue")
    p.add_argument("--claim-comment", type=int, required=True)
    p.add_argument("--evidence-comment", required=True, help="Canonical closed-session attestation issue-comment URL")
    p.add_argument("--role", choices=["supervisor", "direction"], required=True)
    p.add_argument("--session", required=True, help="Releasing session's actual native ID")
    p.add_argument("--confirm-session-ended", action="store_true", help="Attest verified closure, including unavailable peer inventory")
    p.add_argument("--termination-record", type=pathlib.Path, help="Private crash record; freshly verifies source-host process, native transcript and terminal evidence")
    p.add_argument("--related-claim-comment", action="append", type=int, default=[])
    p.add_argument("--retained-pr", action="append", default=[])
    p.add_argument("--dry-run", action="store_true")
    p.set_defaults(func=cmd_release_claim)

    p = sub.add_parser("release", help="Release this session's own claim with the exact directive and a handoff")
    p.add_argument("issue")
    p.add_argument("--claim-comment", type=int, required=True)
    p.add_argument("--session", required=True, help="This session's native ID, as claimed")
    p.add_argument("--handoff-file", help="Handoff narrative posted below the directive; - reads stdin")
    p.add_argument("--next-actor", help="Required here or as a Next actor line in the handoff")
    p.add_argument("--retained-pr", action="append", default=[], help="This session's other-branch PR to name in the retained handoff")
    p.add_argument("--exclude-pr", action="append", default=[], help="Another session's discovered PR to preserve without adopting")
    p.add_argument("--agent", choices=github_agent.FAMILIES, help="Running family; defaults to harness detection")
    p.add_argument("--dry-run", action="store_true")
    p.set_defaults(func=cmd_release)

    p = sub.add_parser("claim", help="Recheck, record, and read back issue or PR ownership before work")
    p.add_argument("issue")
    p.add_argument("--agent", choices=github_agent.FAMILIES, help="Running family; defaults to harness detection")
    p.add_argument("--agent-override", metavar="REASON", help="Record an explicit Director override for this session")
    p.add_argument("--worker", required=True)
    p.add_argument("--session", required=True)
    p.add_argument("--branch", required=True, help="Exact branch for this claim; create or continue its verified worktree only after claim succeeds")
    p.add_argument("--next-action", required=True)
    p.add_argument("--resume-from", help="Original released claim comment ID, or its exact source issue claim URL for retained PR or canonical-parent work")
    p.add_argument("--planning-checkout", help="Canonical planning repository checkout for cross-repository ownership inventory")
    p.add_argument("--wait-resolved", help="Existing resolution evidence for a recorded wait/hold; grants no new authority")
    p.add_argument("--admission", choices=github_plan_claim.ADMISSIONS,
                   help="Which overall Order rule admits this work; milestone records its Track citation without changing dependencies")
    p.add_argument("--admission-link", action="append", default=[], metavar="URL",
                   help="Issue or PR URL, optionally with #issuecomment-ID; preserves the cited comment; repeat-stop needs both occurrences")
    p.add_argument("--admission-unlinked", metavar="REASON",
                   help="Deprecated compatibility context; never replaces Track evidence")
    p.set_defaults(func=cmd_claim)

    p = sub.add_parser("wait", help="Report legacy evidence or record a reviewed structured wait; never parses prose")
    p.add_argument("issue", nargs="?")
    p.add_argument("--all", action="store_true", help="Read every open issue/discussion and list records needing one review")
    choice = p.add_mutually_exclusive_group()
    choice.add_argument("--clear", action="store_true", help="Record verified absence/resolution after full review")
    choice.add_argument("--waiting-for", action="append", help="Person, decision or external event; repeat for every wait")
    p.add_argument("--ask-url", action="append", help="Comment that asks the named person; repeat per person wait, in order")
    p.add_argument("--ends-when", action="append", help="Observable ending condition; repeat in the same order as --waiting-for")
    p.add_argument("--evidence", help="Existing decision or full-record review evidence; grants no authority")
    p.add_argument("--release-product", help="Bind the first wait to this Launchplane product's next successful production release")
    p.add_argument("--release-commit", help="Full product source commit that production must include before resolving this wait")
    p.add_argument("--release-next-action", help="Concrete next agent action after that release")
    p.add_argument("--not-before", help="First wait ends on this YYYY-MM-DD or timezone-qualified timestamp")
    p.add_argument("--event", help="First wait ends on this JSON event, using the reopen-trigger kinds")
    p.add_argument("--recheck", help="YYYY-MM-DD when an agent rechecks each wait nothing else checks; never ends the wait")
    p.set_defaults(func=cmd_wait)

    p = sub.add_parser("create", help="Create a durable plan issue")
    p.add_argument("title", nargs="?", help="Issue title (positional)")
    p.add_argument("--title", dest="title_flag", help="Issue title (flag)")
    p.add_argument("--body")
    p.add_argument("--body-file")
    p.add_argument("--agent", choices=github_agent.FAMILIES, help="Assign this issue to an agent family")
    p.add_argument("--label", action="append")
    p.add_argument("--milestone")
    p.add_argument("--project")
    p.add_argument("--force", action="store_true")
    p.add_argument("--focus", choices=["Now", "Next", "Waiting", "Later"], help="Explicit Project field edit; not part of routine planning")
    p.add_argument("--manager", help="Explicit Project field edit; configured managers are not copied")
    p.add_argument("--finish-line", help="Set the issue body's Finish Line only")
    choice = p.add_mutually_exclusive_group()
    choice.add_argument("--wait-clear", action="store_true", help="Record reviewed absence of person/event/owner holds at creation")
    choice.add_argument("--waiting-for", action="append", help="Record every person/event hold; repeat per wait")
    p.add_argument("--ask-url", action="append", help="Comment that asks the named person; repeat per person wait, in order")
    p.add_argument("--ends-when", action="append", help="Ending condition for each wait, in order")
    p.add_argument("--wait-evidence", help="Existing decision or full-record review evidence")
    p.add_argument("--release-product", help="Bind the first wait to this Launchplane product's next successful production release")
    p.add_argument("--release-commit", help="Full product source commit that production must include before resolving this wait")
    p.add_argument("--release-next-action", help="Concrete next agent action after that release")
    p.add_argument("--not-before", help="First wait ends on this YYYY-MM-DD or timezone-qualified timestamp")
    p.add_argument("--event", help="First wait ends on this JSON event, using the reopen-trigger kinds")
    p.add_argument("--recheck", help="YYYY-MM-DD when an agent rechecks each wait nothing else checks; never ends the wait")
    p.set_defaults(func=cmd_create)

    p = sub.add_parser("update-section", help="Patch one markdown section")
    p.add_argument("issue")
    p.add_argument("section")
    p.add_argument("--body", help="Section text; empty input clears prose but preserves Current Status actor and machine records")
    p.add_argument("--body-file", help="Read section text from a file, or '-' for stdin; same empty-input behavior as --body")
    p.add_argument("--next-actor", help="Current Status actor; otherwise supply its line or preserve the existing actor")
    p.set_defaults(func=cmd_update_section)

    p = sub.add_parser("link", help="Create native issue relationships")
    p.add_argument("issue")
    p.add_argument("relationship", choices=["blocked-by", "blocks", "subissue", "related"])
    p.add_argument("target")
    p.set_defaults(func=cmd_link)

    p = sub.add_parser("unlink", help="Remove native issue relationships")
    p.add_argument("issue")
    p.add_argument("relationship", choices=["blocked-by", "blocks", "subissue", "related"])
    p.add_argument("target")
    p.set_defaults(func=cmd_unlink)

    p = sub.add_parser("deps", help="Show dependencies and sub-issues")
    p.add_argument("issue")
    p.set_defaults(func=cmd_deps)

    p = sub.add_parser("next", help="Rank the next actionable durable plans")
    p.add_argument("--full-output", action="store_true", help="Include full discussion bodies and comments; default rows retain counts, sources and coverage")
    p.add_argument("--batch-read", action="store_true", help="Compatibility option for repository-local GraphQL reads")
    repository_scope.add_include_archived_argument(p)
    p.add_argument("--agent", choices=github_agent.FAMILIES, help="Running family; defaults to harness detection")
    p.add_argument("--milestone", help="Limit selection to one milestone by number or title")
    p.add_argument("--limit", type=positive_limit, default=5,
                   help="How many ranked results to return (default %(default)s); does not widen evaluation")
    p.add_argument("--scan-limit", type=positive_limit, help=f"Optional evaluation bound; global next reads all work by default, repository-local next defaults to {NEXT_DEFAULT_SCAN_LIMIT}")
    p.add_argument("--repo-limit", type=positive_limit, help="Global next: bound accessible repository inventory (default all)")
    p.add_argument("--repository-issue-limit", type=positive_limit, help="Global next: optional open issue inventory bound (default all)")
    p.add_argument("--comment-limit", type=positive_limit, help="Comments per evaluated issue (default all)")
    p.add_argument("--read-workers", type=positive_limit, choices=range(1, 17), default=8, help="Global next: concurrent read workers (default %(default)s)")
    p.add_argument("--time-budget", type=positive_limit, default=0, help="Global next: optional read deadline in seconds (default none)")
    p.set_defaults(func=cmd_next)

    p = sub.add_parser("close", help="Close a completed or not-planned plan safely")
    p.add_argument("issue")
    trigger_options = p.add_mutually_exclusive_group()
    trigger_options.add_argument("--reopen-trigger", help="Version-1 structured reopen-trigger JSON; published before closure")
    trigger_options.add_argument("--clear-reopen-trigger", metavar="EVIDENCE", help="Retire a handled reopen trigger and its discovery label")
    p.add_argument("--planning-checkout", help="Target repository checkout for planning metadata outside automatic discovery")
    p.add_argument("--reason", help="Closure reason (default completed; trigger-only updates preserve an already-closed reason)")
    p.add_argument("--unanswered-decision", metavar="COMMENT_URL",
                   help="The Director's comment on this issue, or a Director decision record they approved, to close over unanswered outside comments")
    p.add_argument("--comment", dest="body")
    p.add_argument("--comment-file", dest="body_file")
    p.add_argument("--owner")
    p.add_argument("--project")
    p.set_defaults(func=cmd_close)

    p = sub.add_parser("reconcile-landing", help="Reconcile landed source metadata and native parent/dependent status; report unproved finish lines")
    p.add_argument("--pr", type=int, required=True)
    p.add_argument("--apply", action="store_true", help="Repair already-closed automation-owned plans; default is read-only")
    p.set_defaults(func=cmd_reconcile_landing)

    p = sub.add_parser("reconcile-status", help="Read an issue's native status and wait evidence")
    p.add_argument("issue")
    p.add_argument("--planning-checkout", help="Verified target repository checkout used for root and same-repository configuration")
    p.add_argument("--include-dependents", action="store_true", help="Also refresh direct native parents and blocking dependents")
    p.add_argument("--apply", action="store_true", help="Accepted for existing recovery commands; status is read-only")
    p.set_defaults(func=cmd_reconcile_status)

    p = sub.add_parser("project-add", help="Add issue to a personal/org Project")
    p.add_argument("issue")
    p.add_argument("--owner")
    p.add_argument("--project")
    p.set_defaults(func=cmd_project_add)

    p = sub.add_parser("project-set", help="Set explicitly requested Project fields (no default writes)")
    p.add_argument("issue")
    p.add_argument("--owner")
    p.add_argument("--project")
    p.add_argument("--focus", choices=["Now", "Next", "Waiting", "Later"])
    p.add_argument("--manager")
    p.add_argument("--finish-line")
    p.add_argument("--item-id", help="Project item id returned by project-add; avoids rediscovery")
    p.set_defaults(func=cmd_project_set)

    p = sub.add_parser("project-list", help="List Projects for an owner")
    p.add_argument("--owner", required=True)
    p.add_argument("--limit", type=int, default=30)
    p.add_argument("--closed", action="store_true")
    p.set_defaults(func=cmd_project_list)

    p = sub.add_parser("ensure-labels", help="Create routing, share and type labels when missing")
    p.set_defaults(func=cmd_ensure_labels)

    p = sub.add_parser("milestone-list", help="List repository milestones")
    p.add_argument("--state", default="open", choices=["open", "closed", "all"])
    p.add_argument("--limit", type=positive_limit, default=100)
    p.set_defaults(func=cmd_milestone_list)

    p = sub.add_parser("milestone-show", help="Show one milestone by number or exact title")
    p.add_argument("milestone")
    p.set_defaults(func=cmd_milestone_show)

    p = sub.add_parser("milestone-create", help="Create an exact-title-idempotent milestone")
    p.add_argument("title")
    p.add_argument("--description")
    p.add_argument("--description-file")
    p.add_argument("--due-on")
    p.add_argument("--state", default="open", choices=["open", "closed"])
    p.set_defaults(func=cmd_milestone_create)

    p = sub.add_parser("milestone-update", help="Update or reopen a milestone")
    p.add_argument("milestone")
    p.add_argument("--title")
    p.add_argument("--description")
    p.add_argument("--description-file")
    due_on_group = p.add_mutually_exclusive_group()
    due_on_group.add_argument("--due-on")
    due_on_group.add_argument("--clear-due-on", action="store_true")
    p.add_argument("--state", choices=["open"])
    p.set_defaults(func=cmd_milestone_update)

    p = sub.add_parser("milestone-close", help="Guarded-close a milestone with no open items")
    p.add_argument("milestone")
    p.set_defaults(func=cmd_milestone_close)

    return parser


def command_repository(args: argparse.Namespace) -> str | None:
    """Bind single-repository commands without narrowing owner/global discovery."""
    if getattr(args, "issue", None):
        # A qualified issue overrides --repo, which is only its default.
        return issue_ref(claim_reference(args).issue, args.repo or "")[0] or default_repo()
    if args.repo:
        return args.repo
    if args.command == "project-list":
        return None
    if args.command == "search" and search_has_scope(args.query):
        return None
    repo = default_repo()
    if args.command == "next" and github_direction_next.is_direction_repository(repo):
        return None
    return repo


def main() -> None:
    global CURRENT_OPERATION, CURRENT_TRANSPORT, CURRENT_BUCKET, CURRENT_IS_WRITE
    global CURRENT_RETRY_FIELDS, CURRENT_RETRY_SUMMARY
    CURRENT_RETRY_FIELDS = {}
    CURRENT_RETRY_SUMMARY = None
    parser = build_parser()
    try:
        args = parser.parse_args()
    except github_api_core.ArgumentParsingError as exc:
        command = github_api_core.requested_subcommand(sys.argv[1:], set(PLAN_COMMAND_CONTEXT))
        CURRENT_OPERATION = f"github.plan.{command.replace('-', '_')}"
        CURRENT_TRANSPORT, CURRENT_BUCKET, CURRENT_IS_WRITE = PLAN_COMMAND_CONTEXT.get(
            command,
            ("helper", "unknown", False),
        )
        failure = github_api_core.FailureDetail(
            cause="validation_error",
            message=str(exc),
            retryable=False,
            fallback_eligible=False,
            disposition="stop",
            write_outcome="not_started" if CURRENT_IS_WRITE else None,
            failed_step="argument_parsing",
        )
        return die(
            str(exc),
            code=2,
            error_code="validation_error",
            failure=failure,
        )
    CURRENT_OPERATION = f"github.plan.{args.command.replace('-', '_')}"
    CURRENT_TRANSPORT, CURRENT_BUCKET, CURRENT_IS_WRITE = PLAN_COMMAND_CONTEXT.get(
        args.command,
        ("helper", "unknown", False),
    )
    if args.command == "wait" and not args.clear and not args.waiting_for:
        CURRENT_IS_WRITE = False
    previous_repo = os.environ.get("GH_REPO")
    try:
        target_repo = command_repository(args)
        if target_repo and not args.repo and getattr(args, "issue", None) and not repo_from_git():
            # Without a GitHub checkout a qualified issue is the only repository
            # the command names, so it is also the default for its other references.
            args.repo = target_repo
        # Bind readers, probes and transport before any cache is prepared.
        if target_repo:
            os.environ["GH_REPO"] = target_repo
        args.func(args)
    except ClassifiedPlanError as exc:
        die(
            str(exc),
            code=130 if plan_cancelled(exc) else 1,
            error_code="cancelled" if plan_cancelled(exc) else exc.code,
            retry_at=exc.retry_at,
            failure=exc.failure,
            api_result=exc.api_result,
            extra_payload=exc.payload,
        )
    except PlanError as exc:
        error_code = exc.failure.cause if exc.failure else classify_project_error(str(exc))
        die(
            str(exc),
            code=130 if plan_cancelled(exc) else 1,
            error_code=error_code,
            failure=exc.failure,
            api_result=exc.api_result,
            extra_payload=exc.payload,
        )
    except github_milestone_core.MilestoneError as exc:
        die(
            str(exc),
            code=130 if exc.failure.cause == "cancelled" else 1,
            error_code=exc.failure.cause,
            failure=exc.failure,
            api_result=exc.api_result,
            extra_payload=exc.payload,
        )
    except KeyboardInterrupt:
        failure = github_api_core.FailureDetail(
            cause="cancelled",
            message="Interrupted",
            retryable=False,
            fallback_eligible=False,
            disposition="stop",
            write_outcome="unknown" if CURRENT_IS_WRITE else None,
        )
        die("Interrupted", code=130, error_code="cancelled", failure=failure)
    finally:
        if previous_repo is None:
            os.environ.pop("GH_REPO", None)
        else:
            os.environ["GH_REPO"] = previous_repo


if __name__ == "__main__":
    main()
