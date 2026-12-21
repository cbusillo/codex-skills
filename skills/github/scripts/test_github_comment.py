#!/usr/bin/env python3
# /// script
# requires-python = ">=3.13"
# dependencies = ["PyYAML==6.0.3"]
# ///

from __future__ import annotations

import json
import os
import pathlib
import subprocess
import tempfile
import sys
import datetime as dt
import math
import io
import urllib.parse
from contextlib import redirect_stdout
from typing import Any, Callable
from unittest.mock import patch

os.environ["CODEX_SKILLS_ENV_FILE"] = "/definitely/missing/codex-skills-test.env"
os.environ["CODEX_AUTOMATION_LOGIN"] = "fixture-automation"
os.environ["CODEX_AUTOMATION_EMAIL"] = "fixture-automation@example.invalid"
os.environ["GH_WITH_ENV_TOKEN_EXPECTED_LOGIN"] = "fixture-automation"

import github_api
import github_comment
from github_plan_status import questions as question_reader
from skills.direction.scripts import question_id as question_counter
from skills.people.scripts import resolve_person
from github_fixture_support import api_failure, api_success, with_call_stub


def success(body: Any, *, headers: dict[str, str] | None = None) -> github_api.ApiResult:
    return api_success(body, operation="github.comment.test", headers=headers)


def failure(status: int, body: Any, *, is_write: bool) -> github_api.ApiResult:
    return api_failure(status, body, operation="github.comment.test", is_write=is_write)


def comment_body(
    comment_id: int,
    actor: str = "fixture-automation",
    *,
    created_at: str = "2026-07-16T12:00:00Z",
    body: str = "body",
) -> dict[str, Any]:
    return {
        "id": comment_id,
        "html_url": f"https://github.com/owner/repo/issues/42#issuecomment-{comment_id}",
        "user": {"login": actor},
        "body": body,
        "created_at": created_at,
        "updated_at": created_at,
    }


def test_create_preserves_markdown_body() -> None:
    markdown = "## Result\n\n`literal` ${NOT_EXPANDED}\n"

    def callback(method: str, path: str, body: Any, **_kwargs: Any) -> github_api.ApiResult:
        if path == "/user":
            return success({"login": "fixture-automation"})
        if method == "GET":
            return success([])
        assert method == "POST"
        assert path == "/repos/owner/repo/issues/42/comments"
        assert body["body"].startswith(markdown)
        assert github_api.body_has_operation_marker(
            body["body"],
            body["body"].split(github_api.OPERATION_MARKER_PREFIX, 1)[1].split(" ", 1)[0],
        )
        return success(comment_body(1001))

    def run(calls: list[dict[str, Any]]) -> None:
        payload = github_comment.comment("issue", 42, markdown, repo="owner/repo", gh_cmd="fake-gh")
        assert payload["comment_action"] == "created", payload
        assert payload["url"].endswith("#issuecomment-1001"), payload
        assert payload["completed_steps"] == ["resolve_actor", "create_comment"], payload
        assert [call["method"] for call in calls] == ["GET", "GET", "POST"], calls

    with_call_stub(callback, run)


def test_dedupe_body_reuses_existing_actor_comment_without_write() -> None:
    markdown = "Completed with evidence.\n"
    prepared = []
    existing = comment_body(
        1002,
        body=github_api.body_with_operation_marker(markdown, "a" * 32),
    )

    def callback(method: str, path: str, _body: Any, **_kwargs: Any) -> github_api.ApiResult:
        if path == "/user":
            return success({"login": "fixture-automation"})
        if method == "GET":
            return success([comment_body(1001, "someone-else", body=markdown), existing])
        raise AssertionError("deduplicated comment must not write")

    def run(calls: list[dict[str, Any]]) -> None:
        payload = github_comment.comment(
            "issue",
            42,
            markdown,
            repo="owner/repo",
            gh_cmd="fake-gh",
            dedupe_body=True,
            before_create=prepared.append,
        )
        assert payload["comment_action"] == "existing", payload
        assert payload["deduplicated"] is True, payload
        assert payload["comment"]["id"] == 1002, payload
        assert not prepared, prepared
        assert payload["completed_steps"] == ["resolve_actor", "reuse_existing_comment"], payload
        assert [call["method"] for call in calls] == ["GET", "GET"], calls

    with_call_stub(callback, run)


def test_edit_last_paginates_and_selects_latest_actor_comment() -> None:
    def callback(method: str, path: str, body: Any, **_kwargs: Any) -> github_api.ApiResult:
        if path == "/user":
            return success({"login": "fixture-automation"})
        if "&page=1" in path:
            return success(
                [comment_body(1, "someone-else")],
                headers={"link": '<https://api.github.com/example?page=2>; rel="next"'},
            )
        if "&page=2" in path:
            return success([
                comment_body(2, created_at="2026-07-16T12:00:00Z"),
                comment_body(3, created_at="2026-07-16T13:00:00Z"),
            ])
        assert method == "PATCH"
        assert path == "/repos/owner/repo/issues/comments/3"
        assert body == {"body": "replacement"}
        return success(comment_body(3, created_at="2026-07-16T13:00:00Z"))

    def run(calls: list[dict[str, Any]]) -> None:
        payload = github_comment.comment(
            "pr",
            42,
            "replacement",
            repo="owner/repo",
            edit_last=True,
            gh_cmd="fake-gh",
        )
        assert payload["comment_action"] == "updated", payload
        assert payload["comment"]["id"] == 3, payload
        assert payload["completed_steps"][-1] == "update_comment", payload
        assert [call["method"] for call in calls] == ["GET", "GET", "GET", "PATCH"], calls

    with_call_stub(callback, run)


def test_edit_last_without_existing_comment_fails_closed() -> None:
    def callback(_method: str, path: str, _body: Any, **_kwargs: Any) -> github_api.ApiResult:
        if path == "/user":
            return success({"login": "fixture-automation"})
        return success([comment_body(1, "someone-else")])

    def run(calls: list[dict[str, Any]]) -> None:
        try:
            github_comment.comment(
                "issue",
                42,
                "replacement",
                repo="owner/repo",
                edit_last=True,
                gh_cmd="fake-gh",
            )
        except github_comment.CommentError as exc:
            assert exc.failure.cause == "comment_not_found", exc.failure
            assert exc.failure.write_outcome == "not_started", exc.failure
            assert exc.payload["attempts"] == 2, exc.payload
            assert exc.payload["outcome_certainty"] == "confirmed", exc.payload
            assert exc.api_result is not None
            assert exc.api_result["attempts"] == 2, exc.api_result
        else:
            raise AssertionError("expected comment_not_found")
        assert not any(call["method"] in ("POST", "PATCH") for call in calls), calls

    with_call_stub(callback, run)


def test_create_if_none_creates_only_when_initial_lookup_is_empty() -> None:
    def callback(method: str, path: str, _body: Any, **_kwargs: Any) -> github_api.ApiResult:
        if path == "/user":
            return success({"login": "fixture-automation"})
        if method == "GET":
            return success([])
        assert method == "POST"
        return success(comment_body(4))

    def run(calls: list[dict[str, Any]]) -> None:
        payload = github_comment.comment(
            "pr",
            42,
            "new comment",
            repo="owner/repo",
            edit_last=True,
            create_if_none=True,
            gh_cmd="fake-gh",
        )
        assert payload["comment_action"] == "created", payload
        assert payload["completed_steps"][-1] == "create_comment", payload
        assert [call["method"] for call in calls] == ["GET", "GET", "POST"], calls

    with_call_stub(callback, run)


def test_deletion_race_never_falls_back_to_create() -> None:
    def callback(method: str, path: str, _body: Any, **_kwargs: Any) -> github_api.ApiResult:
        if path == "/user":
            return success({"login": "fixture-automation"})
        if method == "GET":
            return success([comment_body(5)])
        assert method == "PATCH"
        return failure(404, {"message": "Not Found"}, is_write=True)

    def run(calls: list[dict[str, Any]]) -> None:
        try:
            github_comment.comment(
                "issue",
                42,
                "replacement",
                repo="owner/repo",
                edit_last=True,
                create_if_none=True,
                gh_cmd="fake-gh",
            )
        except github_comment.CommentError as exc:
            assert exc.failure.cause == "not_found", exc.failure
            assert exc.payload["selected_comment_id"] == 5, exc.payload
            assert exc.payload["reconciliation"]["creation_skipped"] is True, exc.payload
        else:
            raise AssertionError("expected deletion-race failure")
        assert [call["method"] for call in calls] == ["GET", "GET", "PATCH"], calls

    with_call_stub(callback, run)


def test_actor_mismatch_blocks_mutation() -> None:
    def callback(_method: str, path: str, _body: Any, **_kwargs: Any) -> github_api.ApiResult:
        assert path == "/user"
        return success({"login": "unexpected-user"})

    def run(calls: list[dict[str, Any]]) -> None:
        try:
            github_comment.comment("issue", 42, "body", repo="owner/repo", gh_cmd="fake-gh")
        except github_comment.CommentError as exc:
            assert exc.failure.cause == "actor_mismatch", exc.failure
            assert exc.failure.write_outcome == "not_started", exc.failure
        else:
            raise AssertionError("expected actor mismatch")
        assert len(calls) == 1, calls

    with_call_stub(callback, run)


def test_create_if_none_requires_edit_last() -> None:
    try:
        github_comment.comment(
            "issue",
            42,
            "body",
            repo="owner/repo",
            create_if_none=True,
            gh_cmd="fake-gh",
        )
    except github_comment.CommentError as exc:
        assert exc.failure.cause == "validation_error", exc.failure
        assert exc.failure.write_outcome == "not_started", exc.failure
    else:
        raise AssertionError("expected validation error")


def test_own_user_write_reports_resolved_actor_and_rejects_wrong_author() -> None:
    for author in ("contributor", "unexpected-user"):
        def callback(method: str, path: str, _body: Any, **_kwargs: Any) -> github_api.ApiResult:
            if path == "/user":
                return success({"login": "fixture-automation"})
            if method == "GET":
                return success([])
            result = success(comment_body(10, author))
            result.actor = "contributor"
            result.expected_actor = None  # Authorized own-user notice from the wrapper.
            return result

        def run(calls: list[dict[str, Any]]) -> None:
            with patch.dict(os.environ, {"GH_WITH_ENV_TOKEN_OWN_USER": "1"}):
                try:
                    payload = github_comment.comment("pr", 42, "body", repo="owner/repo", gh_cmd="fake-gh")
                except github_comment.CommentError as exc:
                    assert author == "unexpected-user", exc
                    assert exc.failure.cause == "actor_mismatch", exc.failure
                    assert exc.failure.write_outcome == "unknown", exc.failure
                else:
                    assert author == "contributor", payload
                    assert payload["actor"] == payload["expected_actor"] == author, payload
                    assert payload["outcome_certainty"] == "confirmed", payload
                assert sum(call["method"] == "POST" for call in calls) == 1, calls

        with_call_stub(callback, run)


