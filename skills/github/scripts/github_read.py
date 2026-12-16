#!/usr/bin/env python3
# /// script
# requires-python = ">=3.13"
# dependencies = []
# ///
"""Shared REST-first readers for GitHub metadata used by public helpers."""

from __future__ import annotations

import argparse
import copy
import fcntl
import hashlib
import json
import math
import os
import pathlib
import random
import re
import subprocess
import threading
import time
import urllib.parse
import uuid
from dataclasses import replace
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import datetime
from typing import Any, NamedTuple, NoReturn, Optional, Self

import github_api as github_api_core
import github_http_cache
import github_identity
import github_plan_status
import github_request_usage
import github_repository_scope
from github_plan_status.workflow_runs import current_workflow_runs, workflow_execution_identity


SCRIPT_DIR = pathlib.Path(__file__).resolve().parent
DEFAULT_GH = os.environ.get("GITHUB_READ_GH") or str(SCRIPT_DIR / "gh-with-env-token")
EXPECTED_ACTOR = github_identity.automation_login()
WORKFLOW_SETTLEMENT_GRACE_SECONDS = 300
GRAPHQL_REPOSITORY_BATCH_SIZE = 100
GRAPHQL_INVENTORY_PAGE_LIMIT = 100
SHARED_QUERY_WINDOW = 300
SHARED_QUERY_ENV = "GITHUB_ROUTINE_QUERY_READS"
SHARED_QUERY_OPERATIONS = {"github.plan.next", "github.comment_radar"}
SHARED_QUERY_MAX_ENTRIES = 2048
SHARED_QUERY_MAX_BYTES = 64 * 1024 * 1024
_query_usage_lock = threading.Lock()
_query_usage: dict[str, float | int] = {"reused": 0, "oldest_age_seconds": 0.0, "unavailable": 0}
FAILED_CHECK_CONCLUSIONS = {"failure", "timed_out", "cancelled", "action_required", "startup_failure"}
PASSED_CHECK_CONCLUSIONS = {"success", "neutral", "skipped"}
MERGE_STATE_STATUS = {
    "behind": "BEHIND",
    "blocked": "BLOCKED",
    "clean": "CLEAN",
    "dirty": "DIRTY",
    "draft": "DRAFT",
    "has_hooks": "HAS_HOOKS",
    "unknown": "UNKNOWN",
    "unstable": "UNSTABLE",
}


def poll_interval(headers: dict[str, str]) -> float:
    try:
        value = float(headers.get("x-poll-interval", 0))
    except (TypeError, ValueError):
        return 0.0
    return value if math.isfinite(value) and value > 0 else 0.0


def poll_delay(interval: float, minimum: float = 0.0, *, repository: Optional[str] = None) -> float:
    base = max(interval, minimum, github_request_usage.polling_floor(repository=repository))
    return base + random.uniform(0.0, min(3.0, base * 0.1))


class GitHubReadError(Exception):
    def __init__(
        self,
        message: str,
        *,
        result: github_api_core.ApiResult,
        diagnostics: dict[str, Any],
    ) -> None:
        super().__init__(github_api_core.redact_string(message))
        self.result = result
        self.diagnostics = diagnostics

    @property
    def rest_recovery_allowed(self) -> bool:
        return graphql_rest_recovery_allowed(self.result)


def graphql_rest_recovery_allowed(result: github_api_core.ApiResult) -> bool:
    cause = result.failure.cause if result.failure is not None else None
    if cause == "deadline_exceeded" and result.retry_summary is not None:
        cause = result.retry_summary.wait_cause
    return result.bucket == "graphql" and cause in {"network_provider_failure", "graphql_primary_rate_limited"}


class GitHubReadShapeError(Exception):
    def __init__(self, message: str, *, retryable: bool = False, rest_recovery_allowed: bool = False) -> None:
        super().__init__(message)
        self.retryable = retryable
        self.rest_recovery_allowed = rest_recovery_allowed


def _default_cache_dir() -> pathlib.Path:
    code_home = os.environ.get("CODE_HOME") or os.environ.get("CODEX_HOME")
    root = pathlib.Path(code_home).expanduser() if code_home else pathlib.Path.home() / ".code"
    return root / "state" / "github-read-cache"


def shared_query_usage() -> dict[str, float | int]:
    with _query_usage_lock:
        return dict(_query_usage)


def query_reuse_context() -> dict[str, Any] | None:
    try:
        value = json.loads(os.environ.get(SHARED_QUERY_ENV, "null"))
        if (isinstance(value, dict) and all(isinstance(value.get(key), str) and value[key] for key in ("root", "scope", "producer"))
                and pathlib.Path(value["root"]).is_absolute() and type(value.get("fresh")) is bool):
            return value
    except (ValueError, TypeError):
        return None
    return None


def prune_shared_queries(root: pathlib.Path) -> None:
    try:
        github_http_cache.prune(root, max_age_seconds=SHARED_QUERY_WINDOW, schema=1,
                                max_entries=SHARED_QUERY_MAX_ENTRIES, max_total_bytes=SHARED_QUERY_MAX_BYTES)
    except OSError:
        with _query_usage_lock:
            _query_usage["unavailable"] += 1


@contextmanager
def shared_query_reads(root: pathlib.Path, scope: str, producer: str, *, fresh: bool = False) -> Iterator[None]:
    previous = os.environ.get(SHARED_QUERY_ENV)
    with _query_usage_lock:
        _query_usage.update(reused=0, oldest_age_seconds=0.0, unavailable=0)
    os.environ[SHARED_QUERY_ENV] = json.dumps({"root": str(root.resolve()), "scope": scope, "producer": producer, "fresh": fresh})
    prune_shared_queries(root)
    try:
        yield
    finally:
        prune_shared_queries(root)
        if previous is None:
            os.environ.pop(SHARED_QUERY_ENV, None)
        else:
            os.environ[SHARED_QUERY_ENV] = previous


class ConditionalResponseCache:
    """Private bodies for validator-backed GETs and opt-in shared GraphQL queries.

    The cache is deliberately opt-in at the reader boundary.  Entries are
    scoped by host, configured authenticated actor, request path (including
    query/page), and representation headers.  It never turns an auth failure
    into cached success; a 304 is usable only when its matching body is present.
    """

    schema_version = 1

    def __init__(self, root: pathlib.Path, *, scope: str, coalesce_seconds: float = 5.0) -> None:
        self.root = root
        self.scope = scope
        self.coalesce_seconds = coalesce_seconds
        self.max_age_seconds = float(os.environ.get("GITHUB_READ_CACHE_MAX_AGE_SECONDS") or 86400)

    @classmethod
    def from_reader(cls, reader: "GitHubReader") -> Optional["ConditionalResponseCache"]:
        if not reader.cache_enabled or not reader.expected_actor:
            return None
        root = pathlib.Path(os.environ.get("GITHUB_READ_CACHE_DIR") or _default_cache_dir()).expanduser()
        # The expected actor is identity context, not a credential.  The digest
        # keeps private repository paths out of filenames and diagnostics.
        scope = hashlib.sha256(
            (f"{github_api_core.DEFAULT_HOST}\0{reader.expected_actor.casefold()}"
             + ("\0revalidate" if reader.cache_revalidate else "")).encode()
        ).hexdigest()
        return cls(root, scope=scope, coalesce_seconds=reader.cache_coalesce_seconds)

    def _key(self, path: str, headers: dict[str, str]) -> str:
        representation = "\n".join(
            f"{name.casefold()}:{value}" for name, value in sorted(headers.items())
            if name.casefold() in {"accept", "x-github-api-version"}
        )
        return hashlib.sha256(f"{self.scope}\0GET\0{path}\0{representation}".encode()).hexdigest()

    def _paths(self, path: str, headers: dict[str, str]) -> tuple[pathlib.Path, pathlib.Path]:
        key = self._key(path, headers)
        return self.root / f"{key}.json", self.root / f"{key}.lock"

    def _read(self, path: pathlib.Path) -> Optional[dict[str, Any]]:
        try:
            if path.stat().st_size > github_http_cache.MAX_ENTRY_BYTES:
                return None
            item = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None
        if not isinstance(item, dict) or item.get("schema") != self.schema_version:
            return None
        if not isinstance(item.get("body"), (dict, list, str, int, float, bool)) and item.get("body") is not None:
            return None
        if not isinstance(item.get("headers"), dict):
            return None
        return item

    def _write(self, path: pathlib.Path, item: dict[str, Any]) -> None:
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.root.chmod(0o700)
        # Both cache modes use the same private, atomic, bounded publisher.
        github_http_cache.publish(self.root, path, item, max_age_seconds=self.max_age_seconds)

    @classmethod
    def for_query(cls, reader: "GitHubReader", operation: str, context: dict[str, Any]) -> Self | None:
        if (not reader.expected_actor
                or reader.actor and reader.actor.casefold() != reader.expected_actor.casefold()
                or operation not in SHARED_QUERY_OPERATIONS):
            return None
        identity = [os.environ.get("GH_HOST") or github_api_core.DEFAULT_HOST, reader.expected_actor.casefold(),
                    reader.gh_cmd, reader.gh_prefix_args, operation]
        scope = hashlib.sha256(json.dumps([identity, github_api_core.DEFAULT_API_VERSION, context["scope"]],
                                         sort_keys=True).encode()).hexdigest()
        cache = cls(pathlib.Path(context["root"]), scope=scope)
        cache.max_age_seconds = SHARED_QUERY_WINDOW
        return cache

    @contextmanager
    def query_metadata(self, path: pathlib.Path) -> Iterator[None]:
        with (self.root / f"metadata-{path.stem[:2]}.lock").open("a+") as lock:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(lock.fileno(), fcntl.LOCK_UN)

    def query(self, reader: "GitHubReader", body: dict[str, Any], context: dict[str, Any],
              read: Callable[[], github_api_core.ApiResult]) -> github_api_core.ApiResult:
        expected_actor = reader.expected_actor
        if not expected_actor:
            return read()
        path, _ = self._paths(json.dumps(body, sort_keys=True), {})
        try:
            self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
            if not github_http_cache.owned(self.root, directory=True):
                raise OSError("shared query directory is not owned")
            self.root.chmod(0o700)
            with self.query_metadata(path):
                cached = self._read(path)
                age = time.time() - float((cached or {}).get("validated_at") or 0)
                if (cached and isinstance(cached.get("generation"), str) and cached.get("producer") != context["producer"] and not context["fresh"]
                        and 0 <= age < self.max_age_seconds and isinstance(cached.get("body"), dict)
                        and isinstance(cached["body"].get("data"), dict) and not cached["body"].get("errors")):
                    content = copy.deepcopy(cached["body"])
                    if "rateLimit" in content["data"]:
                        content["data"]["rateLimit"] = {"cost": 0}
                    with _query_usage_lock:
                        _query_usage["reused"] += 1
                        _query_usage["oldest_age_seconds"] = max(_query_usage["oldest_age_seconds"], age)
                    return github_api_core.ApiResult(ok=True, status=200, body=content,
                        headers={"x-codex-cache": "coalesced", "x-codex-cache-age": str(age)},
                        actor=reader.actor, expected_actor=reader.expected_actor,
                        operation=reader.operation, host=github_api_core.DEFAULT_HOST, bucket="graphql", graphql_operation="query")
                path.unlink(missing_ok=True)
                generation = uuid.uuid4().hex
                github_http_cache.publish(self.root, path,
                    {"schema": self.schema_version, "body": None, "headers": {}, "generation": generation},
                    max_age_seconds=self.max_age_seconds, prune_after=False)
        except (OSError, ValueError, TypeError):
            with _query_usage_lock:
                _query_usage["unavailable"] += 1
            return read()
        result = read()
        content = result.body
        if (result.ok and result.status == 200 and result.failure is None
                and result.expected_actor and result.expected_actor.casefold() == expected_actor.casefold()
                and (not result.actor or result.actor.casefold() == expected_actor.casefold())
                and isinstance(content, dict) and isinstance(content.get("data"), dict) and not content.get("errors")):
            try:
                with self.query_metadata(path):
                    pending = self._read(path)
                    if pending and pending.get("generation") == generation:
                        github_http_cache.publish(self.root, path,
                            {"schema": self.schema_version, "body": content, "headers": {}, "producer": context["producer"],
                             "generation": generation, "validated_at": time.time()}, max_age_seconds=self.max_age_seconds, prune_after=False)
            except OSError:
                with _query_usage_lock:
                    _query_usage["unavailable"] += 1
        return result

    def request(self, reader: "GitHubReader", method: str, path: str, *, step: str) -> github_api_core.ApiResult:
        headers = {"Accept": "application/vnd.github+json"}
        body_path, lock_path = self._paths(path, headers)
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        with lock_path.open("a+", encoding="utf-8") as lock:
            if reader.deadline_at is None:
                fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
            else:
                while True:
                    remaining = reader.deadline_at - time.time()
                    if remaining <= 0:
                        # The shared transport returns the parent deadline failure
                        # without starting a remote call.
                        return reader._transport_request(method, path, step=step)
                    try:
                        fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                        break
                    except BlockingIOError:
                        time.sleep(min(0.05, remaining))
            cached = self._read(body_path)
            now = time.time()
            if cached and now - float(cached.get("validated_at") or 0) > self.max_age_seconds:
                cached = None
                try:
                    body_path.unlink()
                except OSError:
                    pass
            if cached and not reader.cache_revalidate and now - float(cached.get("validated_at") or 0) <= max(self.coalesce_seconds, poll_interval(cached["headers"])):
                result = github_api_core.ApiResult(
                    ok=True, status=200, body=cached["body"], headers=dict(cached["headers"]),
                    operation=reader.operation, actor=reader.expected_actor,
                    expected_actor=reader.expected_actor, host=github_api_core.DEFAULT_HOST,
                    bucket="rest_core",
                )
                result.headers["x-codex-cache"] = "coalesced"
                return result
            validators = {}
            if cached:
                if isinstance(cached.get("etag"), str):
                    validators["If-None-Match"] = cached["etag"]
                elif isinstance(cached.get("last_modified"), str):
                    validators["If-Modified-Since"] = cached["last_modified"]
            if reader.cache_revalidate:
                # Revalidation never coalesces: another reader must be free to
                # wait on the shared transport cooldown independently. Cache
                # publication already uses an atomic replace.
                fcntl.flock(lock.fileno(), fcntl.LOCK_UN)
            result = reader._transport_request(method, path, step=step, extra_headers={**headers, **validators})
            if result.status == 304:
                if cached is None:
                    # A malformed/corrupt cache cannot manufacture success. Make
                    # one unconditioned recovery request for a valid body.
                    result = reader._transport_request(method, path, step=step, extra_headers=headers)
                else:
                    cached["validated_at"] = time.time()
                    cached["headers"] = {**cached["headers"], **result.headers}
                    cache_status = "revalidated"
                    try:
                        self._write(body_path, cached)
                    except OSError:
                        cache_status = "unavailable"
                    result.ok = True
                    result.body = cached["body"]
                    result.headers = {**dict(cached["headers"]), **result.headers, "x-codex-cache": cache_status}
                    result.failure = None
                    return result
            if result.ok and result.status == 200:
                etag = result.headers.get("etag")
                modified = result.headers.get("last-modified")
                if isinstance(etag, str) or isinstance(modified, str):
                    try:
                        self._write(body_path, {
                            "schema": self.schema_version, "body": result.body,
                            "headers": result.headers, "etag": etag, "last_modified": modified,
                            "validated_at": time.time(),
                        })
                    except OSError:
                        result.headers["x-codex-cache"] = "unavailable"
            return result


