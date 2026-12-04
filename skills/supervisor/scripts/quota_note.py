# /// script
# requires-python = ">=3.13"
# ///

import json
import os
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

REFRESH_AFTER = timedelta(days=1)
FORGET_AFTER = timedelta(days=7)
SESSION_VARIABLES = ("CLAUDE_CODE_SESSION_ID", "CODEX_THREAD_ID", "CODEX_SESSION_ID")


def calling_session(env) -> str | None:
    return next((env[name] for name in SESSION_VARIABLES if env.get(name)), None)


def state_directory(env, home: Path) -> Path:
    return Path(env.get("CODE_HOME") or home / ".code").expanduser() / "skill-data/supervisor/quota-notes"


def from_snapshot(snapshot) -> dict | None:
    answers = snapshot.get("answers") if isinstance(snapshot, dict) else None
    note = answers.get("quotaNote") if isinstance(answers, dict) else None
    if isinstance(note, dict) and all(isinstance(note.get(key), str) and note[key] for key in ("signature", "full", "brief")):
        return note
    return None


def show(note: dict | None, *, env=None, home: Path | None = None, now: datetime | None = None) -> str | None:
    if note is None:
        return None
    env = os.environ if env is None else env
    session = calling_session(env)
    if session is None:
        return note["full"]
    now = now or datetime.now(timezone.utc)
    directory = state_directory(env, home or Path.home())
    path = directory / (re.sub(r"[^A-Za-z0-9_.-]", "_", session) + ".json")
    shown = last_shown(path)
    if shown and shown["signature"] == note["signature"] and timedelta() <= now - shown["at"] < REFRESH_AFTER:
        return f"Quota unchanged since {shown['at'].astimezone():%-I:%M %p}: {note['brief']}"
    try:
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        forget_old(directory, now)
        written = path.with_name(f".{path.name}.{os.getpid()}")
        written.write_text(json.dumps({"signature": note["signature"], "at": now.isoformat()}), encoding="utf-8")
        written.replace(path)
    except OSError:
        pass
    return note["full"]


def last_shown(path: Path) -> dict | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        at = datetime.fromisoformat(data["at"])
        return {"signature": data["signature"], "at": at} if at.tzinfo else None
    except (OSError, ValueError, KeyError, TypeError):
        return None


def forget_old(directory: Path, now: datetime) -> None:
    for path in directory.glob("*.json"):
        try:
            if now - datetime.fromtimestamp(path.stat().st_mtime, timezone.utc) > FORGET_AFTER:
                path.unlink()
        except OSError:
            continue