def test_own_user_opt_in_does_not_override_automation_response_context() -> None:
    def callback(method: str, path: str, _body: Any, **_kwargs: Any) -> github_api.ApiResult:
        if path == "/user":
            return success({"login": "fixture-automation"})
        if method == "GET":
            return success([])
        result = success(comment_body(11, "unexpected-user"))
        result.actor = result.expected_actor = "fixture-automation"
        return result

    def run(calls: list[dict[str, Any]]) -> None:
        with patch.dict(os.environ, {"GH_WITH_ENV_TOKEN_OWN_USER": "1"}):
            try:
                github_comment.comment("pr", 42, "body", repo="owner/repo", gh_cmd="fake-gh")
            except github_comment.CommentError as exc:
                assert exc.failure.cause == "actor_mismatch", exc.failure
            else:
                raise AssertionError("expected actor mismatch")
        assert sum(call["method"] == "POST" for call in calls) == 1, calls

    with_call_stub(callback, run)


def test_own_user_invalid_response_reports_resolved_actor() -> None:
    def callback(method: str, path: str, _body: Any, **_kwargs: Any) -> github_api.ApiResult:
        if path == "/user":
            return success({"login": "fixture-automation"})
        if method == "GET":
            return success([])
        result = success({})
        result.actor = "contributor"
        result.expected_actor = None
        return result

    def run(calls: list[dict[str, Any]]) -> None:
        try:
            github_comment.comment("pr", 42, "body", repo="owner/repo", gh_cmd="fake-gh")
        except github_comment.CommentError as exc:
            assert exc.failure.cause == "invalid_response", exc.failure
            assert exc.failure.write_outcome == "unknown", exc.failure
            assert exc.api_result is not None
            assert exc.api_result["actor"] == exc.api_result["expected_actor"] == "contributor", exc.api_result
        else:
            raise AssertionError("expected invalid response")
        assert sum(call["method"] == "POST" for call in calls) == 1, calls

    with_call_stub(callback, run)


def test_edit_preserves_comment_author_after_authorized_route_switch() -> None:
    def callback(method: str, path: str, _body: Any, **_kwargs: Any) -> github_api.ApiResult:
        if path == "/user":
            return success({"login": "fixture-automation"})
        if method == "GET":
            return success([comment_body(14)])
        assert method == "PATCH"
        result = success(comment_body(14))  # Editing does not change the original author.
        result.actor = "contributor"
        result.expected_actor = None
        return result

    def run(calls: list[dict[str, Any]]) -> None:
        payload = github_comment.comment(
            "pr", 42, "body", repo="owner/repo", gh_cmd="fake-gh", edit_last=True
        )
        assert payload["comment"]["author"] == "fixture-automation", payload
        assert payload["actor"] == "contributor", payload
        assert payload["outcome_certainty"] == "confirmed", payload
        assert [call["method"] for call in calls] == ["GET", "GET", "PATCH"], calls

    with_call_stub(callback, run)


def test_own_user_actor_is_resolved_before_edit_selection_and_dedupe() -> None:
    for mode in ("edit_last", "edit_comment", "dedupe_body"):
        contributor_comment = comment_body(20, "contributor", body="replacement")
        contributor_comment["issue_url"] = "https://api.github.com/repos/owner/repo/issues/42"

        def callback(method: str, path: str, _body: Any, **kwargs: Any) -> github_api.ApiResult:
            if path == "/user":
                if kwargs.get("gh_prefix_args") != ["--write-actor-for", "owner/repo"]:
                    return success({"login": "fixture-automation"})
                result = success({"login": "contributor"})
                result.actor = "contributor"
                result.expected_actor = None
                return result
            assert kwargs["actor"] == kwargs["expected_actor"] == "contributor", kwargs
            if method == "GET" and "/issues/comments/" not in path:
                return success([comment_body(30), contributor_comment, comment_body(40, "foreign")])
            assert path == "/repos/owner/repo/issues/comments/20", path
            return success(contributor_comment)

        def run(calls: list[dict[str, Any]]) -> None:
            options = {mode: 20 if mode == "edit_comment" else True}
            with patch.dict(os.environ, {"GH_WITH_ENV_TOKEN_OWN_USER": "1"}):
                result = github_comment.comment(
                    "issue", 42, "replacement", repo="owner/repo", gh_cmd="fake-gh", **options
                )
            assert result["actor"] == result["expected_actor"] == "contributor", result
            assert result["comment"]["id"] == 20, result
            assert not any(call["method"] == "POST" for call in calls), calls
            assert sum(call["method"] == "PATCH" for call in calls) == (mode != "dedupe_body"), calls

        with_call_stub(callback, run)


def test_resolved_own_user_rejects_foreign_exact_comment_before_write() -> None:
    def callback(_method: str, path: str, _body: Any, **_kwargs: Any) -> github_api.ApiResult:
        if path == "/user":
            result = success({"login": "contributor"})
            result.actor = "contributor"
            result.expected_actor = None
            return result
        result = comment_body(20)
        result["issue_url"] = "https://api.github.com/repos/owner/repo/issues/42"
        return success(result)

    def run(calls: list[dict[str, Any]]) -> None:
        try:
            github_comment.comment("issue", 42, "replacement", repo="owner/repo", edit_comment=20, gh_cmd="fake-gh")
        except github_comment.CommentError as exc:
            assert exc.failure.cause == "actor_mismatch", exc.failure
            assert exc.failure.failed_step == "validate_exact_comment", exc.failure
        else:
            raise AssertionError("foreign comment must fail before PATCH")
        assert all(call["method"] == "GET" for call in calls), calls

    with_call_stub(callback, run)


def test_resolved_own_user_failure_keeps_fingerprint_and_reconciliation_actor() -> None:
    def callback(method: str, path: str, _body: Any, **kwargs: Any) -> github_api.ApiResult:
        if path == "/user":
            result = success({"login": "contributor"})
            result.actor = "contributor"
            result.expected_actor = None
            return result
        if method == "GET":
            return success([])
        assert kwargs["actor"] == kwargs["expected_actor"] == "contributor", kwargs
        return failure(503, "Unicorn!", is_write=True)

    def run(calls: list[dict[str, Any]]) -> None:
        try:
            github_comment.comment("issue", 42, "replacement", repo="owner/repo", gh_cmd="fake-gh")
        except github_comment.CommentError as exc:
            assert exc.payload["reconciliation"]["actor"] == "contributor", exc.payload
            assert exc.payload["operation_marker"]["value"] == github_comment.comment_fingerprint(
                "owner/repo", 42, "contributor", "replacement"
            ), exc.payload
        else:
            raise AssertionError("failed write must preserve actor evidence")
        assert sum(call["method"] == "POST" for call in calls) == 1, calls

    with_call_stub(callback, run)


def test_own_user_unknown_write_reconciles_without_duplicate() -> None:
    submitted_body = ""
    get_calls = 0

    def callback(method: str, path: str, body: Any, **kwargs: Any) -> github_api.ApiResult:
        nonlocal submitted_body, get_calls
        if path == "/user":
            assert kwargs["gh_prefix_args"] == ["--write-actor-for", "owner/repo"], kwargs
            result = success({"login": "contributor"})
            result.actor = "contributor"
            result.expected_actor = None
            return result
        if method == "POST":
            assert kwargs["actor"] == kwargs["expected_actor"] == "contributor", kwargs
            submitted_body = body["body"]
            result = failure(503, "Unicorn!", is_write=True)
            result.actor = "contributor"
            result.expected_actor = None
            return result
        get_calls += 1
        if get_calls == 1:
            return success([])
        assert kwargs["actor"] == kwargs["expected_actor"] == "contributor", kwargs
        result = success([comment_body(
            12, "contributor", body=submitted_body, created_at="2026-07-17T18:45:01Z"
        )])
        result.actor = "contributor"
        result.expected_actor = None
        return result

    def run(calls: list[dict[str, Any]]) -> None:
        with patch.dict(os.environ, {"GH_WITH_ENV_TOKEN_OWN_USER": "1"}), patch.object(
            github_comment, "_utc_now", return_value=github_comment.dt.datetime(
                2026, 7, 17, 18, 45, tzinfo=github_comment.dt.timezone.utc
            )
        ):
            payload = github_comment.comment("pr", 42, "body", repo="owner/repo", gh_cmd="fake-gh")
        assert payload["actor"] == payload["expected_actor"] == "contributor", payload
        assert payload["outcome_certainty"] == "reconciled_applied", payload
        assert payload["reconciliation"]["actor"] == "contributor", payload
        assert sum(call["method"] == "POST" for call in calls) == 1, calls

    with_call_stub(callback, run, allow_retry=True)


def test_explicit_active_fallback_accepts_and_reports_actual_actor() -> None:
    def callback(method: str, path: str, _body: Any, **_kwargs: Any) -> github_api.ApiResult:
        if path == "/user":
            return success({"login": "cbusillo"})
        if method == "GET":
            return success([])
        assert method == "POST"
        return success(comment_body(8, "cbusillo"))

    def run(_calls: list[dict[str, Any]]) -> None:
        original = os.environ.get("GH_WITH_ENV_TOKEN_ALLOW_ACTIVE_AUTH_FALLBACK")
        os.environ["GH_WITH_ENV_TOKEN_ALLOW_ACTIVE_AUTH_FALLBACK"] = "1"
        try:
            payload = github_comment.comment("issue", 42, "body", repo="owner/repo", gh_cmd="fake-gh")
        finally:
            if original is None:
                os.environ.pop("GH_WITH_ENV_TOKEN_ALLOW_ACTIVE_AUTH_FALLBACK", None)
            else:
                os.environ["GH_WITH_ENV_TOKEN_ALLOW_ACTIVE_AUTH_FALLBACK"] = original
        assert payload["actor"] == "cbusillo", payload
        assert payload["expected_actor"] is None, payload

    with_call_stub(callback, run)


def test_active_fallback_reports_response_actor_after_route_switch() -> None:
    def callback(method: str, path: str, _body: Any, **_kwargs: Any) -> github_api.ApiResult:
        if path == "/user":
            return success({"login": "fixture-automation"})
        if method == "GET":
            return success([])
        assert method == "POST"
        return success(comment_body(9, "cbusillo"))

    def run(_calls: list[dict[str, Any]]) -> None:
        original = os.environ.get("GH_WITH_ENV_TOKEN_ALLOW_ACTIVE_AUTH_FALLBACK")
        os.environ["GH_WITH_ENV_TOKEN_ALLOW_ACTIVE_AUTH_FALLBACK"] = "1"
        try:
            payload = github_comment.comment("issue", 42, "body", repo="owner/repo", gh_cmd="fake-gh")
        finally:
            if original is None:
                os.environ.pop("GH_WITH_ENV_TOKEN_ALLOW_ACTIVE_AUTH_FALLBACK", None)
            else:
                os.environ["GH_WITH_ENV_TOKEN_ALLOW_ACTIVE_AUTH_FALLBACK"] = original
        assert payload["actor"] == "cbusillo", payload
        assert payload["comment"]["author"] == "cbusillo", payload
        assert payload["expected_actor"] is None, payload

    with_call_stub(callback, run)