class GitHubReader:
    def __init__(
        self,
        *,
        gh_cmd: str = DEFAULT_GH,
        expected_actor: Optional[str] = EXPECTED_ACTOR,
        operation: str = "github.read",
        actor: Optional[str] = None,
        gh_prefix_args: Optional[list[str]] = None,
        strict_actor: bool = False,
        cache_enabled: bool = False,
        cache_coalesce_seconds: float = 5.0,
        cache_revalidate: bool = False,
        deadline_at: Optional[float] = None,
        retry_runtime: Optional[github_api_core.RetryRuntime] = None,
        repository: Optional[str] = None,
        include_archived: bool = False,
    ) -> None:
        self.gh_cmd = gh_cmd
        self.repository = repository
        # Resolve before constructing the opt-in cache: bodies and actor checks
        # must use the same identity as shared transport and quota admission.
        self._identity_error: Optional[github_identity.GitHubAppError] = None
        try:
            actor, expected_actor, gh_prefix_args = github_api_core.request_identity(
                operation=operation, is_write=False, gh_cmd=gh_cmd, gh_prefix_args=gh_prefix_args,
                actor=actor, expected_actor=expected_actor, repository=repository,
            )
        except github_identity.GitHubAppError as error:
            self._identity_error = error
        self.expected_actor = expected_actor
        self.operation = operation
        self.actor = actor
        self.request_actor = actor
        self.gh_prefix_args = [*(gh_prefix_args or []), *github_repository_scope.include_archived_arguments(include_archived, gh_command=gh_cmd)]
        self.strict_actor = strict_actor
        self.cache_enabled = cache_enabled
        self.cache_coalesce_seconds = cache_coalesce_seconds
        self.cache_revalidate = cache_revalidate
        self.deadline_at = deadline_at
        self.retry_runtime = retry_runtime
        self.completed_steps: list[str] = []
        self.requests: list[dict[str, Any]] = []
        self.results: list[github_api_core.ApiResult] = []
        self.failed_results: list[github_api_core.ApiResult] = []
        self.degraded_reasons: list[dict[str, str]] = []
        self.last_result: Optional[github_api_core.ApiResult] = None
        self.batch_responses: dict[str, Any] = {}
        self.batch_identity: tuple[Any, ...] | None = None
        self.batch_diagnostic: dict[str, Any] = {}
        self._escape_sequences_supported: Optional[bool] = None

    def _transport_request(
        self, method: str, path: str, *, step: str, body: Any = None,
        bucket: str = "rest_core", retry_policy: Optional[github_api_core.RetryPolicy] = None,
        deadline_at: Optional[float] = None, operation: Optional[str] = None,
        extra_headers: Optional[dict[str, str]] = None,
        allow_escape_sequences: bool = False,
        conditional_cache: Optional[bool] = None,
    ) -> github_api_core.ApiResult:
        if self._identity_error is not None:
            return github_api_core._identity_failure(
                self._identity_error, operation=operation or self.operation, is_write=False,
                actor=self.request_actor, expected_actor=self.expected_actor, host=None, bucket=bucket,
            )
        return github_api_core.call_gh_with_retry(
            method,
            path,
            body,
            gh_cmd=self.gh_cmd,
            gh_prefix_args=self.gh_prefix_args,
            operation=operation or self.operation,
            actor=self.request_actor,
            expected_actor=self.expected_actor,
            bucket=bucket,
            completed_steps=list(self.completed_steps),
            failed_step=step,
            is_write=False,
            extra_headers=extra_headers,
            retry_policy=retry_policy,
            retry_runtime=self.retry_runtime,
            deadline_at=self.deadline_at if deadline_at is None else deadline_at,
            allow_escape_sequences=allow_escape_sequences,
            conditional_cache=not self.cache_enabled if conditional_cache is None else conditional_cache,
            **({"repository": self.repository} if github_api_core.is_graphql_path(path) and self.repository is not None else {}),
        )

    def graphql_json(
        self,
        query: str,
        variables: dict[str, Any],
        *,
        step: str,
        operation: Optional[str] = None,
        retry_policy: Optional[github_api_core.RetryPolicy] = None,
        deadline_at: Optional[float] = None,
    ) -> github_api_core.ApiResult:
        """Run one bounded, same-actor GraphQL query."""
        body = {"query": query, "variables": variables}
        def read() -> github_api_core.ApiResult:
            return self._transport_request("POST", "/graphql", step=step, body=body, bucket="graphql", operation=operation,
                retry_policy=retry_policy, deadline_at=deadline_at if deadline_at is not None else self.deadline_at)
        context = query_reuse_context()
        pure = github_api_core.infer_graphql_operation_type(body) == "query" and not github_api_core.reader_request_is_write("POST", "/graphql", body)
        deadline = deadline_at if deadline_at is not None else self.deadline_at
        within_deadline = deadline is None or time.time() < deadline
        running = self.retry_runtime is None or not self.retry_runtime.cancelled()
        cache = ConditionalResponseCache.for_query(self, operation or self.operation, context) if context and pure and within_deadline and running and self._identity_error is None else None
        result = cache.query(self, body, context, read) if cache is not None and context is not None else read()
        if result.headers.get("x-codex-cache") == "coalesced" and operation:
            result.operation = operation
        self._record_result(result, method="POST", path="/graphql", step=step)
        return result

    def _record_result(
        self, result: github_api_core.ApiResult, *, method: str, path: str, step: str
    ) -> None:
        actor_mismatch = False
        request_context = bool(result.operation and result.operation != self.operation)
        expected_actor = result.expected_actor if request_context else self.expected_actor
        if result.actor:
            if expected_actor and expected_actor.casefold() != result.actor.casefold():
                self.mark_degraded(
                    "actor",
                    "actor_mismatch",
                    f"GitHub read ran as '{result.actor}', expected '{expected_actor}'",
                )
                actor_mismatch = True
            elif not request_context and self.actor and self.actor.casefold() != result.actor.casefold():
                self.mark_degraded(
                    "actor",
                    "actor_changed",
                    f"GitHub actor changed from '{self.actor}' to '{result.actor}' during one read operation",
                )
            if not request_context:
                self.actor = result.actor
        if actor_mismatch and self.strict_actor:
            result.ok = False
            result.expected_actor = expected_actor
            result.failed_step = step
            result.failure = github_api_core.FailureDetail(
                cause="actor_mismatch",
                message=(
                    f"Authenticated actor '{result.actor}' does not match "
                    f"expected actor '{expected_actor}'"
                ),
                retryable=False,
                fallback_eligible=False,
                disposition="stop",
                completed_steps=list(self.completed_steps),
                failed_step=step,
                request_id=result.request_id,
            )
        self.last_result = result
        self.results.append(result)
        self.requests.append(request_diagnostic(result, method=method, path=path, step=step))
        if not result.ok:
            self.failed_results.append(result)
            message = result.failure.message if result.failure else "GitHub REST read failed"
            self.mark_degraded(step, result.failure.cause if result.failure else "read_failed", message)
        else:
            self.completed_steps.append(step)

    def request(self, method: str, path: str, *, step: str, bucket: str = "rest_core", fresh: bool = False) -> github_api_core.ApiResult:
        # Fresh observations bypass both cache layers without changing identity,
        # quota coordination, error recording or the request deadline.
        transport_options = {"conditional_cache": False} if fresh else {}
        cache = ConditionalResponseCache.from_reader(self) if not fresh and bucket == "rest_core" and method.upper() == "GET" and self._identity_error is None else None
        try:
            result = cache.request(self, method, path, step=step) if cache else self._transport_request(method, path, step=step, bucket=bucket, **transport_options)
        except OSError:
            # Caching is an optional read optimization. Preserve transport,
            # actor checks and shared cooldowns when cache storage is unusable.
            result = self._transport_request(method, path, step=step, bucket=bucket, **transport_options)
            result.headers["x-codex-cache"] = "unavailable"
        self._record_result(result, method=method, path=path, step=step)
        if not result.ok:
            message = result.failure.message if result.failure else "GitHub REST read failed"
            raise GitHubReadError(message, result=result, diagnostics=self.diagnostics())
        return result

    def batch_context(self) -> tuple[Any, ...]:
        return (os.environ.get("GH_HOST") or github_api_core.DEFAULT_HOST,
                self.actor, self.expected_actor, self.operation, self.gh_cmd,
                tuple(self.gh_prefix_args))

    def get_json(self, path: str, *, step: str) -> Any:
        if self.batch_identity != self.batch_context():
            self.batch_responses.clear()
        if path in self.batch_responses:
            return self.batch_responses.pop(path)
        return self.request("GET", path, step=step).body

    def get_text(self, path: str, *, step: str) -> str:
        # Older CLIs print logs without this opt-in. Probe the configured CLI,
        # including wrapper arguments, rather than changing readers or identity.
        if self._escape_sequences_supported is None:
            try:
                help_result = subprocess.run(
                    [self.gh_cmd, *self.gh_prefix_args, "api", "--help"],
                    stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE, timeout=60,
                )
                self._escape_sequences_supported = (
                    help_result.returncode == 0
                    and b"--allow-escape-sequences" in help_result.stdout
                )
                if help_result.returncode != 0:
                    self.mark_degraded(
                        "log_cli_capability", "cli_help_failed",
                        "Configured CLI help probe failed; log escape opt-in support is unknown",
                    )
            except (OSError, subprocess.TimeoutExpired) as exc:
                self._escape_sequences_supported = False
                self.mark_degraded(
                    "log_cli_capability", "cli_help_failed",
                    f"Configured CLI help probe failed ({type(exc).__name__}); log escape opt-in support is unknown",
                )
        # Text logs do not participate in the JSON conditional-response cache.
        result = self._transport_request(
            "GET", path, step=step,
            allow_escape_sequences=self._escape_sequences_supported,
        )
        self._record_result(result, method="GET", path=path, step=step)
        if not result.ok:
            message = result.failure.message if result.failure else "GitHub REST read failed"
            raise GitHubReadError(message, result=result, diagnostics=self.diagnostics())
        body = result.body
        if not isinstance(body, str):
            self.invalid_response(step, f"GitHub {step} response was not text")
        return strip_terminal_controls(body)

    def paged_json(
        self,
        path: str,
        *,
        step_prefix: str,
        params: Optional[dict[str, Any]] = None,
        collection_key: Optional[str] = None,
        limit: Optional[int] = None,
        item_filter: Optional[Callable[[dict[str, Any]], bool]] = None,
        required_query_params: Optional[dict[str, Any]] = None,
    ) -> list[dict[str, Any]]:
        if limit is not None and limit <= 0:
            return []
        if self.batch_identity != self.batch_context():
            self.batch_responses.clear()
        if (path in self.batch_responses
                and not (set(params or {}) - {"per_page"})
                and not required_query_params):
            body = self.batch_responses.pop(path)
            items = collection_items(body, collection_key=collection_key, step=step_prefix)
            return [item for item in items if item_filter is None or item_filter(item)][:limit]
        per_page = min(100, max(limit or 100, 1))
        base_params = {**(params or {}), "per_page": per_page}
        page = 1
        next_path: Optional[str] = path_with_query(path, {**base_params, "page": page})
        items: list[dict[str, Any]] = []
        seen_paths: set[str] = set()

        while next_path:
            if next_path in seen_paths:
                raise GitHubReadShapeError(f"GitHub {step_prefix} pagination repeated the same page")
            seen_paths.add(next_path)
            result = self.request("GET", next_path, step=f"{step_prefix}_page_{page}")
            try:
                page_items = collection_items(result.body, collection_key=collection_key, step=step_prefix)
            except GitHubReadShapeError as exc:
                self.invalid_response(step_prefix, str(exc))
            for item in page_items:
                if item_filter is not None and not item_filter(item):
                    continue
                items.append(item)
                if limit is not None and len(items) >= limit:
                    return items[:limit]

            link_header = result.headers.get("link")
            if link_header is not None:
                next_path = next_link(link_header)
                if next_path and required_query_params:
                    next_path = replace_query_params(next_path, required_query_params)
            elif len(page_items) < per_page:
                next_path = None
            else:
                page += 1
                next_path = path_with_query(path, {**base_params, "page": page})
                continue
            page += 1

        return items if limit is None else items[:limit]

    def invalid_response(self, component: str, message: str) -> NoReturn:
        self.mark_degraded(component, "invalid_response", message)
        raise GitHubReadShapeError(message)

    def mark_degraded(self, component: str, code: str, message: str) -> None:
        reason = {
            "component": component,
            "code": code,
            "message": github_api_core.redact_string(message),
        }
        if reason not in self.degraded_reasons:
            self.degraded_reasons.append(reason)

    def diagnostics(self) -> dict[str, Any]:
        quota = None
        for request in reversed(self.requests):
            if request.get("quota"):
                quota = request["quota"]
                break
        failed_components = sorted({
            str(reason["component"])
            for reason in self.degraded_reasons
            if reason.get("component")
        })
        retry_summary = self.retry_summary()
        buckets = {str(request.get("bucket") or "") for request in self.requests}
        transport = "graphql_api" if buckets == {"graphql"} else "rest_api"
        bucket = next(iter(buckets)) if len(buckets) == 1 else "mixed"
        if len(buckets) > 1:
            transport = "mixed"
        return {
            "transport": transport or "unknown",
            "bucket": bucket or "unknown",
            "actor": self.actor,
            "expectedActor": self.expected_actor,
            "requestCount": len(self.requests),
            "requests": self.requests,
            "quota": quota,
            "degraded": bool(self.degraded_reasons),
            "degradedComponents": failed_components,
            "degradedReasons": self.degraded_reasons,
            "retry": retry_summary.as_dict() if retry_summary is not None else None,
        }

    def retry_summary(self) -> Optional[github_api_core.RetrySummary]:
        summaries = [
            result.retry_summary
            for result in self.results
            if result.retry_summary is not None
        ]
        return github_api_core.aggregate_retry_summaries(
            summaries,
            failed=bool(self.failed_results),
        )


