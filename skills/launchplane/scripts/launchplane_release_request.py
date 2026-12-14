# /// script
# requires-python = ">=3.13"
# dependencies = []
# ///
from __future__ import annotations

import argparse
import hashlib
import http.client
import importlib
import json
import re
import urllib.error
import urllib.parse
from contextlib import nullcontext
from typing import Any, BinaryIO, NamedTuple

COMMAND = "release-request"
COMMANDS = frozenset({COMMAND})
# The request route posts the Client invitation before it replies: three review
# compiles plus GitHub reads took 78 seconds for a seven-change OPW release.
TIMEOUT_SECONDS = 180.0
PROFILE_READ = "product-profile-read"
REVIEW_READ = "release-review-read"
REVIEW_PAGE = "/ui/owner-review"
REQUEST_SOURCE = "director_request"
STANDING_ACCEPTANCE = "director_standing"
MAX_REASON_LENGTH = 1000
MAX_INITIAL_NOTES_LENGTH = 16000
MAX_KEY_LENGTH = 200
SHA256_RE = re.compile(r"[a-f0-9]{64}")
COMMIT_RE = re.compile(r"[a-f0-9]{40}")
DECISION_RE = re.compile(r"https://github\.com/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+/(?:issues|pull)/[1-9][0-9]*#issuecomment-[1-9][0-9]*")

CHECKLIST_CHANGED_DIAGNOSTICS: dict[str, object] = {"error_code": "release_checklist_changed"}

REFUSAL_ADVICE = {
    "release_review_not_required": "Launchplane requires no release review for this product now.",
    "checklist_unavailable": "The checklist is unavailable. Resolve its evidence before requesting a release.",
    "release_already_decided": "A decision already exists for this release. Observe its existing outcome.",
    "temporary_hotfix_pending": "A temporary hotfix is awaiting its Client review first.",
    "no_new_release": "Production already runs the testing version.",
    "checklist_incomplete": "The checklist is incomplete. Finish its evidence before requesting a release.",
    "initial_test_notes_required": "Review the complete initial version in a private --result-file. Supply its Client notes through --initial-version-test-notes-file with the same D0 digest; the service returns the exact prepared D1 for separate acceptance or the existing standing policy.",
    "service_not_opened": "Launchplane recorded no request for this checklist. Read it again with --plan and resolve what the release review reports.",
}

RECOVERY = {
    "ok": "Request recorded. Standing acceptance starts the gated release; observe it and do not promote by hand.",
    "plan": "Nothing was sent. Review this checklist, then submit its checklist_digest with --checklist-digest.",
    "stale": "The checklist changed. Run --plan for a new current read and review it before submitting its digest. A retry or a new key cannot bypass this.",
    "conflict": "A request for this checklist is already recorded with a different decision or reason. Inspect it instead of replacing it.",
    "accepted_unverified": "Launchplane accepted the call but did not return this exact request. Keep the same digest, reason, decision reference and key, and rerun to read it back.",
    "outcome_unknown": "The request may have been recorded. Keep the same digest, reason, decision reference and key, and rerun to read it back. Do not start over with a new key.",
    "unavailable": "The current release review could not be read. Nothing was sent; retry once the service is available.",
}


class Intent(NamedTuple):
    product: str
    digest: str
    reason: str
    decision_reference: str
    key: str
    request: dict[str, object]
    initial_notes: str = ""


class ReviewState(NamedTuple):
    digest: str
    production: dict[str, object] | None
    candidate: dict[str, object] | None
    blocker_count: int
    refusal: str
    saved: dict[str, Any] | None
    initial_notes: str | None = None
    standing_initial_request: bool = False