def test_before_create_receives_the_original_operation_before_provider_effects() -> None:
    body_text = "Prepared immutable claim.\n"
    for mode in ("success", "refused", "crash", "attachments"):
        prepared = []

        def prepare(intent: dict[str, Any]) -> None:
            prepared.append(intent)
            if mode == "refused":
                raise ValueError("fixture local preparation failed")

        def callback(method: str, path: str, body: Any, **_kwargs: Any) -> github_api.ApiResult:
            if path == "/user":
                return success({"login": "fixture-automation"})
            if method == "GET":
                return success([])
            assert prepared, "provider POST preceded durable preparation"
            intent = prepared[0]
            assert intent["repo"] == "owner/repo" and intent["number"] == 42, intent
            assert intent["actor"] == "fixture-automation", intent
            assert intent["operation_marker"]["value"] == github_comment.comment_fingerprint("owner/repo", 42, intent["actor"], body_text)
            assert github_api.body_has_operation_marker(body["body"], intent["operation_marker"]["operation_id"])
            if mode == "crash":
                raise SystemExit("fixture caller exited after POST was sent")
            return success(comment_body(1019, body=body["body"]))

        def run(calls: list[dict[str, Any]]) -> None:
            try:
                github_comment.comment("issue", 42, body_text, repo="owner/repo", gh_cmd="fake-gh", before_create=prepare,
                                       attachments=["fixture.png"] if mode == "attachments" else None)
            except github_comment.CommentError as error:
                assert mode in {"refused", "attachments"}, mode
                assert error.failure.write_outcome == "not_started", error.failure
                assert not any(call["method"] == "POST" for call in calls), calls
            except SystemExit:
                assert mode == "crash", mode
                assert prepared, prepared
            else:
                assert mode == "success", mode
                assert prepared, prepared

        with_call_stub(callback, run)


def test_unknown_create_no_match_fails_closed_without_repeat() -> None:
    post_calls = 0

    def callback(method: str, path: str, body: Any, **_kwargs: Any) -> github_api.ApiResult:
        nonlocal post_calls
        if path == "/user":
            return success({"login": "fixture-automation"})
        if method == "GET":
            assert path.startswith("/repos/owner/repo/issues/42/comments?"), path
            return success([])
        post_calls += 1
        return failure(503, "Unicorn!", is_write=True)

    def run(calls: list[dict[str, Any]]) -> None:
        try:
            github_comment.comment(
                "issue",
                42,
                "retry-safe body",
                repo="owner/repo",
                gh_cmd="fake-gh",
            )
        except github_comment.CommentError as exc:
            assert exc.failure.write_outcome == "unknown", exc.failure
            assert exc.payload["reconciliation"]["result"] == "no_match", exc.payload
            assert exc.payload["retry_eligible"] is False, exc.payload
        else:
            raise AssertionError("unknown comment create must fail closed after no-match reconciliation")
        assert post_calls == 1, post_calls
        assert [call["method"] for call in calls] == ["GET", "GET", "POST", "GET"], calls

    with_call_stub(callback, run, allow_retry=True)


def test_rejected_create_retries_without_reconciliation() -> None:
    post_calls = 0

    def callback(method: str, path: str, body: Any, **_kwargs: Any) -> github_api.ApiResult:
        nonlocal post_calls
        if path == "/user":
            return success({"login": "fixture-automation"})
        if method == "GET":
            return success([])
        assert method == "POST", (method, path)
        post_calls += 1
        if post_calls == 1:
            return failure(429, "API rate limit exceeded", is_write=True)
        return success(comment_body(1010, body=str(body["body"])))

    def run(calls: list[dict[str, Any]]) -> None:
        payload = github_comment.comment(
            "issue",
            42,
            "retry-safe body",
            repo="owner/repo",
            gh_cmd="fake-gh",
        )
        assert payload["attempts"] == 4, payload
        assert payload["reconciliation"] is None, payload
        assert payload["operation_marker"]["kind"] == "request_fingerprint", payload
        assert [call["method"] for call in calls] == ["GET", "GET", "POST", "POST"], calls

    with_call_stub(callback, run, allow_retry=True)


def test_create_unknown_outcome_returns_reconciled_comment_without_retry() -> None:
    post_calls = 0
    get_calls = 0
    submitted_body = ""

    def callback(method: str, path: str, body: Any, **_kwargs: Any) -> github_api.ApiResult:
        nonlocal get_calls, post_calls, submitted_body
        if path == "/user":
            return success({"login": "fixture-automation"})
        if method == "POST":
            post_calls += 1
            submitted_body = str(body["body"])
            return failure(503, "Unicorn!", is_write=True)
        get_calls += 1
        if get_calls == 1:
            return success([])
        return success([
            comment_body(
                1011,
                created_at="2026-07-17T18:29:58Z",
                body=submitted_body,
            )
        ])

    def run(calls: list[dict[str, Any]]) -> None:
        with patch.object(
            github_comment, "_utc_now",
            return_value=github_comment.dt.datetime(2026, 7, 17, 18, 30, tzinfo=github_comment.dt.timezone.utc),
        ):
            payload = github_comment.comment(
                "pr",
                42,
                "reconciled body",
                repo="owner/repo",
                gh_cmd="fake-gh",
                operation="github.pr.comment",
            )
        assert post_calls == 1, post_calls
        assert payload["attempts"] == 4, payload
        assert payload["outcome_certainty"] == "reconciled_applied", payload
        assert payload["reconciliation"]["result"] == "matched", payload
        assert payload["completed_steps"][-1] == "reconcile_create_comment", payload
        assert [call["method"] for call in calls] == ["GET", "GET", "POST", "GET"], calls

    with_call_stub(callback, run, allow_retry=True)


def test_create_reconciliation_uses_explicit_fallback_actor_context() -> None:
    post_calls = 0
    get_calls = 0
    submitted_body = ""

    def callback(method: str, path: str, body: Any, **_kwargs: Any) -> github_api.ApiResult:
        nonlocal get_calls, post_calls, submitted_body
        if path == "/user":
            return success({"login": "fixture-automation"})
        if method == "POST":
            post_calls += 1
            submitted_body = str(body["body"])
            result = failure(503, "Unicorn!", is_write=True)
            result.actor = "cbusillo"
            result.expected_actor = None
            return result
        get_calls += 1
        if get_calls == 1:
            return success([])
        return success([
            comment_body(
                1012,
                actor="cbusillo",
                created_at="2026-07-17T18:45:01Z",
                body=submitted_body,
            )
        ])

    def run(_calls: list[dict[str, Any]]) -> None:
        with (
            patch.object(
                github_comment, "_utc_now",
                return_value=github_comment.dt.datetime(2026, 7, 17, 18, 45, tzinfo=github_comment.dt.timezone.utc),
            ),
            patch.dict(os.environ, {"GH_WITH_ENV_TOKEN_ALLOW_ACTIVE_AUTH_FALLBACK": "1"}),
        ):
            payload = github_comment.comment(
                "issue",
                42,
                "fallback body",
                repo="owner/repo",
                gh_cmd="fake-gh",
            )
        assert post_calls == 1, post_calls
        assert payload["actor"] == "cbusillo", payload
        assert payload["expected_actor"] is None, payload
        assert payload["reconciliation"]["result"] == "matched", payload

    with_call_stub(callback, run, allow_retry=True)


def test_create_reconciliation_rejects_concurrent_identical_comment() -> None:
    get_calls = 0

    def callback(method: str, path: str, _body: Any, **_kwargs: Any) -> github_api.ApiResult:
        nonlocal get_calls
        if path == "/user":
            return success({"login": "fixture-automation"})
        if method == "POST":
            return failure(503, "Unicorn!", is_write=True)
        get_calls += 1
        if get_calls == 1:
            return success([])
        return success([
            comment_body(
                1014,
                body=github_api.body_with_operation_marker("same body", "b" * 32),
            )
        ])

    def run(_calls: list[dict[str, Any]]) -> None:
        with patch.object(
            github_comment, "_utc_now",
            return_value=github_comment.dt.datetime(2026, 7, 17, 3, 20, tzinfo=github_comment.dt.timezone.utc),
        ):
            try:
                github_comment.comment(
                    "issue",
                    42,
                    "same body",
                    repo="owner/repo",
                    gh_cmd="fake-gh",
                )
            except github_comment.CommentError as exc:
                assert exc.payload["reconciliation"]["result"] == "no_match", exc.payload
            else:
                raise AssertionError("a concurrent invocation's marker must not satisfy reconciliation")

    with_call_stub(callback, run, allow_retry=True)


def test_create_reconciliation_excludes_preexisting_same_second_comment() -> None:
    existing = comment_body(
        1013,
        created_at="2026-07-17T19:00:00Z",
        body="original body",
    )
    post_calls = 0
    get_calls = 0

    def callback(method: str, path: str, _body: Any, **_kwargs: Any) -> github_api.ApiResult:
        nonlocal get_calls, post_calls
        if path == "/user":
            return success({"login": "fixture-automation"})
        if method == "POST":
            post_calls += 1
            return failure(503, "Unicorn!", is_write=True)
        get_calls += 1
        if get_calls > 1:
            return success([{**existing, "body": "same-second body"}])
        return success([existing])

    def run(_calls: list[dict[str, Any]]) -> None:
        with patch.object(
            github_comment, "_utc_now",
            return_value=github_comment.dt.datetime(2026, 7, 17, 19, 0, tzinfo=github_comment.dt.timezone.utc),
        ):
            try:
                github_comment.comment(
                    "issue",
                    42,
                    "same-second body",
                    repo="owner/repo",
                    gh_cmd="fake-gh",
                )
            except github_comment.CommentError as exc:
                reconciliation = exc.payload["reconciliation"]
                assert reconciliation["result"] == "no_match", reconciliation
                assert reconciliation["preexisting_comment_ids"] == [1013], reconciliation
            else:
                raise AssertionError("pre-existing same-second comment must not satisfy reconciliation")
        assert post_calls == 1, post_calls

    with_call_stub(callback, run, allow_retry=True)


def test_repo_resolution_launch_failure_is_structured() -> None:
    original_run = github_comment.subprocess.run
    original_repo = os.environ.pop("GH_REPO", None)

    def fake_run(command: list[str], **_kwargs: Any) -> Any:
        if command[:3] == ["git", "remote", "get-url"]:
            return subprocess.CompletedProcess(command, 1, "", "no remote")
        raise FileNotFoundError(command[0])

    github_comment.subprocess.run = fake_run
    try:
        try:
            github_comment.resolve_repo(None, gh_cmd="missing-gh", operation="github.comment.issue")
        except github_comment.CommentError as exc:
            assert exc.failure.cause == "subprocess_launch_failure", exc.failure
            assert exc.failure.failed_step == "resolve_repository", exc.failure
            assert exc.api_result is not None
        else:
            raise AssertionError("expected structured launch failure")
    finally:
        github_comment.subprocess.run = original_run
        if original_repo is not None:
            os.environ["GH_REPO"] = original_repo


