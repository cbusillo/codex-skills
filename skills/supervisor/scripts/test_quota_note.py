#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.13"
# ///
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import quota_note

NOW = datetime(2026, 12, 4, 15, tzinfo=timezone.utc)
NOTE = {"signature": "a1b2c3d4", "full": "Quota guide (full)\n- OpenAI has spare quota.", "brief": "OpenAI spare until Thu."}


class QuotaNoteTests(unittest.TestCase):
    def setUp(self) -> None:
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def show(self, note: dict | None = None, session: str | None = "session-a", now: datetime = NOW) -> str | None:
        note = NOTE if note is None else note
        env = {"CODE_HOME": str(self.home)} | ({"CLAUDE_CODE_SESSION_ID": session} if session else {})
        return quota_note.show(note, env=env, home=self.home, now=now)

    def test_a_session_sees_the_full_note_once_then_the_brief_until_the_state_changes(self) -> None:
        self.assertEqual(self.show(), NOTE["full"])
        self.assertTrue((self.show(now=NOW + timedelta(hours=2)) or "").endswith(NOTE["brief"]))
        changed = NOTE | {"signature": "e5f6a7b8"}
        self.assertEqual(self.show(changed, now=NOW + timedelta(hours=3)), changed["full"])

    def test_sessions_are_independent_and_unknown_callers_always_get_the_full_note(self) -> None:
        self.show()
        self.assertEqual(self.show(session="session-b"), NOTE["full"])
        self.assertEqual(self.show(session=None), NOTE["full"])
        self.assertEqual(self.show(session=None), NOTE["full"])

    def test_the_full_note_returns_after_a_day_even_without_a_change(self) -> None:
        self.show()
        self.assertEqual(self.show(now=NOW + quota_note.REFRESH_AFTER), NOTE["full"])
        self.assertEqual(self.show(now=NOW - timedelta(hours=1)), NOTE["full"])

    def test_a_state_file_without_a_timezone_falls_back_to_the_full_note(self) -> None:
        state = quota_note.state_directory({"CODE_HOME": str(self.home)}, self.home)
        state.mkdir(parents=True)
        (state / "session-a.json").write_text('{"signature": "a1b2c3d4", "at": "2026-12-04T14:00:00"}')
        self.assertEqual(self.show(), NOTE["full"])

    def test_a_snapshot_without_a_complete_note_shows_nothing(self) -> None:
        self.assertIsNone(quota_note.from_snapshot({"answers": {"quotaNote": {"signature": "x", "full": ""}}}))
        self.assertIsNone(quota_note.show(quota_note.from_snapshot(None)))
        self.assertIsNone(quota_note.from_snapshot({"answers": ["unavailable"]}))
        self.assertEqual(quota_note.from_snapshot({"answers": {"quotaNote": NOTE}}), NOTE)


if __name__ == "__main__":
    unittest.main()