def add_parser(subparsers: Any) -> None:
    parser = subparsers.add_parser(
        COMMAND, help="Request review of an exact release checklist under its recorded Client policy; never accepts or promotes."
    )
    parser.add_argument("--product", required=True)
    target = parser.add_mutually_exclusive_group(required=True)
    target.add_argument("--plan", action="store_true", help="Read the current checklist and send nothing.")
    parser.add_argument("--result-file", help="With --plan, save the complete review to a new owner-only task-evidence file.")
    target.add_argument("--checklist-digest", help="checklist_digest from a reviewed --plan read.")
    parser.add_argument("--reason")
    parser.add_argument("--decision-reference", help="Recorded Director decision comment URL.")
    parser.add_argument("--idempotency-key")
    parser.add_argument("--initial-version-test-notes-file", help="Private JSON file containing initial_version_test_notes for the complete initial version.")


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def _intent(h: Any, args: argparse.Namespace) -> Intent:
    product = h.public_identifier(args.product)
    notes = ""
    if args.initial_version_test_notes_file is not None:
        packet = h.read_payload_file(args.initial_version_test_notes_file)
        value = packet.get("initial_version_test_notes")
        if set(packet) != {"initial_version_test_notes"} or not isinstance(value, str) or not value.strip() or len(value.strip()) > MAX_INITIAL_NOTES_LENGTH:
            raise ValueError("invalid_initial_version_test_notes")
        notes = value.strip()
    notes_echo = {"initial_version_test_notes_sha256": _digest(notes)} if notes else {}
    if args.plan:
        return Intent(product, "", "", "", "", {"product": product, "mode": "plan", **notes_echo}, notes)
    reason = (args.reason or "").strip()
    reference = (args.decision_reference or "").strip()
    key = (args.idempotency_key or "").strip()
    if not SHA256_RE.fullmatch(args.checklist_digest):
        raise ValueError("invalid_release_request_digest")
    if not reason or len(reason) > MAX_REASON_LENGTH or not DECISION_RE.fullmatch(reference):
        raise ValueError("invalid_release_request_decision")
    if not key or len(key) > MAX_KEY_LENGTH or h.public_identifier(key) != key:
        raise ValueError("invalid_release_request_key")
    request = {
        "product": product,
        "mode": "request",
        "checklist_digest": args.checklist_digest,
        "reason_sha256": _digest(reason),
        "decision_reference_sha256": _digest(reference),
        **notes_echo,
    }
    h.assert_public_safe_shape(request)
    return Intent(product, args.checklist_digest, reason, reference, key, request, notes)


def _require_mapping(h: Any, value: object) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise h.LaunchplaneSafetyError("invalid_response")
    return value


def _require_known_fields(h: Any, operation: str, response: dict[str, Any], required: frozenset[str] = frozenset()) -> None:
    # noinspection PyProtectedMember
    h._require_read_fields(operation, response, required=required)


def _read_acceptance(h: Any, settings: dict[str, str], product: str, timeout: float) -> str:
    response = h.request_launchplane_read(
        service_url=settings["service_url"],
        path=h.helper_command_path(PROFILE_READ).format(product=urllib.parse.quote(product, safe="")),
        settings=settings,
        query={},
        timeout=timeout,
    )
    _require_known_fields(h, PROFILE_READ, response)
    raw_profile = _require_mapping(h, response.get("profile"))
    # noinspection PyProtectedMember
    profile = h._project_product_profile(raw_profile)
    if response.get("status") != "ok" or profile["product"] != product:
        raise h.LaunchplaneSafetyError("invalid_response")
    return str(profile["release_on_acceptance"])


def _project_version(h: Any, value: object) -> dict[str, object]:
    version = _require_mapping(h, value)
    if "state" in version:
        if set(version) != {"state", "authority_sha256", "recovery_backup_root"} or version["state"] != "absent" or not isinstance(version["authority_sha256"], str) or SHA256_RE.fullmatch(version["authority_sha256"]) is None or not isinstance(version["recovery_backup_root"], str) or not version["recovery_backup_root"].startswith("/"):
            raise h.LaunchplaneSafetyError("invalid_response")
        return {"state": "absent"}
    commit = version.get("source_commit")
    if not isinstance(commit, str) or not COMMIT_RE.fullmatch(commit):
        raise h.LaunchplaneSafetyError("invalid_response")
    return {"source_commit": commit, "carries_runtime_settings": version.get("runtime_settings") is not None}


def _project_saved_request(h: Any, value: object, product: str) -> dict[str, Any] | None:
    if value is None:
        return None
    saved = _require_mapping(h, value)
    if saved.get("product") != product or not isinstance(saved.get("source"), str):
        raise h.LaunchplaneSafetyError("invalid_response")
    for field, pattern in (("record_id", SHA256_RE), ("checklist_digest", SHA256_RE)):
        if not isinstance(saved.get(field), str) or not pattern.fullmatch(saved[field]):
            raise h.LaunchplaneSafetyError("invalid_response")
    if not isinstance(saved.get("decision_reference"), str) or not isinstance(saved.get("reason"), str):
        raise h.LaunchplaneSafetyError("invalid_response")
    notes = saved.get("initial_version_review")
    if notes is not None:
        notes = _require_mapping(h, notes)
        if set(notes) != {"inputs_sha256", "client_test_notes"} or not isinstance(notes["inputs_sha256"], str) or SHA256_RE.fullmatch(notes["inputs_sha256"]) is None or not isinstance(notes["client_test_notes"], str) or not notes["client_test_notes"].strip() or len(notes["client_test_notes"]) > MAX_INITIAL_NOTES_LENGTH:
            raise h.LaunchplaneSafetyError("invalid_response")
    return saved