def exact_comment(comment_id: int, **kwargs: Any) -> dict[str, Any]:
    return {**comment_body(comment_id, **kwargs), "issue_url": "https://api.github.com/repos/owner/repo/issues/42"}


def test_exact_edits_keep_interleaved_session_comments_separate() -> None:
    comments = {11: exact_comment(11, body="session A"), 12: exact_comment(12, body="session B")}
    markdown = "## Session A\n\n`literal` ${NOT_EXPANDED}\n"

    def callback(method: str, path: str, body: Any, **_kwargs: Any) -> github_api.ApiResult:
        if path == "/user":
            return success({"login": "fixture-automation"})
        comment_id = int(path.rsplit("/", 1)[1])
        if method == "GET":
            return success(comments[comment_id].copy())
        assert method == "PATCH"
        comments[comment_id]["body"] = body["body"]
        return success(comments[comment_id].copy())

    def run(calls: list[dict[str, Any]]) -> None:
        for kind, comment_id, prior, replacement in (("issue", 11, "session A", markdown), ("pr", 12, "session B", "B updated\n")):
            # Another session posts after this session saved its target.
            comments[13] = exact_comment(13, body="unrelated later post")
            result = github_comment.comment(kind, 42, replacement, repo="owner/repo", edit_comment=comment_id, expected_body=prior, gh_cmd="fake-gh")
            assert result["selected_comment_id"] == comment_id, result
            assert result["comment"]["id"] == comment_id, result
        assert comments[11]["body"] == markdown, comments
        assert comments[12]["body"] == "B updated\n", comments
        assert comments[13]["body"] == "unrelated later post", comments
        assert not any("?" in call["path"] or call["method"] == "POST" for call in calls), calls

    with_call_stub(callback, run)


def test_exact_edit_refuses_wrong_thread_author_and_stale_expectations() -> None:
    cases = [
        ({"issue_url": "https://api.github.com/repos/owner/repo/issues/43"}, {}, "comment_target_mismatch"),
        ({"issue_url": "https://api.github.com/repos/other/repo/issues/42"}, {}, "comment_target_mismatch"),
        ({"id": 99}, {}, "comment_target_mismatch"),
        ({"user": {"login": "someone-else"}}, {}, "actor_mismatch"),
        ({"user": None}, {}, "actor_mismatch"),
        ({"body": "changed"}, {"expected_body": "body"}, "comment_conflict"),
        ({"body": "body\n"}, {"expected_body": "body"}, "comment_conflict"),
        ({"updated_at": "2026-07-16T13:00:00Z"}, {"expected_updated_at": "2026-07-16T12:00:00Z"}, "comment_conflict"),
    ]
    for changes, expectations, cause in cases:
        def callback(method: str, path: str, _body: Any, **_kwargs: Any) -> github_api.ApiResult:
            assert method == "GET", (method, path)
            if path == "/user":
                return success({"login": "fixture-automation"})
            return success({**exact_comment(11), **changes})

        def run(calls: list[dict[str, Any]]) -> None:
            try:
                github_comment.comment("issue", 42, "replacement", repo="owner/repo", edit_comment=11, gh_cmd="fake-gh", **expectations)
            except github_comment.CommentError as exc:
                assert exc.failure.cause == cause, exc.failure
                assert exc.failure.write_outcome == "not_started", exc.failure
                assert exc.payload["selected_comment_id"] == 11, exc.payload
                assert "body" not in exc.payload, exc.payload
            else:
                raise AssertionError("expected exact edit refusal")
            assert len(calls) == 2, calls

        with_call_stub(callback, run)


def test_exact_edit_accepts_matching_version_and_empty_prior_body() -> None:
    def callback(method: str, path: str, body: Any, **_kwargs: Any) -> github_api.ApiResult:
        if path == "/user":
            return success({"login": "fixture-automation"})
        if method == "GET":
            return success(exact_comment(11, body=""))
        assert body == {"body": "replacement"}, body
        return success(exact_comment(11, body="replacement"))

    def run(_calls: list[dict[str, Any]]) -> None:
        result = github_comment.comment("pr", 42, "replacement", repo="OWNER/REPO", edit_comment=11, expected_body="", expected_updated_at="2026-07-16T12:00:00Z", gh_cmd="fake-gh")
        assert result["comment_action"] == "updated", result

    with_call_stub(callback, run)


def test_exact_edit_never_replays_patch_or_creates_on_failure() -> None:
    for status in (404, 429, 503):
        def callback(method: str, path: str, _body: Any, **_kwargs: Any) -> github_api.ApiResult:
            if path == "/user":
                return success({"login": "fixture-automation"})
            if method == "GET":
                return success(exact_comment(11))
            assert method == "PATCH", method
            return failure(status, {"message": "Not Found" if status == 404 else "API rate limit exceeded" if status == 429 else "Unicorn!"}, is_write=True)

        def run(calls: list[dict[str, Any]]) -> None:
            try:
                github_comment.comment("issue", 42, "replacement", repo="owner/repo", edit_comment=11, expected_body="body", gh_cmd="fake-gh")
            except github_comment.CommentError as exc:
                assert exc.payload["selected_comment_id"] == 11, exc.payload
            else:
                raise AssertionError("expected patch failure")
            assert [call["method"] for call in calls] == ["GET", "GET", "PATCH"], calls

        with_call_stub(callback, run, allow_retry=True)


def test_exact_edit_missing_target_never_selects_another_comment() -> None:
    def callback(method: str, path: str, _body: Any, **_kwargs: Any) -> github_api.ApiResult:
        assert method == "GET", method
        if path == "/user":
            return success({"login": "fixture-automation"})
        return failure(404, {"message": "Not Found"}, is_write=False)

    def run(calls: list[dict[str, Any]]) -> None:
        try:
            github_comment.comment("pr", 42, "replacement", repo="owner/repo", edit_comment=11, gh_cmd="fake-gh")
        except github_comment.CommentError as exc:
            assert exc.failure.write_outcome == "not_started", exc.failure
            assert exc.payload["selected_comment_id"] == 11, exc.payload
        else:
            raise AssertionError("expected missing target refusal")
        assert len(calls) == 2, calls

    with_call_stub(callback, run)


def test_exact_edit_invalid_combinations_fail_before_network() -> None:
    cases = [{"edit_comment": 0}, {"edit_comment": True}, {"edit_comment": "11"}, {"edit_comment": 11, "edit_last": True}, {"edit_comment": 11, "create_if_none": True}, {"edit_comment": 11, "dedupe_body": True}, {"expected_body": "old"}, {"expected_updated_at": "old"}]
    def callback(*_args: Any, **_kwargs: Any) -> github_api.ApiResult:
        raise AssertionError("invalid arguments must not use the network")

    def run(_calls: list[dict[str, Any]]) -> None:
        for kwargs in cases:
            try:
                github_comment.comment("issue", 42, "replacement", repo="owner/repo", gh_cmd="fake-gh", **kwargs)
            except github_comment.CommentError as exc:
                assert exc.failure.cause == "validation_error", exc.failure
            else:
                raise AssertionError("expected input refusal")

    with_call_stub(callback, run)


def test_planning_reference_boundaries_preserve_qualified_repository_names() -> None:
    for text in ("owner/repo#77", "owner/my-repo#42", "my-owner/my.repo#5", "owner/node.appletv-remote#7",
                 "https://github.com/owner/my-repo/issues/42", "https://github.com/owner/repo/pull/77#issuecomment-5",
                 "[my-repo#42](https://github.com/owner/my-repo/issues/42)",
                 "[repo#77](https://github.com/owner/repo/pull/77#issuecomment-5)",
                 "[MY-REPO#42](https://github.com/owner/my-repo/issues/42)",
                 '[my-repo#42](https://github.com/other/my-repo/issues/42 "evidence")'):
        github_comment.validate_planning_references(text, "owner/my-repo")
    for text in ("#77", "other-repo#77", "other.repo#77", "PR77", "\n#77", "\t#77", "&#35;1", "-#77", ".#77",
                 "[my-repo#42](https://github.com/owner/other-repo/issues/42)",
                 "[my-repo#42](https://github.com/owner/my-repo/issues/420)",
                 "[#42](https://github.com/owner/my-repo/issues/42)",
                 *(f"[42]({scheme}://{host}/owner/my-repo/issues/42)"
                   for scheme in ("http", "https") for host in ("github.com", "www.github.com")),
                 "[42](<https://github.com/owner/my-repo/issues/42>)",
                 "[ 42 ](https://github.com/owner/my-repo/issues/42)",
                 "[my-repo#42](https://example.org/owner/my-repo/issues/42)",
                 '[my-repo#42](https://github.com/owner/my-repo/issues/42 "See #77")',
                 "[my-repo#42](https://github.com/owner/my-repo/issues/42) and #77"):
        try:
            github_comment.validate_planning_references(text, "owner/my-repo")
        except ValueError:
            continue
        raise AssertionError(f"ambiguous planning reference was accepted: {text!r}")


def test_explicit_comment_commands_refuse_ambiguous_refs_before_posting() -> None:
    with tempfile.TemporaryDirectory() as directory:
        body_file = pathlib.Path(directory) / "body.md"
        scripts = pathlib.Path(__file__).parent
        fake_gh = pathlib.Path(directory) / "fake-gh"
        calls = pathlib.Path(directory) / "calls"
        fake_gh.write_text(f"#!{sys.executable}\nfrom pathlib import Path\nPath({str(calls)!r}).touch()\nraise SystemExit(1)\n")
        fake_gh.chmod(0o755)
        for body in ("Next actor reads owner/other#550 and #550.", "Verify other#550."):
            body_file.write_text(body)
            for script, prefix in (("github_comment.py", ["issue", "42", "--repo", "owner/repo"]),
                                   ("gh-pr.py", ["--repo", "owner/repo", "comment", "42"])):
                result = subprocess.run([sys.executable, str(scripts / script), *prefix,
                                         "--body-file", str(body_file)], capture_output=True, text=True,
                                        env={**os.environ, "GH_COMMENT_GH": str(fake_gh), "GH_PR_GH": str(fake_gh)})
                assert result.returncode != 0
                payload = json.loads(result.stdout)
                assert payload["write_outcome"] == "not_started", payload
                assert not calls.exists(), result.stderr