def automation_only_gh_prefix_args() -> list[str]:
    return ["--require-automation-auth"]


class GraphQLConnection(NamedTuple):
    nodes: list[dict[str, Any]]
    cursor: str | None
    total: int


def graphql_connection_page(value: Any) -> GraphQLConnection:
    if not isinstance(value, dict):
        raise GitHubReadShapeError("missing GraphQL connection")
    nodes, info, total = (
        value.get("nodes"),
        value.get("pageInfo"),
        value.get("totalCount"),
    )
    if (
        not isinstance(nodes, list)
        or any(not isinstance(n, dict) for n in nodes)
        or type(total) is not int
        or total < 0
        or not isinstance(info, dict)
        or type(info.get("hasNextPage")) is not bool
    ):
        raise GitHubReadShapeError("invalid GraphQL connection")
    cursor = info.get("endCursor") if info["hasNextPage"] else None
    if info["hasNextPage"] and (not nodes or not isinstance(cursor, str) or not cursor):
        raise GitHubReadShapeError("GraphQL cursor did not advance")
    return GraphQLConnection(nodes, cursor, total)


def graphql_data(result: github_api_core.ApiResult, *, root_path: tuple[str, ...] = ()) -> dict[str, Any]:
    body = result.body
    if isinstance(body, dict) and body.get("errors"):
        raise graphql_failure(result, body["errors"], root_path=root_path)
    if not isinstance(body, dict) or not isinstance(body.get("data"), dict):
        raise GitHubReadShapeError("GraphQL returned partial or missing data")
    return body["data"]


def graphql_failure(
    result: github_api_core.ApiResult, errors: list[Any], *, root_path: tuple[str, ...] = ()
) -> GitHubReadError | GitHubReadShapeError:
    kinds = {error.get("type") or (error.get("extensions") or {}).get("code") for error in errors if isinstance(error, dict)}
    paths = [error.get("path") for error in errors if isinstance(error, dict)]
    complete_paths = len(paths) == len(errors)
    direct = bool(root_path and paths and complete_paths) and all(
        isinstance(path, list) and path and tuple(path) == root_path[: len(path)] for path in paths
    )
    nested = bool(root_path and paths and complete_paths) and all(
        isinstance(path, list) and len(path) > len(root_path) and tuple(path[: len(root_path)]) == root_path for path in paths
    )
    root = result.body.get("data") if isinstance(result.body, dict) else None
    for part in root_path:
        root = root.get(part) if isinstance(root, dict) else None
    status = 404 if kinds == {"NOT_FOUND"} else 403 if kinds and kinds <= {"FORBIDDEN", "INSUFFICIENT_SCOPES"} else None
    if not direct:
        return GitHubReadShapeError(
            "GraphQL returned partial or missing data",
            rest_recovery_allowed=nested and isinstance(root, dict) and status is not None,
        )
    if status is None:
        return GitHubReadShapeError("GraphQL returned partial or missing data")
    failure = github_api_core.classify_error(
        status, result.headers, {"message": "GraphQL source not found" if status == 404 else "GraphQL source access denied"}
    )
    failed = replace(result, ok=False, failure=failure)
    return GitHubReadError(failure.message, result=failed, diagnostics={})


