#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.13"
# dependencies = []
# ///
"""Exercise pilot parsers and terminal behavior with disposable transcripts/adapters."""

import argparse
import asyncio
import contextlib
import errno
import io
import json
import os
import re
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock, patch

import account_choice
import codex_idle_watch
import compact_check
import finished_map
import iterm_tab
import oq
import services
import session_liveness
import session_record
import status
from codex_session_proxy import MEMORY_SETTING


def patch_attr(target: Any, name: str, *args: Any, **kwargs: Any) -> Any:
    return patch.object(target, name, *args, **kwargs)


def claude(text, **extra) -> dict[str, Any]:
    return {
        "type": "assistant",
        "timestamp": "2026-10-03T00:00:00Z",
        "message": {"content": [{"type": "text", "text": text}], "stop_reason": "end_turn", **extra},
    }


def event(kind, **extra):
    return {
        "type": "event_msg",
        "timestamp": "2026-10-03T00:00:00Z",
        "payload": {"type": kind, **extra},
    }


def write_jsonl(path: Path, records: list[dict[str, Any]], **fields: Any) -> None:
    path.write_text("".join(json.dumps({**record, **fields}) + "\n" for record in records))


def fixture_executable(path: Path, script: str) -> Path:
    path.write_text(script)
    path.chmod(0o700)
    return path


class CloudPassTests(unittest.TestCase):
    def test_cloud_launch_example_keeps_logs_out_of_repository(self) -> None:
        template = (Path(__file__).parents[1] / "references" / "brief-rules.md").read_text()
        examples = [block for block in re.findall(r"```sh\n(.*?)\n```", template, re.DOTALL) if "codex cloud exec" in block]
        self.assertTrue(examples, "Cloud pass needs an executable scratch-directory example")
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            checkout = root / "checkout"
            checkout.mkdir()
            scratch = root / "scratch"
            scratch.mkdir()
            fixture_executable(root / "codex", "#!/bin/sh\nprintf fixture > error.log\npwd\n")
            shell = shutil.which("sh")
            mktemp = shutil.which("mktemp")
            assert shell is not None and mktemp is not None
            (root / "mktemp").symlink_to(mktemp)
            environment = {**os.environ, "PATH": str(root), "TMPDIR": str(scratch)}
            for example in examples:
                result = subprocess.run([shell, "-c", example],
                                        cwd=checkout, env=environment, capture_output=True, text=True, check=True)
                log_directory = Path(result.stdout.strip().splitlines()[-1]).resolve()
                self.assertEqual(Path(result.stdout.splitlines()[0]).resolve(), log_directory)
                self.assertEqual((log_directory / "error.log").read_text(), "fixture")
                self.assertEqual(list(checkout.iterdir()), [])