def test_exact_comment_cli_preserves_files_and_conflict_envelope() -> None:
    with tempfile.TemporaryDirectory() as directory:
        root = pathlib.Path(directory)
        prior = root / "prior.md"
        prior.write_bytes(b"prior\r\n")
        replacement = root / "replacement.md"
        replacement.write_text("## Result\n\n`literal` ${NO_EXPANSION}\nQuoted reviewer: issue #550; BuildKit #5 [2/4] RUN.\n", encoding="utf-8")
        saved = root / "saved.md"
        fake_gh = root / "fake-gh"
        fake_gh.write_text(
            "#!" + sys.executable + "\n"
            "import json, os, pathlib, sys\n"
            "args = sys.argv[1:]\n"
            "path = next(x for x in args if x.startswith('/'))\n"
            "method = args[args.index('--method') + 1]\n"
            "if path == '/user': print(json.dumps({'login': 'fixture-automation'}))\n"
            "else:\n"
            " assert path == '/repos/owner/repo/issues/comments/11', args\n"
            " body = 'prior\\r\\n'\n"
            " if method == 'PATCH':\n"
            "  body = json.load(sys.stdin)['body']\n"
            "  pathlib.Path(os.environ['COMMENT_TEST_SAVED']).write_text(body, encoding='utf-8')\n"
            " print(json.dumps({'id': 11, 'issue_url': 'https://api.github.com/repos/owner/repo/issues/42', 'html_url': 'https://github.com/owner/repo/issues/42#issuecomment-11', 'user': {'login': 'fixture-automation'}, 'body': body, 'updated_at': '2026-07-16T12:00:00Z'}))\n",
            encoding="utf-8",
        )
        fake_gh.chmod(0o755)
        env = {**os.environ, "GH_COMMENT_GH": str(fake_gh), "GH_PR_GH": str(fake_gh), "COMMENT_TEST_SAVED": str(saved), "GITHUB_RETRY_STATE_DIR": str(root / "retry-state")}
        scripts = pathlib.Path(__file__).parent
        for script, prefix in (("github_comment.py", ["issue", "42", "--repo", "owner/repo"]), ("gh-pr.py", ["--repo", "owner/repo", "comment", "42"])):
            argv = [sys.executable, str(scripts / script), *prefix, "--verbatim", "--edit-comment", "11", "--body-file", str(replacement), "--expected-body-file", str(prior), "--expected-updated-at", "2026-07-16T12:00:00Z"]
            proc = subprocess.run(argv, env=env, capture_output=True, text=True, check=False)
            assert proc.returncode == 0, (proc.stdout, proc.stderr)
            result = json.loads(proc.stdout)
            assert result["selected_comment_id"] == 11, result
            assert saved.read_text(encoding="utf-8") == replacement.read_text(encoding="utf-8")
            saved.unlink()
            prior.write_text("stale\n", encoding="utf-8")
            proc = subprocess.run(argv, env=env, capture_output=True, text=True, check=False)
            assert proc.returncode != 0, proc.stdout
            result = json.loads(proc.stdout)
            assert result["write_outcome"] == "not_started", result
            assert result["selected_comment_id"] == 11, result
            assert not saved.exists()
            prior.write_bytes(b"prior\r\n")


def test_exact_edit_supports_enterprise_api_thread_urls() -> None:
    original_host = github_api.DEFAULT_HOST
    github_api.DEFAULT_HOST = "github.example.test"
    try:
        def callback(method: str, path: str, body: Any, **_kwargs: Any) -> github_api.ApiResult:
            if path == "/user":
                return success({"login": "fixture-automation"})
            result = exact_comment(11)
            result["issue_url"] = "https://github.example.test/api/v3/repos/owner/repo/issues/42"
            return success(result)

        def run(_calls: list[dict[str, Any]]) -> None:
            result = github_comment.comment("issue", 42, "replacement", repo="owner/repo", edit_comment=11, gh_cmd="fake-gh")
            assert result["selected_comment_id"] == 11, result

        with_call_stub(callback, run)
    finally:
        github_api.DEFAULT_HOST = original_host


def test_append_filters_old_pages_but_dedupe_and_edit_last_keep_full_history() -> None:
    old = [comment_body(1000 + index, created_at="2026-07-15T12:00:00Z", body=f"old-{index}")
           for index in range(github_comment.PER_PAGE * 3 + 10)]
    for options, expected_action in [({}, "created"), ({"dedupe_body": True}, "existing"),
                                      ({"edit_last": True}, "updated")]:
        def callback(method: str, path: str, body: Any, **_kwargs: Any) -> github_api.ApiResult:
            if path == "/user":
                return success({"login": "fixture-automation"})
            if method == "GET":
                query = urllib.parse.parse_qs(urllib.parse.urlsplit(path).query)
                page = int(query["page"][0])
                if "since" in query:
                    floor = dt.datetime(2026, 7, 16, 12, tzinfo=dt.timezone.utc) - dt.timedelta(
                        seconds=github_comment.RECONCILIATION_CLOCK_SKEW_SECONDS + 1)
                    assert query["since"] == [github_comment._format_timestamp(floor)], query
                    return success([])
                offset = (page - 1) * github_comment.PER_PAGE
                batch = old[offset:offset + github_comment.PER_PAGE]
                headers = {"link": '<https://api.github.com/next>; rel="next"'} if offset + len(batch) < len(old) else {}
                return success(batch, headers=headers)
            return success(comment_body(2000, body=body["body"]))

        def run(calls: list[dict[str, Any]]) -> None:
            with patch("github_comment._utc_now", return_value=dt.datetime(2026, 7, 16, 12, tzinfo=dt.timezone.utc)):
                result = github_comment.comment("issue", 42, "old-0", repo="owner/repo", gh_cmd="fake-gh", **options)
            assert result["comment_action"] == expected_action, result
            pages = [call for call in calls if call["method"] == "GET" and call["path"] != "/user"]
            assert len(pages) == (math.ceil(len(old) / github_comment.PER_PAGE) if options else 1), pages

        with_call_stub(callback, run)


def test_recent_reconciliation_includes_clock_skew_boundary_and_paginates() -> None:
    clock = dt.datetime(2026, 7, 16, 12, tzinfo=dt.timezone.utc)
    boundary = clock - dt.timedelta(seconds=github_comment.RECONCILIATION_CLOCK_SKEW_SECONDS)
    posted = ""
    pages = []

    def callback(method: str, path: str, body: Any, **_kwargs: Any) -> github_api.ApiResult:
        nonlocal posted
        if path == "/user":
            return success({"login": "fixture-automation"})
        if method == "POST":
            posted = body["body"]
            return failure(503, "Unicorn!", is_write=True)
        query = urllib.parse.parse_qs(urllib.parse.urlsplit(path).query)
        since = github_comment.parse_timestamp(query["since"][0])
        # GitHub's updated-since comparison is exclusive. The created_at
        # boundary remains inclusive in the reconciliation contract.
        assert since < boundary, query
        page = int(query["page"][0])
        if not posted:
            return success([])
        pages.append(page)
        if page == 1:
            return success([comment_body(55, "foreign", body=posted)],
                           headers={"link": '<https://api.github.com/next>; rel="next"'})
        return success([comment_body(56, created_at=github_comment._format_timestamp(boundary), body=posted)])

    def run(calls: list[dict[str, Any]]) -> None:
        with patch("github_comment._utc_now", return_value=clock):
            result = github_comment.comment("issue", 42, "new", repo="owner/repo", gh_cmd="fake-gh")
        assert result["comment"]["id"] == 56, result
        assert pages == [1, 2], pages
        assert sum(call["method"] == "POST" for call in calls) == 1, calls

    with_call_stub(callback, run, allow_retry=True)


def test_question_numbering_follows_confirmed_write_and_repairs_same_assignment() -> None:
    counter = question_counter
    with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, {"CODE_HOME": directory}), \
            patch.object(question_counter, "configured_queue", return_value=None):
        path = counter.counter_path()
        seed = counter.update(path, seed=(50, ["fixture"]), allocate=False)
        saved = {}
        reject_create = True
        reject_number = False

        def callback(method: str, endpoint: str, body: Any, **_kwargs: Any) -> github_api.ApiResult:
            if endpoint == "/user":
                return success({"login": "fixture-automation"})
            if method == "GET":
                if "/comments/" in endpoint:
                    return success(saved)
                return success([saved] if saved else [])
            if method == "POST":
                # The initial write must not consume a number, even if rejected.
                assert json.loads(path.read_text())["last_id"] == seed
                if reject_create:
                    return failure(422, {"message": "invalid"}, is_write=True)
                saved.update(comment_body(1001, body=body["body"]))
                saved["issue_url"] = "https://api.github.com/repos/owner/repo/issues/42"
                return success(dict(saved))
            assert method == "PATCH"
            if reject_number:
                return failure(422, {"message": "invalid"}, is_write=True)
            saved["body"] = body["body"]
            return success(dict(saved))

        def run(_calls: list[dict[str, Any]]) -> None:
            nonlocal reject_create, reject_number
            text = "Owner question: Continue? Context mentions Q7."
            try:
                github_comment.comment("issue", 42, text, repo="owner/repo", gh_cmd="fake-gh")
            except github_comment.CommentError:
                pass
            else:
                raise AssertionError("rejected creation must fail")
            assert json.loads(path.read_text())["last_id"] == seed
            reject_create, reject_number = False, True
            try:
                github_comment.comment("pr", 42, text, repo="owner/repo", gh_cmd="fake-gh")
            except github_comment.CommentError as error:
                assert error.payload["url"] == saved["html_url"]
                assert error.failure.write_outcome == "applied"
                terminal = github_comment._terminal_failure(error, "github.comment.pr", expected_actor="fixture-automation")
                assert terminal["write_outcome"] == "applied", terminal
                assert terminal["outcome_certainty"] == "confirmed_partially_applied", terminal
                assert terminal["failed_request"]["failure"]["write_outcome"] == "rejected", terminal
                assigned = error.payload["question_id"]
            else:
                raise AssertionError("failed numbering must report the saved question")
            assert assigned == f"Q{seed + 1}"
            assert counter.heading_id(saved["body"]) is None
            reject_number = False
            result = github_comment.comment("issue", 42, text, repo="owner/repo", edit_comment=saved["id"], gh_cmd="fake-gh")
            assert result["question_id"] == assigned
            assert counter.heading_id(saved["body"]) == assigned
            assert json.loads(path.read_text())["last_id"] == seed + 1
            for edit in ({"edit_comment": saved["id"]}, {"edit_last": True}):
                before = dict(saved)
                patches = sum(call["method"] == "PATCH" for call in _calls)
                try:
                    github_comment.comment("issue", 42, "Owner question: Q80. Reworded?",
                                           repo="owner/repo", gh_cmd="fake-gh", **edit)
                except github_comment.CommentError as error:
                    assert error.failure.write_outcome == "not_started"
                else:
                    raise AssertionError("an edit must preserve the original question identity")
                assert saved == before
                assert sum(call["method"] == "PATCH" for call in _calls) == patches
            repeated = github_comment.comment("issue", 42, text, repo="owner/repo", dedupe_body=True, gh_cmd="fake-gh")
            assert repeated["comment_action"] == "existing"
            # Rewording an existing question keeps its heading ID.
            github_comment.comment("pr", 42, "Director question: Continue now?", repo="owner/repo", edit_last=True, gh_cmd="fake-gh")
            assert counter.heading_id(saved["body"]) == assigned
            assert json.loads(path.read_text())["last_id"] == seed + 1

        with_call_stub(callback, run)