class RepositoryInventoryUnavailable(GitHubReadShapeError, ValueError):
    pass


def read_repository_connections(
    reader: GitHubReader,
    repositories: list[str],
    *,
    field: str,
    selection: Callable[[str | None], str],
    normalize: Callable[[str, dict[str, Any]], dict[str, Any]],
    step: str,
    retry_policy: github_api_core.RetryPolicy | None = None,
    limit: int | None = None,
    identity: Callable[[dict[str, Any]], Any] | None = None,
    metadata: dict[str, dict[str, Any]] | None = None,
    stop_when: Callable[[dict[str, Any]], bool] | None = None,
) -> dict[str, list[dict[str, Any]] | Exception]:
    repos = list(dict.fromkeys(repositories))
    if any(not isinstance(repo, str) or not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repo) for repo in repos):
        raise ValueError("repository scan requires OWNER/REPO names")
    if len(repos) > GRAPHQL_REPOSITORY_BATCH_SIZE:
        grouped = {}
        for offset in range(0, len(repos), GRAPHQL_REPOSITORY_BATCH_SIZE):
            grouped.update(
                read_repository_connections(
                    reader,
                    repos[offset : offset + GRAPHQL_REPOSITORY_BATCH_SIZE],
                    field=field,
                    selection=selection,
                    normalize=normalize,
                    step=step,
                    retry_policy=retry_policy,
                    limit=limit,
                    identity=identity,
                    metadata=metadata,
                    stop_when=stop_when,
                )
            )
        return grouped
    result: dict[str, list[dict[str, Any]] | Exception] = {repo: [] for repo in repos}
    cursors: dict[str, str | None] = dict.fromkeys(repos)
    totals, seen = {}, {repo: set() for repo in repos}
    identities: dict[str, set[Any]] = {repo: set() for repo in repos}
    for _ in range(GRAPHQL_INVENTORY_PAGE_LIMIT):
        if not cursors:
            return result
        aliases = {}
        selections = []
        for index, (repo, cursor) in enumerate(cursors.items()):
            owner, name = repo.split("/")
            alias = f"r{index}"
            aliases[alias] = repo
            selections.append(
                f"{alias}:repository(owner:{json.dumps(owner)},name:{json.dumps(name)}) {{ nameWithOwner {selection(cursor)} }}"
            )
        response = reader.graphql_json(
            "query { " + " ".join(selections) + " rateLimit { cost remaining resetAt } }",
            {},
            step=step,
            retry_policy=retry_policy,
        )
        if not response.ok:
            error = GitHubReadError("repository scan unavailable", result=response, diagnostics=reader.diagnostics())
            result.update(dict.fromkeys(cursors, error))
            return result
        body = response.body if isinstance(response.body, dict) else {}
        payload = body.get("data")
        data: dict[str, Any] = payload if isinstance(payload, dict) else {}
        invalid: dict[str, list[Any]] = {}
        for error in body.get("errors") or []:
            path = error.get("path") if isinstance(error, dict) else None
            for alias in [path[0]] if isinstance(path, list) and path and path[0] in aliases else aliases:
                invalid.setdefault(alias, []).append(error)
        rate = data.get("rateLimit")
        cost = rate.get("cost") if isinstance(rate, dict) else None
        previous = reader.batch_diagnostic.get("cost", 0)
        reader.batch_diagnostic["cost"] = previous + cost if type(previous) is int and type(cost) is int else None
        pending = {}
        for alias, repo in aliases.items():
            records = result[repo]
            if isinstance(records, Exception):
                continue
            try:
                repository_node = data.get(alias)
                if alias in invalid:
                    error = graphql_failure(response, invalid[alias], root_path=(alias,))
                    if isinstance(error, GitHubReadShapeError):
                        raise RepositoryInventoryUnavailable(
                            str(error), retryable=error.retryable, rest_recovery_allowed=error.rest_recovery_allowed
                        )
                    raise error
                if (
                    not isinstance(repository_node, dict)
                    or str(repository_node.get("nameWithOwner", "")).casefold() != repo.casefold()
                ):
                    raise RepositoryInventoryUnavailable("repository unavailable or mismatched")
                if metadata is not None:
                    metadata[repo] = {key: value for key, value in repository_node.items() if key != field}
                nodes, cursor, total = graphql_connection_page(repository_node.get(field))
                if total != totals.setdefault(repo, total):
                    raise RepositoryInventoryUnavailable("inventory changed during pagination", retryable=True)
                stopped = False
                for node in nodes:
                    key = identity(node) if identity is not None else node.get("number")
                    if key is None or key in identities[repo] or identity is None and (type(key) is not int or key <= 0):
                        raise RepositoryInventoryUnavailable("invalid or duplicate record")
                    identities[repo].add(key)
                    row = normalize(repo, node)
                    if stop_when is not None and stop_when(row):
                        stopped = True
                        break
                    records.append(row)
                    if limit is not None and len(records) >= limit:
                        break
                if stopped or limit is not None and len(records) >= limit:
                    continue
                if cursor:
                    if cursor in seen[repo]:
                        raise RepositoryInventoryUnavailable("repository cursor repeated")
                    seen[repo].add(cursor)
                    pending[repo] = cursor
                elif len(records) != total:
                    raise RepositoryInventoryUnavailable("incomplete repository inventory")
            except GitHubReadError as error:
                result[repo] = error
            except GitHubReadShapeError as error:
                result[repo] = error
            except (KeyError, TypeError, ValueError):
                result[repo] = RepositoryInventoryUnavailable("repository inventory unavailable")
        cursors = pending
    result.update({repo: RepositoryInventoryUnavailable("repository pagination exceeded bound") for repo in cursors})
    return result


def graphql_author(author: dict[str, Any] | None) -> dict[str, str]:
    if author is None:
        return {"login": "ghost", "type": "User"}
    return github_plan_status.normalize_author({"author": author})

def graphql_comment(node: dict[str, Any]) -> dict[str, Any]:
    return {"id": node["databaseId"], "body": node["body"], "created_at": node["createdAt"],
        "updated_at": node["updatedAt"], "html_url": node["url"], "user": graphql_author(node["author"]),
        **({"node_id": node["id"]} if "id" in node else {})}


DISCUSSION_REACTIONS = """reactions(first:10, orderBy:{field:CREATED_AT,direction:ASC}) {
 totalCount nodes { content createdAt user { login } } pageInfo { hasNextPage endCursor }
}"""
DISCUSSION_COMMENT_FIELDS = f"""__typename id databaseId body createdAt updatedAt url author {{ __typename login }}
 ... on Comment {{ lastEditedAt editor {{ login }} }}
 ... on Reactable {{ {DISCUSSION_REACTIONS} }}"""
DISCUSSION_ISSUE_COMMENT_FIELDS = DISCUSSION_COMMENT_FIELDS + " issue { databaseId }"
DISCUSSION_INLINE_FIELDS = DISCUSSION_COMMENT_FIELDS + " replyTo { databaseId }"
DISCUSSION_REVIEW_FIELDS = DISCUSSION_COMMENT_FIELDS + " submittedAt " + (
    "comments(first:10) { totalCount nodes { " + DISCUSSION_INLINE_FIELDS + " } pageInfo { hasNextPage endCursor } }"
)


def discussion_connection(field: str, fields: str, cursor: str | None = None) -> str:
    return (f"{field}(first:{10 if field == 'reviews' else 100}, after:{json.dumps(cursor)}) {{ totalCount nodes {{ {fields} }}"
            " pageInfo { hasNextPage endCursor } }")


def discussion_query(reader: GitHubReader, document: str, variables: dict[str, Any]) -> dict[str, Any]:
    deadline = time.time() + min(60, github_api_core.remaining_retry_timeout_seconds(deadline_at=reader.deadline_at))
    result = reader.graphql_json(document, variables, step="discussion", deadline_at=deadline)
    if not result.ok:
        message = result.failure.message if result.failure else "GitHub discussion query failed"
        raise GitHubReadError(message, result=result, diagnostics=reader.diagnostics())
    return graphql_data(result)


def discussion_nodes(reader: GitHubReader, parent: dict[str, Any], field: str, fields: str) -> list[dict[str, Any]]:
    value = parent[field]
    result: list[dict[str, Any]] = []
    seen: set[str] = set()
    expected = None
    while True:
        page, cursor, total = graphql_connection_page(value)
        if any(not isinstance(node.get("id"), str) for node in page) or expected is not None and total != expected:
            raise GitHubReadShapeError(f"Incomplete discussion {field} connection")
        expected = total
        result.extend(page)
        if cursor is None:
            if len(result) != expected or len({node["id"] for node in result}) != expected:
                raise GitHubReadShapeError(f"Incomplete discussion {field} inventory")
            return result
        if cursor in seen:
            raise GitHubReadShapeError(f"Discussion {field} pagination did not advance")
        seen.add(cursor)
        document = ("query($id:ID!) { node(id:$id) { ... on " + parent["__typename"] + " { "
                    + discussion_connection(field, fields, cursor) + " } } rateLimit { cost } }")
        data = discussion_query(reader, document, {"id": parent["id"]})
        node = data.get("node")
        if not isinstance(node, dict):
            raise GitHubReadShapeError("Discussion disappeared during pagination")
        value = node.get(field)


def discussion_comment(node: dict[str, Any], repo: str, number: int) -> dict[str, Any]:
    if type(node.get("databaseId")) is not int:
        raise GitHubReadShapeError("Discussion message identity is unavailable")
    return {
        **graphql_comment(node), "node_id": node["id"],
        "issue_url": f"https://api.github.com/repos/{repo}/issues/{number}",
        "pull_request_url": f"https://api.github.com/repos/{repo}/pulls/{number}",
        "in_reply_to_id": (node.get("replyTo") or {}).get("databaseId"),
        "submitted_at": node.get("submittedAt"),
        "_graphql": {key: node[key] for key in ("lastEditedAt", "editor", "reactions") if key in node},
    }



def discussion_thread(node: dict[str, Any], repo: str, number: int) -> dict[str, Any]:
    return {
        **discussion_comment(node, repo, number), "number": node["number"], "title": node["title"],
        "state": "closed" if node["state"] in {"CLOSED", "MERGED"} else "open", "closed_at": node["closedAt"],
    }

def discussion_issue_id(
    reader: GitHubReader, repo: str, number: int, thread: dict[str, Any], comments: list[dict[str, Any]],
    *, issue_id: int | None = None,
) -> int:
    resolved_id = thread.get("databaseId")
    if thread["__typename"] == "PullRequest":
        identities = {
            value
            for node in comments
            if isinstance(source := node.get("issue"), dict)
            if type(value := source.get("databaseId")) is int and value > 0
        }
        if len(identities) > 1 or issue_id is not None and identities and issue_id not in identities:
            raise GitHubReadShapeError("PR backing issue identity changed")
        resolved_id = issue_id if issue_id is not None else next(iter(identities), None)
        if resolved_id is None:
            resolved_id = reader.get_json(
            f"/repos/{repo}/issues/{number}", step="discussion_issue_identity"
            )["id"]
    if type(resolved_id) is not int:
        raise GitHubReadShapeError("Discussion message identity is unavailable")
    return resolved_id