class TranscriptTests(unittest.TestCase):
    def test_claude_exit_farewell_preserves_only_completed_closeout(self):
        closeout = "Done.\nSafe to exit: yes"
        prefix = [
            {"type": "user", "message": {"content": "Close out."}},
            claude(closeout),
        ]
        tail = [
            {"type": "user", "isMeta": True, "message": {"content":
                "<local-command-caveat>local command</local-command-caveat>"}},
            {"type": "user", "message": {"content":
                "<command-name>/exit</command-name>\n"
                "<command-message>exit</command-message>\n<command-args></command-args>"}},
            {"type": "user", "message": {"content":
                "<local-command-stdout>Catch you later!</local-command-stdout>"}},
        ]
        with tempfile.TemporaryDirectory() as folder:
            transcript = Path(folder) / "session.jsonl"
            entry = {"harness": "claude", "session_id": "fixture", "transcript": str(transcript)}

            def read(records):
                write_jsonl(transcript, records, sessionId="fixture")
                return session_record.session_status(entry)

            for farewell in ("Catch you later!", "Goodbye!\nSee you soon.", "(no content)"):
                with self.subTest(farewell=farewell):
                    output = {"type": "user", "message": {"content":
                        f"<local-command-stdout>{farewell}</local-command-stdout>"}}
                    result = read(prefix + tail[:2] + [output])
                    self.assertTrue(result["safe_verdict"])
                    self.assertEqual(result["last_text"], closeout)
                    self.assertEqual(result["state"], "turn_ended")

            snapshot = {"type": "file-history-snapshot", "messageId": "m", "isSnapshotUpdate": False, "snapshot": {}}
            prompt = {"type": "last-prompt", "lastPrompt": "Close out.", "leafUuid": "u"}
            cost = {"type": "cost-state", "totalCostUSD": 0}
            for bookkeeping in ([snapshot], [snapshot, cost, prompt, cost]):
                with self.subTest(bookkeeping=bookkeeping):
                    result = read([*prefix, *tail, *bookkeeping])
                    self.assertTrue(result["safe_verdict"])
                    self.assertEqual(result["last_text"], closeout)

            user = {"type": "user", "message": {"content": "Continue working."}}
            for records in (
                prefix + tail[:2] + [snapshot, tail[2]],
                prefix + tail + [snapshot, user],
                prefix + tail + [user, snapshot],
                prefix + tail + [claude("Continuing.", stop_reason="tool_use"), snapshot],
                prefix + tail + [{"type": "system", "subtype": "scheduled_task_fire", "taskId": "t"}, snapshot],
                prefix + tail + [{"type": "unknown-record"}, snapshot],
            ):
                with self.subTest(records=records):
                    self.assertFalse(read(records)["safe_verdict"])

            for records in (
                *[prefix + [tail[0], {"type": "user", "message": {"content": f"<command-name>{kind}</command-name>"}}, tail[2]]
                  for kind in ("/compact", "/clear")],
                prefix + tail[1:],  # Missing the local-command caveat.
                prefix + tail[:2],  # Incomplete exit sequence.
                prefix + [tail[-1]],  # Standalone stdout is still a user turn.
                prefix + [tail[1], tail[0], tail[2]],
                prefix + [user] + tail,
                prefix + tail + [user],
                prefix + [claude("Continuing.", stop_reason="tool_use")] + tail,
                prefix + tail + [claude("Continuing.", stop_reason="tool_use")],
                prefix[:1] + [claude("Still working.")] + tail,
            ):
                with self.subTest(records=records):
                    self.assertFalse(read(records)["safe_verdict"])
            for stdout in (
                "Catch you later!",
                "<local-command-stdout>Goodbye!",  # Unclosed wrapper.
                tail[-1]["message"]["content"] + "\nContinue working.",
                tail[-1]["message"]["content"] * 2,
            ):
                with self.subTest(stdout=stdout):
                    output = {"type": "user", "message": {"content": stdout}}
                    self.assertFalse(read(prefix + tail[:2] + [output])["safe_verdict"])

    def test_claude_compaction_after_closeout_preserves_only_that_verdict(self):
        # Record shapes from an idle automatic compaction after a close-out (#2068).
        closeout = "Done.\nSafe to exit: yes"
        prefix = [{"type": "user", "message": {"content": "Close out."}}, claude(closeout)]
        compaction = [
            {"type": "system", "subtype": "compact_boundary", "content": "Conversation compacted",
             "compactMetadata": {"trigger": "auto"}},
            {"type": "user", "isCompactSummary": True, "isVisibleInTranscriptOnly": True,
             "message": {"content": "This session is being continued from a previous conversation."}},
            {"type": "attachment", "attachment": {"type": "hook_success", "hookName": "SessionStart:compact"}},
            {"type": "system", "subtype": "informational",
             "content": "Compacted while idle, before the prompt cache expired"},
        ]
        exit_tail = [
            {"type": "user", "isMeta": True, "message": {"content":
                "<local-command-caveat>local command</local-command-caveat>"}},
            {"type": "user", "message": {"content":
                "<command-name>/exit</command-name>\n"
                "<command-message>exit</command-message>\n<command-args></command-args>"}},
            {"type": "user", "message": {"content": "<local-command-stdout>Bye!</local-command-stdout>"}},
        ]
        for records in (prefix + compaction, prefix + compaction + exit_tail):
            with self.subTest(records=records):
                result = session_record.summarize(records, "claude")
                self.assertTrue(result["safe_verdict"])
                self.assertEqual(result["last_text"], closeout)
        summary_alone = compaction[1:]  # A summary record without its boundary.
        for records in (
            prefix + summary_alone,
            prefix + compaction + [{"type": "user", "message": {"content": "Continue working."}}],
            prefix + compaction + [claude("Picking the work back up.")],
            prefix + compaction + [claude("Continuing.", stop_reason="tool_use")] + exit_tail,
            prefix[:1] + [claude("Still working.")] + compaction,
        ):
            with self.subTest(records=records):
                self.assertFalse(session_record.summarize(records, "claude")["safe_verdict"])

    def test_status_recognizes_standalone_bold_final_verdict(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            for harness, records in (
                ("claude", [{"sessionId": "fixture", **claude("Done.\n**Safe to exit: yes.**")}]),
                ("codex", [{"type": "session_meta", "payload": {"id": "fixture"}},
                           event("agent_message", message="Done.\n**Safe to exit: yes.**"),
                           event("task_complete")]),
            ):
                transcript = root / f"{harness}.jsonl"
                transcript.write_text("\n".join(json.dumps(record) for record in records))
                ledger = root / "ledger.json"
                ledger.write_text(json.dumps([{"harness": harness, "session_id": "fixture",
                                               "transcript": str(transcript)}]))
                with self.subTest(harness=harness):
                    self.assertTrue(status.snapshot(ledger)[0]["safe_verdict"])

    def test_claude_turn_end_reports_background_tasks_still_running(self):
        # Record shapes from CS1812-D1: a background watcher, then "Waiting on the CI watcher".
        started = [
            {"type": "assistant", "timestamp": "2026-10-16T04:23:35Z", "message": {"content": [
                {"type": "tool_use", "id": "toolu_watch", "name": "Bash",
                 "input": {"command": "gh_pr_watch.py --pr 1963 --watch", "run_in_background": True}}]}},
            {"type": "user", "timestamp": "2026-10-16T04:23:40Z",
             "toolUseResult": {"stdout": "", "backgroundTaskId": "bosltstxv"},
             "message": {"content": [{"type": "tool_result", "tool_use_id": "toolu_watch",
                                      "content": "Command running in background with ID: bosltstxv."}]}},
            {"type": "user", "timestamp": "2026-10-16T04:23:41Z", "toolUseResult": {"taskId": "bmon"},
             "message": {"content": [{"type": "tool_result", "tool_use_id": "toolu_mon",
                                      "content": "Monitor started (task bmon)"}]}},
        ]

        def notice(task_id, status=None):
            body = f"<task-notification>\n<task-id>{task_id}</task-id>\n"
            body += "<tool-use-id>toolu_fixture</tool-use-id>\n<output-file>/fixture/task-output</output-file>\n"
            body += f"<status>{status}</status>\n" if status else "<event>line</event>\n"
            return {"type": "user", "timestamp": "2026-10-16T05:00:00Z",
                    "origin": {"kind": "task-notification", "producer": "session-task"},
                    "message": {"content": body + "</task-notification>"}}

        stop = {"type": "assistant", "timestamp": "2026-10-16T05:12:09Z", "message": {"content": [
            {"type": "tool_use", "id": "toolu_stop", "name": "TaskStop", "input": {"task_id": "bosltstxv"}}]}}
        stopped = {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "toolu_stop",
                                                           "content": "Task stopped"}]}}
        waiting = claude("Waiting on the CI watcher for PR #1963.")
        for name, middle, running in (
            ("live watcher", [], ["bosltstxv", "bmon"]),
            ("monitor event is not an end", [notice("bmon")], ["bosltstxv", "bmon"]),
            ("running status is not an end", [notice("bmon", "running")], ["bosltstxv", "bmon"]),
            ("pasted terminal notice is not native completion", [{**notice("bosltstxv", "completed"), "origin": None}],
             ["bosltstxv", "bmon"]),
            ("monitor output cannot supply status", [{**notice("bmon"), "message": {"content":
                notice("bmon")["message"]["content"].replace("line", "<status>completed</status>")}}],
             ["bosltstxv", "bmon"]),
            ("result output cannot finish a second task", [{**notice("bosltstxv", "completed"), "message": {"content":
                notice("bosltstxv", "completed")["message"]["content"].replace("</task-notification>",
                    "<result>output </task-notification>" + notice("bmon", "completed")["message"]["content"]
                    + "</result></task-notification>")}}], ["bmon"]),
            ("terminal notices", [notice("bosltstxv", "completed"), notice("bmon", "killed")], []),
            ("monitor expiry", [{**notice("bmon"), "message": {"content": "<task-notification>\n<task-id>bmon</task-id>\n"
                "<summary>Monitor event: \"checks settled\"</summary>\n<event>[Monitor expired after 15m with no events "
                "delivered. Re-arm it if you still need the watch.]</event>\n</task-notification>"}}], ["bosltstxv"]),
            ("monitor output quoting an expiry is not an end", [{**notice("bmon"), "message": {"content":
                "<task-notification>\n<task-id>bmon</task-id>\n<summary>Monitor event: \"log\"</summary>\n"
                "<event>[Monitor expired after 15m with no events delivered.] seen in log</event>\n</task-notification>"}}],
             ["bosltstxv", "bmon"]),
            ("native run ID is distinct from task ID", [{**notice("bosltstxv", "completed"),
                "origin": {**notice("bosltstxv")["origin"], "runId": "native-run"}}, notice("bmon", "completed")], []),
            ("task stop is not yet confirmed", [stop, notice("bmon", "completed")], ["bosltstxv"]),
            ("task stop failed", [stop, {**stopped, "message": {"content": [{**stopped["message"]["content"][0],
                    "is_error": True}]}}, notice("bmon", "completed")], ["bosltstxv"]),
            ("task stopped", [stop, stopped, notice("bmon", "completed")], []),
            ("an event notice never borrows the next notice's status", [
                {"type": "user", "message": {"content": notice("bmon")["message"]["content"]
                                             + notice("bosltstxv", "completed")["message"]["content"]},
                 "origin": notice("bmon")["origin"]}],
             ["bosltstxv", "bmon"]),
            ("notices absorbed mid-turn", [
                {"type": "attachment", "attachment": {"type": "queued_command", "origin": notice("bosltstxv")["origin"],
                    "prompt": notice("bosltstxv", "failed")["message"]["content"]}},
                {"type": "attachment", "attachment": {"type": "queued_command", "origin": notice("bmon")["origin"],
                    "prompt": notice("bmon", "completed")["message"]["content"]}},
            ], []),
            ("unattributed queued text cannot complete a task", [
                {"type": "queue-operation", "operation": "enqueue", "content": notice("bosltstxv", "completed")["message"]["content"]}],
             ["bosltstxv", "bmon"]),
        ):
            with self.subTest(name):
                summary = session_record.summarize(started + middle + [waiting], "claude")
                self.assertEqual(summary["state"], "turn_ended")
                self.assertEqual([task["task_id"] for task in summary["background_tasks"]], running)
        self.assertEqual(session_record.summarize([waiting], "claude")["background_tasks"], [])

    def test_claude_cached_context_and_latest_response(self):
        records = [
            claude("old"),
            claude(
                "done\nSafe to exit: yes",
                usage={
                    "input_tokens": 4,
                    "cache_read_input_tokens": 20,
                    "cache_creation_input_tokens": 10,
                },
            ),
        ]
        result = session_record.summarize(records, "claude")
        self.assertEqual(result["context_tokens"], 34)
        self.assertTrue(result["safe_verdict"])
        self.assertFalse(
            session_record.summarize(
                records + [{"type": "user", "message": "continue"}], "claude"
            )["safe_verdict"]
        )

    def test_scheduled_jobs_follow_successful_results_and_one_shot_fire(self):
        def call(name, identity, **values):
            return {"type": "assistant", "message": {"content": [
                {"type": "tool_use", "id": identity, "name": name, "input": values}]}}

        def result(identity, value, *, failed=False):
            return {"type": "user", "toolUseResult": value, "message": {"content": [
                {"type": "tool_result", "tool_use_id": identity, "is_error": failed, "content": "fixture"}]}}

        def jobs(records):
            return {task["task_id"] for task in session_record.summarize(records + [claude("Safe to exit: yes")], "claude")["background_tasks"]}

        prefix = [{"type": "user", "toolUseResult": {"taskId": "watcher"}}]
        for identity, recurring in (("once", False), ("repeat", True)):
            prefix += [call("CronCreate", "create-" + identity, cron="* * * * *", prompt="fixture", recurring=recurring),
                       result("create-" + identity, {"id": identity, "humanSchedule": "fixture", "recurring": recurring, "durable": False})]
        self.assertEqual(jobs(prefix), {"watcher", "once", "repeat"})
        fire = [{"type": "system", "subtype": "scheduled_task_fire", "taskId": "once"},
                {"type": "user", "scheduledTaskId": "once", "scheduledFireId": "fire", "turnOrigin": "scheduled"},
                {"type": "system", "subtype": "scheduled_task_fire", "taskId": "repeat"}]
        self.assertEqual(jobs(prefix + fire[:1]), {"watcher", "repeat"})
        self.assertEqual(jobs(prefix + fire[1:2]), {"watcher", "repeat"})
        self.assertEqual(jobs(prefix + fire[2:]), {"watcher", "once", "repeat"})
        self.assertEqual(jobs(prefix + fire), {"watcher", "repeat"})
        self.assertEqual(jobs(prefix + fire + prefix[1:]), {"watcher", "repeat"})
        deleting = prefix + [call("CronDelete", "delete", id="repeat")]
        self.assertEqual(jobs(deleting + [result("delete", {"id": "repeat"}, failed=True)]), {"watcher", "once", "repeat"})
        self.assertEqual(jobs(deleting + [result("delete", {"id": "different"})]), {"watcher", "once", "repeat"})
        self.assertEqual(jobs(deleting + [result("delete", {"id": "repeat"})]), {"watcher", "once"})
        listing = prefix + [call("CronList", "list")]
        self.assertEqual(jobs(listing + [result("list", {"jobs": []})]), {"watcher"})
        self.assertEqual(jobs(listing + [result("list", {"jobs": "unknown"})]), {"watcher", "once", "repeat"})
        ambiguous = result("list", {"jobs": []})
        ambiguous["message"]["content"].append({"type": "tool_result", "tool_use_id": "other", "content": "fixture"})
        self.assertEqual(jobs(listing + [ambiguous]), {"watcher", "once", "repeat"})

    def test_cron_list_reconciles_unknown_placeholder_and_finished_candidacy(self) -> None:
        records = [
            {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "create", "name": "CronCreate", "input": {}}]}},
            {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "create", "content": "replayed text"}]}},
        ]
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            transcript, ledger = root / "native.jsonl", root / "ledger.json"
            ledger.write_text(json.dumps([{"session_id": "source", "harness": "claude", "supervisor_owned": True, "transcript": "native.jsonl"}]))

            def candidate() -> dict[str, Any]:
                write_jsonl(transcript, [*records, claude("Safe to exit: yes")], sessionId="source")
                return finished_map.candidates(ledger)[0]

            before = candidate()
            self.assertFalse(before["candidate"])
            self.assertIsNone(before["closeout_request"])
            self.assertEqual([task["task_id"] for task in before["closeout_blockers"]], ["cron-create:create"])
            records += [
                {"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "list", "name": "CronList", "input": {}}]}},
                {"type": "user", "toolUseResult": {"jobs": []}, "message": {"content": [{"type": "tool_result", "tool_use_id": "list", "content": "No jobs"}]}},
            ]
            after = candidate()
            self.assertEqual(after["background_tasks"], [])
            self.assertTrue(after["candidate"])

    def test_standard_closeout_bullets_and_bold_labels(self) -> None:
        for text in ("- Safe to exit: yes", "- **Safe to exit:** yes", "* **Safe to exit: yes**"):
            with self.subTest(text=text):
                self.assertTrue(session_record.summarize([claude(text)], "claude")["safe_verdict"])
        for text in (
            "> Safe to exit: yes",
            'I quoted "Safe to exit: yes"',
            "Safe to exit: yes, if CI passes",
            "Safe to exit: conditional",
            "Safe to exit: no",
            "Safe to exit: yes — if CI passes",
            "```text\nSafe to exit: yes",
            "Safe to exit: yes\nStill doing work",
            "> - **Safe to exit:** yes",
            "- **Safe to exit:** yes, if CI passes",
        ):
            with self.subTest(text=text):
                self.assertFalse(session_record.summarize([claude(text)], "claude")["safe_verdict"])

    def test_claude_split_records_require_terminal_stop_reason(self) -> None:
        with_tool = claude("Safe to exit: yes")
        with_tool["message"]["content"].append({"type": "tool_use", "name": "Bash"})
        without_stop = claude("Safe to exit: yes")
        del without_stop["message"]["stop_reason"]
        for record in (with_tool, without_stop):
            self.assertFalse(session_record.summarize([record], "claude")["safe_verdict"])
        with tempfile.TemporaryDirectory() as folder:
            transcript = Path(folder) / "session.jsonl"
            ledger = Path(folder) / "ledger.json"
            entry = {"session_id": "fixture", "harness": "claude", "transcript": str(transcript), "supervisor_owned": True}
            ledger.write_text(json.dumps([entry]))
            for reason in ("tool_use", "max_tokens", "stop_sequence", None):
                with self.subTest(stop_reason=reason):
                    records: list[dict[str, Any]] = [{"sessionId": "fixture", **claude("Safe to exit: yes", stop_reason=reason)}]
                    transcript.write_text("\n".join(json.dumps(r) for r in records))
                    self.assertFalse(session_record.summarize(records, "claude")["at_turn_end"])
                    self.assertFalse(finished_map.candidates(ledger)[0]["candidate"])
                    records.append({**claude("", stop_reason="tool_use"), "message": {"content": [{"type": "tool_use", "name": "Bash"}]}})
                    transcript.write_text("\n".join(json.dumps(r) for r in records))
                    self.assertFalse(finished_map.candidates(ledger)[0]["candidate"])
                    transcript.write_text(json.dumps({"sessionId": entry["session_id"], **claude("Safe to exit: yes")}))
                    self.assertTrue(finished_map.candidates(ledger)[0]["candidate"])

    def test_same_line_closeout_prefaces(self):
        for text in (
            "No Director action needed. Safe to exit: yes.",
            "No Director decision needed. **Safe to exit: yes.**",
        ):
            for harness, records in (
                ("claude", [claude(text)]),
                ("codex", [event("agent_message", message=text), event("task_complete")]),
            ):
                with self.subTest(text=text, harness=harness):
                    result = session_record.summarize(records, harness)
                    self.assertTrue(result["safe_verdict"])
                    self.assertEqual(result["verdict_recognition"], "recognized")
                    self.assertEqual(result["last_text"], text)
        for text in (
            'No Director action needed. "Safe to exit: yes."',
            "> No Director action needed. Safe to exit: yes.",
            "Not No Director action needed. Safe to exit: yes.",
            "If CI passes: No Director action needed. Safe to exit: yes.",
            "No Director action needed. Safe to exit: yes for this check only.",
            "No Director decision needed. Safe to exit: yes, if CI passes.",
            "No Director action needed. Safe to exit: yes. Still working.",
            "Other final prose. Safe to exit: yes.",
        ):
            with self.subTest(text=text):
                result = session_record.summarize([claude(text)], "claude")
                self.assertFalse(result["safe_verdict"])
                self.assertEqual(result["verdict_recognition"], "unrecognized")
        self.assertEqual(session_record.summarize([claude("Working")], "claude")
                         ["verdict_recognition"], "absent")

    def test_terminal_verdict_outside_completed_fences(self):
        for text in (
            "Verified with:\n```sh\nuv run test_supervisor.py\n```\nSafe to exit: yes",
            "~~~sh\ncommand\n~~~\n**Safe to exit: yes.**",
            "````sh\n```\n`````\nSafe to exit: yes",
            "Done.\n   ~~~sh\ncommand\n   ~~~~  \nSafe to exit: yes",
            "```sh\n~~~\n```\n~~~text\nhello\n~~~\nSafe to exit: yes",
            "- ```sh\n  command\n  ```\nSafe to exit: yes",
            "Done.\n  - ```sh\n    command\n    ```\nSafe to exit: yes",
            "1. Verified with:\n    ```sh\n    command\n    ```\nSafe to exit: yes",
            "- Verified with:\n\t```sh\n\tcommand\n\t```\nSafe to exit: yes",
            "> ```sh\n> command\n> ```\nSafe to exit: yes",
        ):
            for harness, records in (
                ("claude", [claude(text)]),
                ("codex", [event("agent_message", message=text), event("task_complete")]),
            ):
                with self.subTest(text=text, harness=harness):
                    self.assertTrue(session_record.summarize(records, harness)["safe_verdict"])
        for text in (
            "```text\nSafe to exit: yes\n```",
            "~~~text\nSafe to exit: yes",
            "````text\n```\nSafe to exit: yes",
            "```sh\n~~~\nSafe to exit: yes",
            "```sh\n``` trailing text\nSafe to exit: yes",
            "```text\n    ```\nSafe to exit: yes",
            "```text\n\t```\nSafe to exit: yes",
            "- ```text\nSafe to exit: yes",
            "1. ~~~text\nSafe to exit: yes",
            "- ```sh\ncommand\n```\nSafe to exit: yes",
            "- Verified:\n  ```sh\n  command\n```\nSafe to exit: yes",
            "- Verified:\n    ```sh\n      ```\nSafe to exit: yes",
            "Output:\n    Safe to exit: yes",
            "Output:\n\tSafe to exit: yes",
            "> ```sh\n> command\n> ```\n```\nSafe to exit: yes",
            "- Outer\n  - Inner\n  ```sh\n  command\n```\nSafe to exit: yes",
            "- - Inner\n  ```sh\n  command\n```\nSafe to exit: yes",
            "Output:\n \tSafe to exit: yes",
            "```sh\ncommand\n```\n> Safe to exit: yes",
            "~~~sh\ncommand\n~~~\nNot Safe to exit: yes",
            "```sh\ncommand\n```\nSafe to exit: yes if CI passes",
            "```sh\ncommand\n```\nSafe to exit: yes for this check only",
        ):
            with self.subTest(text=text):
                self.assertFalse(session_record.summarize([claude(text)], "claude")["safe_verdict"])

    def test_memory_citation_tail_preserves_verdict_constraints(self):
        records = session_record.read_jsonl(
            Path(__file__).parent / "fixtures/codex-closeout-memory-citation.jsonl"
        )
        response = records[1]["payload"]["content"][0]["text"]
        citation = response[response.index("<oai-mem-citation>"):]
        for text in (
            "> Safe to exit: yes",
            '"Safe to exit: yes"',
            "Not Safe to exit: yes",
            "Safe to exit: no",
            "Safe to exit: yes, if CI passes",
            "If CI passes:\n  Safe to exit: yes, conditional",
            "```text\nSafe to exit: yes",
            "Safe to exit: yes\nStill doing work",
        ):
            with self.subTest(text=text):
                self.assertFalse(session_record.summarize(
                    [event("agent_message", message=text + "\n\n" + citation),
                     event("task_complete")], "codex"
                )["safe_verdict"])
        for preface in ("", "No Director action needed. ", "No Director decision needed. "):
            for suffix in (
                citation + "Still doing work",
                citation.replace("</oai-mem-citation>", ""),
                citation.replace("<oai-mem-citation>", "> <oai-mem-citation>"),
                citation + citation,
            ):
                with self.subTest(preface=preface, suffix=suffix):
                    self.assertFalse(session_record.summarize(
                        [event("agent_message", message=preface + "Safe to exit: yes\n\n" + suffix),
                         event("task_complete")], "codex"
                    )["safe_verdict"])
            for text in (preface + "Safe to exit: yes", preface + response):
                records = [event("task_started"), event("agent_message", message=text), event("task_complete")]
                with self.subTest(text=text):
                    self.assertTrue(session_record.summarize(records, "codex")["safe_verdict"])
                for tail in (event("turn_aborted"), event("task_started"),
                             event("user_message", message="continue"), event("function_call")):
                    with self.subTest(text=text, tail=tail):
                        self.assertFalse(session_record.summarize(records + [tail], "codex")["safe_verdict"])
        self.assertFalse(session_record.summarize(
            [event("agent_message", message=citation), event("task_complete")],
            "codex"
        )["safe_verdict"])

    def test_codex_response_item_text_and_usage(self):
        records = [
            event(
                "token_count",
                info={
                    "last_token_usage": {"input_tokens": 12},
                    "total_token_usage": {"total_tokens": 100},
                },
            ),
            {
                "type": "response_item",
                "payload": {
                    "type": "message",
                    "role": "assistant",
                    "content": [{"type": "output_text", "text": "Safe to exit: yes"}],
                },
            },
            event("task_complete"),
        ]
        result = session_record.summarize(records, "codex")
        self.assertTrue(result["safe_verdict"])
        self.assertEqual(result["context_tokens"], 12)
        self.assertEqual(result["total_tokens"], 100)


class LedgerTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(account_choice, "load_config", return_value={"accounts": []}))
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.enterContext(patch.object(codex_idle_watch.Path, "home", return_value=self.root))
        self.transcript = self.root / "session.jsonl"
        self.ledger = self.root / "ledger.json"
        self.entry: dict[str, Any] = {
            "session_id": "02b123-new-prefix",
            "harness": "codex",
            "transcript": "session.jsonl",
            "supervisor_owned": True,
            "pid": 123,
            "tty": "ttys001",
            "iterm_session_id": "term1",
            "handoff_url": "https://github.com/example/repo/issues/1#issuecomment-2",
        }
        self.write(
            [
                event("agent_message", message="Safe to exit: yes"),
                event("task_complete"),
            ]
        )

    def write(self, records):
        write_jsonl(self.transcript, [{"type": "session_meta", "payload": {"id": self.entry["session_id"]}}, *records])
        self.ledger.write_text(json.dumps([self.entry]))
        os.utime(self.transcript, (1000, 1000))

    def write_claude(self, records: list[dict[str, Any]]) -> None:
        self.entry["harness"] = "claude"
        write_jsonl(self.transcript, records, sessionId=self.entry["session_id"])
        self.ledger.write_text(json.dumps([self.entry]))

    def test_bad_watched_transcript_does_not_hide_healthy_session(self):
        bad = {**self.entry, "session_id": "bad", "transcript": "missing.jsonl"}
        self.ledger.write_text(json.dumps([bad, self.entry]))
        seen = {}
        notices = codex_idle_watch.poll(self.ledger, seen, 90, 1200)
        self.assertIn("error", notices[0])
        self.assertEqual(notices[1]["turn_end"], "task_complete")
        self.assertEqual(codex_idle_watch.poll(self.ledger, seen, 90, 1200), [])

    def test_malformed_nested_transcripts_are_isolated(self):
        bad_path = self.root / "bad.jsonl"
        for malformed in (
            {"type": "event_msg", "payload": ["unexpected"]},
            {"type": "event_msg", "payload": []},
            {"type": "event_msg", "payload": {"type": []}},
            {"type": "assistant", "message": "unexpected"},
            {"type": "assistant", "message": {"content": ["unexpected"]}},
            {"type": "assistant", "message": {"content": [{"text": []}]}},
            {"type": "assistant", "message": {"usage": []}},
            {"type": "event_msg", "payload": {"type": "token_count", "info": []}},
            {"type": "event_msg", "payload": {"type": "token_count", "info": {
                "last_token_usage": ["unexpected"]}}},
            {"type": "event_msg", "payload": {"type": "agent_message", "message": []}},
            {"type": "session_meta", "payload": {"id": []}},
            {"type": "assistant", "sessionId": []},
        ):
            with self.subTest(malformed=malformed):
                bad_path.write_text("\n".join(json.dumps(r) for r in (
                    {"type": "session_meta", "payload": {"id": "bad"}}, malformed,
                    event("agent_message", message="Safe to exit: yes"),
                    event("task_complete"))) + "\n")
                bad = {**self.entry, "session_id": "bad", "transcript": "bad.jsonl"}
                self.ledger.write_text(json.dumps([bad, self.entry]))
                for consumer in (status.snapshot, finished_map.candidates,
                                 lambda ledger: codex_idle_watch.poll(ledger, {}, 90, 1200)):
                    results = consumer(self.ledger)
                    self.assertIn("error", results[0])
                    self.assertFalse(results[0].get("safe_verdict", False))
                    self.assertFalse(results[0].get("candidate", False))
                    self.assertEqual(results[1]["session_id"], self.entry["session_id"])
                    self.assertEqual(results[1]["turn_end"], "task_complete")

    def test_inventory_before_first_launch_is_empty_without_creating_a_ledger(self) -> None:
        self.ledger.unlink()
        for consumer in (session_record.load_ledger, iterm_tab.read_launch_ledger, status.snapshot, finished_map.candidates,
                         lambda ledger: codex_idle_watch.poll(ledger, {}, 90, 1200)):
            with self.subTest(consumer=consumer):
                self.assertEqual(consumer(self.ledger), [])
                self.assertFalse(self.ledger.exists())
        with self.assertRaises(finished_map.SessionAbsent):
            finished_map.candidates(self.ledger, self.entry["session_id"])
        with self.assertRaises(ValueError):
            session_record.terminal_entry(self.ledger, "iterm_session_id", "term1")
        state = self.root / "empty-state.json"
        for _ in range(2):
            result = compact_check.check(self.ledger, state)
            self.assertTrue(result["coverage"]["complete"])
            self.assertEqual(result["sessions"], [])
            self.assertFalse(self.ledger.exists())

    def test_unreadable_ledger_does_not_become_an_empty_inventory(self) -> None:
        with patch.object(Path, "read_text", side_effect=PermissionError("fixture denied")), self.assertRaises(PermissionError):
            session_record.load_ledger(self.ledger)
        self.ledger.write_text(json.dumps({"sessions": [self.entry]}))
        for consumer in (status.snapshot, finished_map.candidates, lambda ledger: codex_idle_watch.poll(ledger, {}, 90, 1200)):
            with self.assertRaises(TypeError):
                consumer(self.ledger)
        self.ledger.unlink()
        self.ledger.symlink_to(self.root / "missing-target")
        missing = self.root / "unavailable" / "ledger.json"
        for target in (self.ledger, missing):
            for reader in (session_record.load_ledger, iterm_tab.read_launch_ledger):
                with self.subTest(target=target, reader=reader), self.assertRaises(FileNotFoundError):
                    reader(target)

    def test_missing_previously_observed_ledger_preserves_session_changes(self) -> None:
        state = self.root / "state.json"
        compact_check.check(self.ledger, state)
        previous = state.read_bytes()
        self.ledger.unlink()
        with self.assertRaises(FileNotFoundError):
            compact_check.check(self.ledger, state)
        self.assertEqual(state.read_bytes(), previous)

    def test_watch_mixed_ledger_reports_skips_and_keeps_codex_notices(self):
        others = [{"session_id": "gemini", "harness": "agy"},
                  {"session_id": "claude-tmux", "harness": "claude", "backend": "tmux"}]
        for other in others:
            with self.subTest(other=other):
                self.ledger.write_text(json.dumps([other, self.entry]))
                seen = {}
                results = codex_idle_watch.poll(self.ledger, seen, 90, 1200)
                skipped = next(r for r in results if r["session_id"] == other["session_id"])
                self.assertTrue(skipped["skipped"])
                self.assertIn("reason", skipped)
                self.assertIsNone(skipped["clean"])
                notice = next(r for r in results if r["session_id"] == self.entry["session_id"])
                self.assertEqual(notice["turn_end"], "task_complete")
                self.assertEqual(codex_idle_watch.poll(self.ledger, seen, 90, 1200), [])
        self.ledger.write_text(json.dumps([*others, self.entry]))
        results = codex_idle_watch.poll(self.ledger, {}, 90, 1200)
        self.assertEqual(len(results), len(others) + 1)
        # Shared readers that decide completion/closure retain strict validation.
        with self.assertRaises(ValueError):
            session_record.load_ledger(self.ledger)

    def test_watch_still_validates_selected_codex_entries(self):
        for bad in ({"harness": "codex", "session_id": "missing-transcript"},
                    {**self.entry, "session_id": ""}, self.entry):
            with self.subTest(bad=bad):
                self.ledger.write_text(json.dumps([
                    {"harness": "agy", "session_id": "gemini"}, bad, self.entry]))
                with self.assertRaises(ValueError):
                    codex_idle_watch.poll(self.ledger, {}, 90, 1200)

    def test_native_agent_message_without_message_field_stays_readable(self):
        self.write([event("reasoning", content=None), event("token_count", info=None),
                    event("token_count", info={"last_token_usage": None, "total_token_usage": None}),
                    event("agent_message", content=[{"type": "text", "text": "done"}]),
                    event("task_complete")])
        result = status.snapshot(self.ledger)[0]
        self.assertNotIn("error", result)
        self.assertFalse(result["safe_verdict"])

    def test_unknown_account_transcript_is_invalid_input_in_normalizer_and_loader(self):
        entry = {**self.entry, "transcript": "~q526-absent-account/rollout.jsonl"}
        self.ledger.write_text(json.dumps([entry]))
        before = self.ledger.read_bytes()
        for normalize in (lambda: session_record.normalize_ledger_entry(self.ledger, entry),
                          lambda: session_record.load_ledger(self.ledger)):
            with self.subTest(consumer=normalize), patch("pwd.getpwnam", side_effect=KeyError("fixture account absent")):
                with self.assertRaises(ValueError):
                    normalize()
                self.assertEqual(self.ledger.read_bytes(), before)

    def test_relative_path_and_duplicate_identity(self) -> None:
        self.entry["tty"] = "/dev/ttys001"
        self.ledger.write_text(json.dumps([self.entry]))
        loaded = session_record.load_ledger(self.ledger)[0]
        self.assertEqual(loaded["transcript"], str(self.transcript.resolve()))
        self.assertEqual(loaded["tty"], "ttys001")
        self.ledger.write_text(json.dumps([self.entry, self.entry]))
        with self.assertRaises(ValueError):
            session_record.load_ledger(self.ledger)

    def test_owned_candidate_and_director_session(self) -> None:
        self.assertTrue(finished_map.candidates(self.ledger)[0]["candidate"])
        for change in ({"supervisor_owned": False}, {"session_id": "another-thread"}):
            with self.subTest(change=change):
                self.ledger.write_text(json.dumps([{**self.entry, **change}]))
                self.assertFalse(finished_map.candidates(self.ledger)[0]["candidate"])
        self.ledger.write_text(json.dumps([self.entry]))
        self.transcript.write_text("{unfinished")
        self.assertIn("error", status.snapshot(self.ledger)[0])
        self.assertFalse(finished_map.candidates(self.ledger)[0]["candidate"])
        self.assertIn("error", codex_idle_watch.poll(self.ledger, {}, 90, 1200)[0])

    def test_lead_metrics_use_own_transcript_and_preserve_unreadable_leads(self) -> None:
        self.entry["worker_cap"] = 3
        for harness in ("codex", "claude"):
            with self.subTest(harness=harness):
                started = "2026-10-03T00:00:00Z"
                compacted = "2026-10-03T02:00:00Z"
                if harness == "codex":
                    self.entry["harness"] = harness
                    self.write([event("task_started"), {"type": "compacted", "timestamp": compacted},
                                event("agent_message", message="mentions compacted but is not a boundary")])
                else:
                    self.write_claude([claude("working"), {"type": "system", "subtype": "compact_boundary", "timestamp": compacted},
                                       {"type": "user", "isCompactSummary": True, "timestamp": compacted,
                                        "message": {"content": "summary"}}])
                records = session_record.read_jsonl(self.transcript)
                records[0]["timestamp"] = started
                write_jsonl(self.transcript, records)
                row = compact_check.report(self.ledger)["sessions"][0]
                self.assertEqual(row["lead"], {"started_at": started, "compactions": [compacted]})
                self.transcript.unlink()
                row = compact_check.report(self.ledger)["sessions"][0]
                self.assertIn("lead", row)
                self.assertIsNone(row["lead"])
                self.assertIn("error", row)

    def test_compact_checks_keep_action_and_coverage_without_response_contents(self) -> None:
        state = self.root / "check.json"
        with patch_attr(compact_check, "session_status", wraps=session_record.session_status) as read:
            report = compact_check.check(self.ledger, state)
        self.assertEqual(read.call_count, 1)
        self.assertTrue(report["coverage"]["complete"])
        self.assertEqual(report["sessions"][0]["action"], finished_map.candidates(self.ledger)[0]["closeout_request"]["action"])
        self.assertNotIn("last_text", json.dumps(report))
        self.assertNotIn("lead", report["sessions"][0])
        self.assertTrue(compact_check.check(self.ledger, state)["sessions"])
        self.write([event("task_started", turn_id="working")])
        self.assertTrue(compact_check.check(self.ledger, state)["sessions"])
        self.assertEqual(compact_check.check(self.ledger, state)["sessions"], [])
        capacity = self.root / "capacity.json"
        capacity.write_text(json.dumps({self.entry["session_id"]: {
            "attempts": 1, "last_attempt": 0, "phase": "pending", "target": [str(self.transcript.resolve()), ""]}}))
        for _ in range(2):
            report = compact_check.check(self.ledger, state, capacity)
            self.assertTrue(report["sessions"])
            self.assertTrue(report["sessions"][0]["action"])
        self.transcript.unlink()
        for _ in range(2):
            report = compact_check.check(self.ledger, state)
            self.assertFalse(report["coverage"]["complete"])
            self.assertIn("error", report["sessions"][0])
        self.assertNotIn("Safe to exit", state.read_text())

    def test_watch_dedup_resume_and_abort_notice(self):
        seen = {}
        self.write([event("agent_message", message="Waiting for the next step."),
                    event("task_complete")])
        self.assertEqual(codex_idle_watch.poll(self.ledger, seen, 90, 1050), [])
        notice = codex_idle_watch.poll(self.ledger, seen, 90, 1200)
        self.assertEqual(notice[0]["session_id"], self.entry["session_id"])
        self.assertIsNone(notice[0]["clean"])
        self.assertIsNone(notice[0]["closeout_request"])
        self.assertEqual(codex_idle_watch.poll(self.ledger, seen, 90, 1200), [])
        self.write([event("task_complete"), event("task_started")])
        self.assertEqual(codex_idle_watch.poll(self.ledger, seen, 90, 1200), [])
        self.write([event("task_started"), event("turn_aborted")])
        self.assertEqual(
            codex_idle_watch.poll(self.ledger, {}, 90, 1200)[0]["turn_end"],
            "turn_aborted",
        )

    def test_finished_notice_routes_immediately_without_idle_delay(self):
        seen = {}
        notices = codex_idle_watch.poll(self.ledger, seen, 90, 1001)
        self.assertEqual(len(notices), 1)
        notice = notices[0]
        request = notice["closeout_request"]
        self.assertEqual(request, finished_map.candidates(self.ledger)[0]["closeout_request"])
        self.assertEqual(request["session_id"], self.entry["session_id"])
        self.assertEqual(request["handoff_url"], self.entry["handoff_url"])
        self.assertEqual(request.get("verdict_at"), finished_map.candidates(self.ledger)[0]["timestamp"])
        self.assertIsNone(notice["clean"])
        self.assertEqual(codex_idle_watch.poll(self.ledger, seen, 90, 1002), [])
        # The notice is historical evidence: fresh verification must reject new work.
        self.write([event("agent_message", message="Safe to exit: yes"),
                    event("task_complete"), event("task_started")])
        self.assertFalse(finished_map.candidates(self.ledger)[0]["candidate"])
        self.assertEqual(codex_idle_watch.poll(self.ledger, seen, 90, 1200), [])

    def test_closeout_metadata_does_not_repeat_request_but_later_verdict_does(self) -> None:
        seen: dict[str, Any] = {}
        self.assertEqual(len(codex_idle_watch.poll(self.ledger, seen, 90, 1001)), 1)
        with self.transcript.open("a") as stream:
            stream.write(json.dumps(event("token_count", info={"total_token_usage": {"total_tokens": 99}})) + "\n")
        os.utime(self.transcript, (1002, 1002))
        self.assertEqual(codex_idle_watch.poll(self.ledger, seen, 90, 1003), [])
        with self.transcript.open("a") as stream:
            for record in [event("task_started"), event("agent_message", message="Safe to exit: yes"),
                           {**event("task_complete"), "timestamp": "2026-10-03T00:01:00Z"}]:
                stream.write(json.dumps(record) + "\n")
        os.utime(self.transcript, (1004, 1004))
        self.assertEqual(len(codex_idle_watch.poll(self.ledger, seen, 90, 1005)), 1)
        self.write([event("task_started")])
        self.assertEqual(codex_idle_watch.poll(self.ledger, seen, 90, 1006), [])
        self.write([event("agent_message", message="Safe to exit: yes"),
                    {**event("task_complete"), "timestamp": "2026-10-03T00:01:00Z"}])
        self.assertEqual(len(codex_idle_watch.poll(self.ledger, seen, 90, 1007)), 1)

    def test_early_closeout_requires_owned_completed_unqualified_response(self):
        for text, tail, owned in (
            ("Safe to exit: yes", "task_complete", False),
            ("Still working.", "task_complete", True),
            ('"Safe to exit: yes"', "task_complete", True),
            ("Safe to exit: yes, when CI passes", "task_complete", True),
            ("Safe to exit: yes", "turn_aborted", True),
            ("Safe to exit: yes", "task_started", True),
        ):
            with self.subTest(text=text, tail=tail, owned=owned):
                self.entry["supervisor_owned"] = owned
                self.write([event("agent_message", message=text), event(tail)])
                self.assertEqual(codex_idle_watch.poll(self.ledger, {}, 90, 1001), [])
                self.assertIsNone(finished_map.candidates(self.ledger)[0].get("closeout_request"))

    def test_notice_rechecks_changed_ledger_ownership(self):
        seen = {}
        self.entry["supervisor_owned"] = False
        self.ledger.write_text(json.dumps([self.entry]))
        self.assertIsNone(codex_idle_watch.poll(self.ledger, seen, 90, 1200)[0].get("closeout_request"))
        self.entry["supervisor_owned"] = True
        self.ledger.write_text(json.dumps([self.entry]))
        notices = codex_idle_watch.poll(self.ledger, seen, 90, 1201)
        self.assertEqual(len(notices), 1)
        self.assertIsNotNone(notices[0]["closeout_request"])

    def watch_args(self, **overrides) -> SimpleNamespace:
        return SimpleNamespace(**{
            "ledger": self.ledger, "idle_seconds": 90, "interval": 45, "deadline_seconds": 1800,
            "once": False, "capacity_state": None, "resume_capacity": False, "harness": "codex",
            "delivered_state": self.root / "delivered.json", **overrides})

    def test_watch_exits_on_closeout_request_so_background_caller_wakes(self):
        self.write([event("agent_message", message="Still working."), event("task_started")])
        sleeps = []

        def worker_finishes_between_polls(seconds: float) -> None:
            sleeps.append(seconds)
            self.assertEqual(len(sleeps), 1, "watch kept polling after a closeout request")
            self.write([event("agent_message", message="Safe to exit: yes"), event("task_complete")])

        output = io.StringIO()
        with patch.object(codex_idle_watch.time, "sleep", side_effect=worker_finishes_between_polls), \
                contextlib.redirect_stdout(output):
            self.assertEqual(codex_idle_watch.watch(self.watch_args(), None), 0)
        notices = [json.loads(line) for line in output.getvalue().splitlines()]
        self.assertEqual(notices[-1]["closeout_request"]["session_id"], self.entry["session_id"])

    def persistent_args(self, **overrides: Any) -> SimpleNamespace:
        identity = "11111111-2222-4333-8444-555555555555"
        home = self.root / "recipient"
        transcript = home / "sessions" / f"{identity}.jsonl"
        transcript.parent.mkdir(parents=True, exist_ok=True)
        transcript.write_text(self.transcript.read_text().replace(self.entry["session_id"], identity))
        self.recipient = {"role": "supervisor", "session_id": identity, "harness": "codex",
                          "transcript": str(transcript), "codex_home": str(home)}
        config = self.root / "services.json"
        config.write_text(json.dumps({"uv": sys.executable, "supervisor": self.recipient,
            "services": {name: {"argv": [sys.executable], "cwd": str(self.root), "restart_seconds": 1}
                         for name in services.SERVICES}}))
        return self.watch_args(persistent=True, notify_config=config, **overrides)

    def test_persistent_watch_notifies_immediately_and_keeps_its_watermark_across_restarts(self) -> None:
        import review_notifications
        args = self.persistent_args(deadline_seconds=180)
        sleeps = []
        with patch.object(review_notifications, "send") as notify:
            for _ in range(2):
                clock = iter(range(0, 10_000, 45))
                with patch.object(codex_idle_watch.time, "monotonic", side_effect=lambda c=clock: next(c)), \
                        patch.object(codex_idle_watch.time, "sleep", side_effect=sleeps.append), \
                        contextlib.redirect_stdout(io.StringIO()):
                    self.assertEqual(codex_idle_watch.watch(args, None), 0)
                self.assertEqual(notify.call_count, 1)
            self.assertGreater(len(sleeps), 1)
        self.assertEqual(notify.call_args.args[0]["session_id"], self.recipient["session_id"])

    def test_uncertain_notification_retains_exact_recipient_and_never_replays(self) -> None:
        import review_notifications
        args = self.persistent_args(once=True)
        with patch.object(review_notifications, "send", side_effect=TimeoutError("unknown delivery")) as notify, \
                contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(codex_idle_watch.watch(args, None), 1)
            config = json.loads(args.notify_config.read_text())
            config["supervisor"]["session_id"] = "11111111-2222-4333-8444-555555555556"
            args.notify_config.write_text(json.dumps(config))
            self.assertEqual(codex_idle_watch.watch(args, None), 0)
            self.assertEqual(notify.call_count, 1)
        state = codex_idle_watch.load_delivered(args.delivered_state)
        attempt = next(json.loads(value.removeprefix(codex_idle_watch.ATTEMPT_NOTIFICATION))
                       for value in state if value.startswith(codex_idle_watch.ATTEMPT_NOTIFICATION))
        self.assertEqual(attempt["recipient"], self.recipient)
        self.assertIn(json.dumps(attempt["notice"], sort_keys=True), state)
        args = self.persistent_args(once=True)
        args.delivered_state.unlink()
        with patch.object(review_notifications, "send", side_effect=PermissionError("denied")) as notify, \
                contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(codex_idle_watch.watch(args, None), 1)
            self.assertEqual(codex_idle_watch.watch(args, None), 0)
        self.assertEqual(notify.call_count, 1)

    def test_certainly_unsent_busy_recipient_is_rechecked_without_spending_delivery(self) -> None:
        import review_notifications
        other_transcript = self.root / "other.jsonl"
        write_jsonl(other_transcript, [{"type": "session_meta", "payload": {"id": "other-worker"}},
                                       event("agent_message", message="Still working."), event("task_complete")])
        os.utime(other_transcript, (1000, 1000))
        self.ledger.write_text(json.dumps([self.entry, {**self.entry, "session_id": "other-worker", "transcript": str(other_transcript)}]))
        args = self.persistent_args(deadline_seconds=180)
        clock = iter(range(0, 10_000, 45))
        output = io.StringIO()
        with patch.object(review_notifications, "send", side_effect=[
                review_notifications.NotSent("recipient busy", needs_attention=False), None]) as notify, \
                patch.object(codex_idle_watch.time, "monotonic", side_effect=lambda: next(clock)), \
                patch.object(codex_idle_watch.time, "sleep"), contextlib.redirect_stdout(output):
            self.assertEqual(codex_idle_watch.watch(args, None), 0)
        self.assertEqual(notify.call_count, 2)
        self.assertEqual(sum(json.loads(line).get("session_id") == "other-worker" for line in output.getvalue().splitlines()), 1)
        self.assertFalse(any(value.startswith(codex_idle_watch.ATTEMPT_NOTIFICATION)
                             for value in codex_idle_watch.load_delivered(args.delivered_state)))

    def test_notification_rechecks_exact_candidate_before_any_send(self) -> None:
        import review_notifications
        args = self.persistent_args(once=True)
        candidates = finished_map.candidates

        def remove_worker(ledger: Path, session_id: str) -> list[dict[str, Any]]:
            ledger.write_text("[]")
            return candidates(ledger, session_id)

        for side_effect in (lambda _l, _s: [{"closeout_request": None}], remove_worker):
            self.ledger.write_text(json.dumps([self.entry]))
            with (self.subTest(side_effect=side_effect),
                  patch_attr(finished_map, "candidates", side_effect=side_effect),
                  patch.object(review_notifications, "send") as notify,
                  contextlib.redirect_stdout(io.StringIO())):
                self.assertEqual(codex_idle_watch.watch(args, None), 0)
            notify.assert_not_called()
            self.assertFalse(args.delivered_state.exists())

    def test_changing_candidate_transcript_is_rechecked_without_stopping_service(self) -> None:
        import review_notifications
        args = self.persistent_args(deadline_seconds=180)
        read = session_record.read_jsonl
        calls = 0

        def append_during_recheck(path: Path) -> list[dict[str, Any]]:
            nonlocal calls
            records = read(path)
            calls += 1
            if calls == 2:
                with path.open("a") as stream:
                    stream.write("\n")
            return records

        clock = iter(range(0, 10_000, 45))
        with patch.object(session_record, "read_jsonl", side_effect=append_during_recheck), \
                patch.object(review_notifications, "send") as notify, \
                patch.object(codex_idle_watch.time, "monotonic", side_effect=lambda: next(clock)), \
                patch.object(codex_idle_watch.time, "sleep"), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(codex_idle_watch.watch(args, None), 0)
        self.assertEqual(notify.call_count, 1)

    def test_loaded_watch_rereads_current_supervisor_after_takeover(self) -> None:
        import review_notifications
        args = self.persistent_args(deadline_seconds=180)
        original = self.recipient["session_id"]
        successor = "11111111-2222-4333-8444-555555555556"
        changed = False

        def takeover(_delay: float) -> None:
            nonlocal changed
            if changed:
                return
            changed = True
            config = json.loads(args.notify_config.read_text())
            transcript = Path(config["supervisor"]["transcript"])
            successor_path = transcript.with_name(f"{successor}.jsonl")
            successor_path.write_text(transcript.read_text().replace(original, successor))
            config["supervisor"].update(session_id=successor, transcript=str(successor_path))
            args.notify_config.write_text(json.dumps(config))
            self.write([event("agent_message", message="Safe to exit: yes"),
                        {**event("task_complete"), "timestamp": "2026-10-03T00:05:00Z"}])

        clock = iter(range(0, 10_000, 45))
        with patch.object(review_notifications, "send") as notify, \
                patch.object(codex_idle_watch.time, "monotonic", side_effect=lambda: next(clock)), \
                patch.object(codex_idle_watch.time, "sleep", side_effect=takeover), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(codex_idle_watch.watch(args, None), 0)
        self.assertEqual([call.args[0]["session_id"] for call in notify.call_args_list], [original, successor])

    def test_supervisor_recipient_cannot_be_watched_as_a_worker(self) -> None:
        args = self.persistent_args()
        self.ledger.write_text(json.dumps([self.entry, self.recipient]))
        with self.assertRaises(ValueError):
            codex_idle_watch.notification_recipient(args)

    def test_persistent_watch_sigterm_exits_cleanly_without_a_pending_send(self) -> None:
        self.write([event("agent_message", message="Working."), event("task_started")])
        args = self.persistent_args()
        command = [sys.executable, str(Path(__file__).with_name("codex_idle_watch.py")), "--ledger", str(self.ledger), "--delivered-state",
                   str(args.delivered_state), "--persistent", "--notify-config", str(args.notify_config)]
        child = subprocess.Popen(command, env={**os.environ, "HOME": str(self.root), "CODE_HOME": str(self.root),
                                 "CODEX_HOME": str(self.root)}, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        try:
            deadline = time.monotonic() + 5
            lock = args.delivered_state.with_name(args.delivered_state.name + ".lock")
            while not lock.exists() and child.poll() is None and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertTrue(lock.exists())
            child.send_signal(signal.SIGTERM)
            _, stderr = child.communicate(timeout=5)
            self.assertEqual(child.returncode, 0, stderr)
        finally:
            if child.poll() is None:
                child.kill()
                child.communicate()

    def run_watch_to_deadline(self) -> tuple[int, list[float], list[dict]]:
        clock = iter(range(0, 10_000, 45))
        sleeps = []
        output = io.StringIO()
        with patch.object(codex_idle_watch.time, "monotonic", side_effect=lambda: next(clock)), \
                patch.object(codex_idle_watch.time, "sleep", side_effect=sleeps.append), \
                contextlib.redirect_stdout(output):
            result = codex_idle_watch.watch(self.watch_args(deadline_seconds=180), None)
        return result, sleeps, [json.loads(line) for line in output.getvalue().splitlines()]

    def test_watch_wakes_once_per_closeout_request_across_rearms(self):
        result, sleeps, notices = self.run_watch_to_deadline()
        self.assertEqual((result, sleeps), (0, []))
        self.assertIsNotNone(notices[0]["closeout_request"])
        result, sleeps, notices = self.run_watch_to_deadline()
        self.assertEqual(result, 0)
        self.assertGreater(len(sleeps), 1)
        self.assertEqual(len(notices), 1)
        self.write([event("agent_message", message="Safe to exit: yes"),
                    {**event("task_complete"), "timestamp": "2026-10-03T00:05:00Z"}])
        _, sleeps, _ = self.run_watch_to_deadline()
        self.assertEqual(sleeps, [])

    def test_watch_selects_claude_sessions_for_closeout(self):
        self.write_claude([claude("Safe to exit: yes")])
        self.assertTrue(codex_idle_watch.poll(self.ledger, {}, 90, 1001)[0]["skipped"])
        notice = codex_idle_watch.poll(self.ledger, {}, 90, 1001, harness="claude")[0]
        self.assertEqual(notice["closeout_request"]["harness"], "claude")

    def test_claude_native_notice_uses_exact_session_and_shared_route(self):
        self.write_claude([claude("Safe to exit: yes")])
        command = [sys.executable, str(Path(finished_map.__file__)),
                   "--ledger", str(self.ledger), "--session-id", self.entry["session_id"]]
        result = subprocess.run(command, capture_output=True, text=True, check=True)
        candidate = json.loads(result.stdout)[0]
        self.assertTrue(candidate["candidate"])
        self.assertEqual(candidate["closeout_request"]["harness"], self.entry["harness"])
        # A native idle notice arriving after a new user turn is no longer finish evidence.
        with self.transcript.open("a") as stream:
            stream.write(json.dumps({"type": "user", "sessionId": self.entry["session_id"],
                                     "message": {"content": "Continue working."}}) + "\n")
        self.assertIsNone(finished_map.candidates(self.ledger, self.entry["session_id"])[0]["closeout_request"])
        with self.assertRaises(subprocess.CalledProcessError) as ctx:
            subprocess.run(command[:-1] + ["other-session"], capture_output=True, text=True, check=True)
        self.assertIn("error", json.loads(ctx.exception.stdout))

    def test_claude_closeout_with_live_background_task_stays_open(self):
        self.write_claude([{"type": "user", "toolUseResult": {"taskId": "running-ci"}}, claude("Safe to exit: yes")])
        candidate = finished_map.candidates(self.ledger)[0]
        self.assertFalse(candidate["candidate"])
        self.assertIsNone(candidate["closeout_request"])
        self.assertEqual(candidate.get("closeout_blockers"), candidate["background_tasks"])
        self.assertTrue(candidate["closeout_blockers"])
        self.assertTrue(candidate["next_action"])


    def test_memory_citation_fixture_through_status_candidates_and_close(self):
        fixture = Path(__file__).parent / "fixtures/codex-closeout-memory-citation.jsonl"
        for preface in (
            "", "No Director action needed. ", "No Director decision needed. ",
            "Verified with:\n```sh\ncommand\n```\n",
            "Verified with:\n~~~sh\ncommand\n~~~\nNo Director action needed. ",
            "Verified with:\n```sh\ncommand\n```\nNo Director decision needed. ",
        ):
            with self.subTest(preface=preface):
                records = session_record.read_jsonl(fixture)
                text = records[1]["payload"]["content"][0]["text"]
                records[1]["payload"]["content"][0]["text"] = text.replace(
                    "Safe to exit: yes", preface + "Safe to exit: yes"
                )
                write_jsonl(self.transcript, records)
                result = status.snapshot(self.ledger)[0]
                self.assertTrue(result["safe_verdict"])
                self.assertIn("<oai-mem-citation>", result["last_text"])
                self.assertTrue(finished_map.candidates(self.ledger)[0]["candidate"])




class QuestionTests(unittest.TestCase):
    def test_recorded_numbered_decisions_require_exact_unambiguous_number_and_trusted_author(self) -> None:
        question = {"id": 101, "url": "https://example.test/questions/101",
                    "body": "Owner question: Q906. Continue?", "author": "bot"}
        cases = (
            ("bot", "Director decision: Q906. Chris: Q906 I agree", True),
            ("director", "**Director decision:** Q906, yes.", True),
            ("bot", "Director decision Q906: yes.", True),
            ("bot", "**Director decision Q906:** yes.", True),
            ("bot", "Director decision (Q906): yes, combined with Q905's testing path.", True),
            ("bot", "Director decision (Q906): later", False),
            ("bot", "Director decision (Q906) pending; see https://example.test/questions/101", False),
            ("bot", "Director decision (Q907): no. See https://example.test/questions/101 for Q906's comparison.", False),
            ("bot", "Director decision Q906: yes, refining Q905.", True),
            ("bot", "Director decision Q906: yes, refining Q905. https://example.test/questions/101", True),
            ("bot", "Director decision Q907: no. See https://example.test/questions/101 for Q906's comparison.", False),
            ("bot", "Director decision Q906: later", False),
            ("bot", "Director decision Q906: later\n\nQuestion: https://example.test/questions/101", False),
            ("bot", "Director decision Q906: later\r\n\r\nQuestion: https://example.test/questions/101", False),
            ("bot", "Director decision Q906: pending\nQuestion: https://example.test/questions/101", False),
            ("bot", "Director decision Q906: not yet\n\n<!-- operation -->", False),
            ("bot", "Director decision Q906 pending; continuing independent work.", False),
            ("bot", "Director decision Q906 still needed.", False),
            ("bot", "Owner decision needed: Q906 https://example.test/questions/101", False),
            ("bot", "Director decision: Q906 not yet", False),
            ("bot", "Director decision: Q906 waiting", False),
            ("outsider", "Director decision Q906: yes.", False),
            ("outsider", "Director decision: Q906, yes.", False),
            ("bot", "Q906 I agree", False),
            ("director", "Q906 I agree", False),
            ("bot", "Director decision: Q9060, yes.", False),
            ("bot", "Director decision: Q906x, yes.", False),
            ("bot", "Director decision: xQ906, yes.", False),
            ("bot", "Director decision: Q907, see Q906.", False),
            ("bot", "Director decision: Q906 and Q907, yes.", False),
            ("bot", "Director decision: Q906", False),
            ("bot", "Director decision: Q906 = later", False),
        )
        for author, body, answered in cases:
            with self.subTest(author=author, body=body):
                answer = {"author": author, "body": body, "url": "decision"}
                result = oq.questions([question, answer], "director", {"bot"}, recorded_decisions_only=True)[0]
                self.assertEqual(result["answers"], [answer["url"]] if answered else [])
        duplicates = [{**question, "id": number, "url": f"https://example.test/questions/{number}"} for number in (101, 102)]
        answer = {"author": "bot", "body": "Director decision: Q906, yes.", "url": "decision"}
        self.assertTrue(all(q["status"] == "needs_review" for q in oq.questions([*duplicates, answer], "director", {"bot"})))
        answer["body"] = f"{answer['body']} {duplicates[0]['url']}"
        self.assertEqual([q["status"] for q in oq.questions([*duplicates, answer], "director", {"bot"})], ["answered", "needs_review"])

    def test_both_spellings_preserve_answer_authority_and_question_link(self):
        for question_role in ("Director", "Owner"):
            for decision_role in ("Director", "Owner"):
                with self.subTest(question=question_role, decision=decision_role):
                    question = {
                        "id": 123,
                        "url": "https://example.test/questions/123",
                        "body": f"**{question_role} question:** proceed?",
                        "author": "bot",
                    }
                    answers = [
                        {"author": "outsider", "body": f"{decision_role} decision: yes 123", "url": "foreign"},
                        {"author": "bot", "body": f"{decision_role} decision: yes 1234", "url": "unlinked"},
                        {"author": "bot", "body": "yes 123", "url": "unrecorded"},
                        {"author": "bot", "body": "Director decision needed: see 123", "url": "needed"},
                        {"author": "bot", "body": "Director decisions still open: 123", "url": "open"},
                    ]
                    # Even the Director's linked follow-up question is not an answer.
                    answers.extend(
                        {
                            "id": comment_id,
                            "author": "director",
                            "body": f"{role} question: about 123?",
                            "url": role,
                        }
                        for comment_id, role in enumerate(("Director", "Owner"), start=124)
                    )
                    self.assertEqual(
                        oq.questions([question, *answers], "director", {"bot"})[0]["status"],
                        "needs_review",
                    )
                    for body in (
                        f"**{decision_role} decision:** yes 123",
                        f"{decision_role} decision, recorded: {question['url']}",
                        f"**{decision_role} decision** on {question['url']}: yes",
                        f"{decision_role} decision (recorded in chat): yes 123",
                    ):
                        answer = {"author": "bot", "body": body, "url": "recorded"}
                        result = oq.questions([question, *answers, answer], "director", {"bot"})[0]
                        self.assertEqual(result["answers"], ["recorded"])
                        self.assertEqual(result["status"], "answered")
                    direct = {"author": "director", "body": "yes 123", "url": "direct"}
                    self.assertEqual(
                        oq.questions([question, direct], "director", {"bot"})[0]["answers"],
                        ["direct"],
                    )

    def test_all_questions_and_only_linked_authorized_answers(self):
        q1 = {
            "id": 1,
            "url": "https://example.test/1",
            "author": "bot",
            "body": "Owner question: first?",
        }
        q2 = {
            "id": 2,
            "url": "https://example.test/2",
            "author": "bot",
            "body": "Owner question: second?",
        }
        comments = [
            q1,
            q2,
            {
                "author": "outsider",
                "body": "Owner decision https://example.test/1",
                "url": "a",
            },
            {"author": "owner", "body": "Unrelated reply", "url": "b"},
            {
                "author": "bot",
                "body": "**Owner decision** on https://example.test/2: yes",
                "url": "c",
            },
        ]
        result = oq.questions(comments, "owner", {"bot"})
        self.assertEqual([q["status"] for q in result], ["needs_review", "answered"])
        self.assertEqual(result[1]["answers"], ["c"])

    def test_complete_discussion_preserves_question_inventory(self) -> None:
        from skills.github.scripts import github_read

        with patch.object(github_read.GitHubReader, "paged_json", side_effect=github_read.GitHubReadShapeError("missing page")), \
                self.assertRaises(ValueError):
            oq.fetch("example/repo#1")
        with self.assertRaises(ValueError):
            oq.fetch("repo#1")
        comments = [{"id": 1, "html_url": "question", "user": {"login": "bot"}, "body": "Owner question: proceed?"},
                    {"id": 2, "html_url": "answer", "user": {"login": "owner"}, "body": "question yes"}]
        with patch.object(github_read.GitHubReader, "paged_json", return_value=comments):
            fetched = oq.fetch("example/repo#1")
        self.assertEqual([row["url"] for row in fetched], [row["html_url"] for row in comments])
        self.assertEqual(oq.questions(fetched, "owner", {"bot"})[0]["status"], "answered")
        for malformed in ({}, [None]):
            with patch.object(github_read.GitHubReader, "paged_json", return_value=malformed), self.assertRaises(ValueError):
                oq.fetch("example/repo#1")


NOW = datetime(2026, 10, 3, 16, tzinfo=UTC)
ACCOUNTS_TOML = """
[accounts]
snapshot_command = ["context-panel-snapshot"]
reserve = 0.05

[[accounts.account]]
name = "main"
provider = "anthropic"
context_panel_label = "Main"
env = { CLAUDE_CONFIG_DIR = "~/claude-main" }
reserve = 0.2

[[accounts.account]]
name = "spare"
provider = "anthropic"
context_panel_configuration_id = "cfg-spare"
env = { CLAUDE_CONFIG_DIR = "/accounts/spare dir" }
"""


def account_row(label, remaining, resets, state="available", cfg="cfg"):
    """resets: (five-hour, weekly) reset times, or one unlabeled window's."""
    labels = ["Claude 5-hour", "Claude weekly"] if len(resets) == 2 else ["Claude"]
    return {
        "provider": "anthropic",
        "label": label,
        "configurationID": cfg,
        "id": "anthropic-def" if cfg == "cfg-spare" else "anthropic-abc",
        "state": state,
        "remainingFraction": remaining,
        "windows": [
            {"label": name, "naturalResetAt": reset} for name, reset in zip(labels, resets)
        ],
    }


def accounts_config(text=ACCOUNTS_TOML):
    return account_choice.validate_config(
        __import__("tomllib").loads(text)["accounts"]
    )


GOOGLE_TOML = """
[accounts]
snapshot_command = ["/Applications/Context Panel.app/Contents/MacOS/Context Panel", "--account-snapshot"]

[[accounts.account]]
name = "agy-login"
provider = "google"
context_panel_label = "Gemini"
single_login = true
env = {}
"""


def google_snapshot():
    row = {**account_row("Gemini", .5, []), "provider": "google", "id": "google-abc"}
    return {"schemaVersion": 1, "accounts": [row],
            "answers": {"useNext": [{"provider": row["provider"], "accountID": row["id"]}]},
            "ranking": [{"provider": row["provider"], "launchOrder": [row["id"], row["id"]]}]}


def choose_from(rows, recommendations=None, **extra):
    snapshot = {"schemaVersion": 1, "accounts": rows}
    if recommendations is not None:
        snapshot["answers"] = {"useNext": recommendations}
    return account_choice.choose(
        "anthropic", accounts_config(), snapshot, None, now=NOW, **extra
    )


class AccountChoiceTests(unittest.TestCase):
    def test_plain_install_launches_on_existing_home_without_snapshot_or_receipt(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            home = Path(folder)
            with patch.dict(os.environ, {"CODEX_HOME": str(home / "active-codex"),
                                         "CLAUDE_CONFIG_DIR": str(home / "active-claude")}, clear=True), \
                 patch.object(Path, "home", return_value=home), \
                 patch.object(account_choice, "codex_health", return_value=Mock()), \
                 patch.object(account_choice, "read_snapshot", side_effect=AssertionError("no reader configured")):
                for provider, variable in account_choice.ACCOUNT_VARIABLES.items():
                    choice = account_choice.select(provider)
                    self.assertEqual(choice["env"][variable], os.environ[variable])
                    account_choice.prepare_launch(choice)
                    self.assertIsNone(account_choice.record_launch(choice))
                with self.assertRaises(ValueError):
                    account_choice.select("anthropic", name="unknown")

    def test_multiple_accounts_recommend_context_panel_once_without_selecting_one(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            home = Path(folder)
            (home / ".claude").mkdir()
            active = home / "active"
            active.mkdir()
            config = {"snapshot_command": None, "accounts": []}
            with patch.dict(os.environ, {"XDG_CACHE_HOME": folder, "CLAUDE_CONFIG_DIR": str(active)}, clear=True), \
                 patch.object(Path, "home", return_value=home), \
                 patch.object(account_choice, "load_config", return_value=config), \
                 contextlib.redirect_stderr(io.StringIO()) as output:
                first = account_choice.select("anthropic")
                notice = output.getvalue()
                self.assertTrue(notice)
                self.assertEqual(first["env"], {"CLAUDE_CONFIG_DIR": str(active)})
                account_choice.select_batch("anthropic", count=2)
                self.assertEqual(output.getvalue(), notice)

    def test_incomplete_context_panel_settings_do_not_become_native_login(self) -> None:
        config = account_choice.validate_config({"account": [
            {"name": "incomplete", "provider": "anthropic", "context_panel_label": "fixture", "env": {}}
        ]})
        with patch.object(account_choice, "load_config", return_value=config), self.assertRaises(ValueError):
            account_choice.select("anthropic")

    @staticmethod
    def snapshot(provider="anthropic", order=None, stale=False, age: float = 0) -> dict[str, Any]:
        rows = [account_row("main", .01, []), account_row("spare", .04, [], cfg="cfg-spare")]
        for row in rows:
            row["provider"] = provider
            row["id"] = row["id"].replace("anthropic", provider)
        order = order if order is not None else [rows[1]["id"], rows[0]["id"], rows[1]["id"]]
        return {"schemaVersion": 1, "accounts": rows,
                "answers": {"useNext": [] if stale else [{"provider": provider, "accountID": rows[1]["id"]}]},
                "ranking": [{"provider": provider, "launchOrder": order,
                             "basedOnStaleReadings": stale,
                             "readingsObservedAt": (NOW - timedelta(minutes=age)).isoformat()}]}

    def test_use_next_is_authoritative_despite_config_reserves_order_and_row_state(self):
        for provider in account_choice.ACCOUNT_VARIABLES:
            config = accounts_config()
            for account in config["accounts"]:
                account["provider"] = provider
            snapshot = self.snapshot(provider)
            snapshot["accounts"][1].update(state="limited", useLast=True)
            # The tightest (model-only) window may be empty while CP ranks the main window.
            snapshot["accounts"][1]["remainingFraction"] = 0
            choice = account_choice.choose(provider, config, snapshot, None, now=NOW)
            self.assertEqual((choice["name"], choice["source"]), ("spare", "context-panel"))
            self.assertEqual(choice["account_id"], provider + "-def")
            config["accounts"].reverse()
            self.assertEqual(account_choice.choose(provider, config, snapshot, None, now=NOW)["name"], "spare")

    def test_batch_follows_published_order_including_repeated_accounts(self):
        snapshot = self.snapshot()
        choices = account_choice.choose_batch("anthropic", accounts_config(), snapshot, None, count=3, now=NOW)
        self.assertEqual([c["name"] for c in choices], ["spare", "main", "spare"])
        with self.assertRaisesRegex(ValueError, "smaller batch"):
            account_choice.choose_batch("anthropic", accounts_config(), snapshot, None, count=4, now=NOW)

    def test_stale_list_uses_observation_age_and_refuses_at_thirty_minutes(self):
        for age in (0, 29.99):
            snapshot = self.snapshot(stale=True, age=age)
            choice = account_choice.choose("anthropic", accounts_config(), snapshot, None, now=NOW)
            self.assertEqual((choice["name"], choice["source"]), ("spare", "context-panel-stale"))
        for age in (30, 31, -1):
            with self.subTest(age=age), self.assertRaisesRegex(ValueError, "not under 30 minutes"):
                account_choice.choose("anthropic", accounts_config(), self.snapshot(stale=True, age=age), None, now=NOW)
        snapshot = self.snapshot(stale=True)
        snapshot["ranking"][0].pop("readingsObservedAt")
        with self.assertRaisesRegex(ValueError, "not under 30 minutes"):
            account_choice.choose("anthropic", accounts_config(), snapshot, None, now=NOW)

    def test_no_choice_refuses_and_reports_next_capacity_without_private_fallback(self):
        snapshot = self.snapshot(order=[])
        snapshot["answers"]["useNext"] = []
        snapshot["ranking"][0]["nextCapacityAt"] = "2026-10-04T03:00:00Z"
        ranking = snapshot["ranking"][0]
        ranking["excluded"] = [{"reason": "Fixture gate closed"}]
        ranking["entries"] = [{"reason": "Fixture chosen before"}, {"reason": "Fixture receipts pending", "canLaunch": False}]
        with self.assertRaises(ValueError) as refusal:
            account_choice.choose("anthropic", accounts_config(), snapshot, None, now=NOW)
        self.assertIn(ranking["nextCapacityAt"], str(refusal.exception))
        self.assertIn(ranking["excluded"][0]["reason"], str(refusal.exception))
        self.assertIn(ranking["entries"][1]["reason"], str(refusal.exception))
        self.assertNotIn(ranking["entries"][0]["reason"], str(refusal.exception))
        with self.assertRaisesRegex(ValueError, "snapshot unavailable.*exited 1"):
            account_choice.choose("anthropic", accounts_config(), None, "snapshot command exited 1")

    def test_ambiguous_or_unconfigured_choices_refuse_without_substitution(self):
        for change, error in (("missing", "single account row"), ("unconfigured", "single configured account"),
                              ("duplicates", "ambiguous"), ("rowduplicates", "single account row")):
            snapshot = self.snapshot()
            if change == "missing":
                snapshot["answers"]["useNext"][0]["accountID"] = "anthropic-123"
            elif change == "unconfigured":
                snapshot["accounts"][1]["configurationID"] = "unknown"
            elif change == "duplicates":
                snapshot["answers"]["useNext"] *= 2
            else:
                snapshot["accounts"].append(dict(snapshot["accounts"][1]))
            with self.subTest(change=change), self.assertRaisesRegex(ValueError, error):
                account_choice.choose("anthropic", accounts_config(), snapshot, None, now=NOW)

    def test_explicit_account_overrides_ranking_but_needs_snapshot_receipt_id(self):
        choice = account_choice.choose("anthropic", accounts_config(), self.snapshot(), None, now=NOW, name="main")
        self.assertEqual((choice["name"], choice["source"], choice["account_id"]), ("main", "named", "anthropic-abc"))
        with self.assertRaisesRegex(ValueError, "snapshot unavailable"):
            account_choice.choose("anthropic", accounts_config(), None, "reader failed", name="main")
        with self.assertRaisesRegex(ValueError, "named missing"):
            account_choice.choose("anthropic", accounts_config(), self.snapshot(), None, name="missing")

    def test_configuration_errors_and_plain_reset_lines_reported(self):
        snapshot = self.snapshot()
        snapshot["configurationErrors"] = ["multipleUseLast:anthropic"]
        snapshot["resetPrompts"] = [{"provider": "anthropic", "accountID": "anthropic-abc", "line": "Apply main's reset now"}]
        choice = choose_from(snapshot["accounts"], snapshot["answers"]["useNext"])
        self.assertEqual(choice["name"], "spare")
        choice = account_choice.choose("anthropic", accounts_config(), snapshot, None, now=NOW)
        self.assertEqual(choice["configuration_errors"], snapshot["configurationErrors"])
        self.assertEqual(choice["reset_prompts"], ["Apply main's reset now"])
        snapshot["answers"]["useNext"] = []
        with self.assertRaisesRegex(ValueError, "(?s)no anthropic choice.*multipleUseLast.*Apply main"):
            account_choice.choose("anthropic", accounts_config(), snapshot, None, now=NOW)

    @staticmethod
    def windowed(snapshot, limiting, five_hour, weekly, weekly_burn):
        row = snapshot["accounts"][1]
        row.update(remainingFraction=min(five_hour, weekly), limitingWindowLabel=limiting, windows=[
            {"id": "anthropic-5h", "label": "Claude 5-hour", "period": "fiveHour", "remainingFraction": five_hour,
             "naturalResetAt": "2026-10-03T05:00:00Z", "burn": None},
            {"id": "anthropic-1w", "label": "Claude weekly", "period": "weekly", "remainingFraction": weekly,
             "naturalResetAt": "2026-10-09T00:00:00Z",
             "burn": {"unitsPerHour": weekly_burn, "observedDurationHours": 12, "sampleCount": 8},
             "recentBurn": {"unitsPerHour": 0.0, "observedDurationHours": 2, "sampleCount": 24}}])
        return snapshot

    def test_preview_selects_small_result_or_published_pace_and_keeps_actionable_notices(self) -> None:
        snapshot = self.snapshot()
        row = snapshot["accounts"][1]
        rank = snapshot["ranking"][0]
        rank.update(targetPointsPerHour=2.5, entries=[
            {"accountID": snapshot["accounts"][0]["id"], "targetPointsPerHour": 2.5},
            {"accountID": row["id"], "reason": "Expiring credits", "notes": ["Extra work needed"], "targetPointsPerHour": 0}])
        snapshot["providers"] = [{"provider": row["provider"], "unusedAtPace": {"line": "Add work"}}]
        choice = account_choice.choose(row["provider"], accounts_config(), snapshot, None, now=NOW)
        with patch.object(account_choice, "select_batch", return_value=[choice]):
            def preview(*options: str) -> dict:
                with patch.object(sys, "argv", ["chooser", "--provider", row["provider"], *options]), contextlib.redirect_stdout(io.StringIO()) as out:
                    account_choice.main()
                return json.loads(out.getvalue())
            self.assertEqual(preview(), {"name": choice["name"], "provider": row["provider"]})
            self.assertEqual(preview("--pace")["account_weekly_points_per_hour"], rank["entries"][1]["targetPointsPerHour"])
            self.assertEqual(preview("--pace")["provider_weekly_points_per_hour"], rank["targetPointsPerHour"])
            self.assertEqual(preview("--details")["ranking_entry"]["reason"], rank["entries"][1]["reason"])
            choice["reset_prompts"] = ["Apply fixture reset now"]
            self.assertEqual(preview()["notify_director"], choice["reset_prompts"])

    def test_pace_preview_shows_the_quota_note_and_record_launch_records_each_choice(self) -> None:
        snapshot = self.snapshot()
        snapshot["answers"]["quotaNote"] = {"signature": "s1", "full": "Quota guide", "brief": "All on pace."}
        choice = account_choice.choose("anthropic", accounts_config(), snapshot, None, now=NOW)
        recorded = []
        with patch.object(account_choice, "select_batch", return_value=[choice]), \
                patch.object(account_choice, "record_launch", side_effect=recorded.append), \
                patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": "", "CODEX_THREAD_ID": "", "CODEX_SESSION_ID": ""}):
            def preview(*options: str) -> dict:
                with patch.object(sys, "argv", ["chooser", "--provider", "anthropic", *options]), contextlib.redirect_stdout(io.StringIO()) as out:
                    account_choice.main()
                return json.loads(out.getvalue())
            self.assertEqual(preview("--pace")["quota"], "Quota guide")
            self.assertNotIn("quota", preview())
            self.assertEqual(recorded, [])
            self.assertIn("launch_receipt", preview("--record-launch"))
            self.assertEqual(recorded, [choice])
        with patch.object(account_choice, "select_batch", return_value=[choice, choice]), \
                patch.object(account_choice, "record_launch", side_effect=recorded.append), \
                patch.object(sys, "argv", ["chooser", "--provider", "anthropic", "--count", "2", "--record-launch"]), \
                contextlib.redirect_stdout(io.StringIO()), self.assertRaises(SystemExit):
            account_choice.main()
        self.assertEqual(recorded, [choice])

    def test_named_preview_can_read_an_account_when_the_ranking_is_unusable(self) -> None:
        snapshot = self.snapshot()
        snapshot["ranking"] *= 2
        choice = account_choice.choose("anthropic", accounts_config(), snapshot, None, now=NOW, name="spare")
        self.assertEqual(choice["name"], "spare")
        self.assertIsNone(choice["ranking_entry"])
        with self.assertRaises(ValueError):
            account_choice.choose("anthropic", accounts_config(), snapshot, None, now=NOW)

    def test_registered_launch_returns_handles_and_actionable_view_problem(self) -> None:
        choice = account_choice.choose("anthropic", accounts_config(), self.snapshot(), None, now=NOW)
        receipt: dict[str, Any] = {"session_id": "terminal", "native_session_id": "worker", "ledger_recorded": True,
                                   "account": account_choice.public(choice), "view": {"status": "unavailable", "reason": "fixture failure"}}
        with contextlib.redirect_stdout(io.StringIO()) as out:
            iterm_tab.print_terminal_result(argparse.Namespace(command="new", details=False), receipt)
        result = json.loads(out.getvalue())
        self.assertEqual(result["session_id"], receipt["session_id"])
        self.assertEqual(result["native_session_id"], receipt["native_session_id"])
        self.assertEqual(result["view"], receipt["view"])
        self.assertNotIn("window_capacity", result["account"])
        self.assertIn("window_capacity", receipt["account"])

    def test_compact_launch_relays_only_the_selected_accounts_changed_prompt_note(self) -> None:
        snapshot = self.snapshot("openai")
        main, spare = snapshot["accounts"]
        note = "spare is getting a different Codex prompt for Sol 6.2. Watch its first turn."
        other_entry = {"accountID": main["id"], "notes": [note.replace("spare", "main")]}
        config = accounts_config(ACCOUNTS_TOML.replace("anthropic", "openai").replace("CLAUDE_CONFIG_DIR", "CODEX_HOME"))
        args = argparse.Namespace(command="new", details=False)
        for prompt_status, notes, expected_notes in (
            ("usual", {"notes": ["Routine quota note"]}, None),
            ("unknown", {}, None),
            ("changed", {"notes": ["Routine quota note", note]}, [note]),
        ):
            with self.subTest(prompt_status=prompt_status):
                snapshot["ranking"][0]["entries"] = [other_entry, {"accountID": spare["id"], **notes}]
                choice = account_choice.choose("openai", config, snapshot, None, now=NOW)
                receipt = {"ledger_recorded": True, "account": account_choice.public(choice)}
                with contextlib.redirect_stdout(io.StringIO()) as out:
                    iterm_tab.print_terminal_result(args, receipt)
                account = json.loads(out.getvalue())["account"]
                self.assertEqual(account["name"], "spare")
                self.assertEqual(account.get("notes"), expected_notes)

    def test_report_passes_banked_reset_summary_through_unchanged(self) -> None:
        snapshot = self.snapshot()
        summary = {"availableCount": 3, "earliestKnownExpiry": "2026-11-04T07:00:00Z",
                   "knownExpiries": ["2026-11-06T07:00:00Z", "2026-11-04T07:00:00Z"],
                   "coverage": "partial"}
        snapshot["accounts"][1]["bankedResets"] = {"state": "available", "summary": summary, "unknownExpiryCount": 1}
        choices = account_choice.choose_batch("anthropic", accounts_config(), snapshot, None, count=3, now=NOW)
        expected = {"available_count": summary["availableCount"], "earliest_known_expiry": summary["earliestKnownExpiry"],
                    "known_expiries": summary["knownExpiries"], "coverage": summary["coverage"]}
        self.assertEqual([account_choice.public(choice)["banked_resets"] for choice in choices],
                         [expected, None, expected])
        choice = account_choice.choose("anthropic", accounts_config(), snapshot, None, now=NOW, name="spare")
        self.assertEqual(choice["banked_resets"], expected)
        snapshot["accounts"][1]["bankedResets"]["summary"] = None
        self.assertIsNone(account_choice.choose("anthropic", accounts_config(), snapshot, None, now=NOW)["banked_resets"])

    def test_report_passes_the_providers_unused_at_pace_through_unchanged(self) -> None:
        snapshot = self.snapshot()
        self.assertIsNone(account_choice.choose("anthropic", accounts_config(), snapshot, None, now=NOW)["unused_at_pace"])
        forecast = {"runsOutBeforeRefill": False, "refillsUnusedPoints": 140, "accountsSpendingUsageCredits": 1,
                    "line": "Anthropic: about 140 points will refill unused at this pace. Add work."}
        snapshot["providers"] = [{"provider": "openai", "unusedAtPace": {"refillsUnusedPoints": 0}},
                                 {"provider": "anthropic", "unusedAtPace": forecast}]
        choices = account_choice.choose_batch("anthropic", accounts_config(), snapshot, None, count=2, now=NOW)
        self.assertEqual([account_choice.public(c)["unused_at_pace"] for c in choices], [forecast, forecast])

    def test_report_keeps_five_hour_and_weekly_capacity_separate(self) -> None:
        snapshot = self.windowed(self.snapshot(), "5-hour", .63, .89, 1.5)
        choice = account_choice.choose("anthropic", accounts_config(), snapshot, None, now=NOW)
        self.assertEqual(choice["name"], "spare")
        self.assertEqual((choice["remaining_fraction"], choice["limiting_window_label"]), (.63, "5-hour"))
        five_hour, weekly = choice["window_capacity"]["five_hour"], choice["window_capacity"]["weekly"]
        self.assertEqual([w["remaining_fraction"] for w in five_hour], [.63])
        self.assertEqual([w["remaining_fraction"] for w in weekly], [.89])
        self.assertEqual(account_choice.public(choice)["window_capacity"], choice["window_capacity"])
        readings = [self.windowed(self.snapshot(), "5-hour", .30, .89, 1.5),
                    self.windowed(self.snapshot(), "Weekly", .95, .88, 1.5)]
        choices = [account_choice.choose("anthropic", accounts_config(), s, None, now=NOW) for s in readings]
        self.assertEqual([c["limiting_window_label"] for c in choices], ["5-hour", "Weekly"])
        weekly = [c["window_capacity"]["weekly"][0] for c in choices]
        self.assertEqual([w["remaining_fraction"] for w in weekly], [.89, .88])
        self.assertEqual([w["burn_units_per_hour"] for w in weekly], [1.5, 1.5])
        self.assertEqual([w["recent_burn_units_per_hour"] for w in weekly], [0.0, 0.0])
        self.assertIsNone(choices[0]["window_capacity"]["five_hour"][0]["burn_units_per_hour"])
        self.assertIsNone(choices[0]["window_capacity"]["five_hour"][0]["recent_burn_units_per_hour"])
        snapshot = self.windowed(self.snapshot(), "Weekly", .9, .4, 1.0)
        snapshot["accounts"][1]["windows"].append(
            {"id": "anthropic-opus", "label": "Opus weekly", "period": "weekly", "remainingFraction": .7})
        choice = account_choice.choose("anthropic", accounts_config(), snapshot, None, now=NOW)
        self.assertEqual([w["label"] for w in choice["window_capacity"]["weekly"]], ["Claude weekly", "Opus weekly"])
        snapshot = self.snapshot()
        snapshot["accounts"][1]["windows"] = [{"label": "Claude weekly", "naturalResetAt": "2026-10-09T00:00:00Z"}]
        choice = account_choice.choose("anthropic", accounts_config(), snapshot, None, now=NOW)
        self.assertEqual((choice["name"], choice["remaining_fraction"]), ("spare", .04))
        self.assertIsNone(choice["limiting_window_label"])
        self.assertEqual(choice["window_capacity"], {"five_hour": None, "weekly": None})
        snapshot["accounts"][1]["windows"] = [{"label": "Odd", "period": {}}, {"label": "Daily", "period": "daily"}]
        choice = account_choice.choose("anthropic", accounts_config(), snapshot, None, now=NOW)
        self.assertEqual((choice["name"], choice["window_capacity"]), ("spare", {"five_hour": [], "weekly": []}))

    def test_snapshot_read_failures_mean_unavailable(self):
        for stdout, code, reason in (("{", 0, "not JSON"), ('{"schemaVersion":2}', 0, "version 1"), ("", 1, "exited 1")):
            with self.subTest(reason=reason):
                snapshot, problem = account_choice.read_snapshot(["reader"], runner=Mock(return_value=SimpleNamespace(stdout=stdout, returncode=code)))
                self.assertIsNone(snapshot)
                self.assertIn(reason, problem)
        snapshot, problem = account_choice.read_snapshot(["reader"], runner=Mock(side_effect=FileNotFoundError()))
        self.assertIsNone(snapshot)
        self.assertIn("could not run", problem)

    def test_private_config_location_legacy_reserves_ignored_and_env_validated(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "skill-data/supervisor.toml"
            path.parent.mkdir()
            path.write_text(ACCOUNTS_TOML)
            config = account_choice.load_config(env={"CODE_HOME": folder}, home=Path("/nowhere"))
            self.assertEqual([a["name"] for a in config["accounts"]], ["main", "spare"])
            self.assertTrue(all("reserve" not in a for a in config["accounts"]))
            for text, error in ((ACCOUNTS_TOML.replace('context_panel_label = "Main"', ''), "exactly one"),
                                (ACCOUNTS_TOML.replace('provider = "anthropic"', 'provider = "openai"'), "must set CODEX_HOME"),
                                (ACCOUNTS_TOML.replace('CLAUDE_CONFIG_DIR = "~/claude-main"', 'CLAUDE_CONFIG_DIR = false'), "env must map")):
                path.write_text(text)
                with self.assertRaisesRegex(ValueError, error):
                    account_choice.load_config(env={"CODE_HOME": folder}, home=Path("/nowhere"))

    def test_default_claude_profile_has_no_env_values(self):
        config = accounts_config(ACCOUNTS_TOML.replace('env = { CLAUDE_CONFIG_DIR = "~/claude-main" }', 'env = {}'))
        for name in (None, "main"):
            snapshot = self.snapshot()
            snapshot["answers"]["useNext"][0]["accountID"] = "anthropic-abc"
            choice = account_choice.choose("anthropic", config, snapshot, None, name=name)
            self.assertEqual(account_choice.public(choice)["env_keys"], [])

    def test_google_requires_explicit_single_login_and_empty_environment(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "supervisor.toml"
            path.write_text(GOOGLE_TOML)
            config = account_choice.load_config(path)
            self.assertEqual(config["accounts"][0]["env"], {})
            for text in (GOOGLE_TOML.replace("single_login = true", ""),
                         GOOGLE_TOML.replace("single_login = true", "single_login = false"),
                         GOOGLE_TOML.replace("env = {}", ""),
                         GOOGLE_TOML.replace("env = {}", 'env = { GOOGLE_HOME = "/pretend" }')):
                path.write_text(text)
                with self.subTest(text=text), self.assertRaises(ValueError):
                    account_choice.load_config(path)
            duplicate = GOOGLE_TOML.split("[[accounts.account]]", 1)[1].replace("agy-login", "second")
            path.write_text(GOOGLE_TOML + "\n[[accounts.account]]" + duplicate)
            with self.assertRaises(ValueError):
                account_choice.load_config(path)

    def test_google_follows_context_panel_and_reports_existing_login(self) -> None:
        config, snapshot = accounts_config(GOOGLE_TOML), google_snapshot()
        choice = account_choice.choose("google", config, snapshot, None, now=NOW)
        self.assertEqual(choice["account_id"], snapshot["accounts"][0]["id"])
        self.assertEqual(choice["source"], "context-panel")
        self.assertEqual(account_choice.public(choice)["account_binding"], account_choice.GOOGLE_ACCOUNT_BINDING)
        self.assertEqual(account_choice.public(choice)["env_keys"], [])
        named = account_choice.choose("google", config, snapshot, None, name=choice["name"])
        self.assertEqual((named["account_id"], named["source"]), (choice["account_id"], "named"))
        self.assertEqual(account_choice.public(named)["account_binding"], account_choice.GOOGLE_ACCOUNT_BINDING)
        self.assertEqual(account_choice.public(named)["env_keys"], [])
        with self.assertRaises(ValueError):
            account_choice.choose("google", config, snapshot, None, name="other-login")
        batch = account_choice.choose_batch("google", config, snapshot, None, count=2, now=NOW)
        self.assertEqual([c["account_id"] for c in batch], snapshot["ranking"][0]["launchOrder"])
        snapshot["accounts"].append(account_row("main", .9, []))
        self.assertEqual(account_choice.choose("google", config, snapshot, None)["account_id"], choice["account_id"])
        snapshot["answers"]["useNext"] = []
        with self.assertRaises(ValueError):
            account_choice.choose("google", config, snapshot, None)
        with self.assertRaises(ValueError):
            account_choice.choose("google", config, None, "reader failed")
        for mutate in (
            lambda s: s["accounts"].append({**s["accounts"][0], "id": "google-def", "label": "Other"}),
            lambda s: s["answers"]["useNext"][0].__setitem__("accountID", "google-def"),
            lambda s: s["accounts"][0].__setitem__("label", "Different login"),
        ):
            bad = google_snapshot()
            mutate(bad)
            with self.assertRaises(ValueError):
                account_choice.choose("google", config, bad, None)

    def test_select_preview_and_receipts_use_readers_storage_root(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            config = accounts_config()
            config["snapshot_command"] = ["reader", "--storage-root", str(root)]
            with patch.object(account_choice, "load_config", return_value=config), patch.object(account_choice, "read_snapshot", return_value=(self.snapshot(), None)):
                choice = account_choice.select("anthropic")
            self.assertEqual(list(root.iterdir()), [])  # preview makes no receipt
            path = account_choice.record_launch(choice, NOW)
            receipt = json.loads(path.read_text())
            self.assertEqual(receipt, {"schemaVersion": 1, "provider": "anthropic", "accountID": "anthropic-def", "launchedAt": "2026-10-03T16:00:00Z"})
            self.assertEqual(path.parent, root / "Launch Receipts")
            self.assertLess(path.stat().st_size, 1024)
            self.assertEqual(list(path.parent.glob("*.tmp")), [])
            self.assertNotIn(str(root), json.dumps(account_choice.public(choice)))

    def test_atomic_receipt_and_pruning_preserve_other_writers_and_symlinks(self):
        with tempfile.TemporaryDirectory() as folder:
            choice = account_choice.choose("anthropic", accounts_config(), self.snapshot(), None)
            choice["storage_root"] = Path(folder)
            old = account_choice.record_launch(choice, NOW - timedelta(days=1))
            directory = old.parent
            other = directory / "20261001T160000Z-other.json"
            other.write_bytes(old.read_bytes())
            symlink = directory / "20261001T160000Z-supervisor-11111111111111111111111111111111.json"
            symlink.symlink_to(other)
            recent = account_choice.record_launch(choice, NOW - timedelta(hours=23))
            self.assertTrue(old.exists())
            original_replace = account_choice.os.replace
            observed = []
            def replace(source, target):
                self.assertEqual(source.parent, target.parent)
                self.assertFalse(target.exists())
                self.assertEqual(json.loads(source.read_text())["accountID"], "anthropic-def")
                observed.append(target)
                original_replace(source, target)
            with patch.object(account_choice.os, "replace", side_effect=replace):
                account_choice.record_launch(choice, NOW)
            self.assertEqual(len(observed), 1)
            self.assertFalse(old.exists())
            self.assertTrue(recent.exists())
            self.assertTrue(other.exists())
            self.assertTrue(symlink.is_symlink())

    def test_receipt_rename_failure_leaves_no_partial_json_or_temp_file(self):
        with tempfile.TemporaryDirectory() as folder:
            choice = account_choice.choose("anthropic", accounts_config(), self.snapshot(), None)
            choice["storage_root"] = Path(folder)
            with patch.object(account_choice.os, "replace", side_effect=OSError("disk failure")), self.assertRaises(OSError):
                account_choice.record_launch(choice, NOW)
            self.assertEqual(list((Path(folder) / "Launch Receipts").iterdir()), [])

    def test_app_group_receipts_route_through_the_readers_record_launch(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            app = fixture_executable(root / "Context Panel", "#!/bin/sh\nexit 0\n")
            config = accounts_config()
            config["snapshot_command"] = [str(app), "--account-snapshot"]
            with patch.object(account_choice, "load_config", return_value=config), \
                    patch.object(account_choice, "read_snapshot", return_value=(self.snapshot(), None)):
                choice = account_choice.select("anthropic")
            self.assertEqual(choice["receipt_app"], str(app))
            self.assertNotIn(str(app), json.dumps(account_choice.public(choice)))
            account_choice.prepare_launch(choice)
            name = "20261003T160000Z-supervisor-" + "a" * 32 + ".json"
            runner = Mock(return_value=subprocess.CompletedProcess([], 0, name + "\n", ""))
            choice["storage_root"] = root
            choice["gui"] = {"app": "Codex", "state_path": str(root / "private" / "gui.json")}
            (root / "private").mkdir()
            path = account_choice.record_launch(choice, NOW, runner=runner)
            argv, options = runner.call_args.args[0], runner.call_args.kwargs
            self.assertEqual(argv, [str(app), "--record-launch", "--launcher", "supervisor"])
            self.assertEqual(json.loads(options["input"]), {"schemaVersion": 1, "provider": "anthropic",
                                                            "accountID": "anthropic-def",
                                                            "launchedAt": "2026-10-03T16:00:00Z"})
            self.assertLessEqual(len(options["input"].encode()), 1024)
            self.assertEqual(path, root / "Launch Receipts" / name)
            self.assertFalse((root / "Launch Receipts").exists())  # the app wrote it, not this process
            gui = json.loads((root / "private" / account_choice.GUI_RECEIPT_DIRECTORY / name).read_text())
            self.assertEqual(gui["gui"], choice["gui"])

    def test_app_writer_failures_refuse_without_a_receipt(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            choice = account_choice.choose("anthropic", accounts_config(), self.snapshot(), None)
            choice.update(storage_root=root, receipt_app=str(root / "missing"))
            with self.assertRaises(ValueError):
                account_choice.prepare_launch(choice)
            outcomes = {
                "receipt is not current": subprocess.CompletedProcess([], 64, "", "receipt is not current\n"),
                "storage unavailable": subprocess.CompletedProcess([], 1, "", "storage unavailable\n"),
                "silent failure": subprocess.CompletedProcess([], 2, "", ""),
                "receipt outside the store": subprocess.CompletedProcess([], 0, "../elsewhere.json\n", ""),
                "timeout": subprocess.TimeoutExpired(["app"], 30),
                "missing app": FileNotFoundError(2, "missing"),
            }
            for reason, outcome in outcomes.items():
                with self.subTest(reason=reason):
                    runner = Mock(side_effect=outcome) if isinstance(outcome, BaseException) else Mock(return_value=outcome)
                    with self.assertRaises(ValueError):
                        account_choice.record_launch({**choice, "gui": {"app": "Codex"}}, NOW, runner=runner)
            self.assertEqual(list(root.iterdir()), [])


# Launch fixtures carry the rules link every Supervisor brief needs.
BRIEF = f"brief under {iterm_tab.BRIEF_RULES_URL}"


def fixture_briefs(command_files: Path | list[Path]) -> list[Path]:
    files = command_files if isinstance(command_files, list) else [command_files]
    briefs = [path.with_suffix(".brief") for path in files]
    for path in briefs:
        path.write_text(BRIEF)
    return briefs


def account_launch_args(
    command_file: Path | list[Path],
    provider: str | None = "anthropic",
    *,
    brief_file: list[Path] | None = None,
    account_config: Path | None = None,
) -> argparse.Namespace:
    return argparse.Namespace(
        command="new",
        window_id="chosen",
        command_file=command_file,
        brief_file=fixture_briefs(command_file) if brief_file is None else brief_file,
        account_provider=provider,
        account=None,
        account_config=account_config,
    )


class ProcessArgumentsTests(unittest.TestCase):
    source = "01a1514c-fa7f-7be3-95ba-4d25df73d07e"
    other = "01970242-7941-7f0c-b461-16aa5723fb51"

    def setUp(self) -> None:
        self.enterContext(patch.object(session_liveness.os, "kill", return_value=None))

    def test_claude_browser_helper_cannot_clear_a_replaced_agent(self) -> None:
        helper = ["/tools/claude", "--claude-in-chrome-mcp"]
        diagnostic = [*helper, iterm_tab.agent_tools.CHROME_DEBUG_FLAG]
        agent = [helper[0], "--session-id", self.source]
        for native, command, expected in (
            (helper, " ".join(agent), (agent, False)),
            (agent, " ".join(helper), (agent, True)),
            (diagnostic, " ".join(diagnostic), ([], True)),
            (diagnostic, " ".join(agent), (agent, False)),
            (agent, " ".join(diagnostic), (agent, True)),
            ([*diagnostic, "--session-id", self.source], " ".join([*diagnostic, "--session-id", self.source]),
             ([*diagnostic, "--session-id", self.source], True)),
        ):
            with self.subTest(native=native, command=command), patch.object(session_liveness, "native_arguments", return_value=native):
                self.assertEqual(session_liveness.process_arguments(123, command), expected)

    def test_generation_exit_distinguishes_pid_reuse_from_the_recorded_process(self) -> None:
        original = datetime.now(UTC) - timedelta(hours=1)
        entry = {"pid": 123, "launch_started_at": original.isoformat()}
        for born, ended in ((original, False), (original + timedelta(minutes=1), True),
                            (original - timedelta(minutes=1), False), (original + timedelta(days=1), False)):
            with (self.subTest(born=born), patch.object(session_liveness, "process_absent", return_value=False),
                  patch.object(session_liveness, "process_started_at", return_value=born)):
                self.assertEqual(session_liveness.generation_ended(entry), ended)
        with (patch.object(session_liveness, "process_absent", return_value=False),
              patch.object(session_liveness, "process_started_at", side_effect=OSError("unavailable"))):
            self.assertFalse(session_liveness.generation_ended(entry))
        with patch.object(session_liveness, "process_absent", return_value=True):
            self.assertTrue(session_liveness.generation_ended(entry))

    def test_kernel_boot_time_reads_both_hosts_and_unknown_keeps_strict_route(self) -> None:
        boot_seconds = 1792934190
        expected = datetime.fromtimestamp(boot_seconds, UTC)
        with (patch.object(session_liveness.sys, "platform", "darwin"),
              patch.object(session_liveness.subprocess, "run", return_value=SimpleNamespace(
                  stdout=f"{{ sec = {boot_seconds}, usec = 167419 }}\n")) as kernel):
            self.assertEqual(session_liveness.host_boot_time(), expected)
            kernel.return_value.stdout = "unavailable"
            self.assertIsNone(session_liveness.host_boot_time())
            kernel.side_effect = OSError("unavailable")
            self.assertIsNone(session_liveness.host_boot_time())
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            with patch.object(session_liveness.sys, "platform", "linux"), patch.object(session_liveness, "PROC_ROOT", root):
                (root / "stat").write_text(f"cpu 1 2 3\nbtime {boot_seconds}\n")
                self.assertEqual(session_liveness.host_boot_time(), expected)
                (root / "stat").write_text("cpu 1 2 3\nbtime unknown\n")
                self.assertIsNone(session_liveness.host_boot_time())

    def test_kernel_process_details_bind_executable_incarnation_and_owner(self):
        import ctypes
        import struct
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            executable = root / "native-bin"
            executable.touch()
            process = root / "proc" / "123"
            process.mkdir(parents=True)
            (process / "exe").symlink_to(executable)
            (process / "stat").write_text("123 (native process) S 42 " + "0 " * 17 + "789")
            with patch.object(session_liveness.sys, "platform", "linux"), \
                    patch.object(session_liveness, "PROC_ROOT", root / "proc"):
                observed = session_liveness.native_process_details(123)
                self.assertEqual(observed["executable"], str(executable))
                self.assertEqual(observed["ppid"], 42)
                self.assertEqual(observed["identity"]["startTicks"], int((process / "stat").read_text().split()[-1]))
                (process / "stat").write_text("123 (native process) Z 42 " + "0 " * 17 + "789")
                with self.assertRaises(ValueError):
                    session_liveness.native_process_details(123)
            library = Mock()
            path_bytes = os.fsencode(executable) + b"\0"
            kernel_identity = struct.pack("=16sQQQQQ", b"", 789, 42, 0, 0, 0)
            def path(_pid, output, _size):
                ctypes.memmove(output, path_bytes, len(path_bytes))
                return len(path_bytes)
            def info(_pid, _flavor, _arg, output, size):
                ctypes.memmove(output, kernel_identity, len(kernel_identity))
                return len(kernel_identity) if size == len(kernel_identity) else 0
            library.proc_pidpath.side_effect = path
            library.proc_pidinfo.side_effect = info
            with patch.object(session_liveness.sys, "platform", "darwin"), \
                    patch.object(ctypes, "CDLL", return_value=library), \
                    patch.object(session_liveness.subprocess, "run", return_value=SimpleNamespace(stdout=f"{os.getuid()} 42")) as process_read:
                observed = session_liveness.native_process_details(123)
                self.assertEqual(observed["executable"], str(executable))
                self.assertEqual(observed["identity"]["uniqueId"], struct.unpack("=16sQQQQQ", kernel_identity)[1])
                self.assertEqual(observed["ppid"], 42)
                process_read.return_value.stdout = f"{os.getuid() + 1} 42"
                with self.assertRaises(ValueError):
                    session_liveness.native_process_details(123)
                library.proc_pidinfo.return_value = 0
                library.proc_pidinfo.side_effect = None
                with self.assertRaises(OSError):
                    session_liveness.native_process_details(123)

    def probe(
        self,
        argv: list[str],
        *,
        tty: str = "source-tty",
        scope: str = "session",
        guarded: bool = False,
        harness: str | None = None,
        available: bool = True,
        command: str | None = None,
    ) -> tuple[list[tuple[int, str, str]], Any]:
        cutoff = datetime.now(UTC) - timedelta(minutes=2)
        entry = {
            "session_id": self.source,
            "harness": harness or ("claude" if "claude" in argv[0] else "codex"),
            "pid": 123,
            "tty": "source-tty",
        }
        kwargs: dict[str, Any] = {"return_value": argv} if available else {"side_effect": OSError("argv unavailable")}
        with patch.object(session_liveness, "native_arguments", create=True, **kwargs) as read:
            result = session_liveness.verify_process_exit(
                entry,
                rows=[(456, tty, " ".join(argv) if command is None else command)],
                ended_at=cutoff,
                started_at=lambda _pid: cutoff + timedelta(seconds=1),
                independent_harness=lambda *_args: guarded,
                scope=scope,
            )
        return result, read

    def test_spaced_cli_paths_keep_native_resume_and_unavailable_argv_vetoes(self) -> None:
        for prefix in (["/Tools With Spaces/bin/codex"], ["node", "/Application Support/bin/codex.js"],
                       ["node", "--inspect", "/Application Support/bin/codex.js"]):
            for available in (True, False):
                with self.subTest(prefix=prefix, available=available), self.assertRaises(ValueError):
                    self.probe([*prefix, "resume", self.source], tty="other", available=available)

    def test_command_data_never_supplies_native_harness_ownership(self) -> None:
        data = "resume " + self.source
        cases = (["git", "-C", "/repo/codex-skills", "status", data],
                 ["rg", "codex " + data, "fixture.log"],
                 ["gh-plan", "--repo", "cbusillo/codex-skills", "show", "2285", data],
                 ["python3", "-I", "tool.py", "--repo", "cbusillo/codex-skills", data],
                 ["python3", "-m", "module", "/repo/codex-skills", data],
                 ["zsh", "-lc", "git -C /repo/codex-skills status"],
                 ["node", "--eval", "codex " + data])
        for argv in cases:
            for available in (True, False):
                with self.subTest(argv=argv, available=available):
                    self.probe(argv, tty="other", available=available)

    def test_versioned_claude_resume_can_veto_but_cannot_grant_authority(self) -> None:
        executable = "/fixture/claude/versions/1.2.3"
        for available in (True, False):
            with self.subTest(available=available), self.assertRaises(ValueError):
                self.probe([executable, "--resume", self.source], tty="other", harness="claude", available=available)
        with self.assertRaises(ValueError):
            self.probe([executable, "--resume", self.other], harness="claude")
        self.probe([executable, "--resume", self.other], harness="claude", guarded=True)

    def test_node_preload_values_do_not_hide_or_supply_the_main_harness(self) -> None:
        for preload in (["-r", "bootstrap.js"], ["--require", "bootstrap.js"],
                        ["-rbootstrap.js"], ["--require=bootstrap.js"],
                        ["--import", "bootstrap.js"], ["--loader=bootstrap.js"],
                        ["--experimental-loader", "bootstrap.js"]):
            for available in (True, False):
                for script in ("/fixture/claude.js", "/fixture/codex.js"):
                    resume = ["--resume", self.source] if script.endswith("claude.js") else ["resume", self.source]
                    with self.subTest(preload=preload, available=available, script=script), self.assertRaises(ValueError):
                        self.probe(["node", *preload, script, *resume], tty="other", available=available)

    def test_actual_boundaries_distinguish_quoted_prompts_from_native_commands(self) -> None:
        for word in ("resume", "exec"):
            with self.subTest(word=word), self.assertRaisesRegex(ValueError, "unidentified harness"):
                self.probe(["codex", word + " " + self.other])
        self.probe(["codex", "resume", self.other])
        self.probe(["codex", "exec", "fresh prompt"])
        self.probe(["codex", "exec", "-"])
        self.probe(["codex", "resume", self.other, "-"])
        with self.assertRaisesRegex(ValueError, "unidentified harness"):
            self.probe(["codex", "--model", "model resume " + self.other])

    def test_real_resume_after_separator_vetoes_the_source(self) -> None:
        for prefix in (["codex", "resume"], ["codex", "exec", "resume"], ["codex", "e", "resume", "--json"]):
            with self.subTest(prefix=prefix), self.assertRaisesRegex(ValueError, "resumed harness"):
                self.probe([*prefix, "--", self.source, "prompt"], tty="other")

    def test_last_and_prompt_uuids_never_supply_an_exact_other_exemption(self) -> None:
        for prefix in (["codex", "resume"], ["codex", "exec", "resume"]):
            with self.subTest(prefix=prefix), self.assertRaisesRegex(ValueError, "unidentified harness"):
                self.probe([*prefix, "--last", self.other])
            self.probe([*prefix, "--last", self.source], tty="other")
        self.probe(["codex", "resume", self.other, "prompt " + self.source])
        self.probe(["codex", "resume " + self.source], tty="other")

    def test_unavailable_boundaries_grant_no_invocation_exemption(self) -> None:
        for command in ("codex resume " + self.other, "codex exec -- fresh prompt"):
            with self.subTest(command=command):
                with self.assertRaisesRegex(ValueError, "unidentified harness"):
                    self.probe(["codex"], available=False, command=command)
                self.probe(["codex"], guarded=True, available=False, command=command)

    def test_uncertain_delimiters_do_not_hide_source_veto_candidates(self) -> None:
        cases = (
            (["codex", "-m", "M", "resume", "--", self.source], False),
            (["codex", "exec", "--json", "resume", "--", self.source], False),
            (["codex", "--unlisted-option", "resume", "--", self.source], True),
            (["claude", "--mcp-config", "--", "--resume", self.source], True),
            (["claude", "--append-system-prompt", "keep -- terse", "--resume", self.source], False),
            (["claude", "-pr", self.source], False),
            (["claude", "-cr", self.source], False),
            (["claude", "-pcr", self.source], False),
            (["codex", "-c", 'key="a -- b"', "resume", self.source], False),
        )
        for argv, available in cases:
            with self.subTest(argv=argv, available=available):
                for tty in ("source-tty", "other"):
                    with self.subTest(tty=tty), self.assertRaisesRegex(ValueError, "resumed harness"):
                        self.probe(argv, tty=tty, guarded=True, harness=argv[0], available=available)
                self.assertIsNone(session_liveness.invocation(argv, bounded=available)[2])

    def test_known_native_separator_keeps_fresh_prompt_boundary(self) -> None:
        for argv in (["codex", "--", "please resume " + self.source],
                     ["claude", "--", "please --resume " + self.source]):
            with self.subTest(argv=argv):
                self.probe(argv, tty="other", harness=argv[0])
                with self.assertRaisesRegex(ValueError, "unidentified harness"):
                    self.probe(argv, harness=argv[0])
                candidates, kind, exact = session_liveness.invocation(" ".join(argv).split(), bounded=False)
                self.assertIn(self.source, candidates)
                self.assertNotEqual(kind, "exec")
                self.assertIsNone(exact)

    def test_claude_attached_resume_supplies_only_source_veto_candidates(self) -> None:
        for argv in (["claude", "-r" + self.source], ["claude", "-pr" + self.source],
                     ["claude", "--append-system-prompt", "--", "--resume", self.source]):
            for available in (False, True):
                for tty in ("source-tty", "other"):
                    with self.subTest(argv=argv, available=available, tty=tty), self.assertRaisesRegex(ValueError, "resumed harness"):
                        self.probe(argv, tty=tty, guarded=True, harness="claude", available=available)
        for argv in (["claude", "-r" + self.other], ["claude", "--append-system-prompt", "-r" + self.other],
                     ["claude", "-pr" + self.other]):
            with self.subTest(argv=argv), self.assertRaisesRegex(ValueError, "unidentified harness"):
                self.probe(argv, harness="claude")
        self.assertEqual(session_liveness.invocation(["claude", "-dr" + self.source])[0], [])
        self.assertIsNone(session_liveness.invocation(["claude", "--resume", self.other], bounded=False)[2])

    def test_claude_exact_resume_respects_required_values_and_command_position(self) -> None:
        unsafe = (["--append-system-prompt", "--resume", self.other],
                  ["--append-system-prompt", "-r", self.other],
                  ["--append-system-prompt", "--resume=" + self.other],
                  ["--append-system-prompt", "-r" + self.other],
                  ["-r=" + self.other], ["-pr=" + self.other],
                  ["--unknown-option", "--resume", self.other],
                  ["agents", "--resume", self.other],
                  ["--", "--resume", self.other])
        for args in unsafe:
            with self.subTest(args=args), self.assertRaisesRegex(ValueError, "unidentified harness"):
                self.probe(["claude", *args], harness="claude")
        supported = (["--resume", self.other], ["-r", self.other], ["--resume=" + self.other],
                     ["--model", "synthetic-model", "--resume", self.other],
                     ["--verbose", "--debug=synthetic-filter", "-r", self.other],
                     ["--append-system-prompt", "--resume", "--resume", self.other],
                     ["--append-system-prompt", "-r" + self.source, "--resume", self.other])
        for args in supported[:-1]:
            with self.subTest(args=args):
                self.probe(["claude", *args], harness="claude")
        self.assertEqual(session_liveness.invocation(["claude", *supported[-1]])[2], self.other)

    def test_physical_scope_never_reads_argv_identity(self) -> None:
        _result, read = self.probe(["codex", "resume", self.source], scope="terminal")
        read.assert_not_called()

    def test_known_options_and_late_last_preserve_native_positional_roles(self) -> None:
        for prefix in (["codex", "--model", "model with spaces", "resume"],
                       ["codex", "-c", 'notify=["hello", "world"]', "exec", "--json", "resume"],
                       ["codex", "resume", "--model=other model"]):
            with self.subTest(prefix=prefix):
                self.probe([*prefix, self.other, "prompt " + self.source])
        self.probe(["codex", "resume", self.other, "-i", "image.png"])
        for tail in ([self.other, "--last"], [self.other, "prompt", "--last"]):
            with self.subTest(tail=tail), self.assertRaisesRegex(ValueError, "unidentified harness"):
                self.probe(["codex", "resume", *tail])

    def test_darwin_buffer_decodes_exact_argc_and_never_the_environment(self) -> None:
        from unittest.mock import mock_open

        argv = ["codex", "resume " + self.other, "", "--"]
        tail = b"\0".join(arg.encode() for arg in argv) + b"\0DO_NOT_READ=\xff\0"
        data = len(argv).to_bytes(4, sys.byteorder) + b"/fixture/codex\0\0\0" + tail
        native_data = len(argv).to_bytes(4, sys.byteorder) + b"/fixture/codex\0\0" + tail
        self.assertEqual(session_liveness.darwin_arguments(data), argv)
        for malformed in (b"", b"\0" * 4, data[:4] + b"/fixture/codex\0codex"):
            with self.subTest(malformed=malformed), self.assertRaises(ValueError):
                session_liveness.darwin_arguments(malformed)

        def sysctl(_mib: Any, _count: int, destination: Any, size: Any, _new: Any, _newsize: int) -> int:
            size._obj.value = len(native_data)
            if destination is not None:
                session_liveness.ctypes.memmove(destination, native_data, len(native_data))
            return 0

        library = SimpleNamespace(sysctl=Mock(side_effect=sysctl))
        with patch.object(sys, "platform", "darwin"), patch.object(session_liveness.ctypes, "CDLL", return_value=library):
            self.assertEqual(session_liveness.native_arguments(456), argv)
        linux_data = b"\0".join(arg.encode() for arg in argv[:2]) + b"\0"
        with patch.object(sys, "platform", "linux"), patch.object(Path, "open", mock_open(read_data=linux_data)):
            self.assertEqual(session_liveness.native_arguments(456), argv[:2])
        for malformed in (b"", linux_data[:-1], b"x" * (session_liveness.ARGUMENT_BYTES + 1)):
            with self.subTest(size=len(malformed)), patch.object(sys, "platform", "linux"), \
                    patch.object(Path, "open", mock_open(read_data=malformed)), self.assertRaises(ValueError):
                session_liveness.native_arguments(456)


class TabCloseTests(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.enterContext(patch.object(iterm_tab, "CHROME_OPT_IN", Path(self.folder.name) / "absent"))
        self.ledger = Path(self.folder.name) / "ledger.json"
        self.entry: dict[str, Any] = {"supervisor_owned": True, "iterm_session_id": "owned", "pid": 123,
                                      "tty": "ttys001", "window_id": "supervisor", "tab_id": "tab"}
        self.ledger.write_text(json.dumps([self.entry]))
        self.session = SimpleNamespace(session_id="owned", async_close=AsyncMock(),
                                       async_get_variable=AsyncMock(return_value="/dev/ttys001"))
        self.tab = SimpleNamespace(tab_id="tab", sessions=[self.session])
        self.window = SimpleNamespace(window_id="supervisor", tabs=[self.tab])
        self.app = SimpleNamespace(connection=object(), terminal_windows=[self.window],
                                   async_refresh=AsyncMock())
        self.prompt = SimpleNamespace(state="editing", command="", unique_id="prompt")
        self.api = SimpleNamespace(PromptState=SimpleNamespace(EDITING="editing"),
                                   async_get_last_prompt=AsyncMock(return_value=self.prompt))
        self.rows = [(20, "ttys001", "-zsh"), (21, "ttys001", "/usr/bin/login -fpl user")]
        self.addCleanup(patch.stopall)
        patch.dict("sys.modules", {"iterm2": self.api}).start()
        self.real_inventory = session_liveness.inventory
        self.inventory = patch.object(session_liveness, "inventory", return_value=self.rows).start()
        patch.object(session_liveness, "process_arguments", side_effect=lambda _pid, command:
                     (session_liveness.harness_arguments(command), True)).start()

    def close(self, identity="owned"):
        return asyncio.run(iterm_tab.close_session(self.app, identity, self.ledger))

    @staticmethod
    def verify_exit(entry: dict[str, Any], command: str, *, tty: str = "other", source_ended: bool = False, **options: Any) -> Any:
        if source_ended:
            ended_at = datetime.now(UTC) - timedelta(minutes=2)
            options = {"ended_at": ended_at, "started_at": lambda _pid: ended_at + timedelta(seconds=1), **options}
        return session_liveness.verify_process_exit(entry, rows=[(456, tty, command)], **options)

    def test_only_owned_idle_empty_exact_tab_closes_nonforce(self) -> None:
        self.assertTrue(self.close()["close_requested"])
        self.session.async_close.assert_awaited_once_with(force=False)
        self.assertEqual(self.inventory.call_count, 2)
        self.assertEqual(self.api.async_get_last_prompt.await_count, 2)
        transcript = self.ledger.parent / "interrupted.jsonl"
        transcript.write_text(json.dumps({"sessionId": "source", "type": "user", "message": {"content": "interrupted"}}) + "\n")
        for extra, rows in (
            ({"session_id": "source", "harness": "claude", "transcript": "interrupted.jsonl"}, self.rows),
            ({"session_id": "source", "harness": "codex"}, [*self.rows, (456, "another-tty", "codex resume source")]),
        ):
            with self.subTest(extra=extra):
                self.session.async_close.reset_mock()
                self.ledger.write_text(json.dumps([{**self.entry, **extra}]))
                self.inventory.return_value = rows
                self.assertTrue(self.close()["close_requested"])
                self.session.async_close.assert_awaited_once_with(force=False)

    def test_pidless_idle_iterm_close_retains_prompt_and_launch_pid_guards(self) -> None:
        entry = {key: value for key, value in self.entry.items() if key != "pid"}
        self.ledger.write_text(json.dumps([entry]))
        self.assertTrue(self.close()["close_requested"])
        self.session.async_close.assert_awaited_once_with(force=False)
        for change, rows, command in (
            ({"pid": False}, self.rows, ""), ({"pid": 0}, self.rows, ""),
            ({"pid": "123"}, self.rows, ""), ({"pid": {}}, self.rows, ""),
            ({"launch_pid": 456}, [*self.rows, (456, "other", "codex")], ""),
            ({}, [*self.rows, (456, self.entry["tty"], "codex")], ""),
            ({}, [], ""), ({}, self.rows, "draft"),
        ):
            with self.subTest(change=change, rows=rows, command=command):
                self.session.async_close.reset_mock()
                self.ledger.write_text(json.dumps([{**entry, **change}]))
                self.inventory.return_value = rows
                self.prompt.command = command
                with self.assertRaises(ValueError):
                    self.close()
                self.session.async_close.assert_not_awaited()

    def test_resume_candidates_do_not_prove_an_unrelated_session(self):
        entry = {**self.entry, "pid": 123, "session_id": "source", "harness": "codex"}
        for command in ("codex please resume notes", "codex resume --last", "claude --continue", "claude -c"):
            with self.subTest(command=command), self.assertRaises(ValueError):
                self.verify_exit({**entry, "harness": "claude" if command.startswith("claude") else "codex"}, command,
                                 tty=self.entry["tty"], source_ended=True, replacement_owner=lambda _pid: True)
        for command in ("codex-aarch64-apple-darwin resume source", "codex-aarch64-apple-darwin exec resume source"):
            with self.subTest(command=command), self.assertRaisesRegex(ValueError, "resumed harness"):
                self.verify_exit(entry, command)

    def test_native_uuid_alias_resumes_are_the_source_on_every_tty(self):
        source = "01a1514c-fa7f-7be3-95ba-4d25df73d07e"
        entry = {**self.entry, "session_id": source, "harness": "codex"}
        for alias in (source.upper(), source.replace("-", ""), "{" + source.upper() + "}", "urn:uuid:" + source.upper()):
            for tty in (entry["tty"], "other"):
                with self.subTest(alias=alias, tty=tty), self.assertRaisesRegex(ValueError, "resumed harness"):
                    self.verify_exit(entry, "codex resume " + alias, tty=tty, source_ended=True)

    def test_codex_resume_options_keep_source_ids_separate_from_option_values(self):
        source = "01a1514c-fa7f-7be3-95ba-4d25df73d07e"
        other = "01a14296-2820-7da0-979b-51f158dfeb7b"
        entry = {**self.entry, "session_id": source, "harness": "codex"}
        for command in (
            f"codex exec resume --json {source}", f"codex e resume -m model {source}",
            f"codex resume --all {source}", f"node /bin/codex.js resume --model {other} {source}",
            f"codex exec resume --model={other} {source}",
            f'codex resume -c notify=true {source}',
        ):
            with self.subTest(command=command), self.assertRaises(ValueError):
                self.verify_exit(entry, command)
        for command in (
            f"codex resume -m {source} {other}", f"codex resume --model={source} {other}",
            f"codex resume -i {source} --last", f"codex resume --json {other} -- {source}",
            f"codex exec -- resume --json {source}",
        ):
            with self.subTest(command=command):
                self.verify_exit(entry, command)
        for command in (f"codex resume -m {other} --last", f"codex resume --unknown-value {other} --last"):
            with self.subTest(command=command), self.assertRaises(ValueError):
                self.verify_exit(entry, command, tty=entry["tty"], source_ended=True)
        self.verify_exit(entry, f"codex resume -m {source} {other}", tty=entry["tty"], source_ended=True)

    def test_disappeared_tty_process_needs_kernel_absence_for_session_proof(self) -> None:
        entry = {**self.entry, "pid": 123, "session_id": "source", "harness": "codex"}
        for scope, absent in (("session", True), ("session", False), ("terminal", True)):
            with self.subTest(scope=scope, absent=absent), \
                    patch.object(session_liveness, "process_arguments", return_value=([], True)), \
                    patch.object(session_liveness, "process_absent", return_value=absent):
                started = Mock(side_effect=subprocess.CalledProcessError(1, ["ps"]))
                if scope == "session" and absent:
                    self.verify_exit(entry, "short-helper", tty=self.entry["tty"], source_ended=True, started_at=started, scope=scope)
                else:
                    with self.assertRaises(ValueError):
                        self.verify_exit(entry, "short-helper", tty=self.entry["tty"], source_ended=True, started_at=started, scope=scope)

    def test_managed_wrapper_needs_its_guard_on_the_source_tty(self) -> None:
        entry = {**self.entry, "harness": "codex"}
        for name in ("codex-session.py", "codex_session_proxy.py"):
            command = f"python /repo/{name} launch"
            with self.subTest(name=name, guarded=False), self.assertRaisesRegex(ValueError, "unidentified harness"):
                self.verify_exit(entry, command, tty=entry["tty"], source_ended=True, independent_harness=lambda *_args: False)
            with self.subTest(name=name, guarded=True):
                self.verify_exit(entry, command, tty=entry["tty"], source_ended=True, independent_harness=lambda *_args: True)

    def test_inventory_keeps_long_resume_operands(self):
        source = "01a1514c-fa7f-7be3-95ba-4d25df73d07e"
        self.inventory.side_effect = self.real_inventory
        def ps(argv, **_kwargs):
            # Model ps's truncated command column unless unlimited width is requested.
            command = "/" + "long-vendor-path/" * 8 + "codex resume " + source
            return SimpleNamespace(stdout="456 other " + (command if "-ww" in argv else command[:79]))
        with patch.object(session_liveness.subprocess, "run", side_effect=ps), self.assertRaisesRegex(ValueError, "resumed harness"):
            session_liveness.verify_process_exit({**self.entry, "session_id": source})

    def test_malformed_native_cutoff_falls_back_to_strict_process_proof(self):
        import tmux_terminal
        entry = {**self.entry, "tmux_socket": "fixture", "tmux_session_id": "tmux:fixture:" + "a" * 32,
                 "launch_started_at": 5}
        pane = {"session_id": entry["tmux_session_id"], "pane_id": "%1", "pid": 789,
                "tmux_socket": "fixture", "window_id": entry["window_id"], "tab_id": entry["tab_id"],
                "tty": entry["tty"], "dead": True, "exited_at": "2026-10-01T02:00:00Z"}
        for row in (pane, {key: value for key, value in pane.items() if key != "tab_id"}):
            with self.subTest(row=row), patch.object(tmux_terminal.Terminal, "list", return_value=[row]):
                self.assertIsNone(session_liveness.native_exit_cutoff(entry))
                with self.assertRaises(ValueError):
                    self.verify_exit(entry, "codex exec -- new task", tty=self.entry["tty"])

    def test_unknown_peers_on_other_ttys_remain_the_callers_confirmation(self) -> None:
        entry = {**self.entry, "pid": 123, "session_id": "source"}
        for command, harness in (("codex resume --last", "codex"), ("claude --continue", "claude")):
            with self.subTest(command=command):
                self.verify_exit({**entry, "harness": harness}, command)
        self.assertEqual(session_liveness.invocation(["claude", "--continue"]), ([], "resume", None))
        self.assertEqual(session_liveness.invocation(["claude", "-c"]), ([], "resume", None))
        for value in (None, False, 0, -1, "123"):
            with self.subTest(pid=value), self.assertRaises(ValueError):
                session_liveness.verify_process_exit({**self.entry, "pid": value}, rows=self.rows)
        status_dict = {"safe_verdict": True, "background_tasks": [{"task_id": "wake", "kind": "scheduled"}]}
        session_liveness.require_safe_status(status_dict)
        with self.assertRaises(ValueError):
            session_liveness.require_safe_status({**status_dict, "safe_verdict": False})

    def test_resume_identity_is_read_only_from_harness_operands(self) -> None:
        entry = {**self.entry, "session_id": "source", "pid": 123}
        for command in ("echo codex resume source", "python worker.py resume source", "codex -- resume source", "codex exec -- resume source"):
            with self.subTest(command=command):
                self.verify_exit(entry, command)
        for command in ("codex resume source -- prompt", "bun /bin/claude.js --resume=source", "node /bin/claude --resume source",
                        'codex -c notify=true resume source',
                        "codex exec resume source", "codex e resume source", "node /bin/codex.js exec resume source"):
            with self.subTest(command=command), self.assertRaisesRegex(ValueError, "resumed harness"):
                self.verify_exit(entry, command)

    def test_resume_picker_is_not_fresh_exec_and_explicit_prompt_is_unrelated(self) -> None:
        entry = {**self.entry, "harness": "codex", "session_id": "source"}
        for command in ("codex exec resume --last", "codex e resume --last", "node /bin/codex.js exec resume --last"):
            with self.subTest(command=command), self.assertRaises(ValueError):
                self.verify_exit(entry, command, tty=entry["tty"], source_ended=True)
        for command in ("codex exec -- resume source", "codex e -- resume source",
                        "python /repo/codex_idle_watch.py", "sh /repo/codex-watch.sh"):
            with self.subTest(command=command):
                self.verify_exit(entry, command, tty=entry["tty"], source_ended=True)

    def test_refuses_missing_duplicate_director_or_moved_identity(self) -> None:
        for entries in ([], [self.entry, self.entry],
                        [{**self.entry, "supervisor_owned": False}],
                        [{**self.entry, "tty": "ttys999"}],
                        [{**self.entry, "tty": None}],
                        [{**self.entry, "window_id": "director"}],
                        [{**self.entry, "tab_id": "other"}]):
            with self.subTest(entries=entries):
                self.ledger.write_text(json.dumps(entries))
                with self.assertRaises(ValueError):
                    self.close()
        self.ledger.write_text(json.dumps([self.entry]))
        with self.assertRaises(ValueError):
            self.close("own")
        self.session.async_close.assert_not_awaited()

    def test_refuses_split_tab_jobs_scripts_or_uncertain_inventory(self) -> None:
        self.tab.sessions.append(SimpleNamespace(session_id="other"))
        with self.assertRaisesRegex(ValueError, "split"):
            self.close()
        self.tab.sessions.pop()
        for rows in ([], [(20, "ttys002", "-zsh")],
                     self.rows + [(99, "ttys001", "codex")],
                     self.rows + [(99, "ttys001", "sleep 60")],
                     [(20, "ttys001", "zsh -c task")]):
            with self.subTest(rows=rows):
                self.inventory.return_value = rows
                with self.assertRaises(ValueError):
                    self.close()
        self.ledger.write_text(json.dumps([{**self.entry, "pid": 99}]))
        self.inventory.return_value = self.rows + [(99, "ttys999", "codex")]
        with self.assertRaisesRegex(ValueError, "PID"):
            self.close()
        self.session.async_close.assert_not_awaited()

    def test_refuses_input_unknown_prompt_and_changes_before_close(self) -> None:
        for prompt in (None, SimpleNamespace(state="running", command=""),
                       SimpleNamespace(state="editing", command="typed text"),
                       SimpleNamespace(state="editing", command=" "),
                       SimpleNamespace(state="editing", command=None)):
            with self.subTest(prompt=prompt):
                self.api.async_get_last_prompt.return_value = prompt
                with self.assertRaises(ValueError):
                    self.close()
        self.api.async_get_last_prompt.return_value = self.prompt
        self.inventory.side_effect = [self.rows, self.rows + [(99, "ttys001", "codex")]]
        with self.assertRaises(ValueError):
            self.close()
        self.inventory.side_effect = None
        self.api.async_get_last_prompt.side_effect = [self.prompt,
            SimpleNamespace(state="editing", command="", unique_id="new")]
        with self.assertRaisesRegex(ValueError, "changed"):
            self.close()
        self.session.async_close.assert_not_awaited()

    def test_claude_exec_replaces_launch_shell(self) -> None:
        choice = {"provider": "anthropic", "env": {}}
        env = {k: v for k, v in os.environ.items() if k != "CLAUDE_ACCOUNT_MOVE_ENABLED"}
        probe = fixture_executable(Path(self.folder.name) / "claude",
                                   '#!/bin/sh\nprintf "%s\\n" "$$" "$CLAUDE_ACCOUNT_MOVE_ENABLED" "$1"\n')
        brief = "brief has && ; exec in text"
        command = iterm_tab.with_account(f"cd / && exec {shlex.quote(str(probe))} {shlex.quote(brief)}", choice)
        child = subprocess.Popen(["/bin/sh", "-c", command], stdout=subprocess.PIPE, text=True, env=env)
        output, _ = child.communicate(timeout=5)
        self.assertEqual(child.returncode, 0)
        self.assertEqual(output.splitlines(), [str(child.pid), "1", brief])
        probe.write_text('#!/bin/sh\nprintf "%s " "$CLAUDE_ACCOUNT_MOVE_ENABLED"\n')
        command = iterm_tab.with_account(shlex.quote(str(probe)), choice)
        result = subprocess.run(["/bin/sh", "-c", command + '\nprintf "%s" "${CLAUDE_ACCOUNT_MOVE_ENABLED-unset}"'],
                                env=env, capture_output=True, text=True, timeout=5, check=True)
        self.assertEqual(result.stdout, "1 unset")
        for text in ('cd / && exec claude brief',
                     'cd / &&exec claude "brief has && punctuation"',
                     '. /integration && exec claude "brief has ; punctuation"'):
            self.assertIsNotNone(iterm_tab.scoped_exec(text))
        for text in ('claude "exec task"', 'exec claude task; printf later', '( exec claude task )', 'claude task'):
            self.assertIsNone(iterm_tab.scoped_exec(text))
        command = iterm_tab.with_account('cd /nonexistent-supervisor-test-1627 && exec claude', choice)
        result = subprocess.run(["/bin/sh", "-c", command + '\nprintf "%s" "${CLAUDE_ACCOUNT_MOVE_ENABLED-unset}"'],
                                env=env, capture_output=True, text=True, timeout=5, check=True)
        self.assertEqual(result.stdout, "unset")


def project_fixture_toml(directory: Path) -> str:
    return f'[projects.{json.dumps(str(directory.resolve()))}]\ntrust_level = "trusted"\n'


def write_codex_project_fixture(directory: Path, home: Path) -> None:
    home.mkdir(parents=True, exist_ok=True)
    (home / "config.toml").write_text(project_fixture_toml(directory))


def launch_terminal_fixture() -> tuple[SimpleNamespace, SimpleNamespace, SimpleNamespace]:
    terminal = SimpleNamespace(session_id="new", async_send_text=AsyncMock())
    window = SimpleNamespace(window_id="chosen", async_create_tab=AsyncMock(
        return_value=SimpleNamespace(tab_id="tab", current_session=terminal)))
    app = SimpleNamespace(terminal_windows=[window], current_terminal_window=None)
    return terminal, window, app


def launch_case(root: Path, *commands: str, provider: str | None = "anthropic", **options: Any) -> tuple[Any, ...]:
    names = ("launch.txt",) if len(commands) == 1 else ("first.txt", "second.txt")
    files = [root / name for name in names]
    for path, command in zip(files, commands, strict=True):
        path.write_text(command)
    return account_launch_args(files[0] if len(files) == 1 else files, provider, **options), *launch_terminal_fixture()


def assert_untouched(*effects: Mock) -> None:
    for effect in effects:
        effect.assert_not_called()


def git_fixture(*args: str) -> None:
    subprocess.run(["git", *args], capture_output=True, check=True)


def git_repository(path: Path) -> Path:
    git_fixture("init", str(path))
    git_fixture("-C", str(path), "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                "-c", "commit.gpgsign=false", "commit", "--allow-empty", "-m", "fixture")
    return path


class CodexProjectTests(unittest.TestCase):
    def setUp(self) -> None:
        self.enterContext(patch.object(iterm_tab, "check_launch_issue"))
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.raw_root = Path(folder.name)
        self.root = self.raw_root.resolve()
        self.enterContext(patch.object(iterm_tab, "CHROME_OPT_IN", self.root / "absent"))

    def test_codex_cannot_skip_preflight_through_another_provider(self) -> None:
        for provider in ("anthropic", "google"):
            with self.subTest(provider=provider), self.assertRaises(ValueError):
                iterm_tab.check_codex_project("codex --remote unix:// -C /", {"provider": provider, "env": {}})
        iterm_tab.check_codex_project("claude", {"provider": "anthropic", "env": {}})

    def test_git_main_root_trust_covers_worktree_and_subdirectories(self) -> None:
        repository = git_repository(self.root / "repository")
        worktree = self.root / "worktree"
        git_fixture("-C", str(repository), "worktree", "add", "--detach", str(worktree))
        home = self.root / "selected"
        write_codex_project_fixture(repository, home)
        choice = {"provider": "openai", "env": {"CODEX_HOME": str(home)}}
        for directory in (repository / "subdirectory", worktree / "subdirectory", worktree):
            directory.mkdir(exist_ok=True)
            with self.subTest(directory=directory):
                iterm_tab.check_codex_project("codex -C " + shlex.quote(str(directory)), choice)
        config = home / "config.toml"
        baseline = project_fixture_toml(repository)
        for override in ('trust_level = "untrusted"', ""):
            config.write_text(baseline + f'\n[projects.{json.dumps(str(worktree))}]\n{override}\n')
            with self.subTest(override=override), self.assertRaises(ValueError):
                iterm_tab.check_codex_project("codex -C " + shlex.quote(str(worktree)), choice)
        config.write_text(baseline)
        impostor = self.root / "impostor"
        impostor.mkdir()
        (impostor / ".git").write_bytes((worktree / ".git").read_bytes())
        with self.assertRaises(ValueError):
            iterm_tab.check_codex_project("codex -C " + shlex.quote(str(impostor)), choice)

    def test_original_alias_trust_and_canonical_precedence(self) -> None:
        directory = self.root / "repository"
        directory.mkdir()
        alias = self.root / "alias"
        alias.symlink_to(directory, target_is_directory=True)
        home = self.root / "selected"
        home.mkdir()
        config = home / "config.toml"
        baseline = f'[projects.{json.dumps(str(alias))}]\ntrust_level = "trusted"\n'
        config.write_text(baseline)
        choice = {"provider": "openai", "env": {"CODEX_HOME": str(home)}}
        command = "codex -C " + shlex.quote(str(alias))
        iterm_tab.check_codex_project(command, choice)
        config.write_text(baseline + f'\n[projects.{json.dumps(str(directory))}]\ntrust_level = "untrusted"\n')
        with self.assertRaises(ValueError):
            iterm_tab.check_codex_project(command, choice)

    def test_directory_options_and_selected_home_trust(self) -> None:
        repository = self.raw_root / "brief's repository"
        repository.mkdir()
        home = self.raw_root / "selected"
        choice = {"provider": "openai", "env": {"CODEX_HOME": str(home)}}
        write_codex_project_fixture(repository, home)
        before = (home / "config.toml").read_bytes()
        for options in (["-C", str(repository)], ["--cd", str(repository)],
                        ["--cd=" + str(repository)], ["-C" + str(repository)]):
            with self.subTest(options=options), patch.dict(os.environ, {"CODEX_HOME": "/wrong-home"}):
                iterm_tab.check_codex_project("codex --remote unix:// " + shlex.join(options), choice)
        self.assertEqual((home / "config.toml").read_bytes(), before)

    def test_missing_relative_duplicate_and_nonexistent_directories_refuse(self) -> None:
        choice = {"provider": "openai", "env": {"CODEX_HOME": "/unused"}}
        for command in ("cd / && exec codex --remote unix://", "codex -C", "codex -C .",
                        "codex -C / -C /", "codex -C /nonexistent-supervisor-test-1903",
                        "codex -- --cd /", "claude -C /"):
            with self.subTest(command=command), self.assertRaises(ValueError):
                iterm_tab.check_codex_project(command, choice)

    def test_untrusted_missing_and_parent_only_trust_refuse_without_config_edits(self) -> None:
        repository = self.root / "repository"
        repository.mkdir()
        home = self.root / "selected"
        home.mkdir()
        config = home / "config.toml"
        choice = {"provider": "openai", "env": {"CODEX_HOME": str(home)}}
        command = "codex -C " + shlex.quote(str(repository))
        for contents in (None, "", f'[projects.{json.dumps(str(self.root))}]\ntrust_level = "trusted"',
                         f'[projects.{json.dumps(str(repository))}]\ntrust_level = "untrusted"',
                         "projects = []", f'projects = {{{json.dumps(str(repository))} = "trusted"}}'):
            if contents is not None:
                config.write_text(contents)
            with self.subTest(contents=contents), self.assertRaises(ValueError) as caught:
                iterm_tab.check_codex_project(command, choice)
            self.assertIn(str(home), str(caught.exception))
            self.assertIn(str(repository), str(caught.exception))
            if contents is None:
                self.assertFalse(config.exists())
            else:
                self.assertEqual(config.read_text(), contents)
        config.write_text('private = "DO_NOT_PRINT\n')
        with self.assertRaises(ValueError) as caught:
            iterm_tab.check_codex_project(command, choice)
        self.assertNotIn("DO_NOT_PRINT", str(caught.exception))
        with patch.object(Path, "open", side_effect=PermissionError), self.assertRaises(ValueError):
            iterm_tab.check_codex_project(command, choice)

    def test_untrusted_later_batch_item_prevents_daemons_and_receipts(self) -> None:
        repository = self.root / "repository"
        repository.mkdir()
        homes = [self.root / "trusted", self.root / "untrusted"]
        write_codex_project_fixture(repository, homes[0])
        command = "codex --remote unix:// -C " + shlex.quote(str(repository))
        choices = [{"provider": "openai", "env": {"CODEX_HOME": str(home)}} for home in homes]
        files = [self.root / "first", self.root / "second"]
        for path in files:
            path.write_text(command)
        args = account_launch_args(files, "openai")
        with (patch.object(account_choice, "select_batch", return_value=choices),
              patch.object(iterm_tab, "check_codex_daemon") as daemon,
              patch.object(account_choice, "prepare_launch") as prepare,
              patch.object(account_choice, "record_launch") as receipt,
              self.assertRaises(ValueError)):
            iterm_tab.prepare_launches(args)
        assert_untouched(daemon, prepare, receipt)

    def test_prepared_command_preserves_explicit_directory_and_brief(self) -> None:
        with tempfile.TemporaryDirectory(dir="/tmp") as folder:
            root = Path(folder).resolve()
            repository = root / "brief's repository"
            repository.mkdir()
            fake_codex = fixture_executable(
                root / "codex",
                f'#!{sys.executable}\nimport argparse, json, os\n'
                'parser = argparse.ArgumentParser()\n'
                'parser.add_argument("--remote")\nparser.add_argument("-C", "--cd")\n'
                'parser.add_argument("-c", action="append")\nparser.add_argument("prompt")\nargs = parser.parse_args()\n'
                'os.chdir(args.cd)\nprint(json.dumps([os.getcwd(), args.prompt]))\n'
            )
            home = root / "selected"
            write_codex_project_fixture(repository, home)
            endpoint = iterm_tab.codex_daemon_endpoint(home)
            endpoint.parent.mkdir()
            native_socket = self.enterContext(socket.socket(socket.AF_UNIX))
            native_socket.bind(str(endpoint))
            endpoint.chmod(0o600)
            launch = root / "launch"
            launch.write_text(f"{shlex.quote(str(fake_codex))} -C {shlex.quote(str(repository))}")
            code = root / ".code"
            (code / "skill-data").mkdir(parents=True)
            (code / "skill-data/supervisor.toml").write_text(
                '[[accounts.account]]\nname="fixture"\nprovider="openai"\ncontext_panel_label="fixture"\n'
                + 'env={CODEX_HOME=' + json.dumps(str(home)) + '}\n')
            args = account_launch_args(launch, "openai")
            choice = {"provider": "openai", "env": {"CODEX_HOME": str(home)}}
            with (patch.object(account_choice, "select", return_value=choice),
                  patch.object(iterm_tab, "check_codex_daemon"),
                  patch.object(account_choice, "prepare_launch")):
                commands, _ = iterm_tab.prepare_launches(args)
            result = subprocess.run(["/bin/sh", "-c", commands[0]], cwd=root,
                                    env={**os.environ, "HOME": str(root), "CODE_HOME": str(code)},
                                    capture_output=True, text=True, check=True)
            self.assertEqual(json.loads(result.stdout), [str(repository.resolve()), args.brief_file[0].read_text()])


def claude_projects(config):
    return json.loads(config.read_text())["projects"]


class ClaudeTrustTests(unittest.TestCase):
    """Folder trust in every configured Claude home, with fixture homes only (codex-skills#2100)."""

    def setUp(self):
        self.enterContext(patch.object(iterm_tab, "check_launch_issue"))
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        self.user = self.root / "user"
        self.developer = self.user / "Developer"
        self.worktrees = self.root / "worktrees"
        for path in (self.developer, self.worktrees):
            path.mkdir(parents=True)
        self.homes = [self.root / "claude-main", self.root / "claude-spare"]
        self.configs = [home / ".claude.json" for home in self.homes] + [self.user / ".claude.json"]
        for config in self.configs:
            config.parent.mkdir(exist_ok=True)
            config.write_text(json.dumps({
                "oauthAccount": {"emailAddress": "fixture@example.invalid"},
                "projects": {str(self.developer): {"hasTrustDialogAccepted": True}},
            }))
            config.chmod(0o600)
        accounts = [{"name": "main", "provider": "anthropic", "env": {"CLAUDE_CONFIG_DIR": str(self.homes[0])}},
                    {"name": "spare", "provider": "anthropic", "env": {"CLAUDE_CONFIG_DIR": str(self.homes[1])}},
                    {"name": "codex", "provider": "openai", "env": {"CODEX_HOME": str(self.root / "codex")}}]
        self.choice = {"provider": "anthropic", "env": accounts[0]["env"]}
        for target in (patch.object(Path, "home", return_value=self.user),
                       patch.object(iterm_tab, "CHROME_OPT_IN", self.root / "absent-opt-in"),
                       patch.object(iterm_tab.claude_trust, "worktree_root", return_value=self.worktrees),
                       patch.object(account_choice, "load_config", return_value={"accounts": accounts}),
                       patch.object(account_choice, "select", side_effect=lambda *_: self.choice),
                       patch.object(iterm_tab, "check_codex_daemon"),
                       patch.object(account_choice, "prepare_launch")):
            self.enterContext(target)

    def launch(self, directory):
        command = self.root / "command"
        command.write_text(f"cd {shlex.quote(str(directory))} && exec claude")
        return iterm_tab.prepare_launches(account_launch_args(command))

    def test_repository_under_developer_is_trusted_in_every_claude_home(self):
        # The October 17 stop: ~/Developer itself was trusted, but not the repository inside it.
        repository = git_repository(self.developer / "odoo-enterprise-docker")
        (repository / "addons").mkdir()
        config = self.configs[1]
        data = json.loads(config.read_text())
        data["projects"][str(repository)] = {"allowedTools": ["Read"]}
        config.write_text(json.dumps(data))
        data = json.loads(self.configs[2].read_text())
        del data["projects"]
        self.configs[2].write_text(json.dumps(data))
        linked_config = self.root / "claude-dotfiles.json"
        self.configs[0].rename(linked_config)
        self.configs[0].symlink_to(linked_config)
        self.launch(repository / "addons")
        self.assertTrue(self.configs[0].is_symlink())
        for config in self.configs:
            with self.subTest(config=config):
                data = json.loads(config.read_text())
                self.assertIs(data["projects"][str(repository)]["hasTrustDialogAccepted"], True)
                self.assertEqual(data["oauthAccount"], {"emailAddress": "fixture@example.invalid"})
                self.assertEqual(config.stat().st_mode & 0o777, 0o600)
        self.assertEqual(claude_projects(self.configs[1])[str(repository)]["allowedTools"], ["Read"])
        self.assertFalse((self.root / "codex").exists())

    def test_worktree_of_developer_repository_trusts_main_and_worktree_roots(self):
        repository = git_repository(self.developer / "codex-skills")
        worktree = self.worktrees / "codex-skills" / "task"
        git_fixture("-C", str(repository), "worktree", "add", "--detach", str(worktree))
        self.launch(worktree)
        for config in self.configs:
            with self.subTest(config=config):
                projects = claude_projects(config)
                self.assertIs(projects[str(repository)]["hasTrustDialogAccepted"], True)
                self.assertIs(projects[str(worktree)]["hasTrustDialogAccepted"], True)

    def test_google_worktree_trust_preserves_settings_and_the_same_directory_boundary(self) -> None:
        repository = git_repository(self.developer / "repository")
        worktree = self.worktrees / "repository" / "task"
        git_fixture("-C", str(repository), "worktree", "add", "--detach", str(worktree))
        config = self.user / ".gemini/antigravity-cli/settings.json"
        config.parent.mkdir(parents=True)
        original = {"model": "fixture-model", "permissions": {"allow": ["fixture-rule"]}, "trustedWorkspaces": []}
        config.write_text(json.dumps(original))
        config.chmod(0o600)
        linked_config = self.root / "agy-dotfiles.json"
        config.rename(linked_config)
        config.symlink_to(linked_config)
        claude_before = [path.read_bytes() for path in self.configs]
        self.choice = {"provider": "google", "env": {}}
        command = self.root / "google-command"
        command.write_text(f"cd {shlex.quote(str(worktree))} && exec agy")
        args = account_launch_args(command)
        args.account_provider = "google"
        exchange = iterm_tab.claude_trust.exchange
        saves = []

        def concurrent_save(source: str | Path, target: str | Path) -> None:
            if Path(target).resolve() == config.resolve() and not saves:
                data = json.loads(config.read_text())
                data["parallel_save"] = "preserved"
                config.write_text(json.dumps(data))
                saves.append(target)
            exchange(source, target)

        with patch.object(iterm_tab.claim_history, "AGY_SETTINGS", config):
            with patch.object(iterm_tab.claude_trust, "exchange", side_effect=concurrent_save):
                iterm_tab.prepare_launches(args)
            after = json.loads(config.read_text())
            self.assertTrue(config.is_symlink())
            self.assertIn(str(worktree), after.pop("trustedWorkspaces"))
            self.assertEqual(after, {**{key: value for key, value in original.items() if key != "trustedWorkspaces"}, "parallel_save": "preserved"})
            self.assertEqual(config.stat().st_mode & 0o777, 0o600)
            self.assertEqual([path.read_bytes() for path in self.configs], claude_before)
            outside = git_repository(self.root / "outside-google")
            command.write_text(f"cd {shlex.quote(str(outside))} && exec agy")
            trusted = config.read_bytes()
            with self.assertRaises(ValueError):
                iterm_tab.prepare_launches(args)
            self.assertEqual(config.read_bytes(), trusted)

    def test_folders_outside_developer_refuse_before_any_write_or_launch_step(self):
        outside = git_repository(self.root / "outside")
        foreign = self.worktrees / "foreign"
        git_fixture("-C", str(outside), "worktree", "add", "--detach", str(foreign))
        escape = self.developer / "escape"
        escape.symlink_to(outside, target_is_directory=True)
        plain = self.worktrees / "plain"
        plain.mkdir()
        disguised = self.worktrees / "disguised"
        git_fixture("-C", str(outside), "worktree", "add", "--detach", str(disguised))
        pointer = (disguised / ".git").read_text().split(":", 1)[1].strip()
        (disguised / ".git").write_text(f"gitdir: {escape / Path(pointer).relative_to(outside)}\n")
        before = [config.read_bytes() for config in self.configs]
        for directory in (outside, foreign, escape, plain, disguised, self.developer.parent):
            with (self.subTest(directory=directory),
                  patch.object(account_choice, "prepare_launch") as prepare,
                  self.assertRaisesRegex(ValueError, "not trusted") as caught):
                self.launch(directory)
            prepare.assert_not_called()
            self.assertIn(str(self.configs[0]), str(caught.exception))
            self.assertEqual([config.read_bytes() for config in self.configs], before)

    def test_folder_outside_developer_launches_when_the_selected_home_already_trusts_it(self):
        outside = self.root / "outside"
        outside.mkdir()
        data = json.loads(self.configs[0].read_text())
        data["projects"][str(outside)] = {"hasTrustDialogAccepted": True}
        self.configs[0].write_text(json.dumps(data))
        before = [config.read_bytes() for config in self.configs]
        commands, _ = self.launch(outside)
        self.assertIn(str(outside), commands[0])
        self.assertEqual([config.read_bytes() for config in self.configs], before)

    def session_save(self):
        # Another Claude session saves a refreshed login from its own view of the file,
        # which does not include this launch's trust key.
        data = json.loads(self.configs[0].read_text())
        data["oauthAccount"] = {"emailAddress": "refreshed@example.invalid"}
        saved = self.homes[0] / ".claude.json.tmp.session"
        saved.write_text(json.dumps(data))
        os.replace(saved, self.configs[0])

    def assert_both_saves_kept(self, repository):
        data = json.loads(self.configs[0].read_text())
        self.assertEqual(data["oauthAccount"], {"emailAddress": "refreshed@example.invalid"})
        self.assertIs(data["projects"][str(repository)]["hasTrustDialogAccepted"], True)
        self.assertEqual(sorted(path.name for path in self.homes[0].iterdir()), [".claude.json"])

    def test_session_save_on_either_side_of_the_swap_is_kept(self) -> None:
        repository = git_repository(self.developer / "repository")
        exchange = iterm_tab.claude_trust.exchange
        seen: set[bool] = set()
        for save_before in (True, False):
            def concurrent_save(source: Path, target: Path, sb: bool = save_before) -> None:
                if sb and sb not in seen and Path(target) == self.configs[0]:
                    self.session_save()
                exchange(source, target)
                if not sb and sb not in seen and Path(target) == self.configs[0]:
                    self.session_save()
                if Path(target) == self.configs[0]:
                    seen.add(sb)

            data = json.loads(self.configs[0].read_text())
            data["projects"].pop(str(repository), None)
            data.pop("oauthAccount", None)
            self.configs[0].write_text(json.dumps(data))
            with self.subTest(save_before=save_before), patch.object(iterm_tab.claude_trust, "exchange", side_effect=concurrent_save):
                self.launch(repository)
                self.assert_both_saves_kept(repository)

    def test_missing_directory_or_home_config_refuses_without_partial_writes(self) -> None:
        command = self.root / "command"
        command.write_text("exec claude")
        with self.assertRaisesRegex(ValueError, "cd /absolute/repository"):
            iterm_tab.prepare_launches(account_launch_args(command))
        repository = git_repository(self.developer / "repository")
        spare_bytes = self.configs[1].read_bytes()
        self.configs[1].unlink()
        before = [self.configs[0].read_bytes(), self.configs[2].read_bytes()]
        with self.assertRaisesRegex(ValueError, "does not exist"):
            self.launch(repository)
        self.assertEqual([self.configs[0].read_bytes(), self.configs[2].read_bytes()], before)
        self.assertFalse(self.configs[1].exists())
        self.configs[1].write_bytes(spare_bytes)
        self.configs[2].unlink()
        self.launch(repository)
        self.assertFalse(self.configs[2].exists())
        for config in self.configs[:2]:
            with self.subTest(config=config):
                self.assertIs(claude_projects(config)[str(repository)]["hasTrustDialogAccepted"], True)


class TerminalTests(unittest.TestCase):
    def setUp(self) -> None:
        self.enterContext(patch.dict("sys.modules", {"iterm2": SimpleNamespace()}))
        self.enterContext(patch.object(iterm_tab, "check_launch_issue"))
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.enterContext(patch.object(iterm_tab, "CHROME_OPT_IN", self.root / "absent"))
        self.enterContext(patch.object(iterm_tab, "inspect_codex_daemon"))

        async def submit(_app: Any, session: Any, command: str, **_: Any) -> None:
            await iterm_tab.send(session, command, allow_tabs=True)

        self.enterContext(patch.object(iterm_tab, "submit_iterm_launch", side_effect=submit))
        self.enterContext(patch.object(iterm_tab, "folder_trust_writes", return_value=[]))

    def test_exit_send_reports_ended_only_for_matching_process_absence(self) -> None:
        for text, commands, absent, submit, ended in (
            ("/quit", ("codex",), True, True, True),
            ("/exit", ("claude",), True, True, True),
            ("/quit", ("node /opt/codex.js", "codex"), True, True, True),
            ("/quit", ("node /opt/codex.js", "codex"), (True, False), True, False),
            ("/quit", ("python codex_session_proxy.py", "codex"), True, True, True),
            ("/quit", ("codex",), False, True, False),
            ("/quit", ("claude",), True, True, False),
            ("/exit", ("codex", "claude"), True, True, False),
            ("message", ("codex",), True, True, False),
            ("/quit", ("codex",), True, False, False),
        ):
            processes = [(pid, "ttys001", command) for pid, command in enumerate(commands, 123)]
            with (self.subTest(text=text, commands=commands, absent=absent, submit=submit),
                  patch.object(session_liveness, "inventory", return_value=processes),
                  patch.object(session_liveness, "process_absent", side_effect=lambda pid, observed=absent:
                               observed[pid - 123] if isinstance(observed, tuple) else observed),
                  patch("asyncio.sleep", new=AsyncMock())):
                observer = iterm_tab.exit_observer(text, "/dev/ttys001")
                before = {"screen": [f"› {text}"], "input_line": {"line_index": 0, "style": "non_dim", "text": text}}
                for after in (before, ValueError("pane disappeared")):
                    read = AsyncMock(side_effect=[before, after])
                    press = AsyncMock()
                    if not ended and submit and isinstance(after, ValueError):
                        with self.assertRaises(iterm_tab.SendFailure):
                            asyncio.run(iterm_tab.submit_message("exact", text, submit, read, press, observer))
                        continue
                    result = asyncio.run(iterm_tab.submit_message("exact", text, submit, read, press, observer))
                    self.assertEqual(result["delivery"], "session_ended" if ended else "typed")
                    self.assertEqual(result["readback_required"], not ended)
                    self.assertEqual(press.await_count, int(submit))
        before = {"screen": ["› /quit"], "input_line": {"line_index": 0, "text": "/quit"}}
        with patch("asyncio.sleep", new=AsyncMock()):
            result = asyncio.run(iterm_tab.submit_message(
                "exact", "/quit", True, AsyncMock(side_effect=[before, ValueError("pane disappeared")]),
                AsyncMock(), Mock(side_effect=[False, True])))
        self.assertEqual(result["delivery"], "session_ended")
        self.assertFalse(result["readback_required"])
        for error in (OSError(), ValueError(), subprocess.TimeoutExpired("ps", 10)):
            with self.subTest(error=type(error)), patch.object(session_liveness, "inventory", side_effect=error):
                self.assertIsNone(iterm_tab.exit_observer("/quit", "/dev/ttys001"))

    def test_verified_send_queues_busy_codex_and_reports_observed_delivery(self) -> None:
        message = "Check the new scope"

        def readback(lines: list[str]) -> dict[str, Any]:
            screen, styles = iterm_tab.ansi_screen("\n".join(lines))
            return {"screen": screen, "input_line": iterm_tab.input_line(screen, styles)}

        busy = readback(["• Working", f"› {message}", "  tab to queue message"])
        queued = readback(["• Working", "• Queued follow-up inputs", f"  ↳ {message}", "› "])
        submitted = readback([f"› {message}", "• Working", "› "])
        idle = readback([f"› {message}", "? for shortcuts"])
        for before, after, submit, delivery, key in (
            (busy, queued, True, "queued", "\t"),
            (busy, submitted, True, "submitted", "\t"),
            (idle, submitted, True, "submitted", "\r"),
            (busy, busy, True, "typed", "\t"),
            (busy, busy, False, "typed", None),
            (busy, readback(["no visible prompt"]), True, "unknown", "\t"),
            (busy, readback(["• Queued follow-up inputs", "  ↳ Check the", "    new scope", "› "]), True, "queued", "\t"),
            (busy, readback(["› Check the", "  new scope", "• Working", "› "]), True, "submitted", "\t"),
            (readback(["• Queued follow-up inputs", f"  ↳ {message}", f"› {message}", "tab to queue message"]), queued, True, "unknown", "\t"),
        ):
            with self.subTest(delivery=delivery, key=key):
                read = AsyncMock(side_effect=[before, after])
                press = AsyncMock()
                result = asyncio.run(iterm_tab.submit_message("exact", message, submit, read, press))
                self.assertEqual(result["delivery"], delivery)
                self.assertEqual(result["readback_required"], delivery in {"typed", "unknown"})
                if key is None:
                    press.assert_not_awaited()
                else:
                    press.assert_awaited_once_with(key)

    def test_verified_iterm_send_reads_and_queues_through_same_target(self) -> None:
        message = "Check the new scope"
        for text, snapshots, expected_keys in (
            (message, ([f"› {message}", "tab to queue message"], ["• Queued follow-up inputs", f"  ↳ {message}", "› "]), [message, "\t"]),
            ("/quit", (["› /quit "], ["› /quit "]), ["/quit ", "\r"]),
        ):
            terminal = SimpleNamespace(session_id="exact", async_send_text=AsyncMock(), async_get_variable=AsyncMock(return_value=None))
            app = SimpleNamespace(terminal_windows=[SimpleNamespace(tabs=[SimpleNamespace(sessions=[terminal])])])
            args = argparse.Namespace(command="send", session_id="exact", text=text, text_file=None, verified_target=True, no_submit=False)
            frames = iter(snapshots)

            async def screen(f: Any = frames) -> SimpleNamespace:
                lines = next(f)
                return SimpleNamespace(number_of_lines=len(lines), line=lambda i: SimpleNamespace(
                    string=lines[i], string_at=lambda x: lines[i][x], style_at=lambda _x: SimpleNamespace(faint=False, inverse=False)))

            terminal.async_get_screen_contents = screen
            with self.subTest(text=text), patch("asyncio.sleep", new=AsyncMock()):
                result = asyncio.run(iterm_tab.operate(app, args))
            if text == message:
                self.assertEqual(result["delivery"], "queued")
            self.assertEqual([call.args[0] for call in terminal.async_send_text.await_args_list], expected_keys)

    def test_verified_send_read_failure_preserves_partial_delivery(self) -> None:
        press = AsyncMock()
        with self.assertRaises(iterm_tab.SendFailure) as caught:
            asyncio.run(iterm_tab.submit_message("exact", "message", True, AsyncMock(side_effect=RuntimeError("read failed")), press))
        press.assert_not_awaited()
        self.assertTrue(caught.exception.detail["text_sent"])
        self.assertTrue(caught.exception.detail["readback_required"])
        self.assertEqual(caught.exception.detail["submission"], "not_attempted")
        terminal = SimpleNamespace(session_id="exact", async_send_text=AsyncMock(side_effect=RuntimeError("RPC failed")))
        with self.assertRaises(iterm_tab.SendFailure) as caught:
            asyncio.run(iterm_tab.send(terminal, "draft"))
        self.assertIsNone(caught.exception.detail["text_sent"])
        self.assertTrue(caught.exception.detail["input_may_contain_text"])
        self.assertEqual(caught.exception.detail["submission"], "not_attempted")
        terminal = SimpleNamespace(session_id="exact", async_send_text=AsyncMock(side_effect=[None, RuntimeError("RPC failed")]))
        with self.assertRaises(iterm_tab.SendFailure) as caught:
            asyncio.run(iterm_tab.send(terminal, "draft"))
        self.assertEqual(caught.exception.detail["submission"], "unknown")
        self.assertTrue(caught.exception.detail["text_sent"])

    def test_account_launch_label_preserves_exec_and_does_not_escape_a_returning_worker(self) -> None:
        for harness, provider in (("claude", "anthropic"), ("codex", "openai")):
            agent = fixture_executable(self.root / harness, '#!/bin/sh\nprintf "%s" "$DISCORD_BLUE_SESSION_KIND"\n')
            choice = {"provider": provider, "env": {}}
            for replace in (True, False):
                invocation = ("exec " if replace else "") + shlex.quote(str(agent))
                prepared = iterm_tab.with_account(invocation, choice)
                after = '; printf "|%s" "${DISCORD_BLUE_SESSION_KIND-unlabelled}"'
                result = subprocess.run(["/bin/sh", "-c", "unset DISCORD_BLUE_SESSION_KIND; " + prepared + after],
                                        capture_output=True, text=True, check=True)
                self.assertEqual(result.stdout, "spawned" if replace else "spawned|unlabelled")
            command = self.root / f"{harness}-fresh"
            command.write_text(harness)
            commands, _ = iterm_tab.prepare_launches(account_launch_args(command, None))
            probe = commands[0].replace(harness + " ", "capture ", 1)
            result = subprocess.run(["/bin/sh", "-c", 'capture() { printf "%s" "$DISCORD_BLUE_SESSION_KIND"; }; ' + probe],
                                    capture_output=True, text=True, check=True)
            self.assertEqual(result.stdout, "spawned")
            after_fresh = subprocess.run(["/bin/sh", "-c", 'unset DISCORD_BLUE_SESSION_KIND; capture() { :; }; ' + probe
                                          + '; printf "%s" "${DISCORD_BLUE_SESSION_KIND-unlabelled}"'],
                                         capture_output=True, text=True, check=True)
            self.assertEqual(after_fresh.stdout, "unlabelled")

    def assert_file_settings_argument(self, command: str, path: str | Path, brief: str) -> None:
        args = shlex.split(command)
        separator = args.index("--")
        parser = argparse.ArgumentParser(add_help=False)
        parser.add_argument("--settings")
        options, _ = parser.parse_known_args(args[:separator])
        self.assertEqual(options.settings, str(path))
        self.assertEqual(args[separator + 1:], [brief])

    def test_claude_launch_sets_a_launch_window_so_the_autocompact_offer_cannot_block(self) -> None:
        def autocompact(command: str) -> list[str] | None:
            args = shlex.split(command)
            separator = args.index("--")
            parser = argparse.ArgumentParser(add_help=False)
            parser.add_argument("--autocompact", action="append")
            options, _ = parser.parse_known_args(args[:separator])
            self.assertEqual(args[separator + 1:], ["brief"])
            return options.autocompact

        self.assertEqual(autocompact(iterm_tab.append_brief("cd /work && exec claude", "brief")), ["auto"])
        for option in ("--autocompact 500k", "--autocompact=500k"):
            with self.subTest(option=option):
                self.assertEqual(autocompact(iterm_tab.append_brief(f"claude {option}", "brief")), ["500k"])
        self.assertNotIn("--autocompact", iterm_tab.append_brief("codex --remote unix://", "brief"))

    def test_every_claude_account_home_launches_denying_unanswerable_prompts_without_the_question_picker_or_auto_memory(self) -> None:
        default_home = ACCOUNTS_TOML.replace('env = { CLAUDE_CONFIG_DIR = "~/claude-main" }', 'env = {}')
        homes = [(text, name) for text in (ACCOUNTS_TOML, default_home) for name in ("main", "spare")]
        fake_claude = fixture_executable(self.root / "claude", f"#!{sys.executable}\nimport json, sys\nprint(json.dumps(sys.argv[1:]))\n")
        brief = "--permission-mode plan\nKeep $(touch injected) literal."
        commands = []
        for option in ("", "--allow-dangerously-skip-permissions", "--permission-mode auto", "--permission-mode=auto"):
            launch = f"cd / && exec {shlex.quote(str(fake_claude))} {option}"
            commands.append(iterm_tab.append_brief(launch, brief))
            for text, name in homes:
                choice = account_choice.choose("anthropic", accounts_config(text), AccountChoiceTests.snapshot(), None, name=name)
                commands.append(iterm_tab.with_account(launch, choice, brief))
        for command in commands:
            with self.subTest(command=command):
                args = json.loads(subprocess.run(["/bin/sh", "-c", command], capture_output=True, text=True, check=True).stdout)
                separator = args.index("--")
                parser = argparse.ArgumentParser(add_help=False)
                parser.add_argument("--permission-mode", action="append", required=True)
                parser.add_argument("--dangerously-skip-permissions", action="store_true")
                parser.add_argument("--disallowedTools", action="append")
                parser.add_argument("--settings")
                options, _ = parser.parse_known_args(args[:separator])
                self.assertEqual(options.permission_mode, ["auto"])
                self.assertFalse(options.dangerously_skip_permissions)
                self.assertEqual(options.disallowedTools, [iterm_tab.CLAUDE_QUESTION_TOOL])
                received = json.loads(options.settings)
                self.assertIs(received[iterm_tab.CLAUDE_AUTO_MEMORY_SETTING], False)
                self.assertIs(received["permissions"][iterm_tab.CLAUDE_UNATTENDED_DENY_SETTING], True)
                self.assertEqual(args[separator + 1 :], [brief])
        self.assertNotIn(iterm_tab.CLAUDE_QUESTION_TOOL, iterm_tab.append_brief("codex --remote unix://", "brief"))

    def test_claude_conflicting_or_incomplete_permission_modes_refuse_before_launch(self) -> None:
        for option in (
            "--permission-mode plan",
            "--permission-mode=bypassPermissions",
            "--permission-mode",
            "--permission-mode auto --permission-mode manual",
            "--dangerously-skip-permissions",
            "-- legacy prompt",
        ):
            with self.subTest(option=option), self.assertRaises(ValueError):
                iterm_tab.append_brief(f"claude {option}", "brief")
        for launch in ("codex --remote unix://", "agy"):
            self.assertNotIn("--permission-mode", iterm_tab.launch_words(iterm_tab.append_brief(launch, "brief")))

    def test_codex_launch_turns_off_memory_generation_over_the_command_file(self) -> None:
        for launch in ("codex --remote unix://", f"cd /work && exec codex -c {MEMORY_SETTING}=true"):
            with self.subTest(launch=launch):
                args = shlex.split(iterm_tab.append_brief(launch, "brief"))
                flags = args[:args.index("--")]
                overrides = [flags[i + 1] for i, flag in enumerate(flags[:-1]) if flag == "-c"]
                self.assertEqual(overrides[-1], f"{MEMORY_SETTING}=false")
                self.assertEqual(args[-1], "brief")

    def test_claude_launch_preserves_existing_settings_and_overrides_unattended_settings(self) -> None:
        settings: dict[str, Any] = {"model": "fixture-model", "permissions": {"allow": ["Read"]},
                                    iterm_tab.CLAUDE_SUGGESTION_SETTING: True, iterm_tab.CLAUDE_AUTO_MEMORY_SETTING: True}
        path = self.root / "settings.json"
        path.write_text(json.dumps(settings))
        for option in ("--settings " + shlex.quote(json.dumps(settings)),
                       "--settings=" + shlex.quote(json.dumps(settings))):
            with self.subTest(option=option):
                command = iterm_tab.append_brief(f"cd {shlex.quote(str(self.root))} && exec claude {option}", "brief")
                args = shlex.split(command)
                index = max(i for i, arg in enumerate(args) if arg == "--settings")
                received = json.loads(args[index + 1])
                self.assertEqual(received["model"], settings["model"])
                self.assertEqual(received["permissions"], {**settings["permissions"], iterm_tab.CLAUDE_UNATTENDED_DENY_SETTING: True})
                self.assertIs(received[iterm_tab.CLAUDE_SUGGESTION_SETTING], False)
                self.assertIs(received[iterm_tab.CLAUDE_AUTO_MEMORY_SETTING], False)
                self.assertEqual(args[-1], "brief")
        with self.assertRaises(ValueError):
            iterm_tab.append_brief(f"cd {shlex.quote(str(self.root))} && exec claude --settings settings.json", "brief")
        settings[iterm_tab.CLAUDE_SUGGESTION_SETTING] = False
        path.write_text(json.dumps(settings))
        with self.assertRaises(ValueError):
            iterm_tab.append_brief(f"cd {shlex.quote(str(self.root))} && exec claude --settings settings.json", "brief")
        settings[iterm_tab.CLAUDE_AUTO_MEMORY_SETTING] = False
        path.write_text(json.dumps(settings))
        with self.assertRaises(ValueError):
            iterm_tab.append_brief(f"cd {shlex.quote(str(self.root))} && exec claude --settings settings.json", "brief")
        settings["permissions"][iterm_tab.CLAUDE_UNATTENDED_DENY_SETTING] = True
        settings["env"] = {"FIXTURE_PRIVATE_VALUE": "opaque-fixture-value"}
        path.write_text(json.dumps(settings))
        for invocation in (f"cd {shlex.quote(str(self.root))} && exec claude --settings settings.json",
                           f"cd {shlex.quote(str(self.root))}&&exec claude --settings settings.json"):
            command = iterm_tab.append_brief(invocation, "brief")
            self.assertNotIn(settings["env"]["FIXTURE_PRIVATE_VALUE"], command)
            self.assert_file_settings_argument(command, "settings.json", "brief")
        self.assertEqual(json.loads(path.read_text()), settings)
        for bad in ("claude --settings settings.json", "cd relative&&exec claude --settings settings.json"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                iterm_tab.append_brief(bad, "brief")
        self.assertIn(shlex.quote(str(path)), iterm_tab.append_brief(f"claude --settings {shlex.quote(str(path))}", "brief"))

    def test_claude_launch_overrides_inherited_suggestion_environment(self) -> None:
        child = fixture_executable(self.root / "claude",
                                   f'#!{sys.executable}\nimport os\nprint(os.getenv({iterm_tab.CLAUDE_SUGGESTION_ENV!r}))\n')
        with patch.dict(os.environ, {iterm_tab.CLAUDE_SUGGESTION_ENV: "true"}):
            command = iterm_tab.with_account(f"exec {shlex.quote(str(child))}", {"provider": "anthropic", "env": {}}, "brief")
            result = subprocess.run(["/bin/sh", "-c", command], check=True, capture_output=True, text=True)
        self.assertNotEqual(result.stdout.strip(), "true")
        with self.assertRaises(ValueError):
            iterm_tab.with_account(f"env {iterm_tab.CLAUDE_SUGGESTION_ENV}=true claude", {"provider": "anthropic", "env": {}}, "brief")

    def test_inverse_cursor_suggestion_and_normal_typed_text_on_both_backends(self) -> None:
        for rest_dim, expected in ((True, "dim"), (False, "non_dim")):
            ansi = "❯ \x1b[7mc\x1b[0m" + ("\x1b[2m" if rest_dim else "") + "andidate\x1b[0m"
            lines, styles = iterm_tab.ansi_screen(ansi)
            self.assertEqual(iterm_tab.input_line(lines, styles)["style"], expected)
            text = "❯ candidate"
            line = SimpleNamespace(string=text, string_at=lambda x, t=text: t[x],
                                   style_at=lambda x, rd=rest_dim: SimpleNamespace(faint=rd and x > 2, inverse=x == 2))
            screen = SimpleNamespace(number_of_lines=1, line=lambda _i, ln=line: ln)
            self.assertEqual(iterm_tab.iterm_input_line(screen)["style"], expected)
        for captured, expected in (("❯ \x1b[2myes\x1b[0m", "dim"),
                                   ("❯ yes", "non_dim"),
                                   ("❯ \x1b[2myes\x1b[22m typed", "mixed"),
                                   ("\x1b[2mstatus\x1b[0m\n❯ yes", "non_dim"),
                                   ("❯ \x1b[38;2;2;22;0myes", "non_dim"),
                                   ("❯ \x1b[38:2:2:22:0myes", "non_dim"),
                                   ("❯ ", "empty"), ("no prompt", "unknown")):
            with self.subTest(captured=captured):
                lines, styles = iterm_tab.ansi_screen(captured)
                result = iterm_tab.input_line(lines, styles)
                self.assertEqual(result["style"], expected)
                self.assertFalse(result["director_input_verified"])
        for faint, expected in ((True, "dim"), (False, "non_dim"), (None, "unknown")):
            text = "❯ yes"
            line = SimpleNamespace(string=text, string_at=lambda x, t=text: t[x],
                                   style_at=lambda _x, f=faint: None if f is None else SimpleNamespace(faint=f, inverse=False))
            screen = SimpleNamespace(number_of_lines=1, line=lambda _i, ln=line: ln)
            terminal = SimpleNamespace(session_id="exact", async_get_screen_contents=AsyncMock(return_value=screen))
            app = SimpleNamespace(terminal_windows=[SimpleNamespace(tabs=[SimpleNamespace(sessions=[terminal])])])
            with self.subTest(faint=faint):
                result = asyncio.run(iterm_tab.operate(app, argparse.Namespace(command="read", session_id="exact")))
                self.assertEqual(result["screen"], [text])
                self.assertEqual(result["input_line"]["style"], expected)
                self.assertFalse(result["input_line"]["director_input_verified"])
        draft = "❯ draft"
        for line in (SimpleNamespace(string=draft, string_at=lambda x: draft[x]),
                     SimpleNamespace(string=draft, string_at=lambda _x: "", style_at=lambda _x: None)):
            screen = SimpleNamespace(number_of_lines=1, line=lambda _i, ln=line: ln)
            self.assertEqual(iterm_tab.iterm_input_line(screen)["style"], "unknown")
    def test_google_launch_loads_config_preserves_brief_and_writes_receipt(self) -> None:
        config_path = self.root / "supervisor.toml"
        config_path.write_text(GOOGLE_TOML)
        child = fixture_executable(self.root / "agy", f'#!{sys.executable}\nimport argparse\n'
                                   'parser = argparse.ArgumentParser()\n'
                                   'parser.add_argument("--dangerously-skip-permissions", action="store_true", required=True)\n'
                                   'parser.add_argument("--prompt-interactive", required=True)\n'
                                   'print(parser.parse_args().prompt_interactive, end="")\n')
        args, terminal, _window, app = launch_case(self.root, "cd / && exec " + shlex.quote(str(child)),
                                                   provider="google", account_config=config_path)
        brief = "--Google brief\nKeep $(touch injected) literal.\n" + BRIEF
        args.brief_file[0].write_text(brief)
        with (patch.object(account_choice, "read_snapshot", return_value=(google_snapshot(), None)),
              patch.object(iterm_tab.claude_trust, "plan", return_value=[]),
              patch.object(account_choice, "receipt_route", return_value={"storage_root": self.root})):
            result = asyncio.run(iterm_tab.operate(app, args))
        sent = terminal.async_send_text.await_args_list[0].args[0]
        command = sent.removeprefix("\x1b[200~").removesuffix("\x1b[201~")
        completed = subprocess.run(["/bin/sh", "-c", command], cwd=self.root, capture_output=True, text=True, check=True)
        self.assertEqual(completed.stdout, brief)
        self.assertEqual(result["account"]["account_binding"], account_choice.GOOGLE_ACCOUNT_BINDING)
        self.assertEqual(result["account"]["env_keys"], [])
        receipts = list((self.root / "Launch Receipts").glob("*.json"))
        self.assertEqual(len(receipts), 1)
        self.assertEqual(json.loads(receipts[0].read_text())["accountID"], result["account"]["account_id"])

    def test_google_wrong_harness_or_home_override_refuses_before_tabs_and_receipts(self) -> None:
        choice = account_choice.choose("google", accounts_config(GOOGLE_TOML), google_snapshot(), None)
        for command in ("codex", "claude", "HOME=/alt agy", "cd / && env HOME=/alt exec agy", "CODEX_HOME=/alt agy"):
            args, _terminal, window, app = launch_case(self.root, command, provider="google")
            with (self.subTest(command=command),
                  patch.object(account_choice, "select", return_value=choice),
                  patch.object(account_choice, "prepare_launch") as prepare,
                  patch.object(account_choice, "record_launch") as receipt,
                  self.assertRaises(ValueError)):
                asyncio.run(iterm_tab.operate(app, args))
            assert_untouched(prepare, receipt, window.async_create_tab)

    def test_brief_cannot_be_discarded_by_a_comment_or_shell_wrapper(self) -> None:
        for command in ("codex --remote unix:// # launch", "bash -c 'codex'",
                        "codex --remote unix://;", "codex --remote unix:// &&",
                        "codex --remote unix:// && exit", "dash -c 'codex'",
                        "/bin/ksh -c 'codex'"):
            with self.subTest(command=command), self.assertRaises(ValueError):
                iterm_tab.append_brief(command, "task")
        for settings in ("cd /work/sh && exec codex --add-dir /work/zsh",
                         'claude --allowedTools="Bash(git status)"', "codex -c key='a;b'",
                         "codex -c key='a #b'", "cd '/work/space dir' && exec codex"):
            with self.subTest(settings=settings):
                self.assertEqual(shlex.split(iterm_tab.append_brief(settings, "task"))[-1], "task")

    def test_brief_reaches_agent_as_one_literal_argument(self) -> None:
        child = fixture_executable(self.root / "claude", f'#!{sys.executable}\nimport sys\n'
                                   'args = sys.argv[1:]\n'
                                   'prompt = args[args.index("--") + 1:]\n'
                                   'print(len(prompt))\nprint(prompt[0])\n')
        brief = self.root / "brief.txt"
        content = "--Don't substitute $(touch injected) or `touch injected`\n\tFollow the issue.\n" + BRIEF
        brief.write_text(content)
        args, terminal, _window, app = launch_case(self.root, "cd / && exec " + shlex.quote(str(child)), brief_file=[brief])
        with (patch.object(account_choice, "select", return_value={"provider": "anthropic", "env": {}}),
              patch.object(account_choice, "prepare_launch"),
              patch.object(account_choice, "record_launch")):
            asyncio.run(iterm_tab.operate(app, args))
        sent = terminal.async_send_text.await_args_list[0].args[0]
        command = sent.removeprefix("\x1b[200~").removesuffix("\x1b[201~")
        result = subprocess.run(["/bin/sh", "-c", command], cwd=self.root, capture_output=True, text=True, check=True)
        self.assertEqual(result.stdout, "1\n" + content + "\n")
        self.assertFalse((self.root / "injected").exists())

    def test_invalid_batch_brief_refuses_every_launch(self) -> None:
        args, _, window, app = launch_case(self.root, "codex --remote unix://", "codex --remote unix://")
        args.brief_file[1].write_text("")
        with (patch.object(account_choice, "select_batch") as select,
              patch.object(account_choice, "record_launch") as receipt):
            for briefs in (args.brief_file, args.brief_file[:1], None):
                args.brief_file = briefs
                with self.subTest(briefs=briefs), self.assertRaises(ValueError):
                    asyncio.run(iterm_tab.operate(app, args))
                assert_untouched(select, receipt, window.async_create_tab)

    def test_missing_or_empty_brief_refuses_before_launch_side_effects(self) -> None:
        launch = self.root / "launch.txt"
        launch.write_text("codex --remote unix://")
        brief = self.root / "brief.txt"
        terminal, window, app = launch_terminal_fixture()
        args = account_launch_args([launch], "openai", brief_file=[brief])
        with (patch.object(account_choice, "select", return_value={"provider": "openai", "env": {}}) as select,
              patch.object(account_choice, "prepare_launch") as prepare,
              patch.object(account_choice, "record_launch") as receipt,
              patch.object(iterm_tab, "check_codex_daemon") as daemon):
            rules = iterm_tab.brief_rules_block()
            middle = len(rules) // 2
            edited = rules[:middle] + " edited " + rules[middle:]
            copy = self.root / "old/skills/supervisor/references/brief-rules.md"
            copy.parent.mkdir(parents=True)
            copy.write_text(f"<!-- brief-rules:start -->\n{edited}\n<!-- brief-rules:end -->\n")
            stale = (None, "", "   \n", "Do the task.",
                     "Rules: https://github.com/o/r/blob/0a1b2c3/skills/supervisor/references/brief-rules.md",
                     f"Rules: {iterm_tab.BRIEF_RULES_URL}.old", f"Rules: {iterm_tab.BRIEF_RULES_URL}%2Eold",
                     f"Rules: {iterm_tab.BRIEF_RULES_URL}/other.md", f"Rules: {iterm_tab.BRIEF_RULES}/other.md",
                     "Rules: skills/supervisor/references/brief-rules.md",
                     f"Rules: {copy}", f"Rules: {self.root / 'missing' / copy.relative_to(self.root / 'old')}",
                     "Do the task.\n" + edited)
            for content in stale:
                if content is not None:
                    brief.write_text(content)
                with self.subTest(content=content), self.assertRaises((ValueError, OSError)):
                    asyncio.run(iterm_tab.operate(app, args))
                assert_untouched(select, prepare, receipt, daemon, window.async_create_tab, terminal.async_send_text)

    def test_brief_links_or_includes_the_current_rules(self) -> None:
        rules = iterm_tab.brief_rules_block()
        for brief in (f"Do the task.\nRules for this brief: {iterm_tab.BRIEF_RULES_URL}",
                      f"Read {iterm_tab.BRIEF_RULES_URL}. Then start.",
                      f"Do the task. Rules: ({iterm_tab.BRIEF_RULES}#rules-every-brief-carries)",
                      "Do the task.\n\n" + " ".join(rules.split())):
            with self.subTest(brief=brief):
                iterm_tab.validate_brief_rules(brief)

    def test_codex_daemon_preflight_checks_selected_home_before_tabs_and_receipts(self) -> None:
        with tempfile.TemporaryDirectory(dir="/tmp") as folder:
            root = Path(folder)
            home = root / "selected home's"
            endpoint = home / "app-server-control/app-server-control.sock"
            endpoint.parent.mkdir(parents=True)
            choice = {"provider": "openai", "name": "selected", "source": "context-panel",
                      "reason": "use next", "env": {"CODEX_HOME": str(home)}}
            write_codex_project_fixture(root, home)
            args, terminal, window, app = launch_case(root, "codex --remote unix:// -C " + shlex.quote(str(root)), provider="openai")
            with (patch.dict(os.environ, {"CODEX_HOME": str(root / "inherited")}),
                  patch.object(account_choice, "select", return_value=choice),
                  patch.object(account_choice, "prepare_launch") as prepare,
                  patch.object(account_choice, "record_launch") as receipt,
                  patch.object(iterm_tab.subprocess, "run", return_value=SimpleNamespace(returncode=0)) as start):
                with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as daemon:
                    daemon.bind(str(endpoint))
                    daemon.listen()
                    result = asyncio.run(iterm_tab.operate(app, args))
                    self.assertEqual(result["session_id"], "new")
                    self.assertEqual(start.call_args.args[0], ["codex", "app-server", "daemon", "start"])
                    self.assertEqual(start.call_args.kwargs["env"]["CODEX_HOME"], str(home))
                    window.async_create_tab.assert_awaited_once_with(select=False)
                    receipt.assert_called_once_with(choice)
                    sent = terminal.async_send_text.await_args_list[0].args[0]
                    self.assertIn(f"export CODEX_HOME={shlex.quote(str(home))}", sent)
                for state in ("stale", "missing"):
                    if state == "missing":
                        endpoint.unlink()
                    window.async_create_tab.reset_mock()
                    terminal.async_send_text.reset_mock()
                    receipt.reset_mock()
                    prepare.reset_mock()
                    with self.subTest(state=state), self.assertRaises(ValueError) as refused:
                        asyncio.run(iterm_tab.operate(app, args))
                    reason = str(refused.exception)
                    self.assertIn(str(home), reason)
                    recovery = reason.split("run ", 1)[1].split(", then retry", 1)[0]
                    self.assertEqual(shlex.split(recovery), [f"CODEX_HOME={home}", "codex", "app-server", "daemon", "start"])
                    assert_untouched(window.async_create_tab, terminal.async_send_text, receipt, prepare)

    def test_codex_batch_checks_all_homes_before_first_launch(self) -> None:
        with tempfile.TemporaryDirectory(dir="/tmp") as folder:
            root = Path(folder)
            home = root / "ready"
            endpoint = home / "app-server-control/app-server-control.sock"
            endpoint.parent.mkdir(parents=True)
            choices = [{"provider": "openai", "env": {"CODEX_HOME": str(h)}} for h in (home, root / "down")]
            for choice in choices:
                write_codex_project_fixture(root, Path(choice["env"]["CODEX_HOME"]))
            command = "codex --remote unix:// -C " + shlex.quote(str(root))
            args, _, window, app = launch_case(root, command, command, provider="openai")
            with (socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as daemon,
                  patch.object(account_choice, "select_batch", return_value=choices),
                  patch.object(account_choice, "prepare_launch") as prepare,
                  patch.object(account_choice, "record_launch") as receipt,
                  patch.object(iterm_tab.subprocess, "run", return_value=SimpleNamespace(returncode=0)) as start):
                daemon.bind(str(endpoint))
                daemon.listen()
                with self.assertRaisesRegex(ValueError, str(root / "down")):
                    asyncio.run(iterm_tab.operate(app, args))
                assert_untouched(window.async_create_tab, prepare, receipt)
                self.assertEqual([call.kwargs["env"]["CODEX_HOME"] for call in start.call_args_list],
                                 [choice["env"]["CODEX_HOME"] for choice in choices])

    def test_codex_daemon_timeout_refuses_and_closes_probe(self) -> None:
        probe = Mock()
        probe.connect.side_effect = TimeoutError()
        adapter = Mock()
        adapter.__enter__ = Mock(return_value=probe)
        adapter.__exit__ = Mock(return_value=False)
        with (patch.object(iterm_tab.socket, "socket", return_value=adapter),
              patch.object(iterm_tab.subprocess, "run", return_value=SimpleNamespace(returncode=0)),
              self.assertRaisesRegex(ValueError, "TimeoutError")):
            iterm_tab.check_codex_daemon({"provider": "openai", "env": {"CODEX_HOME": "/selected"}})
        self.assertGreater(probe.settimeout.call_args.args[0], 0)
        adapter.__exit__.assert_called_once()

    def test_codex_native_start_recovers_missing_socket(self) -> None:
        with tempfile.TemporaryDirectory(dir="/tmp") as folder:
            home = Path(folder) / "selected"
            endpoint = home / "app-server-control/app-server-control.sock"
            endpoint.parent.mkdir(parents=True)
            choice = {"provider": "openai", "env": {"CODEX_HOME": str(home)}}
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as daemon:
                def native_start(argv: list[str], **kwargs: Any) -> SimpleNamespace:
                    self.assertFalse(endpoint.exists())
                    self.assertEqual(argv, ["codex", "app-server", "daemon", "start"])
                    self.assertEqual(kwargs["env"]["CODEX_HOME"], str(home))
                    daemon.bind(str(endpoint))
                    daemon.listen()
                    return SimpleNamespace(returncode=0)

                with patch.object(iterm_tab.subprocess, "run", side_effect=native_start) as start:
                    self.assertIsNone(iterm_tab.check_codex_daemon(choice))
                    start.assert_called_once()

    def test_codex_start_failure_refuses_before_socket_tabs_and_receipts(self) -> None:
        failures = [
            (SimpleNamespace(returncode=1, stderr="native startup failed", stdout=""), "native startup failed"),
            (SimpleNamespace(returncode=2, stderr="", stdout="startup diagnostic"), "startup diagnostic"),
            (FileNotFoundError("codex unavailable"), "FileNotFoundError"),
            (subprocess.TimeoutExpired("codex", 30), "TimeoutExpired"),
        ]
        choice = {"provider": "openai", "env": {"CODEX_HOME": str(self.root / "selected")}}
        write_codex_project_fixture(self.root, Path(choice["env"]["CODEX_HOME"]))
        args, _, window, app = launch_case(self.root, "codex --remote unix:// -C " + shlex.quote(str(self.root)), provider="openai")
        for failure, reason in failures:
            probe = Mock()
            with (self.subTest(reason=reason),
                  patch.object(account_choice, "select", return_value=choice),
                  patch.object(account_choice, "prepare_launch") as prepare,
                  patch.object(account_choice, "record_launch") as receipt,
                  patch.object(iterm_tab.subprocess, "run") as start):
                if isinstance(failure, Exception):
                    start.side_effect = failure
                else:
                    start.return_value = failure
                with asyncio.Runner() as runner:
                    runner.get_loop()
                    with patch.object(socket, "socket", probe), self.assertRaisesRegex(ValueError, reason) as refused:
                        runner.run(iterm_tab.operate(app, args))
                self.assertIn(choice["env"]["CODEX_HOME"], str(refused.exception))
                self.assertGreater(start.call_args.kwargs["timeout"], 0)
                assert_untouched(probe, window.async_create_tab, prepare, receipt)

    def test_claude_preflight_never_starts_codex(self) -> None:
        with patch.object(iterm_tab.subprocess, "run") as start, patch.object(iterm_tab.socket, "socket") as probe:
            self.assertIsNone(iterm_tab.check_codex_daemon({"provider": "anthropic", "env": {}}))
        assert_untouched(start, probe)

    def test_default_claude_launch_clears_inherited_profile_after_cd(self) -> None:
        config = accounts_config(ACCOUNTS_TOML.replace('env = { CLAUDE_CONFIG_DIR = "~/claude-main" }', 'env = {}'))
        choice = account_choice.choose("anthropic", config, AccountChoiceTests.snapshot(), None, name="main")
        fake_claude = fixture_executable(self.root / "claude", '#!/bin/sh\nprintf "%s\\n" "${CLAUDE_CONFIG_DIR+set}" "$1"\n')
        command = iterm_tab.with_account(f'cd / && {shlex.quote(str(fake_claude))} brief', choice)
        launched = subprocess.run(
            ["/bin/sh", "-c", command], capture_output=True, text=True, check=True,
            env={**os.environ, "CLAUDE_CONFIG_DIR": "/inherited/alternate"},
        )
        self.assertEqual(launched.stdout.splitlines(), ["", "brief"])
        self.assertIn(account_choice.ACCOUNT_VARIABLES["anthropic"],
                      iterm_tab.account_settings("env CLAUDE_CONFIG_DIR=/other claude", {account_choice.ACCOUNT_VARIABLES["anthropic"]}))
        with self.assertRaises(ValueError):
            iterm_tab.with_account("env CLAUDE_CONFIG_DIR=/other claude", choice)

    def test_exact_session_and_ambiguity(self) -> None:
        one = SimpleNamespace(session_id="id1")
        two = SimpleNamespace(session_id="id2")
        app = SimpleNamespace(terminal_windows=[SimpleNamespace(tabs=[SimpleNamespace(sessions=[one, two])])])
        self.assertIs(iterm_tab.select_session(app, "id1"), one)
        with self.assertRaises(ValueError):
            iterm_tab.select_session(app, "id")
        two.session_id = "id1"
        with self.assertRaises(ValueError):
            iterm_tab.select_session(app, "id1")

    def test_send_separate_return_and_broadcast_suppression(self) -> None:
        for text, expected in (("brief", "brief"), ("two\nlines", "\x1b[200~two\nlines\x1b[201~")):
            terminal = SimpleNamespace(session_id="term", async_send_text=AsyncMock())
            asyncio.run(iterm_tab.send(terminal, text))
            self.assertEqual(terminal.async_send_text.await_args_list[0].args, (expected,))
            self.assertEqual(terminal.async_send_text.await_args_list[1].args, ("\r",))
            self.assertTrue(all(call.kwargs["suppress_broadcast"] for call in terminal.async_send_text.await_args_list))
        with self.assertRaises(ValueError):
            asyncio.run(iterm_tab.send(terminal, "\x1bunsafe"))
        terminal.async_send_text.reset_mock()
        app = SimpleNamespace(terminal_windows=[SimpleNamespace(tabs=[SimpleNamespace(sessions=[terminal])])])
        with self.assertRaises(ValueError):
            asyncio.run(iterm_tab.operate(app, argparse.Namespace(command="send", session_id="term", verified_target=False)))
        terminal.async_send_text.assert_not_awaited()

    def test_launch_explicit_window_without_moving_focus(self) -> None:
        args, *_ = launch_case(self.root, "codex\n", provider=None)
        for sid, late in (("new", False), ("late", True)):
            terminal = SimpleNamespace(session_id=sid, async_send_text=AsyncMock())
            created = SimpleNamespace(tab_id="newtab", current_session=None if late else terminal)
            refreshed = SimpleNamespace(tab_id="newtab", current_session=terminal)
            previous = SimpleNamespace(async_select=AsyncMock(), async_send_text=AsyncMock())
            window = SimpleNamespace(window_id="chosen", async_create_tab=AsyncMock(return_value=created))
            app = SimpleNamespace(
                terminal_windows=[window],
                current_terminal_window=SimpleNamespace(current_tab=previous),
                async_refresh=AsyncMock(),
                get_tab_by_id=Mock(side_effect=[created, refreshed]),
            )
            result = asyncio.run(iterm_tab.operate(app, args))
            self.assertEqual(result["session_id"], sid)
            self.assertEqual(app.async_refresh.await_count, 2 if late else 0)
            if late:
                self.assertTrue(all(call.args == ("newtab",) for call in app.get_tab_by_id.call_args_list))
            window.async_create_tab.assert_awaited_once_with(select=False)
            assert_untouched(previous.async_select, previous.async_send_text)
            self.assertEqual(terminal.async_send_text.await_count, 2)
            self.assertEqual(terminal.async_send_text.await_args_list[-1].args, ("\r",))

    def test_session_wait_timeout_covers_stalled_refresh(self) -> None:
        async def stalled_refresh() -> None:
            await asyncio.Future()

        tab = SimpleNamespace(tab_id="newtab", current_session=None)
        for refresh in (AsyncMock(), AsyncMock(side_effect=stalled_refresh)):
            with self.subTest(stalled=bool(refresh.side_effect)):
                app = SimpleNamespace(async_refresh=refresh, get_tab_by_id=Mock(return_value=tab))
                with self.assertRaisesRegex(ValueError, "newtab.*no session after"):
                    asyncio.run(iterm_tab.wait_for_session(app, tab, timeout=0.01))
        previous = SimpleNamespace(async_select=AsyncMock(), async_send_text=AsyncMock())
        window = SimpleNamespace(window_id="chosen", async_create_tab=AsyncMock(return_value=tab))
        app = SimpleNamespace(
            terminal_windows=[window],
            current_terminal_window=SimpleNamespace(current_tab=previous),
            async_refresh=AsyncMock(),
            get_tab_by_id=Mock(return_value=tab),
        )
        wait = iterm_tab.wait_for_session

        async def short_wait(target_app: Any, target_tab: Any) -> Any:
            return await wait(target_app, target_tab, timeout=0.01)

        args, *_ = launch_case(self.root, "codex\n", provider=None)
        with (patch.object(iterm_tab, "wait_for_session", side_effect=short_wait),
              patch.object(iterm_tab, "send", new_callable=AsyncMock) as send,
              self.assertRaisesRegex(ValueError, "newtab.*no session after")):
            asyncio.run(iterm_tab.operate(app, args))
        window.async_create_tab.assert_awaited_once_with(select=False)
        assert_untouched(send, previous.async_select, previous.async_send_text)
        terminal = SimpleNamespace(async_send_text=AsyncMock())
        closed_app = SimpleNamespace(
            async_refresh=AsyncMock(),
            get_tab_by_id=Mock(return_value=None),
            current_terminal_window=SimpleNamespace(current_tab=SimpleNamespace(current_session=terminal)),
        )
        for closed_tab in (None, SimpleNamespace(tab_id="closed", current_session=None)):
            with self.subTest(tab=closed_tab), self.assertRaises(ValueError):
                asyncio.run(iterm_tab.wait_for_session(closed_app, closed_tab))
        terminal.async_send_text.assert_not_awaited()

    def test_codex_remote_launch_inherits_selected_home_after_cd(self) -> None:
        rows = [account_row("main", 0.6, []), account_row("spare", 0.5, [], cfg="cfg-spare")]
        for row in rows:
            row["provider"] = "openai"
            row["id"] = row["id"].replace("anthropic", "openai")
        config = accounts_config(ACCOUNTS_TOML.replace("anthropic", "openai").replace("CLAUDE_CONFIG_DIR", "CODEX_HOME"))
        choice = account_choice.choose("openai", config, {
            "accounts": rows,
            "answers": {"useNext": [{"provider": "openai", "accountID": "openai-def"}]},
        }, None, now=NOW)
        fake_codex = fixture_executable(self.root / "codex", '#!/bin/sh\nprintf "%s\\n" "$CODEX_HOME" "$@"\n')
        settings = ["--remote", "unix://", "-c", 'model="test-model"', "-c", "model_reasoning_effort=medium"]
        command = iterm_tab.with_account(f"cd / && {shlex.quote(str(fake_codex))} {shlex.join(settings)}", choice)
        launched = subprocess.run(["/bin/sh", "-c", command], capture_output=True, text=True, check=True)
        self.assertEqual(launched.stdout.splitlines(), [choice["env"]["CODEX_HOME"], *settings])

    def test_launch_on_chosen_account_prefixes_env_only(self) -> None:
        choice = account_choice.decision(accounts_config()["accounts"][1], "context-panel", "resets soonest")
        child = fixture_executable(self.root / "claude", f'#!{sys.executable}\nimport os, sys\n'
                                   'args = sys.argv[1:]\n'
                                   'print(os.getenv("CLAUDE_CONFIG_DIR"))\n'
                                   'print(os.getenv("CLAUDE_ACCOUNT_MOVE_ENABLED"))\n'
                                   'print(args[args.index("--") + 1])\n')
        args, terminal, window, app = launch_case(self.root, "cd / && " + shlex.quote(str(child)) + "\n")
        with (patch.object(account_choice, "select", return_value=choice),
              patch.object(account_choice, "record_launch") as receipt,
              patch.object(account_choice, "prepare_launch")):
            result = asyncio.run(iterm_tab.operate(app, args))
            args.command_file.write_text("env CLAUDE_CONFIG_DIR=/other claude\n")
            with self.assertRaisesRegex(ValueError, "already sets"):
                asyncio.run(iterm_tab.operate(app, args))
        sent = terminal.async_send_text.await_args_list[0].args[0].removeprefix("\x1b[200~").removesuffix("\x1b[201~")
        launched = subprocess.run(["/bin/sh", "-c", sent], capture_output=True, text=True, check=True)
        self.assertEqual(launched.stdout.splitlines(), [choice["env"]["CLAUDE_CONFIG_DIR"], "1", BRIEF])
        window.async_create_tab.assert_awaited_once_with(select=False)
        receipt.assert_called_once_with(choice)
        self.assertEqual(result["account"]["env_keys"], ["CLAUDE_CONFIG_DIR"])
        self.assertNotIn("env", result["account"])

    def test_batch_creates_one_count_only_receipt_before_each_command(self) -> None:
        args, *_ = launch_case(self.root, "claude brief-0", "claude brief-1")
        snapshot = AccountChoiceTests.snapshot()
        config = accounts_config()
        config["snapshot_command"] = ["reader", "--storage-root", str(self.root)]
        counts_at_send: list[int] = []

        async def submit(_text: str, **_kwargs: Any) -> None:
            counts_at_send.append(len(list((self.root / "Launch Receipts").glob("*.json"))))

        terminals = [SimpleNamespace(session_id=f"session-{i}", async_send_text=AsyncMock(side_effect=submit)) for i in range(2)]
        tabs = [SimpleNamespace(tab_id=f"tab-{i}", current_session=t) for i, t in enumerate(terminals)]
        window = SimpleNamespace(window_id="chosen", async_create_tab=AsyncMock(side_effect=tabs))
        app = SimpleNamespace(terminal_windows=[window], current_terminal_window=None)
        with patch.object(account_choice, "load_config", return_value=config), patch.object(account_choice, "read_snapshot", return_value=(snapshot, None)):
            results = asyncio.run(iterm_tab.operate(app, args))
        self.assertEqual([r["account"]["name"] for r in results], ["spare", "main"])
        self.assertEqual(counts_at_send, [1, 1, 2, 2])
        receipts = [json.loads(p.read_text()) for p in (self.root / "Launch Receipts").glob("*.json")]
        self.assertCountEqual([r["accountID"] for r in receipts], ["anthropic-def", "anthropic-abc"])
        for receipt in receipts:
            self.assertEqual(set(receipt), {"schemaVersion", "provider", "accountID", "launchedAt"})

    def test_new_cli_requires_provider_before_connecting_to_iterm(self) -> None:
        fake = SimpleNamespace(run_until_complete=Mock())
        with (patch.dict("sys.modules", {"iterm2": fake}),
              patch.object(sys, "argv", ["iterm_tab.py", "new", "--window-id", "window", "--command-file", "launch.txt", "--brief-file", "brief.txt"]),
              self.assertRaises(SystemExit) as failed):
            iterm_tab.main()
        self.assertEqual(failed.exception.code, 2)
        fake.run_until_complete.assert_not_called()
        args, _, window, app = launch_case(self.root, "", provider=None)
        for command, pattern in (
            ("env CODEX_HOME=/manual codex brief", "account settings need --account-provider"),
            ("export CLAUDE_CONFIG_DIR=/manual && claude brief", "account settings need --account-provider"),
            ("codex --remote unix:///daemon.sock -C /work", "--account-provider openai"),
            ("cd /work && exec codex --remote=unix://", "--account-provider openai"),
            ("codex --remote unix://\x1b", ""),
            ("codex --remote unix://\t", ""),
        ):
            args.command_file.write_text(command)
            with self.subTest(command=command), self.assertRaisesRegex(ValueError, pattern):
                asyncio.run(iterm_tab.operate(app, args))
        window.async_create_tab.assert_not_awaited()
        with self.assertRaises(ValueError):
            asyncio.run(iterm_tab.operate(SimpleNamespace(terminal_windows=[], current_terminal_window=None),
                                          argparse.Namespace(command="new", window_id="missing")))

    def test_account_setters_reject_override_but_briefs_and_other_variables_work(self) -> None:
        choice = account_choice.decision(accounts_config()["accounts"][1], "context-panel", "test")
        for command in ("CLAUDE_CONFIG_DIR=/other claude brief", "cd / && env CLAUDE_CONFIG_DIR=/other claude brief",
                        "export CLAUDE_CONFIG_DIR=/other && claude brief", "declare -x CLAUDE_CONFIG_DIR=/other; claude brief",
                        "unset CLAUDE_CONFIG_DIR && claude brief", "env -u CLAUDE_CONFIG_DIR claude brief",
                        "env --unset=CLAUDE_CONFIG_DIR claude brief", "env -uCLAUDE_CONFIG_DIR claude brief",
                        "exec env CLAUDE_CONFIG_DIR=/other claude brief", "command env CLAUDE_CONFIG_DIR=/other claude brief",
                        "time CLAUDE_CONFIG_DIR=/other claude brief", "{ CLAUDE_CONFIG_DIR=/other claude brief; }",
                        "zsh -lc 'CLAUDE_CONFIG_DIR=/other claude brief'", "eval 'CLAUDE_CONFIG_DIR=/other claude brief'",
                        "env -P /usr/bin CLAUDE_CONFIG_DIR=/other claude brief", "env -S 'CLAUDE_CONFIG_DIR=/other claude brief'",
                        "env -i claude brief", "env - claude brief", "readonly CLAUDE_CONFIG_DIR=/other; claude brief",
                        "CLAUDE_CONFIG_DIR+=/other claude brief",
                        "bash --noprofile --norc -c 'CLAUDE_CONFIG_DIR=/other claude brief'",
                        "env TERM=xterm-256color zsh -lc 'CLAUDE_CONFIG_DIR=/other claude brief'",
                        "env FOO=1 env CLAUDE_CONFIG_DIR=/other claude brief",
                        "FOO=1 exec env CLAUDE_CONFIG_DIR=/other claude brief",
                        "fish -c 'set -gx CLAUDE_CONFIG_DIR /other; claude brief'",
                        "sh -c -- 'CLAUDE_CONFIG_DIR=/other claude brief'",
                        "zsh -c -l 'CLAUDE_CONFIG_DIR=/other claude brief'",
                        "fish --command 'set -gx CLAUDE_CONFIG_DIR /other; claude brief'",
                        "fish --command='set -gx CLAUDE_CONFIG_DIR /other; claude brief'",
                        "cd /x; and set -gx CLAUDE_CONFIG_DIR /other; and claude brief",
                        "env -S'CLAUDE_CONFIG_DIR=/other claude brief'",
                        "env --split-string='CLAUDE_CONFIG_DIR=/other claude brief'"):
            with self.subTest(command=command), self.assertRaises(ValueError):
                self.assertIn(account_choice.ACCOUNT_VARIABLES["anthropic"],
                              iterm_tab.account_settings(command, {account_choice.ACCOUNT_VARIABLES["anthropic"]}))
                iterm_tab.with_account(command, choice)
        for command in ("bash --noprofile --norc -c 'claude brief'",
                        "env TERM=xterm-256color claude 'Discuss CLAUDE_CONFIG_DIR=/x'",
                        "fish -c 'set -gx TERM xterm; claude brief'"):
            with self.subTest(allowed=command):
                self.assertFalse(iterm_tab.account_settings(command, account_choice.ACCOUNT_VARIABLES.values()))
        with self.assertRaisesRegex(ValueError, "already sets CODEX_HOME"):
            iterm_tab.with_account("CODEX_HOME=/manual codex brief", choice)
        fixture_executable(self.root / "claude", '#!/bin/sh\nprintf "%s\\n" "$CLAUDE_CONFIG_DIR" "$1"\n')
        env = {**os.environ, "PATH": f"{self.root}:{os.environ['PATH']}"}
        command = "MY_CLAUDE_CONFIG_DIR=example claude 'Discuss CLAUDE_CONFIG_DIR=/example and CODEX_HOME=/example'"
        result = subprocess.run(["/bin/sh", "-c", iterm_tab.with_account(command, choice)], env=env, capture_output=True, text=True, check=True)
        self.assertEqual(result.stdout.splitlines(), [choice["env"]["CLAUDE_CONFIG_DIR"], "Discuss CLAUDE_CONFIG_DIR=/example and CODEX_HOME=/example"])
        brief = self.root / "brief.txt"
        content = "Don't change CLAUDE_CONFIG_DIR=/example; discuss the setting."
        brief.write_text(content)
        prepared = iterm_tab.with_account(f'claude "$(cat {shlex.quote(str(brief))})"', choice)
        result = subprocess.run(["/bin/sh", "-c", prepared], env=env, capture_output=True, text=True, check=True)
        self.assertEqual(result.stdout.splitlines(), [choice["env"]["CLAUDE_CONFIG_DIR"], content])

    def test_unwritable_receipt_root_refuses_before_any_tab_and_creates_no_receipt(self) -> None:
        choice = account_choice.choose("anthropic", accounts_config(), AccountChoiceTests.snapshot(), None)
        choice["storage_root"] = self.root / "missing-store"
        args, _, window, app = launch_case(self.root, "claude brief")
        with patch.object(account_choice, "select", return_value=choice), self.assertRaises(ValueError) as failed:
            asyncio.run(iterm_tab.operate(app, args))
        window.async_create_tab.assert_not_awaited()
        self.assertNotIn(str(self.root), str(failed.exception))
        self.assertFalse(choice["storage_root"].exists())
        choice["storage_root"] = self.root
        account_choice.prepare_launch(choice)
        self.assertEqual(list((self.root / "Launch Receipts").iterdir()), [])
        with patch.object(account_choice.os, "fsync", side_effect=OSError("disk full")), self.assertRaises(ValueError):
            account_choice.prepare_launch(choice)
        self.assertEqual(list((self.root / "Launch Receipts").iterdir()), [])
        reasons: dict[int, str] = {}
        for code in (errno.EPERM, errno.EACCES):
            refusal = PermissionError(code, os.strerror(code))
            with patch.object(account_choice.tempfile, "NamedTemporaryFile", side_effect=refusal), self.assertRaises(ValueError) as failed:
                account_choice.prepare_launch({"storage_root": self.root})
            self.assertNotIn(str(self.root), str(failed.exception))
            reasons[code] = str(failed.exception)
        self.assertIn("--record-launch", reasons[errno.EPERM])
        self.assertNotIn("--record-launch", reasons[errno.EACCES])

    def test_partial_batch_failure_preserves_started_and_failed_launch_identities(self) -> None:
        args, *_ = launch_case(self.root, "claude brief", "claude brief")
        choices = account_choice.choose_batch("anthropic", accounts_config(), AccountChoiceTests.snapshot(), None, count=2)
        for choice in choices:
            choice["storage_root"] = self.root
        terminals = [SimpleNamespace(session_id=f"session-{i}", async_send_text=AsyncMock()) for i in range(2)]
        tabs = [SimpleNamespace(tab_id=f"tab-{i}", current_session=t) for i, t in enumerate(terminals)]
        window = SimpleNamespace(window_id="chosen", async_create_tab=AsyncMock(side_effect=tabs))
        app = SimpleNamespace(terminal_windows=[window], current_terminal_window=None)
        with (patch.object(account_choice, "select_batch", return_value=choices),
              patch.object(account_choice, "record_launch", side_effect=[self.root / "receipt.json", PermissionError("private-root")]),
              self.assertRaises((ValueError, OSError)) as caught):
            asyncio.run(iterm_tab.operate(app, args))
        detail = getattr(caught.exception, "detail", {})
        self.assertEqual(detail["launched"][0]["session_id"], "session-0")
        self.assertIsNone(detail["failed_launch"]["tab_id"])
        self.assertEqual(window.async_create_tab.await_count, 1)
        self.assertTrue(detail["mutation_started"])
        self.assertFalse(detail["failed_launch"]["receipt_written"])
        self.assertEqual(detail["failed_launch"]["submission"], "not_attempted")
        self.assertIn("private-root", detail["reason"])
        terminals[1].async_send_text.assert_not_awaited()

    def test_receipt_failure_prevents_command_submission(self) -> None:
        args, terminal, window, app = launch_case(self.root, "claude brief")
        choice = account_choice.choose("anthropic", accounts_config(), AccountChoiceTests.snapshot(), None)
        choice["storage_root"] = self.root
        with (patch.object(account_choice, "select", return_value=choice),
              patch.object(account_choice, "record_launch", side_effect=OSError("disk full")),
              patch.object(account_choice, "prepare_launch"),
              self.assertRaises(iterm_tab.LaunchFailure)):
            asyncio.run(iterm_tab.operate(app, args))
        terminal.async_send_text.assert_not_awaited()
        terminal.async_send_text.side_effect = Exception("private RPC payload")
        with patch.object(account_choice, "select", return_value=choice), self.assertRaises(iterm_tab.LaunchFailure) as failed:
            asyncio.run(iterm_tab.operate(app, args))
        self.assertEqual(len(list((self.root / "Launch Receipts").glob("*.json"))), 1)
        self.assertEqual(failed.exception.detail["failed_launch"]["submission"], "unknown")
        self.assertTrue(failed.exception.detail["failed_launch"]["receipt_written"])
        self.assertEqual(failed.exception.detail["failed_launch"]["tab_id"], window.async_create_tab.return_value.tab_id)
        self.assertNotIn("private RPC payload", json.dumps(failed.exception.detail))

    def test_batch_refusal_and_bad_second_command_create_no_tabs_or_receipts(self) -> None:
        args, _, window, app = launch_case(self.root, "claude brief", "env CLAUDE_CONFIG_DIR=/other claude")
        choices = account_choice.choose_batch("anthropic", accounts_config(), AccountChoiceTests.snapshot(), None, count=2)
        with (patch.object(account_choice, "select_batch", return_value=choices),
              patch.object(account_choice, "record_launch") as receipt,
              patch.object(account_choice, "prepare_launch"),
              self.assertRaisesRegex(ValueError, "already sets")):
            asyncio.run(iterm_tab.operate(app, args))
        assert_untouched(window.async_create_tab, receipt)
        with patch.object(account_choice, "select_batch", side_effect=ValueError("no choice")), self.assertRaises(ValueError):
            asyncio.run(iterm_tab.operate(app, args))
        window.async_create_tab.assert_not_awaited()

    def test_process_verification_preserves_scripts_missing_tty_and_malformed_inventory(self) -> None:
        entry = {"pid": 123, "tty": "ttys001"}
        for command in ("bash build.sh", "zsh -c 'while :; do :; done'", "/bin/sh /tmp/task.sh"):
            with self.subTest(command=command), self.assertRaises(ValueError):
                session_liveness.verify_process_exit(entry, rows=[(20, "ttys001", command)])
        session_liveness.verify_process_exit(entry, rows=[(20, "ttys001", "-zsh"), (21, "ttys001", "/usr/bin/login -fp user")])
        with self.assertRaises(ValueError):
            session_liveness.verify_process_exit(entry, rows=[(20, "ttys999", "-zsh")], require_tty=True)
        self.assertEqual(session_liveness.process_rows("123 ttys001 /bin/claude\n"), [(123, "ttys001", "/bin/claude")])
        with self.assertRaises(ValueError):
            session_liveness.process_rows("unexpected")
        with self.assertRaises(ValueError):
            session_liveness.verify_process_exit({}, rows=[])


if __name__ == "__main__":
    unittest.main()