def test_concurrent_numbering_reconciles_the_same_saved_body() -> None:
    with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, {"CODE_HOME": directory}), \
            patch.object(question_counter, "configured_queue", return_value=None):
        path = question_counter.counter_path()
        seed = question_counter.update(path, seed=(50, ["fixture"]), allocate=False)
        saved = {}
        reads = 0
        changed_question = False

        def callback(method: str, endpoint: str, body: Any, **_kwargs: Any) -> github_api.ApiResult:
            nonlocal reads
            if endpoint == "/user":
                return success({"login": "fixture-automation"})
            if method == "POST":
                saved.update(comment_body(1001, body=body["body"]))
                saved["issue_url"] = "https://api.github.com/repos/owner/repo/issues/42"
                return success(dict(saved))
            assert method == "GET", method
            if "/comments/" not in endpoint:
                return success([])
            reads += 1
            if reads == 1:
                assigned = question_counter.update(path, question_url=saved["html_url"])
                saved["body"] = question_counter.number_heading(saved["body"], f"Q{assigned}")
                if changed_question:
                    saved["body"] += " Changed by another editor."
            return success(dict(saved))

        def run(calls: list[dict[str, Any]]) -> None:
            nonlocal reads, changed_question
            result = github_comment.comment("issue", 42, "Owner question: Continue?", repo="owner/repo", gh_cmd="fake-gh")
            assert result["question_id"] == question_counter.heading_id(saved["body"])
            assert json.loads(path.read_text())["last_id"] == seed + 1
            assert sum(call["method"] == "POST" for call in calls) == 1
            assert not any(call["method"] == "PATCH" for call in calls)
            reads, changed_question = 0, True
            try:
                github_comment.comment("issue", 42, "Owner question: Continue?", repo="owner/repo", gh_cmd="fake-gh")
            except github_comment.CommentError as error:
                assert error.failure.cause == "comment_conflict"
                assert error.failure.write_outcome == "applied"
            else:
                raise AssertionError("a concurrent text edit must remain a conflict")
            assert json.loads(path.read_text())["last_id"] == seed + 1
            assert not any(call["method"] == "PATCH" for call in calls)

        with_call_stub(callback, run)


def test_numbered_questions_require_owned_source_or_unbound_reservation() -> None:
    with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, {"CODE_HOME": directory}), \
            patch.object(question_counter, "configured_queue", return_value=None):
        path = question_counter.counter_path()
        question_counter.update(path, seed=(10, ["fixture"]), allocate=False)
        for kind in ("issue", "pr"):
            number = question_counter.update(path)
            markdown = f"**Director question:** Q{number}. Continue?"

            def callback(method: str, endpoint: str, body: Any, **_kwargs: Any) -> github_api.ApiResult:
                if endpoint == "/user":
                    return success({"login": "fixture-automation"})
                if method == "GET":
                    return success([])
                return success(comment_body(number, body=body["body"]))

            def run(calls: list[dict[str, Any]]) -> None:
                result = github_comment.comment(kind, 42, markdown, repo="owner/repo", gh_cmd="fake-gh")
                question_counter.verify_number(path, number, result["url"])
                for text in (markdown, "Director question: Q9999. Invented?"):
                    before = len([c for c in calls if c["method"] in {"POST", "PATCH"}])
                    try:
                        github_comment.comment(kind, 42, text, repo="owner/repo", gh_cmd="fake-gh")
                    except github_comment.CommentError as error:
                        assert error.failure.write_outcome == "not_started"
                    else:
                        raise AssertionError("invented or reused numbers must fail before publication")
                    assert len([c for c in calls if c["method"] in {"POST", "PATCH"}]) == before

            with_call_stub(callback, run)


def test_unowned_deduplicated_question_refuses_without_claiming_a_write() -> None:
    with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, {"CODE_HOME": directory}), \
            patch.object(question_counter, "configured_queue", return_value=None):
        path = question_counter.counter_path()
        legacy = question_counter.update(path, seed=(11, ["fixture"]), allocate=False)
        body = f"Director question: Q{legacy}. Continue?"
        prior = json.loads(path.read_text())

        def callback(method: str, endpoint: str, _body: Any, **_kwargs: Any) -> github_api.ApiResult:
            assert method == "GET"
            return success({"login": "fixture-automation"} if endpoint == "/user" else [comment_body(1001, body=body)])

        def run(_calls: list[dict[str, Any]]) -> None:
            try:
                github_comment.comment("issue", 42, body, repo="owner/repo", dedupe_body=True, gh_cmd="fake-gh")
            except github_comment.CommentError as error:
                assert error.failure.write_outcome == "not_started"
            else:
                raise AssertionError("a reused legacy heading does not prove source ownership")
            assert json.loads(path.read_text()) == prior

        with_call_stub(callback, run)


def recording_callback(posted: list[str]) -> Callable[..., github_api.ApiResult]:
    def callback(method: str, endpoint: str, body: Any, **_kwargs: Any) -> github_api.ApiResult:
        if endpoint == "/user":
            return success({"login": "fixture-automation"})
        if method == "GET":
            return success([])
        posted.append(github_comment._canonical_comment_body(body["body"]))
        return success(comment_body(1001, body=body["body"]))

    return callback


def test_question_refuses_live_mentions_of_anyone_but_the_owner() -> None:
    quiet = ("Owner question: Post this?\n\n> <code>@mike-b</code> Fixed, thanks @Owner.\n\n"
             "Mail a@b.com.")
    posted: list[str] = []

    def run(calls: list[dict[str, Any]]) -> None:
        try:
            github_comment.comment("issue", 42, "Owner question: Q16. Post this?\n\n> @mike-b Fixed.", repo="owner/repo", gh_cmd="fake-gh")
        except github_comment.CommentError as error:
            assert error.failure.write_outcome == "not_started"
            assert "@mike-b" in str(error)
        else:
            raise AssertionError("a question must never notify the person it quotes")
        assert not calls, calls
        github_comment.comment("issue", 42, quiet, repo="owner/repo", gh_cmd="fake-gh")

    with patch.object(github_comment, "_number_saved_question", side_effect=lambda payload, *a, **k: payload):
        with_call_stub(recording_callback(posted), run)
    assert posted == [quiet]


def test_only_an_unescaped_code_tag_quiets_a_mention() -> None:
    owner = frozenset({"acme"})
    assert github_comment.live_mentions("<code>@mike-b</code> @acme a@b.com", notify=owner) == []
    for live in ("`@mike-b`", "\\<code>@mike-b</code>", "<code>@mike-b </code>", "@acme/support", "(mentions:@mike-b)",
                 "&#64;mike-b", "&#x40;mike-b", "&#0064;mike-b", "@acme&#45;bot", "&lt;code&gt;@mike-b&lt;/code&gt;"):
        assert github_comment.live_mentions(live, notify=owner), live


def test_ordinary_comment_keeps_its_mentions() -> None:
    reply = "@mike-b Fixed, thanks."
    posted: list[str] = []

    def run(_calls: list[dict[str, Any]]) -> None:
        github_comment.comment("issue", 42, reply, repo="owner/repo", gh_cmd="fake-gh")

    with_call_stub(recording_callback(posted), run)
    assert posted == [reply]


def test_decision_writer_refuses_unmatched_headings_before_writing() -> None:
    refused = (
        'Director decision: "Proceed."',
        'Owner decision Q1234 and Q1235: "Proceed."',
        'Director decision Q1234 (also Q1235): "Proceed."',
        'Director decision Q1234, Q1235: "Proceed."',
        'Director decision: Q1234 and Q1235, "Proceed."',
        'Director decision, December 20, 2026: Q1234, "Proceed."',
        '## Agent Comments\r\n\r\n**Owner decision:** "Proceed."',
        'Director decision Q1234:',
    )
    posted: list[str] = []

    def run(_calls: list[dict[str, Any]]) -> None:
        for body in refused:
            try:
                github_comment.comment("issue", 42, body, repo="owner/repo", gh_cmd="fake-gh")
            except github_comment.CommentError as error:
                assert error.failure.write_outcome == "not_started"
                example = str(error).split("\n", 1)[1]
                github_comment.comment("pr", 42, example, repo="owner/repo", gh_cmd="fake-gh")
                assert posted.pop() == example

    with_call_stub(recording_callback(posted), run)
    assert not posted, f"Malformed decisions reached the comment API: {posted}"


def test_decision_writer_posts_valid_decision_and_withdrawal() -> None:
    bodies = [
        'Director decision Q1234:\n\n> "Proceed after Q1235 is resolved."',
        'Director decision Q1234: Proceed after Q1235 is resolved.',
        'Owner decision: Q1234, "Proceed."',
        "Q1234 withdrawn by the Supervisor. Replaced by Q1235.",
    ]
    posted: list[str] = []

    def run(_calls: list[dict[str, Any]]) -> None:
        for body in bodies:
            github_comment.comment("pr", 42, body, repo="owner/repo", gh_cmd="fake-gh")

    with_call_stub(recording_callback(posted), run)
    assert posted == bodies
    question = {"id": 1000, "url": "https://github.com/owner/repo/issues/42#issuecomment-1000",
                "author": "fixture-automation", "body": "Director question: Q1234. Proceed?"}
    for decision_body in posted[:-1]:
        answer_url = "https://github.com/owner/repo/issues/42#issuecomment-1001"
        answer = {"id": 1001, "url": answer_url, "author": "fixture-automation", "body": decision_body}
        result = question_reader.questions([question, answer], "owner", {"fixture-automation"}, recorded_decisions_only=True)
        assert result[0]["answers"] == [answer_url]


def test_personal_question_uses_chat_id_before_exact_text_approval() -> None:
    with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, {"CODE_HOME": directory}), \
            patch.object(question_counter, "configured_queue", return_value=None):
        path = question_counter.counter_path()
        question_counter.update(path, seed=(100, ["fixture"]), allocate=False)
        chat_id = f"Q{question_counter.update(path)}"
        approved = f"Owner question: {chat_id}. Continue?"

        def callback(method: str, endpoint: str, body: Any, **_kwargs: Any) -> github_api.ApiResult:
            if endpoint == "/user":
                return success({"login": "fixture-automation"})
            if method == "GET":
                return success([])
            assert method == "POST", method
            assert github_comment._canonical_comment_body(body["body"]) == approved
            return success(comment_body(1001, body=body["body"]))

        def run(calls: list[dict[str, Any]]) -> None:
            with patch.object(github_comment.github_identity, "acts_as_own_user", return_value=True):
                try:
                    github_comment.comment("issue", 42, "Owner question: Continue?", repo="owner/repo", gh_cmd="fake-gh")
                except github_comment.CommentError as error:
                    assert error.failure.write_outcome == "not_started"
                else:
                    raise AssertionError("unapproved numbering must not publish personal-identity text")
                assert not calls, calls
                github_comment.comment("issue", 42, approved, repo="owner/repo", gh_cmd="fake-gh")
            assert sum(call["method"] == "POST" for call in calls) == 1
            assert not any(call["method"] == "PATCH" for call in calls)
            assert json.loads(path.read_text())["last_id"] == int(chat_id[1:])

        with_call_stub(callback, run)