def _review_prerequisite(status: dict[str, Any], checklist: dict[str, Any] | None, *, hotfix: bool) -> str:
    service_decides_prelaunch_odoo = checklist is not None and bool(checklist.get("first_live_origin"))
    if status.get("required") is not True and not service_decides_prelaunch_odoo:
        return "release_review_not_required"
    if status.get("unavailable_reason") is not None or checklist is None:
        return "checklist_unavailable"
    checks = (
        ("temporary_hotfix_pending", hotfix),
        ("release_already_decided", status.get("approved") is True or status.get("latest_decision") is not None),
        ("no_new_release", status.get("no_new_release") is True or checklist.get("production") == checklist.get("candidate")),
        ("checklist_incomplete", status.get("checklist_complete") is not True),
    )
    refusal = next((code for code, failed in checks if failed), "")
    initial = checklist.get("initial_version")
    if refusal == "checklist_incomplete" and isinstance(initial, dict) and initial.get("client_test_notes") == "" and len(status.get("blockers") or []) == 1:
        return "initial_test_notes_required"
    return refusal


def _project_versions(h: Any, checklist: dict[str, Any] | None) -> tuple[dict[str, object] | None, dict[str, object] | None]:
    if checklist is None:
        return None, None
    return _project_version(h, checklist.get("production")), _project_version(h, checklist.get("candidate"))


def _project_review(h: Any, response: dict[str, Any], product: str) -> ReviewState:
    _require_known_fields(h, REVIEW_READ, response, frozenset({"product", "review"}))
    if response.get("product") != product:
        raise h.LaunchplaneSafetyError("invalid_response")
    status = _require_mapping(h, response.get("review"))
    checklist = None if status.get("checklist") is None else _require_mapping(h, status.get("checklist"))
    digest = status.get("checklist_digest") or ""
    blockers = status.get("blockers") or []
    if not isinstance(digest, str) or (digest and not SHA256_RE.fullmatch(digest)) or not isinstance(blockers, list):
        raise h.LaunchplaneSafetyError("invalid_response")
    if checklist is not None and not SHA256_RE.fullmatch(digest):
        raise h.LaunchplaneSafetyError("invalid_response")
    production, candidate = _project_versions(h, checklist)
    initial = checklist.get("initial_version") if checklist is not None else None
    initial_notes = None
    if initial is not None:
        initial = _require_mapping(h, initial)
        initial_notes = initial.get("client_test_notes")
        if not isinstance(initial_notes, str) or len(initial_notes) > MAX_INITIAL_NOTES_LENGTH or production != {"state": "absent"}:
            raise h.LaunchplaneSafetyError("invalid_response")
    if production == {"state": "absent"} and initial_notes is None:
        raise h.LaunchplaneSafetyError("invalid_response")
    standing = response.get("initial_request_uses_standing_acceptance", False)
    if type(standing) is not bool:
        raise h.LaunchplaneSafetyError("invalid_response")
    return ReviewState(
        digest=digest,
        production=production,
        candidate=candidate,
        blocker_count=len(blockers),
        refusal=_review_prerequisite(status, checklist, hotfix=response.get("reviewing_temporary_hotfix") is True),
        saved=_project_saved_request(h, response.get("release_request"), product),
        initial_notes=initial_notes,
        standing_initial_request=standing,
    )


def _read_review(h: Any, settings: dict[str, str], product: str, timeout: float, evidence: BinaryIO | None = None) -> ReviewState:
    response = h.request_launchplane_read(
        service_url=settings["service_url"],
        path=h.internal_helper_path(REVIEW_READ),
        settings=settings,
        query={"product": product},
        timeout=timeout,
    )
    if evidence is not None:
        _require_known_fields(h, REVIEW_READ, response, frozenset({"product", "review"}))
        if not importlib.import_module("launchplane-call").save_evidence(evidence, json.dumps(response).encode()):
            raise h.LaunchplaneSafetyError("private_result_unavailable")
    return _project_review(h, response, product)