def read_discussion(reader: GitHubReader, repo: str, number: int, *, issue_id: int | None = None) -> dict[str, Any]:
    owner, name = repo.split("/")
    fields = DISCUSSION_COMMENT_FIELDS + " number title state closedAt " + discussion_connection("comments", DISCUSSION_ISSUE_COMMENT_FIELDS)
    review_fields = discussion_connection("reviews", DISCUSSION_REVIEW_FIELDS)
    document = (
        "query($owner:String!,$name:String!,$number:Int!) { repository(owner:$owner,name:$name) { "
        "issueOrPullRequest(number:$number) { ... on Issue { " + fields + " } ... on PullRequest { "
        + fields + " " + review_fields + " } } } rateLimit { cost } }"
    )
    data = discussion_query(reader, document, {"owner": owner, "name": name, "number": number})
    repository_node = data.get("repository")
    thread = repository_node.get("issueOrPullRequest") if isinstance(repository_node, dict) else None
    if not isinstance(thread, dict) or thread.get("__typename") not in {"Issue", "PullRequest"}:
        raise GitHubReadShapeError(f"GitHub did not expose {repo}#{number}")
    comments = discussion_nodes(reader, thread, "comments", DISCUSSION_ISSUE_COMMENT_FIELDS)
    resolved_id = discussion_issue_id(reader, repo, number, thread, comments, issue_id=issue_id)
    result: dict[str, Any] = {
        **discussion_thread({**thread, "databaseId": resolved_id}, repo, number),
        "comments": [discussion_comment(node, repo, number) for node in comments],
        "reviews": [], "review_comments": [],
    }
    if thread["__typename"] == "PullRequest":
        result["pull_request"] = {"url": f"https://api.github.com/repos/{repo}/pulls/{number}"}
        for review in discussion_nodes(reader, thread, "reviews", DISCUSSION_REVIEW_FIELDS):
            result["reviews"].append(discussion_comment(review, repo, number))
            result["review_comments"].extend(
                discussion_comment(node, repo, number) for node in discussion_nodes(reader, review, "comments", DISCUSSION_INLINE_FIELDS)
            )
    return result


def request_diagnostic(
    result: github_api_core.ApiResult,
    *,
    method: str,
    path: str,
    step: str,
) -> dict[str, Any]:
    payload = result.as_dict()
    diagnostic: dict[str, Any] = {
        "step": step,
        "method": method.upper(),
        "endpoint": github_api_core.redact_path(path),
        "ok": result.ok,
        "status": result.status,
        "transport": payload.get("transport"),
        "requestId": payload.get("request_id"),
        "bucket": payload.get("bucket"),
        "actor": payload.get("actor"),
        "expectedActor": payload.get("expected_actor"),
        "quota": payload.get("quota"),
        "retryable": payload.get("retryable", False),
        "retryAt": payload.get("retry_at"),
        "retryAfter": payload.get("retry_after"),
        "attempts": payload.get("attempts"),
        "elapsedWait": payload.get("elapsed_wait"),
        "retryEligible": payload.get("retry_eligible"),
        "outcomeCertainty": payload.get("outcome_certainty"),
        "recommendedNextAction": payload.get("recommended_next_action"),
        "lastActor": payload.get("last_actor"),
        "lastBucket": payload.get("last_bucket"),
        "reconciliation": payload.get("reconciliation"),
        "effectiveDeadline": payload.get("effective_deadline"),
            "retryExhaustedReason": payload.get("retry_exhausted_reason"),
            "cache": result.headers.get("x-codex-cache"),
    }
    if result.failure:
        diagnostic["cause"] = result.failure.cause
        diagnostic["message"] = github_api_core.redact_string(result.failure.message)
    return {key: value for key, value in diagnostic.items() if value is not None}


def path_with_query(path: str, params: dict[str, Any]) -> str:
    separator = "&" if "?" in path else "?"
    return f"{path}{separator}{urllib.parse.urlencode(params, doseq=True)}"


def replace_query_params(path: str, params: dict[str, Any]) -> str:
    parsed = urllib.parse.urlsplit(path, scheme="")
    replacements = {str(key): str(value) for key, value in params.items()}
    query = [
        (key, value)
        for key, value in urllib.parse.parse_qsl(parsed.query, keep_blank_values=True)
        if key not in replacements
    ]
    query.extend(replacements.items())
    return urllib.parse.urlunsplit(parsed._replace(query=urllib.parse.urlencode(query)))


def next_link(link_header: Optional[str]) -> Optional[str]:
    if not link_header:
        return None
    for item in link_header.split(","):
        if 'rel="next"' not in item:
            continue
        match = re.search(r"<([^>]+)>", item)
        if match:
            return match.group(1)
    return None


def collection_items(body: Any, *, collection_key: Optional[str], step: str) -> list[dict[str, Any]]:
    value = body.get(collection_key) if collection_key and isinstance(body, dict) else body
    if not isinstance(value, list):
        raise GitHubReadShapeError(f"GitHub {step} response did not contain a list")
    if not all(isinstance(item, dict) for item in value):
        raise GitHubReadShapeError(f"GitHub {step} response contained a non-object item")
    return value


def resolve_repo(repo_root: pathlib.Path, explicit_repo: Optional[str] = None) -> str:
    if explicit_repo:
        if re.fullmatch(r"[^/\s]+/[^/\s]+", explicit_repo):
            return explicit_repo.removesuffix(".git")
        raise ValueError("repository must use OWNER/REPO form")
    return resolve_repo_from_remote(repo_root, "origin")


def resolve_repo_from_remote(repo_root: pathlib.Path, remote_name: str) -> str:
    process = subprocess.run(
        ["git", "remote", "get-url", remote_name],
        cwd=repo_root,
        capture_output=True,
        text=True,
    )
    if process.returncode != 0:
        raise ValueError(f"could not resolve GitHub repository from {remote_name}; pass --repo OWNER/REPO")
    remote = process.stdout.strip()
    return repo_from_remote_url(remote)


def repo_from_remote_url(remote: str) -> str:
    expected_host = os.environ.get("GH_HOST") or "github.com"
    if "://" in remote:
        parsed = urllib.parse.urlparse(remote)
        host = parsed.hostname or ""
        remote_path = parsed.path
    else:
        match = re.fullmatch(r"(?:[^@]+@)?([^:]+):(.+)", remote)
        if not match:
            raise ValueError("could not resolve GitHub repository from remote URL; pass --repo OWNER/REPO")
        host = match.group(1)
        remote_path = match.group(2)
    if host.casefold() != expected_host.casefold():
        raise ValueError("could not resolve GitHub repository from remote URL; pass --repo OWNER/REPO")
    parts = [part for part in remote_path.strip("/").removesuffix(".git").split("/") if part]
    if len(parts) != 2:
        raise ValueError("could not resolve GitHub repository from remote URL; pass --repo OWNER/REPO")
    return f"{parts[0]}/{parts[1]}"


def normalize_pull_request(item: dict[str, Any]) -> dict[str, Any]:
    head = item.get("head") or {}
    base = item.get("base") or {}
    mergeable_state = item.get("mergeable_state")
    merged = item.get("merged")
    if merged is None and item.get("merged_at"):
        merged = True
    return {
        "number": item.get("number"),
        "title": item.get("title"),
        "state": item.get("state"),
        "draft": item.get("draft"),
        "isDraft": item.get("draft"),
        "merged": merged,
        "mergedAt": item.get("merged_at"),
        "mergeCommitOid": item.get("merge_commit_sha"),
        "mergeable": item.get("mergeable"),
        "mergeable_state": mergeable_state,
        "mergeStateStatus": MERGE_STATE_STATUS.get(str(mergeable_state), str(mergeable_state).upper()) if mergeable_state else None,
        "reviewDecision": item.get("reviewDecision"),
        "statusCheckRollup": item.get("statusCheckRollup"),
        "labels": item.get("labels") or [],
        "url": item.get("html_url"),
        "baseRefName": base.get("ref"),
        "baseDefaultBranch": (base.get("repo") or {}).get("default_branch"),
        "headRefName": head.get("ref"),
        "headRefOid": head.get("sha"),
        "headRepository": (head.get("repo") or {}).get("full_name"),
        "baseRepository": (base.get("repo") or {}).get("full_name"),
    }


def strip_terminal_controls(text: str) -> str:
    """Remove terminal commands before remote text reaches reports or snippets."""
    text = re.sub(r"\x1b][^\x07\x1b]*(?:\x07|\x1b\\)", "", text)
    text = re.sub(r"\x1b\[[0-?]*[ -/]*[@-~]", "", text)
    text = re.sub(r"\x1b[ -/]*[@-~]", "", text)
    return re.sub(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]", "", text)


def actions_ids(url: Any) -> tuple[Optional[int], Optional[int]]:
    value = str(url or "")
    run_match = re.search(r"/actions/runs/(\d+)", value)
    job_match = re.search(r"/job/(\d+)", value)
    return (
        int(run_match.group(1)) if run_match else None,
        int(job_match.group(1)) if job_match else None,
    )


def normalize_check_run(item: dict[str, Any]) -> dict[str, Any]:
    details_url = item.get("details_url") or item.get("html_url")
    run_id, job_id = actions_ids(details_url)
    return {
        "id": item.get("id"),
        "name": item.get("name"),
        "status": item.get("status"),
        "conclusion": item.get("conclusion"),
        "detailsUrl": details_url,
        "startedAt": item.get("started_at"),
        "completedAt": item.get("completed_at"),
        "workflowName": (item.get("app") or {}).get("name"),
        "checkSuiteId": (item.get("check_suite") or {}).get("id"),
        "headSha": item.get("head_sha"),
        "appSlug": (item.get("app") or {}).get("slug"),
        "appId": (item.get("app") or {}).get("id"),
        "runId": run_id,
        "jobId": job_id,
    }


def normalize_status(item: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": item.get("id"),
        "context": item.get("context"),
        "state": item.get("state"),
        "description": item.get("description"),
        "targetUrl": item.get("target_url"),
        "createdAt": item.get("created_at"),
        "updatedAt": item.get("updated_at"),
    }