def test_attachment_limits_refuse_before_cli() -> None:
    with tempfile.TemporaryDirectory() as directory:
        image = pathlib.Path(directory) / "proof.png"
        image.write_bytes(b"image fixture")
        pdf = image.with_suffix(".pdf")
        pdf.write_bytes(b"%PDF-1.7")
        options = [
            {"repo": "another/repo"}, {"attachments": [str(pdf)]},
            {"attachments": [str(image.with_name("missing.png"))]},
            {"edit_last": True}, {"edit_comment": 1}, {"dedupe_body": True},
            {"body": "Owner question: decide"},
            {"body": github_comment.AGENT_POSTED_LINE + "\n\nOwner question: Q123. Decide about @outside?"},
        ]
        with patch.dict(os.environ, {"GH_WITH_ENV_TOKEN_OWN_USER": "1"}), patch.object(
            github_comment.subprocess, "run", side_effect=AssertionError("must not call CLI")
        ):
            for changes in options:
                arguments = {"kind": "issue", "number": 42, "body": "proof", "repo": f"{github_comment.ATTACHMENT_OWNER}/repo",
                             "attachments": [str(image)], **changes}
                try:
                    github_comment.comment(**arguments)
                except github_comment.CommentError as error:
                    assert error.failure.write_outcome == "not_started"
                else:
                    raise AssertionError(changes)
            image.write_bytes(b"%PDF-1.7 renamed")
            try:
                github_comment.comment("issue", 42, "proof", repo=f"{github_comment.ATTACHMENT_OWNER}/repo", attachments=[str(image)])
            except github_comment.CommentError as error:
                assert error.failure.write_outcome == "not_started"
            else:
                raise AssertionError("renamed PDF must refuse")