def _matching_request(state: ReviewState, intent: Intent) -> dict[str, Any] | None:
    saved = state.saved
    if saved is None or (saved["decision_reference"], saved["reason"], saved["source"]) != (intent.decision_reference, intent.reason, REQUEST_SOURCE):
        return None
    if not intent.initial_notes:
        return saved if saved["checklist_digest"] == intent.digest else None
    notes = saved.get("initial_version_review")
    if not isinstance(notes, dict) or notes["inputs_sha256"] != intent.digest or notes["client_test_notes"] != intent.initial_notes:
        return None
    if state.digest == saved["checklist_digest"] and state.initial_notes != intent.initial_notes:
        return None
    return saved


def _recorded_differently(state: ReviewState, intent: Intent) -> bool:
    saved = state.saved
    if saved is None:
        return False
    notes = saved.get("initial_version_review")
    same_input = saved["checklist_digest"] == intent.digest or bool(intent.initial_notes and isinstance(notes, dict) and notes["inputs_sha256"] == intent.digest)
    return same_input and _matching_request(state, intent) is None


def _result(h: Any, settings: dict[str, str], intent: Intent, state: ReviewState, acceptance: str) -> dict[str, object]:
    return {
        "release_on_acceptance": acceptance,
        "checklist_digest": state.digest,
        "production": state.production,
        "candidate": state.candidate,
        "blocker_count": state.blocker_count,
        "review_url": h.build_launchplane_url(settings["service_url"], REVIEW_PAGE, query=urllib.parse.urlencode({"product": intent.product})),
        **({"initial_request_uses_standing_acceptance": True} if state.standing_initial_request else {}),
    }


def _finish(
    h: Any,
    intent: Intent,
    status: str,
    *,
    result: dict[str, object] | None = None,
    refusal: str = "",
    diagnostics: dict[str, object] | None = None,
    recommendation: str = "",
) -> int:
    output = h.base_payload(status=status, operation=COMMAND, request=intent.request)
    summary = dict(diagnostics or {})
    if intent.key:
        summary["idempotency_key"] = intent.key
    if refusal:
        summary["refusal_reason"] = refusal
    service_advice = summary.get("recommendation")
    advice = recommendation or REFUSAL_ADVICE.get(refusal) or RECOVERY.get(status) or (service_advice if isinstance(service_advice, str) else "Inspect the service refusal before retrying.")
    summary["recommendation"] = advice
    output["summary"] = summary
    if result is not None:
        output["result"] = result
    if status != "ok":
        error_code = summary.get("error_code")
        output["warnings"] = [h.warning(error_code if isinstance(error_code, str) else refusal or status, advice)]
    for value in output.values():
        h.assert_public_safe_shape(value)
    h.emit(output)
    return 0 if status == "ok" else 1


def _finish_recorded(
    h: Any,
    settings: dict[str, str],
    intent: Intent,
    state: ReviewState,
    acceptance: str,
    saved: dict[str, Any],
    *,
    readback: bool = False,
    delivery_confirmed: bool = False,
    diagnostics: dict[str, object] | None = None,
) -> int:
    result: dict[str, object] = {
        "release_on_acceptance": acceptance,
        "checklist_digest": intent.digest,
        "request_id": saved["record_id"],
        "request_recorded": True,
    }
    standing = acceptance == STANDING_ACCEPTANCE
    if not standing:
        result["invitation_delivery"] = "confirmed" if delivery_confirmed else "unverified"
    if readback:
        result["verified_by_readback"] = True
    acknowledged_digest = saved["checklist_digest"] if intent.initial_notes else intent.digest
    result["checklist_digest"] = acknowledged_digest
    if intent.initial_notes:
        result["requested_checklist_digest"] = intent.digest
    if state.digest and state.digest != acknowledged_digest:
        return _finish(h, intent, "stale", result=result, diagnostics=diagnostics or CHECKLIST_CHANGED_DIAGNOSTICS)
    result.update(_result(h, settings, intent, state, acceptance))
    result["checklist_digest"] = acknowledged_digest
    if state.refusal == "release_already_decided":
        result["review_decided"] = True
        return _finish(h, intent, "ok", result=result, refusal=state.refusal, diagnostics=diagnostics)
    if state.refusal:
        return _finish(h, intent, "refused", result=result, refusal=state.refusal, diagnostics=diagnostics)
    if not standing and not delivery_confirmed:
        return _finish(
            h,
            intent,
            "accepted_unverified",
            result=result,
            diagnostics=diagnostics,
            recommendation=(
                "The request is recorded; Client invitation delivery is unverified. Keep the same digest, reason, decision reference and key. "
                "Rerun those same inputs to ask the existing service route to confirm its receipt; do not create a replacement request."
            ),
        )
    advice = (
        RECOVERY["ok"]
        if standing
        else (
            "The service confirmed its invitation receipt. Separate Client acceptance and the recorded release policy still govern the gated release; "
            "this call never accepts or promotes."
        )
    )
    return _finish(h, intent, "ok", result=result, diagnostics=diagnostics, recommendation=advice)