def latest_status_events(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    latest: dict[str, tuple[tuple[str, int], dict[str, Any]]] = {}
    for item in items:
        context = str(item.get("context") or "")
        key = context.casefold()
        timestamp = str(item.get("updated_at") or item.get("created_at") or "")
        try:
            identifier = int(item.get("id") or 0)
        except (TypeError, ValueError):
            identifier = 0
        freshness = (timestamp, identifier)
        previous = latest.get(key)
        if previous is None or freshness > previous[0]:
            latest[key] = (freshness, item)
    return [entry[1] for entry in sorted(latest.values(), key=lambda entry: entry[0], reverse=True)]


def combined_status_state(statuses: list[dict[str, Any]]) -> str:
    states = {item.get("state") for item in statuses}
    if states & {"failure", "error"}:
        return "failure"
    return "success" if states == {"success"} else "pending"


def normalize_issue(item: dict[str, Any]) -> dict[str, Any]:
    return {
        "number": item.get("number"),
        "title": item.get("title"),
        "state": str(item.get("state") or "").upper(),
        "labels": item.get("labels") or [],
        "url": item.get("html_url"),
        "updatedAt": item.get("updated_at"),
    }


def normalize_workflow_run(item: dict[str, Any]) -> dict[str, Any]:
    return {
        "databaseId": item.get("id"),
        "name": item.get("name"),
        "workflowName": item.get("name"),
        "displayTitle": item.get("display_title"),
        "status": item.get("status"),
        "conclusion": item.get("conclusion"),
        "headBranch": item.get("head_branch"),
        "headSha": item.get("head_sha"),
        "event": item.get("event"),
        "createdAt": item.get("created_at"),
        "updatedAt": item.get("updated_at"),
        "url": item.get("html_url"),
        "runAttempt": item.get("run_attempt"),
    }


def normalize_workflow_job(item: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": item.get("id"),
        "runId": item.get("run_id"),
        "runAttempt": item.get("run_attempt"),
        "name": item.get("name"),
        "status": item.get("status"),
        "conclusion": item.get("conclusion"),
        "startedAt": item.get("started_at"),
        "completedAt": item.get("completed_at"),
        "url": item.get("html_url"),
    }


def repository_disposition(item: Any, *, recognize_frozen: bool = False) -> dict[str, Any]:
    archived = item.get("archived") if isinstance(item, dict) else None
    if not isinstance(archived, bool):
        archived = None
    return {"archived": archived,
            "disposition": "frozen_historical" if archived is True else
                           "frozen" if recognize_frozen and isinstance(item, dict) and github_repository_scope.is_frozen(item) else
                           "current" if archived is False else "unknown"}


def normalize_repository(item: dict[str, Any]) -> dict[str, Any]:
    return {
        "nameWithOwner": item.get("full_name"),
        "defaultBranchRef": {"name": item.get("default_branch")},
        "deleteBranchOnMerge": item.get("delete_branch_on_merge"),
        "url": item.get("html_url"),
    }


def list_pull_requests(
    reader: GitHubReader,
    repo: str,
    *,
    state: str = "open",
    limit: int = 20,
    head_branch: Optional[str] = None,
    head_owner: Optional[str] = None,
) -> list[dict[str, Any]]:
    params: dict[str, Any] = {"state": state}
    if head_branch:
        params["head"] = f"{head_owner or repo.split('/', 1)[0]}:{head_branch}"
    items = reader.paged_json(
        f"/repos/{repo}/pulls",
        step_prefix="pull_requests",
        params=params,
        limit=limit,
    )
    return [normalize_pull_request(item) for item in items]


def current_check_runs(
    reader: GitHubReader, repo: str, head_sha: str, checks: list[dict[str, Any]],
    runs: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], bool]:
    selection = current_workflow_runs(runs, head_sha)
    by_id = {run.get("id"): run for run in selection["current"]}
    old_by_id = {run.get("id"): run for run in selection["superseded"] if run.get("id") not in by_id}
    current, superseded = [], []
    latest_jobs: dict[int, Optional[set[int]]] = {}
    complete = True
    for check in checks:
        if (check.get("appSlug") != "github-actions"
                or check.get("runId") is None or check.get("jobId") is None
                or check.get("id") != check.get("jobId")):
            # GITHUB_TOKEN can publish independent reporter checks with custom
            # links. The App slug alone does not make a check an Actions job.
            current.append(check)
            continue
        run_id: int = check["runId"]
        run: Optional[dict[str, Any]] = by_id.get(run_id) or old_by_id.get(run_id)
        if run is None:
            current.append(check)
            complete = False
            continue
        if (check.get("headSha") != head_sha
                or workflow_execution_identity(run) is None
                or check.get("checkSuiteId") != run.get("check_suite_id")):
            current.append(check)
            complete = False
            continue
        if run_id in old_by_id:
            superseded.append(check)
            continue
        attempt = run["run_attempt"]
        if attempt > 1:
            # A partial rerun can reuse successful jobs from a prior attempt.
            # GitHub's latest job inventory owns that selection, not check IDs
            # or timestamps inferred from check names.
            if run_id not in latest_jobs:
                try:
                    jobs = reader.paged_json(
                        f"/repos/{repo}/actions/runs/{run_id}/jobs",
                        step_prefix=f"current_run_{run_id}_jobs",
                        params={"filter": "latest"}, collection_key="jobs",
                    )
                    latest_jobs[run_id] = {job["id"] for job in jobs
                                           if isinstance(job.get("id"), int)}
                    if (not jobs and run.get("status") == "completed") or any(
                        job.get("run_id") != run_id or not isinstance(job.get("id"), int)
                        or not isinstance(job.get("run_attempt"), int)
                        or not 0 < job["run_attempt"] <= attempt
                        or job.get("head_sha", head_sha) != head_sha
                        for job in jobs
                    ):
                        latest_jobs[run_id] = None
                except (GitHubReadError, GitHubReadShapeError):
                    latest_jobs[run_id] = None
            job_ids = latest_jobs[run_id]
            job_id = check.get("jobId")
            if job_ids is None:
                complete = False
            elif job_id not in job_ids:
                superseded.append(check)
                continue
        current.append(check)
    return current, superseded, complete


def _aware_timestamp(value: Any) -> Optional[float]:
    try:
        parsed = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None
    return parsed.timestamp() if parsed.tzinfo else None


def settle_stale_check_runs(
    reader: GitHubReader, repo: str, pending: list[dict[str, Any]], runs: list[dict[str, Any]], *, now: float,
) -> list[dict[str, Any]]:
    """Settle a passed check GitHub left in_progress, only when its own job record agrees."""
    runs_by_id = {run.get("id"): run for run in runs}
    jobs_by_run: dict[int, dict[Any, dict[str, Any]]] = {}
    settlements = []
    for check in pending:
        run = runs_by_id.get(check.get("runId"))
        completed = _aware_timestamp(check.get("completedAt"))
        if (check.get("status") != "in_progress" or check.get("appSlug") != "github-actions"
                or check.get("id") != check.get("jobId")
                or check.get("conclusion") not in PASSED_CHECK_CONCLUSIONS
                or completed is None or now - completed < WORKFLOW_SETTLEMENT_GRACE_SECONDS
                or run is None or run.get("status") != "completed" or workflow_execution_identity(run) is None
                or check.get("headSha") != run["head_sha"] or check.get("checkSuiteId") != run["check_suite_id"]):
            continue
        run_id = run["id"]
        if run_id not in jobs_by_run:
            jobs = reader.paged_json(
                f"/repos/{repo}/actions/runs/{run_id}/jobs",
                step_prefix=f"settle_check_run_{run_id}_jobs", params={"filter": "latest"}, collection_key="jobs",
            )
            jobs_by_run[run_id] = {job.get("id"): job for job in jobs}
        job = jobs_by_run[run_id].get(check["id"])
        if (job is None or job.get("run_id") != run_id or job.get("head_sha") != run["head_sha"]
                or job.get("run_attempt") != run["run_attempt"] or job.get("status") not in {"in_progress", "completed"}
                or job.get("conclusion") != check["conclusion"] or job.get("completed_at") != check["completedAt"]):
            continue
        settlements.append({
            "runId": run_id, "checkRunId": check["id"], "conclusion": check["conclusion"],
            "message": f"Check run {check['id']} in workflow run {run_id} settled from its job record after the grace period; GitHub still reports in_progress.",
        })
    return settlements


def settle_workflow_from_jobs(
    reader: GitHubReader, repo: str, run: dict[str, Any], *, now: float,
) -> dict[str, Any]:
    if run.get("status") != "in_progress" or workflow_execution_identity(run) is None:
        return run
    run_id = run["id"]
    jobs = reader.paged_json(
        f"/repos/{repo}/actions/runs/{run_id}/jobs",
        step_prefix=f"settle_run_{run_id}_jobs", params={"filter": "latest"}, collection_key="jobs",
    )
    if not jobs or not any(job.get("run_attempt") == run["run_attempt"] for job in jobs):
        return run
    completions: list[float] = []
    for job in jobs:
        attempt = job.get("run_attempt")
        if (job.get("run_id") != run_id or job.get("head_sha") != run["head_sha"]
                or not isinstance(attempt, int) or isinstance(attempt, bool) or not 0 < attempt <= run["run_attempt"]
                or job.get("status") != "completed"
                or job.get("conclusion") not in FAILED_CHECK_CONCLUSIONS | PASSED_CHECK_CONCLUSIONS):
            return run
        completed = _aware_timestamp(job.get("completed_at"))
        if completed is None:
            return run
        completions.append(completed)
    if now - max(completions) < WORKFLOW_SETTLEMENT_GRACE_SECONDS:
        return run
    conclusion = next((job["conclusion"] for job in jobs if job["conclusion"] in FAILED_CHECK_CONCLUSIONS), "success")
    return {
        **run, "status": "completed", "conclusion": conclusion,
        "jobLevelSettlement": {
            "runId": run_id, "conclusion": conclusion,
            "message": f"Workflow run {run_id} settled from completed jobs after the grace period; GitHub still reports in_progress.",
        },
    }


def _repository_identity(value: object) -> tuple[int, str] | None:
    if not isinstance(value, dict):
        return None
    identifier, name = value.get("id"), value.get("full_name")
    if not isinstance(identifier, int) or isinstance(identifier, bool) or identifier <= 0 or not isinstance(name, str) or not name:
        return None
    return identifier, name.casefold()


def _owner_pr_run(run: dict[str, Any], repo: str, number: int, sha: str) -> bool:
    identity = _repository_identity(run.get("repository"))
    return bool(
        identity and identity[1] == repo.casefold()
        and _repository_identity(run.get("head_repository")) == identity
        and run.get("head_sha") == sha and workflow_execution_identity(run) is not None
        and run.get("event") == "pull_request" and run.get("status") == "completed" and run.get("conclusion") == "success"
        and any(target.get("number") == number for target in run.get("pull_requests", []))
    )