def test_attachment_passthrough_and_failures_never_replay() -> None:
    with tempfile.TemporaryDirectory() as directory:
        image = pathlib.Path(directory) / "proof.png"
        video = image.with_suffix(".mp4")
        image.write_bytes(b"image fixture")
        video.write_bytes(b"video fixture")
        mentioned_image = image.with_name("@outsider.png")
        mentioned_image.write_bytes(b"image fixture")
        attachments = [str(image) + "#Evidence", str(video)]
        repo = f"{github_comment.ATTACHMENT_OWNER}/repo"
        url = f"https://github.com/{repo}/issues/42#issuecomment-1001"
        bot_url = f"https://github.com/{repo}/issues/42#issuecomment-7351"
        modes = (
            "success", "old_cli", "failed_upload", "bad_readback", "wrong_author", "missing_author",
            "canonical_case", "prewrite_refusal", "forged_receipt", "help_failure", "crlf_body", "readback_failure",
            "attributed_question", "question_binding_failure", "bot_failure", "bot_actor", "extra_prose",
            "launch_failure", "unmatched_bracket", "escaped_alt",
        )
        successful_modes = {"success", "canonical_case", "crlf_body", "attributed_question", "escaped_alt"}
        upload_url_modes = {"failed_upload", "bad_readback", "wrong_author", "missing_author", "readback_failure",
                            "extra_prose", "unmatched_bracket"}
        client_refusals = {"outside_page", "outside_review", "missing_client", "alt_mention", "filename_mention", "personal"}

        def assert_upload_reconciliation(mode: str, reconciliation: dict[str, Any]) -> None:
            assert reconciliation["required_before_retry"] is True, reconciliation
            if mode in upload_url_modes:
                assert reconciliation == {**reconciliation, "strategy": "read_comment_by_url", "url": url}, reconciliation
            elif mode in ("forged_receipt", "launch_failure"):
                assert reconciliation["strategy"] == "list_actor_comments_and_compare_body", reconciliation
                assert reconciliation["actor"] == github_comment.ATTACHMENT_OWNER, reconciliation
                assert reconciliation["body_starts_with"] == f"[{github_comment.AGENT_POSTED_LINE}]({bot_url})", reconciliation
                assert "url" not in reconciliation, reconciliation
            else:
                assert reconciliation["url"] == bot_url, reconciliation
        def exercise(kind: str, mode: str, *, guarded: bool = False) -> None:
            calls: list[list[str]] = []
            posted: list[str] = []
            readback: dict[str, Any] = {**comment_body(1001, github_comment.ATTACHMENT_OWNER), "html_url": url}
            requested_attachments = ([str(mentioned_image), str(video)] if mode == "filename_mention" else
                                     [str(image) + "#&#64;outsider", str(video)] if mode == "alt_mention" else attachments)

            def run(command: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
                calls.append(command)
                if command[1] == "help":
                    return subprocess.CompletedProcess(command, 1 if mode == "help_failure" else 0,
                                                       "" if mode == "old_cli" else "--attach", "authentication unavailable")
                assert len(posted) == 1, posted
                assert command[:4] == ["fake-gh", kind, "comment", "42"]
                assert command[command.index("--repo") + 1].casefold() == repo
                assert [command[index + 1] for index, value in enumerate(command) if value == "--attach"] == requested_attachments
                assert kwargs["input"] == f"[{github_comment.AGENT_POSTED_LINE}]({bot_url})"
                if mode == "launch_failure":
                    raise OSError("gh could not start")
                readback["body"] = kwargs["input"] + "\n\n![proof](https://github.com/user-attachments/assets/image)\n\nhttps://github.com/user-attachments/assets/video"
                if mode == "escaped_alt":
                    readback["body"] = readback["body"].replace("![proof]", r"![a\]b\[c\\]")
                if mode == "unmatched_bracket":
                    readback["body"] = readback["body"].replace("\n\n![proof]", "\n\n[Unexpected report prose\n\n![proof]")
                if mode == "bad_readback":
                    readback["body"] = "no uploaded image"
                if mode == "extra_prose":
                    readback["body"] = readback["body"].replace("/image)", "/image) Unexpected report prose")
                if mode == "crlf_body":
                    readback["body"] = readback["body"].replace("\n", "\r\n")
                if mode in ("wrong_author", "missing_author"):
                    readback["user"] = {"login": "someone-else" if mode == "wrong_author" else None}
                if mode in ("prewrite_refusal", "forged_receipt"):
                    nonce = kwargs["env"]["GH_WITH_ENV_TOKEN_RECEIPT_NONCE"] if mode != "forged_receipt" else "forged"
                    receipt = {"schema_version": 1, "nonce": nonce, "write_outcome": "not_started"}
                    return subprocess.CompletedProcess(command, 1, "", json.dumps(receipt))
                return subprocess.CompletedProcess(command, 1 if mode == "failed_upload" else 0, url, "upload failed")

            def read_api(method: str, path: str, body: Any, **_kwargs: Any) -> github_api.ApiResult:
                if path.casefold() == f"/repos/{repo}":
                    return success({"owner": {"login": github_comment.ATTACHMENT_OWNER}, "full_name": repo})
                if path == "/user":
                    return success({"login": github_comment.ATTACHMENT_OWNER if mode == "bot_actor" else "fixture-automation"})
                if path.endswith("/issues/42"):
                    return success({"user": {"login": "client"}, "body": "status", **({"pull_request": {}} if kind == "pr" else {})})
                if guarded and "/issues/42/comments?" in path:
                    if mode == "outside_page":
                        return (success([comment_body(2, "outsider")]) if "page=2" in path else
                                success([], headers={"link": '<https://api.github.com/next>; rel="next"'}))
                    return success([comment_body(2, "client-agent[bot]"), comment_body(3, "teammate")])
                if guarded and "/pulls/42/reviews?" in path:
                    return success([comment_body(4, "outsider")] if mode == "outside_review" else [])
                if method == "POST":
                    posted.append(body["body"])
                    if mode == "bot_failure":
                        raise github_comment._local_error("Bot unavailable", operation="github.comment.issue", cause="network_provider_failure",
                                                          failed_step="create_comment", write_outcome="unknown")
                    return success({**comment_body(7351, body=body["body"]), "html_url": bot_url})
                if path.endswith("/comments/1001"):
                    if mode == "readback_failure":
                        raise github_comment._local_error("Read unavailable", operation="github.comment.issue", cause="permission_denied",
                                                          failed_step="attachment_readback")
                    return success(readback)
                return success([])

            requested = (github_comment.AGENT_POSTED_LINE + "\r\n\r\nproof") if mode == "crlf_body" else "proof"
            counter_file = pathlib.Path(directory) / f"question-{kind}-{mode}.json"
            if mode in ("attributed_question", "question_binding_failure"):
                with patch.object(question_counter, "configured_queue", return_value=None):
                    question_counter.update(counter_file, seed=(10, ["fixture"]), allocate=False)
                    reserved = question_counter.update(counter_file)
                requested = github_comment.AGENT_POSTED_LINE + f"\n\nOwner question: Q{reserved}. Decide about <code>@outside</code>?"
            original_update = question_counter.update

            def update_question(*args: Any, **kwargs: Any) -> Any:
                if mode == "question_binding_failure" and kwargs.get("question_url"):
                    raise OSError("Question source unavailable")
                return original_update(*args, **kwargs)

            requested_repo = repo.upper() if mode == "canonical_case" else repo
            with patch.object(question_counter, "counter_path", return_value=counter_file), \
                    patch.object(question_counter, "configured_queue", return_value=None), \
                    patch.object(question_counter, "update", side_effect=update_question), \
                    patch.dict(os.environ, {"GH_WITH_ENV_TOKEN_OWN_USER": "1", "GH_WITH_ENV_TOKEN_OWN_USER_LOGIN": github_comment.ATTACHMENT_OWNER}), \
                    patch.object(github_comment.github_identity, "acts_as_own_user", return_value=mode == "personal"), \
                    patch.object(github_comment, "people_team", side_effect=lambda login, **_kwargs: ["teammate"] if login == "client" else []), \
                    patch.object(github_api.github_catalog_health, "marker_fields", return_value="catalog=fixture"), \
                    patch.object(github_comment.subprocess, "run", side_effect=run), \
                    patch.object(github_comment, "_call_api", side_effect=read_api):
                try:
                    result = github_comment.comment(
                        kind, 42, requested, repo=requested_repo, gh_cmd="fake-gh", attachments=requested_attachments,
                        client_logins=(["client"] if mode == "missing_client" else ["client", "app/client-agent"]) if guarded else None,
                    )
                except github_comment.CommentError as error:
                    assert mode not in successful_modes, error
                    before_post = mode in ("old_cli", "help_failure", "bot_actor") or mode in client_refusals
                    assert error.failure.write_outcome == ("not_started" if before_post else "unknown" if mode == "bot_failure" else "applied")
                    if mode in client_refusals:
                        assert error.failure.cause == "client_reply_refused", error
                    if not before_post and mode != "bot_failure":
                        assert error.payload["url"] == bot_url
                        assert error.payload["attachment_write_outcome"] == ("not_started" if mode in ("prewrite_refusal", "question_binding_failure") else
                                                                          "unknown" if mode in ("failed_upload", "forged_receipt", "launch_failure") else "applied")
                        assert_upload_reconciliation(mode, error.payload["reconciliation"])
                else:
                    assert mode in successful_modes
                    assert result["actor"] == "fixture-automation"
                    assert result["url"] == bot_url
                    assert result["attachment_comment"]["url"] == url
                    if mode == "attributed_question":
                        question_counter.verify_number(counter_file, reserved, bot_url)
                assert len(posted) == (0 if mode in ("old_cli", "help_failure", "bot_actor") or mode in client_refusals else 1)
                if posted:
                    assert github_comment.canonical_comment_body(posted[0]).strip() == requested.removeprefix(github_comment.AGENT_POSTED_LINE).strip()
            assert len(calls) == (1 if mode in ("old_cli", "help_failure", "bot_actor", "bot_failure", "question_binding_failure") or mode in client_refusals else 2)

        for comment_kind in ("issue", "pr"):
            for failure_mode in modes:
                exercise(comment_kind, failure_mode)
            for client_mode in ("success", "failed_upload", "forged_receipt", *sorted(client_refusals - {"outside_review"})):
                exercise(comment_kind, client_mode, guarded=True)
        exercise("pr", "outside_review", guarded=True)
        with patch.dict(os.environ, {"GH_WITH_ENV_TOKEN_OWN_USER": "0"}), patch.object(
            github_comment.subprocess, "run", side_effect=AssertionError("must not call CLI")
        ):
            try:
                github_comment.comment("issue", 42, "proof", repo=repo, attachments=attachments)
            except github_comment.CommentError as refusal:
                assert refusal.failure.write_outcome == "not_started"
            else:
                raise AssertionError("missing opt-in must refuse")


def test_client_reply_refuses_outside_participants_and_mentions_before_writing() -> None:
    hidden = '<!-- github-plan:wait {"evidence": "The ask @mentions the Client"} -->'
    allowed = {"allowed", "hidden_opening", "hidden_timeline", "hidden_review", "hidden_inline", "rendered_code"}
    css = "@media (max-width: 900px) { .nav { display: none; } }"
    rendered = {"rendered_mention": '<p>cc <a class="user-mention" href="https://github.com/outsider">@outsider</a></p>',
                "rendered_code": f'<div class="highlight" data-snippet-clipboard-copy-content="{css}"><pre>'
                                 f'<span class="pl-k">@media</span> (max-width: 900px) {{}}</pre></div><p><code>@media</code></p>'}

    def exercise(source: str) -> None:
        def callback(method: str, path: str, _body: Any, **_kwargs: Any) -> github_api.ApiResult:
            if path == "/user":
                return success({"login": "fixture-automation"})
            if method == "POST":
                return success(comment_body(1001))
            history = comment_body(5, actor="client", body=f"```css\n{css}\n```" if source == "rendered_code" else hidden)
            accept = (_kwargs.get("extra_headers") or {}).get("Accept", "")
            if accept.endswith((".full+json", ".html+json")) and source != "raw_fallback":
                history["body_html"] = rendered.get(source, "<p>Recorded.</p>")
            if path.endswith("/issues/42"):
                return success({"user": {"login": "client"}, "body": "@client", "pull_request": {}} | (
                    {"user": {"login": "outsider"}} if source == "opening" else
                    {"user": {"login": "own-app"}} if source == "bot_slug_author" else
                    history if source == "hidden_opening" else
                    {"title": "@mentions"} if source == "title" else {}))
            if "/issues/42/comments?" in path:
                if source == "unreadable":
                    return failure(403, {}, is_write=False)
                if source == "second_page":
                    if "page=2" in path:
                        return success([comment_body(2, actor="outsider")])
                    return success([], headers={"link": '<https://api.github.com/next>; rel="next"'})
                return success([None] if source == "malformed" else
                               [comment_body(2, actor="outsider")] if source == "timeline" else
                               [{"body": "missing identity"}] if source == "missing_author" else
                               [history] if source in ("hidden_timeline", "rendered_mention", "rendered_code", "raw_fallback") else [])
            if "/pulls/42/reviews?" in path:
                return success([comment_body(3, actor="client", body="<code>@outsider</code>")] if source == "review" else
                               [history] if source == "hidden_review" else [])
            if "/pulls/42/comments?" in path:
                return success([comment_body(4, actor="client", body="&#64;outsider")] if source == "inline" else
                               [history] if source == "hidden_inline" else [])
            raise AssertionError(path)

        def run(calls: list[dict[str, Any]]) -> None:
            try:
                result = github_comment.comment(
                    "issue", 42, "@outsider status" if source == "outgoing" else "@client @own-app status",
                    repo="owner/repo", gh_cmd="fake-gh", client_logins=["client"],
                )
            except github_comment.CommentError as error:
                assert source not in allowed, error
                assert error.failure.write_outcome == "not_started"
                if source != "unreadable":
                    assert error.failure.cause == "client_reply_refused", error
                assert all(call["method"] == "GET" for call in calls), calls
            else:
                assert source in allowed, source
                assert result["comment_action"] == "created"
                assert sum(call["method"] == "POST" for call in calls) == 1

        with (patch.object(github_comment.github_identity, "acts_as_own_user", return_value=source == "personal"),
              patch.object(github_comment.github_identity, "configured_bot_logins", return_value=("own-app[bot]",)),
              patch.object(github_comment, "people_team", return_value=[])):
            with_call_stub(callback, run)

    for case in ("opening", "timeline", "review", "inline", "outgoing", "second_page", "missing_author", "malformed", "personal",
                 "bot_slug_author", "unreadable", *sorted(allowed), "rendered_mention", "title", "raw_fallback"):
        exercise(case)


def test_client_reply_reads_the_client_team_and_names_who_it_refuses() -> None:
    teams = {"client": ["client", "client-agent[bot]", "teammate"]}
    for logins, expected in ((["client"], None), (["app/client-agent", "teammate"], None),
                             (["client-agent", "teammate"], "client-agent[bot]"), (["teammate"], "client-agent[bot]")):
        def callback(method: str, path: str, _body: Any, **_kwargs: Any) -> github_api.ApiResult:
            if path == "/user":
                return success({"login": "fixture-automation"})
            if method == "POST":
                return success(comment_body(1001))
            if path.endswith("/issues/42"):
                return success({"user": {"login": "client-agent[bot]"}, "body": "Please add Abel."})
            if "/issues/42/comments?" in path:
                return success([comment_body(2, actor="teammate", body="verified, he is in")])
            raise AssertionError(path)

        def run(calls: list[dict[str, Any]]) -> None:
            try:
                github_comment.comment("issue", 42, "Thanks, closing.", repo="owner/repo", gh_cmd="fake-gh",
                                       client_logins=logins)
            except github_comment.CommentError as error:
                assert expected and expected in str(error), (logins, error)
                assert all(call["method"] == "GET" for call in calls), calls
            else:
                assert expected is None, logins

        with (patch.object(github_comment.github_identity, "acts_as_own_user", return_value=False),
              patch.object(github_comment.github_identity, "configured_bot_logins", return_value=("own-app[bot]",)),
              patch.object(github_comment, "people_team", side_effect=lambda login, **_kwargs: teams.get(login, []))):
            with_call_stub(callback, run)


def test_client_release_reply_recognizes_only_uniquely_owned_director_automation() -> None:
    delivery = "launchplane-delivery-cb[bot]"
    people = [
        {"id": "director", "display_name": "Director", "organization": {"company": "Director Company"},
         "github": {"username": "owner", "bot_usernames": [delivery]}},
        {"id": "client", "display_name": "Client", "github": {"username": "client"}},
        {"id": "colleague", "display_name": "Colleague", "organization": {"company": "Director Company"},
         "github": {"username": "colleague", "bot_usernames": ["colleague-agent[bot]"]}},
    ]
    outsiders = {"outside_person": "outside", "outside_bot": "outside[bot]",
                 "colleague": "colleague", "colleague_agent": "colleague-agent[bot]"}
    for scenario in ("release", *outsiders, "shared_bot", "ambiguous_director", "unreadable_index", "writer"):
        index = [*people]
        if scenario == "shared_bot":
            index.append({"id": "other", "display_name": "Other", "github": {"username": "outside", "bot_usernames": [delivery]}})
        if scenario == "ambiguous_director":
            index.append({"id": "other", "display_name": "Other", "github": {"username": "owner"}})

        def callback(method: str, path: str, body: Any, **_kwargs: Any) -> github_api.ApiResult:
            if path == "/user":
                return success({"login": delivery if scenario == "writer" else "fixture-automation"})
            if method == "POST":
                return success(comment_body(1001, body=body["body"]))
            if path.endswith("/issues/42"):
                return success({"user": {"login": delivery.upper()}, "body": "@client please review this release."})
            if "/issues/42/comments?" in path:
                return success([
                    comment_body(2, actor="client", body="Thanks."),
                    comment_body(3, body="Release is ready."),
                    *([comment_body(4, actor=outsiders[scenario])] if scenario in outsiders else []),
                ])
            raise AssertionError(path)

        def run(calls: list[dict[str, Any]]) -> None:
            try:
                result = github_comment.comment("issue", 42, f"@client reminder from @{delivery.removesuffix('[bot]')}.",
                                                repo="owner/repo", gh_cmd="fake-gh", client_logins=["client"], expected_actor=None)
            except github_comment.CommentError as error:
                assert scenario != "release", error
                assert error.failure.write_outcome == "not_started"
                assert error.failure.cause == "client_reply_refused"
                assert error.failure.failed_step == "validate_client_reply"
                assert all(call["method"] == "GET" for call in calls)
            else:
                assert scenario == "release", scenario
                assert result["comment_action"] == "created"
                assert sum(call["method"] == "POST" for call in calls) == 1

        def run_resolver(argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
            output = io.StringIO()
            code = 0
            with patch.object(sys, "argv", argv[3:]), redirect_stdout(output):
                try:
                    resolve_person.main()
                except SystemExit as error:
                    code = int(error.code or 0)
            return subprocess.CompletedProcess(argv, code, output.getvalue(), "")

        with (patch.dict(os.environ, {"GH_WITH_ENV_TOKEN_OWN_USER_LOGIN": "owner"}),
              patch.object(github_comment.github_identity, "configured_bot_logins", return_value=()),
              patch.object(github_comment.github_identity, "acts_as_own_user", return_value=False),
              patch.object(resolve_person, "load_scoped_people", return_value=("ok", index, {}),
                           side_effect=resolve_person.PeopleConfigError("invalid index") if scenario == "unreadable_index" else None),
              patch.object(github_comment.subprocess, "run", side_effect=run_resolver)):
            with_call_stub(callback, run)


def main() -> None:
    tests = [test for name, test in globals().items() if name.startswith("test_") and callable(test)]
    for test in tests:
        test()
        print(f"ok {test.__name__}")
    print(f"\nAll {len(tests)} tests passed.")


if __name__ == "__main__":
    main()