def _finish_unmatched(
    h: Any, settings: dict[str, str], intent: Intent, state: ReviewState, acceptance: str,
    *, status: str, refusal: str = "", diagnostics: dict[str, object] | None = None,
) -> int:
    if intent.initial_notes and _recorded_differently(state, intent):
        return _finish(h, intent, "conflict", result=_result(h, settings, intent, state, acceptance), diagnostics=diagnostics)
    if state.digest and state.digest != intent.digest:
        return _finish(h, intent, "stale", diagnostics=diagnostics or CHECKLIST_CHANGED_DIAGNOSTICS)
    if _recorded_differently(state, intent):
        status = "conflict"
    return _finish(
        h, intent, status, result=_result(h, settings, intent, state, acceptance),
        refusal=state.refusal or refusal, diagnostics=diagnostics,
        recommendation=RECOVERY.get(status, ""),
    )


def _settle_uncertain_post(
    h: Any,
    settings: dict[str, str],
    intent: Intent,
    acceptance: str,
    timeout: float,
    *,
    status: str,
    refusal: str = "",
    diagnostics: dict[str, object] | None = None,
) -> int:
    try:
        state = _read_review(h, settings, intent.product, timeout)
    except (ValueError, OSError, TimeoutError, urllib.error.URLError, http.client.HTTPException):
        return _finish(h, intent, "outcome_unknown", diagnostics=diagnostics)
    if (saved := _matching_request(state, intent)) is not None:
        return _finish_recorded(h, settings, intent, state, acceptance, saved, readback=True, diagnostics=diagnostics)
    return _finish_unmatched(h, settings, intent, state, acceptance, status=status, refusal=refusal, diagnostics=diagnostics)


def _submit(h: Any, settings: dict[str, str], intent: Intent, acceptance: str, timeout: float) -> int:
    body: dict[str, object] = {
        "product": intent.product,
        "checklist_digest": intent.digest,
        "reason": intent.reason,
        "source": REQUEST_SOURCE,
        "decision_reference": intent.decision_reference,
        **({"initial_version_test_notes": intent.initial_notes} if intent.initial_notes else {}),
    }
    try:
        response = h.request_launchplane(
            service_url=settings["service_url"],
            path=h.helper_command_path(COMMAND),
            settings=settings,
            body=body,
            timeout=timeout,
            idempotency_key=intent.key,
        )
        state = _project_review(h, response, intent.product)
    except urllib.error.HTTPError as error:
        try:
            return _finish_refused_post(h, settings, intent, acceptance, timeout, error)
        finally:
            error.close()
    except (ValueError, OSError, TimeoutError, urllib.error.URLError, http.client.HTTPException) as error:
        diagnostics: dict[str, object] = {"error_code": "release_request_unverified", **h.service_response_diagnostics(error)}
        return _settle_uncertain_post(h, settings, intent, acceptance, timeout, status="outcome_unknown", diagnostics=diagnostics)
    if (saved := _matching_request(state, intent)) is not None:
        return _finish_recorded(
            h,
            settings,
            intent,
            state,
            acceptance,
            saved,
            delivery_confirmed=True,
            diagnostics=h.service_response_diagnostics(response),
        )
    return _finish_unmatched(h, settings, intent, state, acceptance, status="accepted_unverified", diagnostics=h.service_response_diagnostics(response))