def unexecuted_fork_approvals(
    reader: GitHubReader, repo: str, number: int, sha: str, runs: list[dict[str, Any]],
    checks: list[dict[str, Any]], pull: dict[str, Any] | None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    owner_runs = [run for run in current_workflow_runs(runs, sha)["current"] if _owner_pr_run(run, repo, number, sha)]
    candidates = [run for run in runs if (
        run.get("head_sha") == sha and workflow_execution_identity(run) is not None
        and run.get("event") == "pull_request" and run.get("status") == "completed" and run.get("conclusion") == "action_required"
        and _repository_identity(run.get("head_repository")) is not None
        and _repository_identity(run.get("repository")) is not None
        and _repository_identity(run.get("head_repository")) != _repository_identity(run.get("repository"))
        and any(owner.get("workflow_id") == run.get("workflow_id") for owner in owner_runs)
    )]
    if not candidates:
        return runs, []
    pull = pull or reader.get_json(f"/repos/{repo}/pulls/{number}", step="fork_approval_pr_identity")
    if not isinstance(pull, dict) or not isinstance(pull.get("head"), dict) or not isinstance(pull.get("base"), dict):
        reader.invalid_response("fork_approval_pr_identity", "GitHub PR identity is malformed")
    head, base = pull.get("head") or {}, pull.get("base") or {}
    identity = _repository_identity(head.get("repo"))
    if (not identity or identity[1] != repo.casefold() or identity != _repository_identity(base.get("repo"))
            or head.get("sha") != sha):
        return runs, []
    held = []
    for run in candidates:
        if (_repository_identity(run.get("repository")) != identity
                or any(target.get("number") == number for target in run.get("pull_requests", []))
                or any(check.get("runId") == run["id"] for check in checks)):
            continue
        counterparts = [owner for owner in owner_runs if owner.get("workflow_id") == run["workflow_id"]
                        and owner.get("head_branch") == head.get("ref")
                        and _repository_identity(owner.get("repository")) == identity
                        and any(target.get("number") == number and (target.get("base") or {}).get("ref") == base.get("ref")
                                and ((target.get("base") or {}).get("repo") or {}).get("id") == identity[0]
                                and isinstance(target.get("head"), dict) and isinstance(target["head"].get("repo"), dict)
                                and ((target.get("head") or {}).get("repo") or {}).get("id") == identity[0]
                                for target in owner.get("pull_requests", []))]
        passed = False
        for owner in counterparts:
            linked = [check for check in checks if check.get("runId") == owner["id"]]
            if linked and any(check.get("conclusion") == "success" for check in linked) and all(
                              check.get("headSha") == sha and check.get("checkSuiteId") == owner["check_suite_id"]
                              and check.get("status") == "completed" and check.get("conclusion") in PASSED_CHECK_CONCLUSIONS
                              for check in linked):
                passed = True
                break
        if not passed:
            continue
        jobs = reader.paged_json(f"/repos/{repo}/actions/runs/{run['id']}/jobs", step_prefix=f"fork_approval_{run['id']}_jobs",
                                 params={"filter": "all"}, collection_key="jobs")
        if not jobs:
            held.append({"id": run["id"], "workflowId": run["workflow_id"], "headSha": sha,
                         "conclusion": run["conclusion"], "sourceRepository": run["head_repository"]["full_name"],
                         "reason": "Unexecuted fork approval; matching owner-side PR workflow passed"})
    identifiers = {run["id"] for run in held}
    return [run for run in runs if run.get("id") not in identifiers], held


def pull_request_checks(
    reader: GitHubReader, repo: str, number: int, *, head_sha: Optional[str] = None,
    workflow_runs: Optional[list[dict[str, Any]]] = None,
) -> dict[str, Any]:
    pull: Optional[dict[str, Any]] = None
    sha = str(head_sha or "")
    if not sha:
        candidate = reader.get_json(f"/repos/{repo}/pulls/{number}", step="pull_request")
        if not isinstance(candidate, dict) or not isinstance(candidate.get("head"), dict) or not candidate["head"].get("sha"):
            reader.invalid_response("pull_request", "GitHub pull request response did not contain a head SHA")
        pull = candidate
        sha = str(pull["head"]["sha"])
    availability = {"checkRuns": True, "commitStatuses": True, "combinedStatus": True}
    try:
        check_runs = reader.paged_json(
            f"/repos/{repo}/commits/{sha}/check-runs",
            step_prefix="check_runs",
            collection_key="check_runs",
        )
    except (GitHubReadError, GitHubReadShapeError):
        availability["checkRuns"] = False
        check_runs = []
    try:
        statuses = reader.paged_json(
            f"/repos/{repo}/commits/{sha}/statuses",
            step_prefix="commit_statuses",
        )
    except (GitHubReadError, GitHubReadShapeError):
        availability["commitStatuses"] = False
        statuses = []
    availability["combinedStatus"] = availability["commitStatuses"]
    statuses = latest_status_events(statuses)
    normalized_checks = [normalize_check_run(item) for item in check_runs]
    superseded_checks = []
    approval_held_runs = []
    # A workflow can queue or fail before publishing its first job check.
    availability["workflowSelection"] = True
    try:
        if workflow_runs is None:
            workflow_runs = reader.paged_json(
                f"/repos/{repo}/actions/runs", step_prefix="check_workflow_runs",
                params={"head_sha": sha}, collection_key="workflow_runs",
            )
        normalized_checks, superseded_checks, complete = current_check_runs(
            reader, repo, sha, normalized_checks, workflow_runs,
        )
        availability["workflowSelection"] = complete
        if availability["checkRuns"] and complete:
            workflow_runs, approval_held_runs = unexecuted_fork_approvals(
                reader, repo, number, sha, workflow_runs, normalized_checks, pull,
            )
    except (GitHubReadError, GitHubReadShapeError):
        availability["workflowSelection"] = False
    normalized_statuses = [normalize_status(item) for item in statuses]
    failing = [item for item in normalized_checks if item.get("conclusion") in FAILED_CHECK_CONCLUSIONS]
    pending = [item for item in normalized_checks if item.get("status") != "completed"]
    current_runs = current_workflow_runs(workflow_runs or [], sha)["current"]
    check_settlements: list[dict[str, Any]] = []
    try:
        now = time.time()
        check_settlements = settle_stale_check_runs(reader, repo, pending, current_runs, now=now)
        settled_check_ids = {item["checkRunId"] for item in check_settlements}
        pending = [check for check in pending if check.get("id") not in settled_check_ids]
        pending_run_ids = {check.get("runId") for check in pending}
        current_runs = [run if run.get("id") in pending_run_ids else settle_workflow_from_jobs(reader, repo, run, now=now)
                        for run in current_runs]
    except (GitHubReadError, GitHubReadShapeError):
        availability["workflowSettlement"] = False
    unfinished_runs = [run for run in current_runs if run.get("status") != "completed"]
    pending_workflows_without_checks = sum(
        not any(check.get("runId") == run.get("id") for check in pending)
        for run in unfinished_runs
    )
    failed_workflows_without_checks = sum(
        run.get("status") == "completed" and run.get("conclusion") in FAILED_CHECK_CONCLUSIONS
        and not any(check.get("runId") == run.get("id") for check in failing)
        for run in current_runs
    )
    failed_statuses = [item for item in normalized_statuses if item.get("state") in {"failure", "error"}]
    pending_statuses = [item for item in normalized_statuses if item.get("state") == "pending"]
    combined_state = combined_status_state(statuses) if availability["commitStatuses"] else None
    counts_complete = all(available for name, available in availability.items() if name != "combinedStatus")
    unavailable_components = [name for name, available in availability.items() if not available]
    return {
        "repo": repo,
        "pr": normalize_pull_request(pull) if pull is not None else None,
        "headSha": sha,
        "summary": {
            "checkRunCount": len(normalized_checks) if availability["checkRuns"] else None,
            "statusCount": len(normalized_statuses) if availability["commitStatuses"] else None,
            "failingCount": len(failing) + len(failed_statuses) + failed_workflows_without_checks,
            "failedWorkflowRunCount": failed_workflows_without_checks,
            "pendingCount": len(pending) + len(pending_statuses) + pending_workflows_without_checks,
            "pendingWorkflowRunCount": pending_workflows_without_checks,
            "unfinishedWorkflowRunCount": len(unfinished_runs),
            "jobLevelSettlements": [*(run["jobLevelSettlement"] for run in current_runs if "jobLevelSettlement" in run), *check_settlements],
            "countsComplete": counts_complete,
            "countsAreLowerBounds": not counts_complete,
            "combinedState": combined_state if normalized_statuses and availability["combinedStatus"] else None,
            "combinedStateRaw": combined_state,
            "legacyStatusesPresent": bool(normalized_statuses),
            "availability": availability,
            "unavailableComponents": unavailable_components,
        },
        "checkRuns": normalized_checks,
        "supersededCheckRuns": superseded_checks,
        "approvalHeldForkRuns": approval_held_runs,
        "statuses": normalized_statuses,
    }


def list_issues(reader: GitHubReader, repo: str, *, state: str = "open", limit: int = 30) -> list[dict[str, Any]]:
    items = reader.paged_json(
        f"/repos/{repo}/issues",
        step_prefix="issues",
        params={"state": state},
        limit=limit,
        item_filter=lambda item: item.get("pull_request") is None,
    )
    return [normalize_issue(item) for item in items]


def list_workflow_runs(
    reader: GitHubReader,
    repo: str,
    *,
    branch: Optional[str] = None,
    limit: int = 10,
) -> list[dict[str, Any]]:
    params: dict[str, Any] = {}
    if branch:
        params["branch"] = branch
    items = reader.paged_json(
        f"/repos/{repo}/actions/runs",
        step_prefix="workflow_runs",
        params=params,
        collection_key="workflow_runs",
        limit=limit,
    )
    return [normalize_workflow_run(item) for item in items]


def workflow_run(reader: GitHubReader, repo: str, run_id: int) -> dict[str, Any]:
    item = reader.get_json(f"/repos/{repo}/actions/runs/{run_id}", step=f"workflow_run_{run_id}")
    if not isinstance(item, dict):
        reader.invalid_response("workflowRun", "GitHub workflow run response was not an object")
    return normalize_workflow_run(item)


def workflow_jobs(reader: GitHubReader, repo: str, run_id: int) -> list[dict[str, Any]]:
    items = reader.paged_json(
        f"/repos/{repo}/actions/runs/{run_id}/jobs",
        step_prefix=f"workflow_run_{run_id}_jobs",
        params={"filter": "latest"},
        collection_key="jobs",
    )
    return [normalize_workflow_job(item) for item in items]


def job_log(reader: GitHubReader, repo: str, job_id: int) -> str:
    text = reader.get_text(f"/repos/{repo}/actions/jobs/{job_id}/logs", step=f"job_{job_id}_log")
    if text.startswith("PK"):
        reader.invalid_response("workflowLog", "GitHub job log response was an unsupported zip archive")
    return text


def repository(reader: GitHubReader, repo: str) -> dict[str, Any]:
    item = reader.get_json(f"/repos/{repo}", step="repository")
    if not isinstance(item, dict):
        reader.invalid_response("repository", "GitHub repository response was not an object")
    return normalize_repository(item)


def redacted_repository_context(item: dict[str, Any]) -> dict[str, Any]:
    private = item.get("private") if isinstance(item.get("private"), bool) else None
    visibility = item.get("visibility") if isinstance(item.get("visibility"), str) else None
    if visibility is None:
        visibility = "private" if private is True else "public" if private is False else "unknown"
    return {
        "visibility": visibility,
        "isPrivate": private,
    }


def repository_scanning_disabled(item: dict[str, Any]) -> bool:
    security = item.get("security_and_analysis")
    scanning_feature = security.get("secret_scanning") if isinstance(security, dict) else None
    feature_status = scanning_feature.get("status") if isinstance(scanning_feature, dict) else None
    return isinstance(feature_status, str) and feature_status.casefold() == "disabled"


def redacted_security_signal(
    repository_context: dict[str, Any],
    *,
    status: str,
    reason: Optional[str],
    open_alert_count: Optional[int] = None,
    count_is_lower_bound: bool = False,
) -> dict[str, Any]:
    return {
        "signal": "redacted_security_status",
        "status": status,
        "reason": reason,
        "openAlertCount": open_alert_count,
        "openAlertCountIsLowerBound": count_is_lower_bound,
        "literalValuesHidden": True,
        "repository": repository_context,
    }


def verify_security_status_actor(reader: GitHubReader) -> bool:
    identity = reader.get_json("/user", step="security_status_actor")
    if not isinstance(identity, dict) or not isinstance(identity.get("login"), str):
        reader.invalid_response("security_status_actor", "GitHub user response did not contain a login")
    login = identity["login"]
    reader.actor = login
    reader.request_actor = login
    if reader.last_result is not None:
        reader.last_result.actor = login
        if reader.last_result.retry_summary is not None:
            reader.last_result.retry_summary.last_actor = login
    if reader.requests:
        reader.requests[-1]["actor"] = login
        reader.requests[-1]["lastActor"] = login
    if reader.expected_actor and reader.expected_actor.casefold() != login.casefold():
        reader.mark_degraded(
            "actor",
            "actor_mismatch",
            f"GitHub secret-scanning read ran as '{login}', expected '{reader.expected_actor}'",
        )
        return False
    return True


def redacted_secret_scanning_status(reader: GitHubReader, repo: str, *, limit: int = 100) -> dict[str, Any]:
    if limit <= 0 or limit > 1000:
        raise ValueError("secret-scanning alert limit must be between 1 and 1000")

    unknown_repository = {
        "visibility": "unknown",
        "isPrivate": None,
    }
    if not verify_security_status_actor(reader):
        return redacted_security_signal(
            unknown_repository,
            status="unavailable",
            reason="actor_mismatch",
        )

    try:
        repository_item = reader.get_json(f"/repos/{repo}", step="security_status_repository")
    except GitHubReadError as exc:
        cause = exc.result.failure.cause if exc.result.failure else None
        if cause in {"permission_denied", "not_found"} or exc.result.status in {403, 404}:
            return redacted_security_signal(
                unknown_repository,
                status="unavailable",
                reason="repository_permission_or_visibility_limited",
            )
        raise
    if not isinstance(repository_item, dict):
        reader.invalid_response(
            "security_status_repository",
            "GitHub repository response was not an object",
        )
    repository_context = redacted_repository_context(repository_item)
    if repository_context["visibility"] == "public":
        return redacted_security_signal(
            repository_context,
            status="unavailable",
            reason="public_repository_alert_api_unavailable",
        )
    if repository_scanning_disabled(repository_item):
        return redacted_security_signal(
            repository_context,
            status="not_enabled",
            reason="scanning_disabled",
        )

    try:
        alerts = reader.paged_json(
            f"/repos/{repo}/secret-scanning/alerts",
            step_prefix="security_alerts",
            params={"state": "open", "hide_secret": "true"},
            limit=limit,
            required_query_params={"state": "open", "hide_secret": "true"},
        )
    except GitHubReadError as exc:
        cause = exc.result.failure.cause if exc.result.failure else None
        if cause == "permission_denied":
            return redacted_security_signal(
                repository_context,
                status="unavailable",
                reason="permission_limited",
            )
        if cause == "not_found" or exc.result.status == 404:
            return redacted_security_signal(
                repository_context,
                status="unavailable",
                reason="alert_endpoint_404_ambiguous",
            )
        raise

    open_alert_count = len(alerts)
    return redacted_security_signal(
        repository_context,
        status="findings" if open_alert_count else "clean",
        reason=None,
        open_alert_count=open_alert_count,
        count_is_lower_bound=open_alert_count >= limit,
    )


def parse_args() -> argparse.Namespace:
    parser = github_api_core.TerminalArgumentParser(description="Shared paged REST readers for GitHub metadata.")
    parser.add_argument("--gh", default=DEFAULT_GH, help="Path to gh or gh-with-env-token.")
    parser.add_argument("--repo", help="Repository in OWNER/REPO form. Defaults to the origin remote.")
    parser.add_argument("--repo-root", default=".", help="Path inside the local repository used for repo resolution.")
    sub = parser.add_subparsers(dest="command", required=True, parser_class=github_api_core.TerminalArgumentParser)

    pulls = sub.add_parser("pulls")
    pulls.add_argument("--state", choices=("open", "closed", "all"), default="open")
    pulls.add_argument("--limit", type=int, default=20)
    pulls.add_argument("--head-branch")

    checks = sub.add_parser("pull-checks")
    checks.add_argument("number", type=int)

    issues = sub.add_parser("issues")
    issues.add_argument("--state", choices=("open", "closed", "all"), default="open")
    issues.add_argument("--limit", type=int, default=30)

    runs = sub.add_parser("workflow-runs")
    runs.add_argument("--branch")
    runs.add_argument("--limit", type=int, default=10)

    run = sub.add_parser("workflow-run")
    run.add_argument("run_id", type=int)

    jobs = sub.add_parser("workflow-jobs")
    jobs.add_argument("run_id", type=int)

    log = sub.add_parser("job-log")
    log.add_argument("job_id", type=int)

    security_status_parser = sub.add_parser("secret-scanning-status")
    security_status_parser.add_argument("--limit", type=int, default=100)

    sub.add_parser("repository")
    return parser.parse_args()


def main() -> int:
    try:
        args = parse_args()
    except github_api_core.ArgumentParsingError as exc:
        failure = github_api_core.FailureDetail(
            cause="validation_error",
            message=str(exc),
            retryable=False,
            fallback_eligible=False,
            disposition="stop",
            failed_step="argument_parsing",
        )
        return github_api_core.emit_terminal(
            github_api_core.terminal_failure(
                failure,
                operation="github.read.unknown",
                expected_actor=EXPECTED_ACTOR,
                transport="rest_api",
                bucket="rest_core",
                exit_code=2,
            ),
            stderr_message=f"error: {exc}",
        )

    operation = (
        "github.read.redacted_secret_scanning_status"
        if args.command == "secret-scanning-status"
        else f"github.read.{args.command.replace('-', '_')}"
    )
    gh_prefix_args = automation_only_gh_prefix_args() if args.command == "secret-scanning-status" else None
    reader = GitHubReader(
        gh_cmd=args.gh,
        expected_actor=EXPECTED_ACTOR,
        operation=operation,
        gh_prefix_args=gh_prefix_args,
        strict_actor=args.command == "secret-scanning-status",
    )
    try:
        repo_root = pathlib.Path(args.repo_root).resolve()
        repo = resolve_repo(repo_root, args.repo)
        if args.command == "pulls":
            data = list_pull_requests(
                reader,
                repo,
                state=args.state,
                limit=args.limit,
                head_branch=args.head_branch,
            )
        elif args.command == "pull-checks":
            data = pull_request_checks(reader, repo, args.number)
        elif args.command == "issues":
            data = list_issues(reader, repo, state=args.state, limit=args.limit)
        elif args.command == "workflow-runs":
            data = list_workflow_runs(reader, repo, branch=args.branch, limit=args.limit)
        elif args.command == "workflow-run":
            data = workflow_run(reader, repo, args.run_id)
        elif args.command == "workflow-jobs":
            data = workflow_jobs(reader, repo, args.run_id)
        elif args.command == "job-log":
            data = job_log(reader, repo, args.job_id)
        elif args.command == "secret-scanning-status":
            data = redacted_secret_scanning_status(reader, repo, limit=args.limit)
        else:
            data = repository(reader, repo)
    except GitHubReadError as exc:
        result = exc.result
        failure = result.failure or github_api_core.FailureDetail(
            cause="helper_error",
            message=str(exc),
            retryable=False,
            fallback_eligible=False,
            disposition="stop",
        )
        return github_api_core.emit_terminal(
            github_api_core.terminal_failure(
                failure,
                operation=operation,
                payload={"diagnostics": exc.diagnostics},
                actor=result.actor,
                expected_actor=result.expected_actor,
                host=result.host,
                transport="rest_api",
                bucket=result.bucket or "rest_core",
                status=result.status,
                request_id=result.request_id,
                rate_limit=result.rate_limit,
                completed_steps=result.completed_steps,
                failed_step=result.failed_step,
                error=str(exc),
            ),
            stderr_message=f"error: {exc}",
        )
    except ValueError as exc:
        failure = github_api_core.FailureDetail(
            cause="validation_error",
            message=str(exc),
            retryable=False,
            fallback_eligible=False,
            disposition="stop",
            completed_steps=list(reader.completed_steps),
            failed_step="input_validation",
        )
        return github_api_core.emit_terminal(
            github_api_core.terminal_failure(
                failure,
                operation=operation,
                payload={"diagnostics": reader.diagnostics()},
                expected_actor=EXPECTED_ACTOR,
                transport="rest_api",
                bucket="rest_core",
                exit_code=2,
                completed_steps=reader.completed_steps,
                failed_step="input_validation",
            ),
            stderr_message=f"error: {exc}",
        )
    except GitHubReadShapeError as exc:
        failure = github_api_core.FailureDetail(
            cause="validation_error",
            message=str(exc),
            retryable=False,
            fallback_eligible=False,
            disposition="stop",
            completed_steps=list(reader.completed_steps),
            failed_step="response_validation",
        )
        return github_api_core.emit_terminal(
            github_api_core.terminal_failure(
                failure,
                operation=operation,
                payload={"diagnostics": reader.diagnostics()},
                expected_actor=EXPECTED_ACTOR,
                transport="rest_api",
                bucket="rest_core",
                exit_code=2,
                completed_steps=reader.completed_steps,
                failed_step="response_validation",
            ),
            stderr_message=f"error: {exc}",
        )

    last_result = reader.last_result
    return github_api_core.emit_terminal(
        github_api_core.terminal_success(
            {"repo": repo, "data": data, "diagnostics": reader.diagnostics()},
            operation=operation,
            actor=reader.actor,
            expected_actor=EXPECTED_ACTOR,
            host=last_result.host if last_result else github_api_core.DEFAULT_HOST,
            transport="rest_api",
            bucket="rest_core",
            status=last_result.status if last_result else 0,
            request_id=last_result.request_id if last_result else None,
            rate_limit=last_result.rate_limit if last_result else None,
            completed_steps=reader.completed_steps,
        )
    )


if __name__ == "__main__":
    raise SystemExit(main())