def _finish_refused_post(h: Any, settings: dict[str, str], intent: Intent, acceptance: str, timeout: float, error: urllib.error.HTTPError) -> int:
    # noinspection PyProtectedMember
    provider = h._error_payload_from_http(error)
    projected = h.summarize_http_error(operation=COMMAND, request=intent.request, exc=error, provider_payload=provider)
    diagnostics = projected["summary"]
    code = diagnostics.get("error_code")
    if code == "release_checklist_changed":
        return _finish(h, intent, "stale", diagnostics=diagnostics, recommendation=RECOVERY["stale"])
    if code == "release_review_not_opened":
        return _settle_uncertain_post(h, settings, intent, acceptance, timeout, status="refused", refusal="service_not_opened", diagnostics=diagnostics)
    if error.code >= 500:
        return _settle_uncertain_post(h, settings, intent, acceptance, timeout, status="outcome_unknown", diagnostics=diagnostics)
    return _finish(h, intent, projected["status"], diagnostics=diagnostics)


def _finish_read_failure(h: Any, intent: Intent, timeout: float, error: Exception) -> int:
    if isinstance(error, h.LaunchplaneSafetyError) and getattr(error, "code", None) == "private_result_unavailable":
        return _finish_private_failure(h, intent, "unavailable")
    if isinstance(error, urllib.error.HTTPError):
        try:
            h.emit_http_error_payload(operation=COMMAND, request=intent.request, exc=error)
        finally:
            error.close()
    elif isinstance(error, h.LaunchplaneSafetyError):
        h.emit_safety_error_payload(operation=COMMAND, request=intent.request, exc=error)
    elif isinstance(error, OSError | http.client.HTTPException):
        h.emit_read_transport_error(operation=COMMAND, request=intent.request, timeout=timeout, exc=error)
    else:
        h.emit_invalid_response(operation=COMMAND, request=intent.request, diagnostics=h.service_response_diagnostics(error))
    return 1


def _finish_private_failure(h: Any, intent: Intent, status: str) -> int:
    return _finish(
        h, intent, status, diagnostics={"error_code": "private_result_unavailable"},
        recommendation="The private result could not be saved. Preserve any partial file and choose a new file in the evidence directory outside the repository. Nothing was sent.",
    )


def execute(h: Any, args: argparse.Namespace) -> int:
    intent = _intent(h, args)
    if args.result_file is not None and not args.plan:
        raise ValueError("private_result_requires_plan")
    try:
        destination = (
            importlib.import_module("launchplane-call").open_evidence(args.result_file)
            if args.result_file is not None else nullcontext()
        )
    except (ValueError, OSError):
        return _finish_private_failure(h, intent, "invalid")
    try:
        with destination as evidence:
            settings = h.prepare_operator_settings(args=args, operation=COMMAND, request=intent.request)
            if settings is None:
                return 2
            try:
                acceptance = _read_acceptance(h, settings, intent.product, args.timeout)
                state = _read_review(h, settings, intent.product, args.timeout, evidence)
            except (ValueError, OSError, http.client.HTTPException) as error:
                return _finish_read_failure(h, intent, args.timeout, error)
    except OSError:
        return _finish_private_failure(h, intent, "unavailable")
    if args.plan:
        return _finish_plan(h, settings, intent, state, acceptance)
    if state.refusal == "initial_test_notes_required" and not intent.initial_notes:
        return _finish(h, intent, "refused", result=_result(h, settings, intent, state, acceptance), refusal=state.refusal)
    saved = _matching_request(state, intent)
    if saved is not None:
        if acceptance == STANDING_ACCEPTANCE or state.refusal or state.digest != saved["checklist_digest"]:
            return _finish_recorded(h, settings, intent, state, acceptance, saved)
    elif _recorded_differently(state, intent) or state.digest and state.digest != intent.digest:
        return _finish_unmatched(h, settings, intent, state, acceptance, status="conflict")
    return _submit(h, settings, intent, acceptance, args.timeout)


def _finish_plan(h: Any, settings: dict[str, str], intent: Intent, state: ReviewState, acceptance: str) -> int:
    result = _result(h, settings, intent, state, acceptance)
    saved = state.saved
    if saved is not None and saved["checklist_digest"] == state.digest:
        result.update(request_id=saved["record_id"], request_recorded=True)
        if acceptance != STANDING_ACCEPTANCE:
            result["invitation_delivery"] = "unverified"
    if state.refusal:
        return _finish(h, intent, "refused", result=result, refusal=state.refusal)
    return _finish(h, intent, "ok", result=result, recommendation=RECOVERY["plan"])
