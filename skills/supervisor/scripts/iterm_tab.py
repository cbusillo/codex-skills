#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.13"
# dependencies = [
#     "iterm2==2.30",
#     "websockets==17.4",
#     "zstandard==0.25.0",
# ]
# ///
"""Target iTerm or tmux sessions by exact identity; separate text and Return sends."""

import argparse
import asyncio
from collections.abc import Awaitable, Callable, Coroutine, Iterator, Sequence
from contextlib import contextmanager
from datetime import datetime
from functools import wraps
import errno
import json
import importlib
import os
import re
import shlex
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import time
import tomllib
import uuid
from pathlib import Path
from typing import Any, NamedTuple

import account_choice
import claude_trust
import agent_tools
import gui_launch
import claim_history
from session_record import LAUNCH_LEDGER_ENV, read_ledger

CLAUDE_SUGGESTION_SETTING = "promptSuggestionEnabled"
CLAUDE_AUTO_MEMORY_SETTING = "autoMemoryEnabled"
CLAUDE_UNATTENDED_SETTINGS = (CLAUDE_SUGGESTION_SETTING, CLAUDE_AUTO_MEMORY_SETTING)
CLAUDE_UNATTENDED_DENY_SETTING = "denyInsteadOfPrompting"
CLAUDE_SUGGESTION_ENV = "CLAUDE_CODE_ENABLE_PROMPT_SUGGESTION"
CLAUDE_AUTOCOMPACT_OPTION = "--autocompact"
CLAUDE_QUESTION_TOOL = "AskUserQuestion"
# Codex draws its first screen seconds after exec (3.3s from an isolated home
# on Chris-Studio; account and MCP startup add more), so watch for its
# hook-review prompt until the brief's turn runs, within this bound.
CODEX_PROMPT_WINDOW = 20.0
LAUNCH_TIMEOUT = 30.0
# The agent each terminal-launchable provider runs; Grok has none.
TERMINAL_AGENTS = {"openai": "codex", "anthropic": "claude", "google": "agy"}
EXIT_READBACK_ATTEMPTS = 5
EXIT_READBACK_INTERVAL = 0.2
# The catalog's Chrome opt-in; with it, browser tools come only from the pinned server.
CHROME_OPT_IN = Path(__file__).resolve().parents[3] / ".local" / "chrome.toml"
# Every brief carries the reviewed rules, by link or as an unchanged copy (Q587).
BRIEF_RULES = Path(__file__).resolve().parents[1] / "references" / "brief-rules.md"
BRIEF_RULES_URL = "https://github.com/cbusillo/codex-skills/blob/main/skills/supervisor/references/brief-rules.md"
# A link to main stays current; a pinned commit, relative path or longer name does not.
# The link ends at an anchor, whitespace, a closing delimiter or sentence punctuation.
_BRIEF_RULES_TAIL = (re.escape("skills/supervisor/references/brief-rules.md")
                     + r"(?=#|$|[\s)>\]`'\"]|[.,;:](?:\s|$))")
BRIEF_RULES_URL_LINK = re.compile(r"https://github\.com/[\w.-]+/[\w.-]+/blob/main/" + _BRIEF_RULES_TAIL)
# An absolute path counts only when that file holds the current rules block.
BRIEF_RULES_PATH_LINK = re.compile(r"(?<![^\s(<\[`'\"])(/(?:[^\s:()<>\[\]`'\"]+/)?" + _BRIEF_RULES_TAIL + ")")



class SendFailure(ValueError):
    """Input may have reached the terminal; never append another command blindly."""

    def __init__(self, identity, submission, reason, text_sent=True):
        self.detail = {"status": "send_failed", "session_id": identity,
                       "text_sent": text_sent, "submission": submission,
                       "input_may_contain_text": True, "readback_required": True,
                       "error": reason,
                       "next_action": "Read the exact session before any next send. If unsubmitted, "
                                      "clear with verified-target clear (Ctrl-U) and verify empty input."}
        text_outcome = "text was sent" if text_sent else "text send outcome unknown"
        super().__init__(text_outcome + "; submission " + submission + "; input may still contain text")


def _is_horizontal_border(line: str) -> bool:
    return re.fullmatch(r"\s*─{3,}\s*", line) is not None


def _is_slash_menu_row(lines: Sequence[str], index: int) -> bool:
    for border_index in range(index - 1, -1, -1):
        if _is_horizontal_border(lines[border_index]):
            return (
                border_index >= 2
                and _is_horizontal_border(lines[border_index - 2])
                and re.match(r"^\s*[❯›>]\s?(.*)$", lines[border_index - 1]) is not None
            )
    return False


def input_line(lines, styles):
    """Report the last visible agent prompt's styling, never its author or authority."""
    for index in range(len(lines) - 1, -1, -1):
        match = re.match(r"^\s*[❯›>]\s?(.*)$", lines[index])
        if not match:
            continue
        if _is_slash_menu_row(lines, index):
            continue
        text = match.group(1)
        flags = [styles[index][x] for x in range(match.start(1), len(lines[index]))
                 if not lines[index][x].isspace()]
        # Claude renders the first suggestion character as an inverse cursor.
        if flags and flags[0] == "cursor" and len(flags) > 1 and all(f is True for f in flags[1:]):
            flags = flags[1:]
        if not flags:
            style = "empty"
        elif None in flags:
            style = "unknown"
        elif all(f is True for f in flags):
            style = "dim"
        elif any(f is True for f in flags):
            style = "mixed"
        else:
            style = "non_dim"
        return {"line_index": index, "text": text, "style": style,
                "director_input_verified": False}
    return {"line_index": None, "text": None, "style": "unknown",
            "director_input_verified": False}


def ansi_screen(captured):
    """Decode tmux capture-pane -e SGR faint attributes alongside plain text."""
    lines, styles = [], []
    faint, inverse = False, False
    for raw in captured.splitlines():
        text, flags, offset = "", [], 0
        for match in re.finditer(r"\x1b(?:\[([0-9;:]*)m|\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\))", raw):
            chunk = raw[offset:match.start()]
            text += chunk
            flags.extend(["cursor" if inverse else faint] * len(chunk))
            params = match.group(1).split(";") if match.group(1) is not None else []
            i = 0
            while i < len(params):
                value = params[i]
                if value in {"38", "48", "58"} and i + 1 < len(params):
                    # RGB components (including 2 and 22) are not intensity codes.
                    i += 5 if params[i + 1] == "2" else 3
                    continue
                if value in {"", "0", "22"}:
                    faint = False
                    if value in {"", "0"}:
                        inverse = False
                elif value == "2":
                    faint = True
                elif value == "7":
                    inverse = True
                elif value == "27":
                    inverse = False
                i += 1
            offset = match.end()
        chunk = raw[offset:]
        lines.append(text + chunk)
        styles.append(flags + ["cursor" if inverse else faint] * len(chunk))
    return lines, styles


def iterm_input_line(screen):
    lines, styles = [], []
    for i in range(screen.number_of_lines):
        line = screen.line(i)
        lines.append(line.string)
        flags, consumed = [], 0
        try:
            # Wide characters can use two cells. Keep optional style data bounded.
            for cell in range(2 * len(line.string)):
                if consumed >= len(line.string):
                    break
                value = line.string_at(cell)
                style = line.style_at(cell)
                flag = None if style is None else "cursor" if style.inverse else style.faint
                flags.extend([flag] * len(value))
                consumed += len(value)
            if consumed != len(line.string):
                flags = [None] * len(line.string)
        except (AttributeError, IndexError):
            flags = [None] * len(line.string)
        styles.append(flags)
    return input_line(lines, styles)


class LaunchFailure(ValueError):
    """Preserve launch identities so a partial batch is never mistaken for refusal."""

    def __init__(self, launched, failed, error):
        if isinstance(error, account_choice.PartialReceiptFailure):
            failed.update(receipt_written=True, receipt_path=str(error.target))
        reason = str(error) if isinstance(error, ValueError) else type(error).__name__
        if isinstance(error, OSError):
            reason += f": {error}"
        self.detail: dict[str, Any] = {"status": "launch_failed", "reason": reason,
                       "mutation_started": bool(launched) or failed.get("mutation_started", bool(failed.get("tab_id"))),
                       "launched": launched, "failed_launch": failed,
                       "next_action": "List and read these tabs before retrying; earlier launches may be running."}
        if isinstance(error, StartupFailure):
            self.detail["failed_launch"]["startup"] = error.snapshot
            if error.snapshot.get("blocked_prompt"):
                self.detail["status"] = "launch_blocked"
        super().__init__(reason)


class StartupFailure(ValueError):
    def __init__(self, snapshot):
        self.snapshot = snapshot
        if snapshot.get("blocked_prompt"):
            reason = f"startup blocked by {snapshot['blocked_prompt']} prompt; inspect the exact terminal; do not relaunch or grant trust automatically"
        else:
            reason = ("terminal exited during startup; inspect its last output before retrying"
                      if snapshot["dead"] else
                      "startup observation unavailable; submitted agent may be running; inspect before retrying")
        super().__init__(reason)


class InputRefused(ValueError):
    pass


@contextmanager
def input_preflight():
    try:
        yield
    except Exception as error:
        raise InputRefused(str(error)) from error


class CloseUncertain(ValueError):
    pass


def empty_agent_input(readback: dict) -> bool:
    return (readback.get("input_line") or {}).get("style") in {"empty", "dim"}


def startup_prompt_window(choice):
    """Only Codex shows the hook-review prompt; other launches keep the short check."""
    return CODEX_PROMPT_WINDOW if choice and choice["provider"] == "openai" else 0.0


def running_turn(screen, submitted):
    """A Codex status row such as "• Working (0s • esc to interrupt)".

    The echoed launch command, brief included, is not evidence; an unknown
    row format only means the full prompt window is used.
    """
    return any(re.match(r"\s*[^\w\s]?\s*\w[\w ]*\(\d+[hms].*\besc to interrupt\b", line)
               and line.strip() not in submitted.casefold()
               for line in screen.splitlines())


async def verify_startup(read, timeout=2.0, prompt_window=0.0, submitted=""):
    """Observe immediate exit or native trust prompts; not full readiness."""
    deadline = time.monotonic() + timeout
    # A running turn is past every startup prompt; stop watching there.
    watch_until = max(deadline, time.monotonic() + prompt_window)
    last_dead = None
    collect_until = deadline
    while True:
        try:
            snapshot = await read()
        except Exception as error:
            if last_dead is not None:
                raise StartupFailure({**last_dead, "observation_error": type(error).__name__}) from error
            raise
        if not snapshot["dead"]:
            screen = "\n".join(snapshot.get("screen", [])).casefold()
            choice = r"(?m)^[\s│┃|]*[›❯>]?\s*(?:[12][.)]\s*)?"
            if (re.search(choice + r"trust all and\s+continue\b", screen)
                    and re.search(choice + r"continue without trusting\b", screen)):
                raise StartupFailure({**snapshot, "blocked_prompt": "hook_trust"})
            if running_turn(screen, submitted):
                watch_until = deadline
        if snapshot["dead"]:
            if last_dead is None:
                # A death seen late in the prompt watch gets the same window
                # to collect its cause as one seen at launch.
                collect_until = max(deadline, time.monotonic() + timeout)
            last_dead = snapshot
        # tmux can observe PTY EOF before SIGCHLD supplies the exit status.
        # Keep the failure, but use the remaining window to collect its cause.
        awaiting_status = (last_dead is not None and last_dead.get("exit_status") == ""
                           and not last_dead.get("exit_signal"))
        if last_dead is not None and (not awaiting_status or time.monotonic() >= collect_until):
            raise StartupFailure(last_dead)
        if last_dead is None and time.monotonic() >= watch_until:
            return
        await asyncio.sleep(min(0.2, max(0, (collect_until if last_dead else watch_until) - time.monotonic())))


async def submit_iterm_launch(app, session, command, prompt_window=0.0):
    import iterm2

    last_screen = []
    async with iterm2.SessionTerminationMonitor(app.connection) as monitor:
        async def terminated():
            while await monitor.async_get() != session.session_id:
                pass

        termination = asyncio.create_task(terminated())
        try:
            # Replace the interactive shell so any agent exit ends this exact
            # terminal, even when the launch file didn't itself use exec.
            submitted = "exec /bin/zsh -c " + shlex.quote(command)
            await send(session, submitted, allow_tabs=True)

            async def read():
                nonlocal last_screen
                await app.async_refresh()
                matches = [s for s in sessions(app) if s.session_id == session.session_id]
                if termination.done() and termination.exception() is not None:
                    raise ValueError("iTerm termination monitor failed")
                dead = termination.done() or len(matches) != 1
                if matches:
                    try:
                        screen = await matches[0].async_get_screen_contents()
                        last_screen = [screen.line(i).string for i in range(screen.number_of_lines)][-80:]
                    except Exception:
                        if not dead:
                            raise
                return {"dead": dead, "screen": last_screen}

            try:
                # The shell echoes the quoted text as sent, wrapped at the
                # terminal width; compare screen rows against that text.
                await verify_startup(read, prompt_window=prompt_window, submitted=submitted)
            except StartupFailure:
                raise
            except Exception as error:
                raise StartupFailure({"dead": None, "screen": last_screen,
                                      "observation_error": type(error).__name__}) from error
        finally:
            termination.cancel()
            await asyncio.gather(termination, return_exceptions=True)


def sessions(app):
    return [
        session
        for window in app.terminal_windows
        for tab in window.tabs
        for session in tab.sessions
    ]


def select_session(app, session_id):
    matches = [session for session in sessions(app) if session.session_id == session_id]
    if len(matches) != 1:
        raise ValueError(f"expected one session matching id; found {len(matches)}")
    return matches[0]


def validate_text(text, allow_tabs=False):
    allowed = "\n\t" if allow_tabs else "\n"
    if not text or any(ord(c) < 32 and c not in allowed for c in text):
        raise ValueError("text must be nonempty with no terminal control characters")


def brief_rules_block(path=BRIEF_RULES):
    """Return the marked rules block from a brief rules reference."""
    text = read_launch_text(Path(path))
    start, end = "<!-- brief-rules:start -->", "<!-- brief-rules:end -->"
    if text.count(start) != 1 or text.count(end) != 1:
        raise ValueError(f"{path} needs exactly one marked rules block")
    return text.split(start, 1)[1].split(end, 1)[0].strip()


def current_rules_path(path, rules):
    try:
        return brief_rules_block(path) == rules
    except (OSError, ValueError):
        return False


def validate_brief_rules(brief):
    rules = brief_rules_block()
    if (BRIEF_RULES_URL_LINK.search(brief)
            or any(current_rules_path(path, rules) for path in BRIEF_RULES_PATH_LINK.findall(brief))
            or " ".join(rules.split()) in " ".join(brief.split())):
        return
    raise ValueError(f"brief must link the current Supervisor brief rules ({BRIEF_RULES_URL} or {BRIEF_RULES}) "
                     "or include their rules block unchanged")


def launch_parts(command_text):
    """Validate a direct agent invocation and return its executable and settings."""
    lexer = shlex.shlex(command_text, posix=True, punctuation_chars=";&|()<>")
    lexer.whitespace_split = True
    lexer.commenters = ""
    tokens = list(lexer)
    directory = None
    reason = "brief delivery needs a direct agent invocation; use cd PATH && exec AGENT SETTINGS"
    if (not tokens or "\n" in command_text or tokens.count("&&") > 1
            or any(token.startswith("#")
                   or (all(c in ";&|()<>" for c in token) and token != "&&") for token in tokens)):
        raise ValueError(reason)
    if "&&" in tokens:
        separator = tokens.index("&&")
        prefix = tokens[:separator]
        if len(prefix) != 2 or prefix[0] != "cd":
            raise ValueError(reason)
        directory = prefix[1]
        tokens = tokens[separator + 1:]
    words = tokens
    while words and (re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", words[0])
                     or words[0] in {"exec", "command", "nohup", "time", "env"}):
        words = words[1:]
    if not words or Path(words[0]).name not in {"codex", "claude", "agy"}:
        raise ValueError(reason)
    return words, directory


def launch_words(command_text):
    return launch_parts(command_text)[0]


def launch_agent(command_text):
    """Identify a direct invocation, optionally after cd, using the brief parser."""
    return Path(launch_words(command_text)[0]).name


def claude_settings(command_text, words):
    source = None
    for index, word in enumerate(words[1:], 1):
        if word == "--settings":
            if index + 1 >= len(words):
                raise ValueError("Claude --settings requires a JSON object or file")
            source = words[index + 1]
        elif word.startswith("--settings="):
            source = word.split("=", 1)[1]
    settings = {}
    if source is not None:
        try:
            if source.lstrip().startswith("{"):
                settings = json.loads(source)
            else:
                path = Path(source).expanduser()
                directory = launch_parts(command_text)[1]
                if not path.is_absolute():
                    if directory is None:
                        raise ValueError()
                    directory_path = Path(directory).expanduser()
                    if not directory_path.is_absolute():
                        raise ValueError()
                    path = directory_path / path
                settings = json.loads(read_launch_text(path))
                # Keep file settings in the file: inlining exposes private values
                # and changes the base for relative permission rules.
                if (isinstance(settings, dict) and all(settings.get(key) is False for key in CLAUDE_UNATTENDED_SETTINGS)
                        and isinstance(settings.get("permissions"), dict)
                        and settings["permissions"].get(CLAUDE_UNATTENDED_DENY_SETTING) is True):
                    return None
                raise ValueError()
            if not isinstance(settings, dict) or not isinstance(settings.get("permissions", {}), dict):
                raise ValueError()
        except (ValueError, OSError):
            raise ValueError("Claude --settings must be a readable literal JSON object or file; "
                             f"file settings must set {' and '.join(CLAUDE_UNATTENDED_SETTINGS)} to false "
                             f"and permissions.{CLAUDE_UNATTENDED_DENY_SETTING} to true; "
                             "use an absolute file path for shell-expanded paths") from None
    return {**settings, **dict.fromkeys(CLAUDE_UNATTENDED_SETTINGS, False),
            "permissions": {**settings.get("permissions", {}), CLAUDE_UNATTENDED_DENY_SETTING: True}}


def codex_daemon_without_ingress(command_text):
    words = launch_words(command_text)
    return Path(words[0]).name == "codex" and any(
        word == "--remote" or word.startswith("--remote=") for word in words[1:])


def append_brief(command_text, brief):
    """Append a literal prompt only to a direct invocation, optionally after cd."""
    words = launch_words(command_text)
    agent = Path(words[0]).name
    if agent == "claude":
        if "--" in words[1:]:
            raise ValueError("Claude launches need --permission-mode auto before the prompt; put the prompt in --brief-file")
        for index, word in enumerate(words[1:], 1):
            if (
                word == "--dangerously-skip-permissions"
                or word == "--permission-mode"
                and words[index + 1 : index + 2] != ["auto"]
                or word.startswith("--permission-mode=")
                and word != "--permission-mode=auto"
            ):
                raise ValueError("Claude launches require --permission-mode auto; remove conflicting permission flags")
        if not any(word == "--permission-mode" or word.startswith("--permission-mode=") for word in words[1:]):
            command_text += " --permission-mode auto"
        settings = claude_settings(command_text, words)
        if settings is not None:
            command_text += " --settings " + shlex.quote(json.dumps(settings))
        command_text += f" --disallowedTools {CLAUDE_QUESTION_TOOL}"
        # A launch-flag window stops the autocompact offer dialog, which an unattended
        # session cannot answer; "auto" keeps the window Claude Code tunes for the model.
        if not any(word == CLAUDE_AUTOCOMPACT_OPTION or word.startswith(CLAUDE_AUTOCOMPACT_OPTION + "=")
                   for word in words[1:]):
            command_text += f" {CLAUDE_AUTOCOMPACT_OPTION} auto"
    elif agent == "codex":
        from codex_session_proxy import MEMORY_SETTING
        command_text += " -c " + shlex.quote(f"{MEMORY_SETTING}=false")
    elif agent == "agy" and "--dangerously-skip-permissions" not in words[1:]:
        command_text += " --dangerously-skip-permissions"
    prompt_option = " --prompt-interactive=" if agent == "agy" else " -- "
    return command_text + prompt_option + shlex.quote(brief)


async def send(session, text, submit=True, allow_tabs=False):
    with input_preflight():
        if resume_input(text):
            validate_resume_input(text, tty=await session.async_get_variable("tty"))
        validate_text(text, allow_tabs=allow_tabs)
    if "\n" in text or "\t" in text:
        text = "\x1b[200~" + text + "\x1b[201~"
    try:
        await session.async_send_text(text, suppress_broadcast=True)
    except Exception as error:
        raise SendFailure(session.session_id, "not_attempted", "text send outcome unknown", text_sent=None) from error
    if submit:
        await asyncio.sleep(0.4)
        try:
            await session.async_send_text("\r", suppress_broadcast=True)
        except Exception as error:
            raise SendFailure(session.session_id, "unknown", "Return send failed") from error


def message_sections(readback: dict[str, Any]) -> tuple[str, str]:
    lines = readback["screen"][:readback["input_line"]["line_index"]]
    queued = next((i for i, line in enumerate(lines)
                   if line.strip() in {"• Queued follow-up inputs", "• Queued messages"}), len(lines))
    def normalize(rows: list[str]) -> str:
        return "\n".join(" ".join(line.split()) for line in rows)

    return normalize(lines[:queued]), normalize(lines[queued:])


def close_codex_slash_popup(text: str) -> str:
    return text + " " if text == "/quit" else text


def exit_observer(text: str, tty: str | None) -> Callable[[], bool] | None:
    import session_liveness

    families = {"/quit": {"codex"}, "/exit": {"claude", "agy"}}.get(text)
    if not families or not tty:
        return None
    try:
        rows = session_liveness.inventory()
    except (OSError, ValueError, subprocess.SubprocessError):
        return None
    candidates = []
    for pid, terminal, command in rows:
        if terminal != tty.removeprefix("/dev/"):
            continue
        argv = session_liveness.harness_arguments(command)
        if argv:
            candidates.append((pid, session_liveness.harness_family(argv[0])))
    native = {candidate_family for _, candidate_family in candidates if candidate_family is not None}
    if len(native) != 1 or not native <= families:
        return None
    return lambda: all(session_liveness.process_absent(candidate_pid) for candidate_pid, _ in candidates)


async def submit_message(
    identity: str, text: str, submit: bool,
    read: Callable[[], Awaitable[dict[str, Any]]],
    press: Callable[[str], Awaitable[None]],
    ended: Callable[[], bool] | None = None,
) -> dict[str, Any]:
    submission = "not_attempted"
    pressed = False
    after = None
    failure = None
    key = "\r"
    try:
        await asyncio.sleep(0.4)
        before = await read()
        prompt = before["input_line"]
        if prompt["line_index"] is not None:
            footer = before["screen"][prompt["line_index"] + 1:]
            if (before["screen"][prompt["line_index"]].lstrip().startswith("›")
                    and any(re.search(r"\btab to queue(?: message)?\b", line) for line in footer)):
                key = "\t"
        if submit:
            if text in {"/quit", "/exit"} and ((prompt.get("text") or "").rstrip() != text or key != "\r"):
                raise SendFailure(identity, "not_attempted", "exit input changed or would be queued")
            submission = "unknown"
            await press(key)
            pressed = True
            await asyncio.sleep(0.4)
        after = await read() if submit else before
    except SendFailure:
        raise
    except Exception as error:
        failure = error
    if pressed and ended:
        for attempt in range(EXIT_READBACK_ATTEMPTS if failure else 1):
            if attempt:
                await asyncio.sleep(EXIT_READBACK_INTERVAL)
            if ended():
                return {"session_id": identity, "sent": True, "delivery": "session_ended",
                        "submission_key": key, "readback_required": False}
    if failure is not None:
        raise SendFailure(identity, submission, "message submission or readback failed") from failure
    assert after is not None
    delivery = "unknown"
    current = after["input_line"]
    if current["style"] in {"non_dim", "mixed"} and current["text"]:
        delivery = "typed"
    elif current["style"] in {"empty", "dim"}:
        normalized = r"\s+".join(re.escape(word) for word in text.split())
        previous_sections = message_sections(before)
        for index, section in enumerate(message_sections(after)):
            prefix = r"[›❯>]" if index == 0 else "↳"
            pattern = rf"(?m)^{prefix} {normalized}(?=\n|$)"
            if len(re.findall(pattern, section)) > len(re.findall(pattern, previous_sections[index])):
                delivery = "submitted" if index == 0 else "queued"
    return {"session_id": identity, "sent": True, "delivery": delivery,
            "submission_key": key if submit else None, "readback": after,
            "readback_required": delivery in {"typed", "unknown"}}


async def wait_for_session(app, tab, timeout=10.0):
    """Refresh only the created tab's identity until its session is available."""
    if tab is None:
        raise ValueError("new tab identity unavailable; run list and inspect before retrying")
    tab_id = tab.tab_id
    try:
        async with asyncio.timeout(timeout):
            while True:
                if tab.current_session:
                    return tab.current_session
                await app.async_refresh()
                tab = app.get_tab_by_id(tab_id)
                if tab is None:
                    raise ValueError(f"new tab {tab_id} closed before its session was available")
                if not tab.current_session:
                    await asyncio.sleep(0.1)
    except TimeoutError as error:
        raise ValueError(
            f"new tab {tab_id} has no session after {timeout:g}s; inspect it before retrying"
        ) from error


def account_settings(command_text, keys, depth=0):
    """Find shell setters, rather than matching text inside a brief argument."""
    if depth >= 5:
        raise ValueError("nested launch commands are too deep; use one invocation and a brief file")
    lexer = shlex.shlex(command_text, posix=True, punctuation_chars=";&|()")
    lexer.whitespace_split = True
    segments = [[]]
    for token in lexer:
        if token and all(c in ";&|()" for c in token):
            segments.append([])
        else:
            segments[-1].append(token)
    found = set()
    for words in segments:
        index = 0
        while index < len(words):
            if Path(words[index]).name in {"exec", "command", "nohup", "time", "builtin", "{",
                                          "then", "do", "else", "!", "and", "or", "not", "begin"}:
                wrapper = Path(words[index]).name
                index += 1
                while index < len(words) and words[index].startswith("-"):
                    if wrapper == "exec" and words[index] == "-c":
                        found.update(keys)
                    if wrapper == "exec" and words[index] == "-a":
                        index += 1
                    index += 1
            elif re.match(r"^[A-Za-z_][A-Za-z0-9_]*\+?=", words[index]):
                found.add(words[index].split("=", 1)[0].rstrip("+"))
                index += 1
            else:
                break
        if index == len(words):
            continue
        command = Path(words[index]).name
        args = words[index + 1:]
        if command in {"export", "declare", "typeset", "local", "readonly", "unset", "set"}:
            found.update(arg.split("=", 1)[0].rstrip("+") for arg in args if not arg.startswith("-"))
        elif command in {"eval", "sh", "bash", "zsh", "dash", "fish"}:
            body = " ".join(args) if command == "eval" else ""
            if command != "eval":
                for i, arg in enumerate(args):
                    if command == "fish" and arg.startswith("--command="):
                        body = arg.split("=", 1)[1]
                        break
                    if re.fullmatch(r"-[A-Za-z]*c[A-Za-z]*", arg) or (command == "fish" and arg == "--command"):
                        tail = args[i + 1:]
                        while tail and tail[0].startswith("-"):
                            tail = tail[1:]
                        body = tail[0] if tail else ""
                        break
            found.update(account_settings(body, keys, depth + 1))
        elif command == "env":
            index = 0
            while index < len(args):
                arg = args[index]
                if arg in {"-i", "--ignore-environment", "-"}:
                    found.update(keys)
                elif arg in {"-P", "-C", "--chdir"}:
                    index += 1
                elif arg in {"-S", "--split-string"}:
                    index += 1
                    if index < len(args):
                        found.update(account_settings(args[index], keys, depth + 1))
                elif arg.startswith("--split-string="):
                    found.update(account_settings(arg.split("=", 1)[1], keys, depth + 1))
                elif arg.startswith("-S"):
                    found.update(account_settings(arg[2:], keys, depth + 1))
                elif arg in {"-u", "--unset"}:
                    index += 1
                    if index < len(args):
                        found.add(args[index])
                elif arg.startswith("--unset="):
                    found.add(arg.split("=", 1)[1])
                elif arg.startswith("-u"):
                    found.add(arg[2:])
                elif "=" in arg and not arg.startswith("-"):
                    found.add(arg.split("=", 1)[0])
                elif not arg.startswith("-"):
                    found.update(account_settings(shlex.join(args[index:]), keys, depth + 1))
                    break
                index += 1
    return found.intersection(keys)


def codex_daemon_endpoint(home):
    return home / "app-server-control" / "app-server-control.sock"


class DaemonRefusal(ValueError):
    def __init__(self, state, active_threads=None, inventory_error=None):
        self.state = state
        self.active_threads = active_threads
        self.inventory_error = inventory_error
        inventory = ("active threads unknown" if active_threads is None
                     else f"{active_threads} active thread(s)")
        detail = f"; {inventory_error}" if inventory_error else ""
        super().__init__(f"Codex daemon admission {state}; {inventory}{detail}. "
                         "Do not restart or stop it. Wait for it to exit, or select another "
                         "Context Panel account with --account; inspect active threads before any manual restart")


def inspect_codex_daemon(home, directory=None):
    """Check admission; inventory only explains a draining refusal, never permits restart."""
    from websockets.sync.client import unix_connect

    deadline = time.monotonic() + 10
    with unix_connect(str(codex_daemon_endpoint(home)), open_timeout=2, close_timeout=1,
                      max_size=32 * 1024 * 1024) as ws:
        request_id = 0

        def request(method, params):
            nonlocal request_id
            request_id += 1
            ws.send(json.dumps({"id": request_id, "method": method, "params": params}))
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise ValueError(f"daemon {method} timed out")
                try:
                    message = json.loads(ws.recv(timeout=remaining))
                except TimeoutError as error:
                    raise ValueError(f"daemon {method} timed out") from error
                if message.get("id") == request_id:
                    return message

        def result(method, params):
            response = request(method, params)
            if "error" in response or not isinstance(response.get("result"), dict):
                error = response.get("error")
                code = error.get("code") if isinstance(error, dict) else None
                raise ValueError(f"daemon {method} read failed (RPC code {code})")
            return response["result"]

        result("initialize", {"clientInfo": {"name": "supervisor_launch_preflight", "version": "1"}})
        ws.send(json.dumps({"method": "initialized", "params": {}}))
        # The daemon gates thread/resume before parsing the native UUID. An
        # invalid UUID cannot load/create a thread or run its hooks. There is
        # currently no read-only draining flag in the native protocol.
        probe = request("thread/resume", {"threadId": "supervisor-launch-preflight-invalid-id"})
        error = probe.get("error", {})
        if not isinstance(error, dict):
            raise DaemonRefusal("unknown")
        message = error.get("message", "")
        if not isinstance(message, str):
            raise DaemonRefusal("unknown")
        if error.get("code") == -32600 and message.startswith("invalid session id:"):
            if directory is None:
                return None
            try:
                return result("plugin/list", {"cwds": [str(directory)], "marketplaceKinds": ["local"]})
            except Exception:
                return {"inventory_error": "Codex plugin inventory unavailable; daemon admission passed"}
        if "Server is draining" not in message:
            raise DaemonRefusal("unknown")

        # Admission is already refused. A concurrent thread unload, storage
        # failure or slow inventory must not obscure that known draining state.
        active, inventory_error = 0, None
        cursor, seen = None, set()
        try:
            while True:
                page = result("thread/loaded/list", {"cursor": cursor, "limit": 100})
                if not isinstance(page.get("data"), list):
                    raise ValueError("daemon thread inventory unavailable")
                for thread_id in page["data"]:
                    thread = result("thread/read", {"threadId": thread_id, "includeTurns": False})["thread"]
                    state = thread["status"]["type"]
                    if state not in {"active", "idle", "systemError", "notLoaded"}:
                        raise ValueError("daemon thread state unknown")
                    active += state == "active"
                cursor = page.get("nextCursor")
                if cursor is None:
                    break
                if not isinstance(cursor, str) or cursor in seen:
                    raise ValueError("daemon thread pagination unavailable")
                seen.add(cursor)
        except Exception as error:
            active = None
            inventory_error = str(error) if isinstance(error, ValueError) else type(error).__name__
        raise DaemonRefusal("draining", active, inventory_error)


def check_codex_daemon(choice):
    """Start the selected home's daemon natively, then verify its Unix socket."""
    if choice["provider"] != "openai":
        return
    home = Path(choice["env"]["CODEX_HOME"]).expanduser()
    command = f"CODEX_HOME={shlex.quote(str(home))} codex app-server daemon start"
    try:
        started = subprocess.run(
            ["codex", "app-server", "daemon", "start"],
            env={**os.environ, "CODEX_HOME": str(home)},
            capture_output=True, text=True, timeout=LAUNCH_TIMEOUT,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        raise ValueError(
            f"Codex daemon start failed for CODEX_HOME={home} ({type(error).__name__}); "
            f"run {command} to diagnose, then retry the launch"
        ) from error
    if started.returncode:
        diagnostic = (started.stderr.strip() or started.stdout.strip())[-2000:]
        raise ValueError(
            f"Codex daemon start failed for CODEX_HOME={home} (exit {started.returncode}): "
            f"{diagnostic or 'no command diagnostic'}; run {command} to diagnose, then retry the launch"
        )
    endpoint = codex_daemon_endpoint(home)
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as probe:
            probe.settimeout(1.0)
            probe.connect(str(endpoint))
    except OSError as error:
        raise ValueError(
            f"Codex daemon unavailable after start for CODEX_HOME={home} ({type(error).__name__}); "
            f"run {command}, then retry the launch"
        ) from error
    preflight_codex_daemon(choice)


def preflight_codex_daemon(choice, *, exact_source=False):
    """Inspect without startup, with one error boundary for both launch modes."""
    home = Path(choice["env"]["CODEX_HOME"]).expanduser()
    try:
        inspect_plugins = choice.get("require_browser", False)
        directory = choice.get("tool_directory") if inspect_plugins else None
        if inspect_plugins and directory is None:
            raise ValueError("plugin inventory needs the validated launch directory")
        inventory = inspect_codex_daemon(home, directory=directory)
        if inspect_plugins and isinstance(inventory, dict) and not choice.get("tools", {}).get("remote_endpoint_unverified"):
            plugins = agent_tools.daemon_codex_plugins(inventory)
            missing = agent_tools.missing_codex_plugins(plugins, agent_tools.CODEX_BROWSER_PLUGINS)
            choice.setdefault("tools", {"warnings": []})
            if missing or inventory.get("inventory_error"):
                message = inventory.get("inventory_error") or (
                    "daemon-routed Codex is missing enabled bundled plugins: " + ", ".join(missing))
                raise ValueError(message +
                                 "; use local codex --no-daemon -C with the launcher's account-relative override; "
                                 "-c and -p do not forward marketplace settings through --remote")
    except Exception as error:
        detail = str(error) if isinstance(error, ValueError) else type(error).__name__
        if exact_source and isinstance(error, DaemonRefusal):
            active = "unknown" if error.active_threads is None else str(error.active_threads)
            detail = f"admission {error.state}; active threads: {active}"
            if error.inventory_error:
                detail += "; " + error.inventory_error
        if isinstance(error, TimeoutError):
            detail = "daemon Unix WebSocket transport timed out; admission unknown"
        remedy = ("keep this source account and wait for its daemon to admit resumption; "
                  "do not restart the daemon" if exact_source else
                  "do not restart the daemon automatically")
        if exact_source and isinstance(error, OSError) and error.errno in {errno.ENOENT, errno.ECONNREFUSED}:
            from codex_session_proxy import stopped_daemon_remedy
            remedy = stopped_daemon_remedy(home)
        raise ValueError(f"Codex daemon preflight refused for CODEX_HOME={home}: {detail}; "
                         f"no terminal was launched; {remedy}") from error


def scoped_exec(command_text: str, settings: str = "CLAUDE_ACCOUNT_MOVE_ENABLED=1") -> str | None:
    """Scope the marker to a final simple exec without exporting into the shell."""
    lexer = shlex.shlex(command_text, posix=True, punctuation_chars=";&|()")
    lexer.whitespace_split = True
    try:
        words = []
        for token in lexer:
            if token and all(c in ";&|()" for c in token):
                if token != "&&":
                    return None
                words = []
            else:
                words.append(token)
    except ValueError:
        return None
    if (len(words) < 2 or words[0] != "exec" or words[1].startswith("-")
            or any(token and all(c in ";&|()" for c in token) for token in words)):
        return None
    for match in reversed(list(re.finditer(r"\bexec\s+", command_text))):
        try:
            if shlex.split(command_text[match.start():]) == words:
                return (command_text[:match.end()] + f"env {settings} "
                        + command_text[match.end():])
        except ValueError:
            continue
    return None


def scoped_environment(command_text: str, settings: str) -> str:
    return scoped_exec(command_text, settings) or f"( export {settings}; {command_text}\n)"


def with_account(command_text, choice, brief=None, *, coordinate=False):
    """Prefix one agent invocation with the chosen account's environment."""
    if "\n" in command_text:
        raise ValueError("account selection needs a one-line launch command")
    default_claude = choice["provider"] == "anthropic" and "CLAUDE_CONFIG_DIR" not in choice["env"]
    checked_keys = set(choice["env"]) | set(account_choice.ACCOUNT_VARIABLES.values())
    if choice["provider"] == "openai":
        checked_keys.add(agent_tools.CODEX_SOURCE_ENV)
    if choice["provider"] == "anthropic":
        checked_keys.update({CLAUDE_SUGGESTION_ENV, agent_tools.CHROME_ENV})
        if CHROME_OPT_IN.is_file() and "--chrome" in launch_words(command_text)[1:]:
            raise ValueError("remove --chrome: it starts the built-in Chrome server on this session's own "
                             "login, which cannot reach the Agents browser; the catalog-chrome server "
                             "supplies browser tools on every account")
    google = choice["provider"] == "google"
    if google:
        checked_keys.add("HOME")
    if default_claude:
        checked_keys.add("CLAUDE_CONFIG_DIR")
    conflicts = account_settings(command_text, checked_keys)
    if conflicts:
        remedy = ("remove those settings to use the existing AGY login" if google else
                  "remove those settings and use --account for an explicit override")
        raise ValueError(f"launch file already sets {', '.join(sorted(conflicts))}; "
                         + remedy)
    expected = TERMINAL_AGENTS[choice["provider"]]
    if launch_agent(command_text) != expected:
        raise ValueError(f"{choice['provider']} account selection requires a direct {expected} invocation")
    original_words, directory = launch_parts(command_text)
    original_tokens = shlex.split(command_text)
    if directory is not None:
        original_tokens = original_tokens[original_tokens.index("&&") + 1:]
    prefix_count = len(original_tokens) - len(original_words)
    if brief is not None:
        command_text = append_brief(command_text, brief)
    if coordinate and choice["provider"] == "openai":
        # Preserve assignments and direct invocation prefixes, while the
        # wrapper registers its own PID before exec starts the native client.
        tokens = shlex.split(command_text)
        if directory is not None:
            tokens = tokens[tokens.index("&&") + 1:]
        prefix, words = tokens[:prefix_count], tokens[prefix_count:]
        from codex_session_proxy import managed_argv
        words = managed_argv(Path(choice["env"]["CODEX_HOME"]), words)
        wrapper = ["uv", "run", str(Path(__file__).with_name("codex-session.py")), "launch",
                   "--codex-home", choice["env"]["CODEX_HOME"],
                   *(["--launch-receipt", choice["native_receipt"]] if choice.get("native_receipt") else []), "--", *words]
        command_text = shlex.join([*prefix, *wrapper])
        if directory is not None:
            command_text = "cd " + shlex.quote(directory) + " && " + command_text
    settings = " ".join(
        f"{key}={shlex.quote(os.path.expanduser(value))}"
        for key, value in choice["env"].items()
    )
    # export, not env: the account must also reach an agent after `cd dir &&`.
    prefixes = ["unset CLAUDE_CONFIG_DIR"] if default_claude else []
    if google:
        prefixes.append("unset CODEX_SESSION_ID CODEX_THREAD_ID CLAUDE_CODE_SESSION_ID CLAUDECODE")
    if settings:
        prefixes.append(f"export {settings}")
    session_settings = "DISCORD_BLUE_SESSION_KIND=spawned"
    if choice["provider"] == "anthropic":
        prefixes.append(f"export {CLAUDE_SUGGESTION_ENV}=false")
        if CHROME_OPT_IN.is_file():
            prefixes.append(f"export {agent_tools.CHROME_ENV}=0")
        move_enabled = int(not choice.get("resume_session_id"))
        session_settings = f"CLAUDE_ACCOUNT_MOVE_ENABLED={move_enabled} " + session_settings
    command_text = scoped_environment(command_text, session_settings)
    return " && ".join([*prefixes, command_text])


def git_trust_metadata(path):
    """Read bounded regular Git metadata, as Codex's trust-root resolver does."""
    if path.is_symlink() or not path.is_file() or path.stat().st_size > 64 * 1024:
        raise ValueError("unusable Git trust metadata")
    return path.read_text(encoding="utf-8").strip()


def git_trust_pointer(marker):
    text = git_trust_metadata(marker)
    if not text.startswith("gitdir:") or not text[7:].strip():
        raise ValueError("invalid Git directory pointer")
    return Path(os.path.normpath(marker.parent / text[7:].strip()))


def codex_git_trust_root(directory):
    """Resolve the main checkout, validating linked-worktree backlinks read-only.

    Mirrors openai/codex codex-rs/git-utils/src/trust.rs: an arbitrary .git
    pointer (including a submodule) does not inherit another checkout's trust.
    """
    try:
        for root in (directory, *directory.parents):
            marker = root / ".git"
            if marker.is_dir():
                if (marker / "HEAD").exists():
                    return root
                continue
            if not marker.exists():
                continue
            git_dir = git_trust_pointer(marker)
            if git_dir.is_symlink() or not git_dir.is_dir():
                return None
            canonical = git_dir.resolve()
            if canonical.parent.name != "worktrees":
                return None
            common = canonical.parent.parent
            backlink = canonical / git_trust_metadata(canonical / "gitdir")
            linked_common = canonical / git_trust_metadata(canonical / "commondir")
            if (backlink.name != ".git" or backlink.parent.resolve() != root.resolve()
                    or linked_common.resolve() != common):
                return None
            main_root = git_dir.parent.parent.parent
            main_marker = main_root / ".git"
            main_git_dir = main_marker if main_marker.is_dir() else git_trust_pointer(main_marker)
            return main_root if main_git_dir.resolve() == common else None
    except (OSError, ValueError):
        return None
    return None


def check_claude_tools(command_text, choice, without_browser=False, probes=None, require_browser=False):
    """Check the pinned route; browser briefs require it, ordinary work gets warnings."""
    if choice["provider"] != "anthropic":
        return
    # Validate account setters and conflicting flags before spawning a server.
    with_account(command_text, choice)
    if not CHROME_OPT_IN.is_file():
        if require_browser:
            raise ValueError("required browser has no catalog Chrome setup; see README: Chrome across Claude account homes")
        return
    home_value = choice["env"].get("CLAUDE_CONFIG_DIR")
    home = Path(home_value).expanduser() if home_value else None
    directory = launch_parts(command_text)[1]
    if require_browser and (directory is None or not Path(directory).expanduser().is_absolute()):
        raise ValueError("required Claude browser needs cd /absolute/repository && exec claude")
    with preparation_read():
        directory = (Path(directory).expanduser() if directory else Path.cwd()).resolve()
    # The launch exports CLAUDE_CODE_ENABLE_CFC=0, so the built-in server stays off.
    tools = {"warnings": agent_tools.claude_problems(
        home, directory, {agent_tools.CHROME_ENV: "0"}, check_computer_use=False)}
    if without_browser:
        tools["browsers"] = "not checked (--without-browser)"
    elif tools["warnings"]:
        # Static Chrome failures already explain why this route cannot work.
        # Do not spawn a server or repeat the same diagnostic.
        if require_browser:
            raise ValueError("Chrome check failed: " + "; ".join(tools["warnings"]) +
                             "; no terminal was launched")
    else:
        try:
            server = agent_tools.chrome_server(home)
            key = json.dumps(server, sort_keys=True)
            probes = {} if probes is None else probes
            if key not in probes:
                try:
                    probes[key] = agent_tools.connected_browsers(server)
                except ValueError as error:
                    probes[key] = error
            if isinstance(probes[key], ValueError):
                raise probes[key]
            tools["browsers"] = len(probes[key])
        except ValueError as error:
            if require_browser:
                raise ValueError(f"Chrome check failed: {error}; no terminal was launched") from None
            tools["warnings"].append(str(error))
    choice["tools"] = tools


def prepare_codex_tools(command_text, choice, required=False, *, gui=False):
    """Use native local loading; remote sessions keep the daemon's own inventory."""
    if choice["provider"] != "openai":
        return command_text
    choice["require_browser"] = required
    words = launch_words(command_text)
    with preparation_read():
        choice["tool_directory"] = str(codex_directory(words).resolve())
    endpoints = [words[index + 1] if word == "--remote" and index + 1 < len(words)
                 else word.partition("=")[2] for index, word in enumerate(words)
                 if word == "--remote" or word.startswith("--remote=")]
    remote = bool(endpoints)
    if remote and endpoints != ["unix://"]:
        warning = "explicit remote endpoint's plugins are unverified; use local codex -C for a browser brief"
        if required:
            raise ValueError(warning)
        choice["tools"] = {"warnings": [warning], "remote_endpoint_unverified": True}
    must_work = required or gui
    if remote:
        return command_text
    local_flag = "--no-daemon" in words
    if not must_work and not CHROME_OPT_IN.is_file():
        if local_flag:
            choice["tools"] = {"warnings": [], "route": "local"}
        return command_text
    needed = ((agent_tools.CODEX_BROWSER_PLUGINS if required else set())
              | ({agent_tools.COMPUTER_USE} if gui else set())) if must_work else None
    home = Path(choice["env"]["CODEX_HOME"]).expanduser()
    try:
        market = gui_launch.marketplace(home, Path.home() / ".codex")
    except ValueError as error:
        if must_work:
            raise
        route = "local" if local_flag else "daemon"
        detail = ("source launch keeps its explicit local configuration" if local_flag
                  else "source launch falls back to the selected-home daemon")
        choice["tools"] = {"warnings": [str(error) + "; " + detail], "route": route}
        return command_text
    try:
        missing = agent_tools.missing_codex_plugins(
            agent_tools.codex_plugins(home, Path(market["path"]), codex_directory(words)), needed)
    except ValueError as error:
        if must_work:
            raise
        # The validated local marketplace route still works for source tasks;
        # an optional discovery failure must not silently switch transports.
        warnings = [str(error)]
    else:
        warnings = ["Codex bundled plugins missing or disabled: " + ", ".join(missing)] if missing else []
    if must_work and warnings:
        raise ValueError(warnings[0] + f"; install/enable them through Codex in CODEX_HOME={shlex.quote(str(home))} "
                         "before retrying this tool launch")
    choice["tools"] = {"warnings": warnings, "marketplace": market, "route": "local"}
    choice["env"][agent_tools.CODEX_SOURCE_ENV] = market["path"]
    override = "marketplaces.openai-bundled.source=" + json.dumps(market["path"])
    return command_text + ("" if local_flag else " --no-daemon") + " -c " + shlex.quote(override)


def codex_directory(words):
    """Parse the one literal workspace used by trust and plugin discovery."""
    parser = argparse.ArgumentParser(add_help=False, allow_abbrev=False, exit_on_error=False)
    parser.add_argument("-C", "--cd", action="append")
    try:
        options, _ = parser.parse_known_args(words[1:])
    except argparse.ArgumentError as error:
        raise ValueError("Codex launches require -C /absolute/repository") from error
    if not options.cd or len(options.cd) != 1:
        raise ValueError("Codex launches require exactly one -C /absolute/repository (or --cd)")
    return Path(options.cd[0])


class CodexProjectEntry(NamedTuple):
    target: Path
    project: object
    matched: bool


def codex_project_entry(directory, config_path):
    try:
        with config_path.open("rb") as stream:
            config = tomllib.load(stream)
    except FileNotFoundError:
        config = {}
    except (OSError, ValueError) as error:
        raise ValueError(f"Cannot verify Codex folder trust in {config_path} "
                         f"({type(error).__name__}); inspect that config before retrying") from None
    projects = config.get("projects", {})
    trust_root = codex_git_trust_root(directory)
    target = trust_root or directory
    project = {}
    matched = False
    if isinstance(projects, dict):
        for path in (directory, trust_root):
            if path is None:
                continue
            for key in (str(path.resolve()), str(path)):
                if key in projects:
                    target, project = Path(key), projects[key]
                    matched = True
                    break
            else:
                continue
            break
    return CodexProjectEntry(target, project, matched)


def codex_folder_trusted(project):
    return isinstance(project, dict) and project.get("trust_level") == "trusted"


def check_codex_project(command_text, choice):
    """Require an explicit, already-trusted directory in the selected Codex home."""
    if choice["provider"] != "openai":
        if launch_agent(command_text) == "codex":
            raise ValueError("Codex launches require --account-provider openai")
        return
    words, _ = launch_parts(command_text)
    if Path(words[0]).name != "codex":
        raise ValueError("openai account selection requires a direct Codex invocation")
    directory = codex_directory(words)
    if not directory.is_absolute() or not directory.is_dir():
        raise ValueError("Codex -C/--cd must name an existing absolute repository directory")
    home = Path(choice["env"]["CODEX_HOME"]).expanduser()
    config_path = home / "config.toml"
    target, project, matched = codex_project_entry(directory, config_path)
    if not codex_folder_trusted(project):
        command = shlex.join(["codex", "-C", str(directory)])
        recovery = (
            f"review the existing projects entry for {target} yourself and deliberately set "
            "its trust_level to trusted only if appropriate, then retry; Codex may not "
            "show another folder-trust prompt"
            if matched else
            f"open CODEX_HOME={shlex.quote(str(home))} {command} interactively and review "
            "the folder-trust prompt, then retry"
        )
        raise ValueError(
            f"Codex folder is not trusted: {directory} (trust target: {target}) in {config_path}; "
            f"{recovery}. An unrelated trusted parent is insufficient; "
            "the launcher never edits config.toml"
        )


def folder_trust_writes(command_text: str, choice: dict, config_path: Path | None) -> list[tuple[Path, list[Path]]]:
    if choice["provider"] not in {"anthropic", "google"}:
        return []
    directory = launch_parts(command_text)[1]
    if directory is None:
        raise ValueError(f"{choice['provider']} launches require cd /absolute/repository && exec {launch_agent(command_text)}")
    def homes():
        return [account for account in account_choice.load_config(config_path)["accounts"]
                if account["provider"] == "anthropic"]
    return claude_trust.plan(directory, choice, homes, codex_git_trust_root)


def claude_resume_identity(entry: dict) -> tuple[Path, Path]:
    import session_liveness
    import session_record

    session = entry["session_id"]
    account = entry.get("account", {})
    if not isinstance(account, dict):
        raise ValueError("Claude resume account identity is malformed")
    native = account.get("file_native", {})
    if (
        not isinstance(native, dict)
        or session_liveness.native_uuid(session) != session
        or account.get("provider") != "anthropic"
        or native.get("harness") != "claude"
        or native.get("session_id") != session
        or not isinstance(native.get("home"), str)
        or not Path(native["home"]).expanduser().is_absolute()
    ):
        raise ValueError("Claude resume requires its original native identity and account home")
    home = Path(native["home"]).expanduser().resolve(strict=True)
    transcript = session_record.recorded_transcript(entry["transcript"])
    if transcript.name != session + ".jsonl" or transcript.parent.parent != (home / "projects").resolve() or not home.is_dir():
        raise ValueError("Claude resume transcript is outside its original account")
    records = session_record.read_jsonl(transcript)
    claim_history.root_records(transcript, "claude", session, records)
    directories = [record["cwd"] for record in records if record.get("sessionId") == session and "cwd" in record]
    if not directories or not isinstance(directories[0], str) or not Path(directories[0]).is_absolute():
        raise ValueError("Claude resume requires its native original working directory")
    directory = Path(directories[0]).resolve(strict=True)
    if not directory.is_dir():
        raise ValueError("Claude resume working directory is unavailable")
    return home, directory


def require_claude_resume_source(entry: dict) -> None:
    from check_operation import closure
    from codex_session_proxy import require_resume_available

    session = entry["session_id"]
    source = closure.resume_record(session, closure.log_rows() if closure.closed_log().exists() else [])
    if source is not None or closure.action_pending(session):
        raise ValueError("Claude source has recorded closure or an unresolved action; preserve its existing recovery")
    require_resume_available(session)


def prepare_resume(args: argparse.Namespace) -> tuple[list[str], list[dict | None]]:
    """Build only the maintained exact-source helper, never caller shell text."""
    import session_liveness
    import session_record
    from codex_session_proxy import source_endpoint

    session = args.resume_session_id
    provider = args.account_provider
    if (
        provider not in {"openai", "anthropic"}
        or not getattr(args, "ledger", None)
        or getattr(args, "command_file", None)
        or getattr(args, "brief_file", None)
        or getattr(args, "brief_issue", None)
        or getattr(args, "computer_use", None)
        or getattr(args, "require_browser", False)
        or getattr(args, "without_browser", False)
    ):
        raise ValueError(
            "resume needs --account-provider openai or anthropic and --ledger, without launch/brief files or browser/Computer Use flags"
        )
    with preparation_read():
        entries = [entry for entry in session_record.load_ledger(args.ledger) if entry["session_id"] == session]
    harness = "codex" if provider == "openai" else "claude"
    if len(entries) != 1 or entries[0].get("supervisor_owned") is not True or entries[0]["harness"] != harness:
        raise ValueError("resume source is not uniquely Supervisor-owned in the ledger")
    entry = entries[0]
    if not session_liveness.generation_ended(entry):
        raise ValueError("resume needs the original source's verified exited PID")
    directory = None
    variable = account_choice.ACCOUNT_VARIABLES[provider]
    if harness == "claude":
        with preparation_read():
            home, directory = claude_resume_identity(entry)
            require_claude_resume_source(entry)
    else:
        if not isinstance(entry.get("codex_home"), str):
            raise ValueError("resume ledger needs the source's absolute codex_home")
        home = Path(entry["codex_home"]).expanduser()
        if not home.is_absolute():
            raise ValueError("resume ledger needs the source's absolute codex_home")
    with preparation_read():
        home = home.resolve(strict=True)
        if harness == "codex":
            transcript = Path(entry["transcript"])
            if not any(transcript.is_relative_to((home / root).resolve()) for root in ("sessions", "archived_sessions")):
                raise ValueError("resume transcript is outside the source account")
            source_endpoint(session, home, transcript=transcript, for_resume=True)
        config = account_choice.load_config(args.account_config)
        accounts = [
            account
            for account in config["accounts"]
            if account["provider"] == provider
            and Path(
                account["env"].get(variable, str(Path.home() / account_choice.DEFAULT_HOMES[provider]))
                if harness == "claude"
                else account["env"][variable]
            )
            .expanduser()
            .resolve()
            == home
        ]
    if not config["accounts"] and not config.get("snapshot_command") and args.account is None:
        choice = account_choice.select(provider, args.account_config)
    elif len(accounts) != 1 or (args.account is not None and args.account != accounts[0]["name"]):
        raise ValueError("resume requires the source's unique configured account; account switching is unsupported")
    else:
        if harness == "claude" and entry["account"].get("name") != accounts[0]["name"]:
            raise ValueError("resume configured account differs from the original source")
        choice = account_choice.select(provider, args.account_config, accounts[0]["name"])
    with preparation_read():
        selected = (
            choice["env"].get(variable, str(Path.home() / account_choice.DEFAULT_HOMES[provider]))
            if harness == "claude"
            else choice["env"][variable]
        )
        selected_path = Path(selected).expanduser()
        if (
            harness == "claude"
            and (
                choice.get("provider") != provider
                or not selected_path.is_absolute()
                or choice.get("name") != entry["account"].get("name")
                or entry["account"].get("account_id")
                and choice.get("account_id") != entry["account"]["account_id"]
            )
            or selected_path.resolve() != home
        ):
            raise ValueError("selected resume account differs from the source")
    # Read the existing daemon only. Recovery never starts or restarts one.
    if harness == "codex":
        preflight_codex_daemon(choice, exact_source=True)
    account_choice.prepare_launch(choice)
    choice["resume_session_id"] = session
    choice["resume_source"] = entry
    if harness == "claude":
        command = f"cd {shlex.quote(str(directory))} && exec claude --resume {shlex.quote(session)}"
        return [with_account(command, choice)], [choice]
    invocation = ["uv", "run", str(Path(__file__).with_name("codex-session.py").resolve()),
                  "resume", "--session-id", session, "--codex-home", str(home)]
    settings = [f"{key}={os.path.expanduser(value)}" for key, value in choice["env"].items()]
    settings.append("DISCORD_BLUE_SESSION_KIND=spawned")
    return [shlex.join(["exec", "env", *settings, *invocation])], [choice]


class PreparationExpired(BaseException):
    pass


def expire_preparation(signum: int, frame: object) -> None:
    raise PreparationExpired


@contextmanager
def preparation_read() -> Iterator[None]:
    previous_handler = signal.signal(signal.SIGALRM, expire_preparation)
    started = time.monotonic()
    previous_timer = signal.getitimer(signal.ITIMER_REAL)
    signal.setitimer(signal.ITIMER_REAL, min(LAUNCH_TIMEOUT, previous_timer[0]) if previous_timer[0] else LAUNCH_TIMEOUT)
    try:
        try:
            yield
        finally:
            signal.setitimer(signal.ITIMER_REAL, 0)
    finally:
        signal.signal(signal.SIGALRM, previous_handler)
        if previous_timer[0]:
            signal.setitimer(signal.ITIMER_REAL, max(0.000001, previous_timer[0] - (time.monotonic() - started)), previous_timer[1])


def read_launch_text(path: Path) -> str:
    with preparation_read():
        return path.read_text(encoding="utf-8")


def read_issue_brief(issue: str, header: str, lead_session_id: str | None = None, wait_resolved: str | None = None) -> str:
    github = str(Path(__file__).resolve().parents[2] / "github/scripts")
    if github not in sys.path:
        sys.path.append(github)
    from github_plan_status import next_actor

    match = re.fullmatch(r"https://github\.com/([\w.-]+/[\w.-]+)/issues/[1-9]\d*", issue)
    if not match or not re.search(rf"(?m)^Anchor and claim: {re.escape(issue)}\s*$", header):
        raise ValueError("--brief-issue needs a full issue URL matching the header's Anchor and claim")
    helper = Path(__file__).resolve().parents[2] / "github/scripts/gh-plan.py"
    try:
        result = subprocess.run(["uv", "run", str(helper), "--repo", match[1], "show", issue, "--sections", "Current Status"],
                                stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=120)
        payload = json.loads(result.stdout)
        status = payload["issue"]["recorded_current_status"] if not result.returncode and payload.get("ok") else ""
        managed = payload["issue"]["provenance"]["current_status_managed"]
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError) as error:
        raise ValueError(f"Brief source unavailable for {issue}") from error
    if managed is not True:
        raise ValueError(f"{issue} needs a managed Current Status written through gh-plan.py update-section")
    actor = "agent:" + (lead_session_id or "supervisor")
    actors = {actor} if lead_session_id else next_actor.SUPERVISOR_ACTORS
    brief = next_actor.launch_brief(status)
    if brief is None or next_actor.read(status) not in actors:
        raise ValueError(f"{issue} needs Next actor: {actor} and a fenced Brief: in Current Status; use ###, not ##, inside briefs")
    if wait_resolved:
        source = launch_resume_source(header)
        if not source:
            raise ValueError("Wait resolution needs its exact Resume from source claim")
        instruction = "Verify the current source, every hold and the scoped evidence before your own-identity gh-plan.py claim. Pass these arguments together:"
        header = header.rstrip("\n") + f"\n{instruction}\n" + shlex.join(["--resume-from", source, "--wait-resolved", wait_resolved]) + "\n"
    return header.rstrip("\n") + "\n\n" + brief


def launch_wait_resolution(brief: str) -> str | None:
    resolutions = re.findall(r"(?mi)^[^\S\n]*(?:[-*] )?(?:\*\*)?Wait resolution:(?:\*\*)?[^\S\n]*([^\n]*)$", brief)
    if len(resolutions) > 1 or (resolutions and not resolutions[0].strip()):
        raise ValueError("A launch header needs one nonempty Wait resolution line for existing scoped evidence")
    return resolutions[0].strip() if resolutions else None


def launch_resume_source(brief: str) -> str | None:
    resume = re.search(r"(?mi)^\s*(?:[-*] )?(?:\*\*)?Resume from:(?:\*\*)?\s*"
                       r"([1-9]\d*|https://github\.com/[\w.-]+/[\w.-]+/issues/[1-9]\d*#issuecomment-[1-9]\d*)\s*$", brief)
    return resume[1] if resume else None


def launch_anchors(brief: str) -> list[tuple[str, str]]:
    labels = re.findall(r"(?mi)^\s*(?:[-*] )?(?:\*\*)?(Read-only anchor|Anchor(?: and claim)?):(?:\*\*)?[^\S\n]*([^\n]*)", brief)
    anchors = []
    for mode, value in labels:
        match = re.search(r"(https://github\.com/[\w.-]+/[\w.-]+/issues/[1-9]\d*)/?(?=$|[#\s)>.,;\]])", value)
        if match:
            anchors.append((mode, match[1]))
        elif not re.search(r"https://github\.com/[\w.-]+/[\w.-]+/pull/[1-9]\d*", value):
            raise ValueError("An explicit issue anchor needs its full https://github.com/OWNER/REPO/issues/N URL")
    return anchors


def ledger_anchor(brief: str) -> dict:
    claimed = {anchor for mode, anchor in launch_anchors(brief) if mode.casefold() != "read-only anchor"}
    if len(claimed) != 1:
        return {}
    owner, repo, _issues, number = claimed.pop().split("/")[3:7]
    return {"repository": f"{owner}/{repo}", "issue": int(number)}


def check_launch_issue(brief: str, *, wait_resolved: str | None = None, command_text: str | None = None, agent_override: str | None = None) -> bool:
    anchors = launch_anchors(brief)
    if not anchors:
        return False
    override_used = False
    agent = launch_agent(command_text) if command_text is not None else None
    read_only_anchors = {anchor.casefold() for mode, anchor in anchors if mode.casefold() == "read-only anchor"}
    execution_anchors = {anchor.casefold() for mode, anchor in anchors if mode.casefold() != "read-only anchor"}
    if read_only_anchors & execution_anchors:
        raise ValueError("An issue cannot be both a read-only anchor and an execution anchor")
    if read_only_anchors and not execution_anchors and (wait_resolved is not None or re.search(
            r"(?mi)^[^\S\n]*(?:[-*] )?(?:\*\*)?(?:Resume from|Wait resolution):", brief)):
        raise ValueError("Read-only briefs cannot resume execution custody or resolve waits")
    resume = launch_resume_source(brief)
    if resume and len(set(anchor for _, anchor in anchors)) != 1:
        raise ValueError("A retained-delivery brief needs one anchor for its source claim")
    declarations = re.findall(r"(?mi)^[^\S\n]*(?:[-*] )?(?:\*\*)?Admission(?: for [^:\n]+)?:(?:\*\*)?[^\S\n]*([^\n]*)", brief)
    if len(declarations) > 1:
        raise ValueError("An execution brief needs one Admission line naming the claim kind and its evidence links")
    admission = re.match(r"([\w-]*)(.*)", declarations[0]) if declarations else None
    heading = next((line for line in brief.splitlines() if line.strip() and not line.startswith("GUI task:")), "")
    worker = re.search(r"\bTrial token:[ \t]*(\S+)", heading)
    helper = Path(__file__).resolve().parents[2] / "github/scripts/gh-plan.py"
    if str(helper.parent) not in sys.path:
        sys.path.append(str(helper.parent))
    import github_agent

    for mode, anchor in dict.fromkeys(anchors):
        repo = "/".join(anchor.split("/")[3:5])
        argv = ["uv", "run", str(helper), "--repo", repo, "show", anchor, "--full", "--launch-check"]
        if worker:
            argv.extend(["--worker", worker[1].rstrip(".;")])
        if mode.casefold() == "read-only anchor":
            argv.append("--read-only")
        if admission and mode.casefold() != "read-only anchor":
            argv.extend(["--admission", admission[1].casefold()])
            for link in re.findall(r"https://github\.com/[\w.-]+/[\w.-]+/(?:issues|pull)/[1-9]\d*(?:#issuecomment-[1-9]\d*)?", admission[2]):
                argv.extend(["--admission-link", link])
        if resume:
            argv.extend(["--resume-from", resume])
        if wait_resolved and mode.casefold() != "read-only anchor":
            argv.extend(["--wait-resolved", wait_resolved])
        try:
            result = subprocess.run(argv, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=120)
            payload = json.loads(result.stdout)
            check = payload["issue"]["launch_check"] if not result.returncode and payload.get("ok") else {}
        except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError) as error:
            raise ValueError(f"Launch state unavailable for {anchor}; read its full status before dispatch") from error
        if not check.get("allowed"):
            error = check.get("error") or payload.get("error") or {}
            if error:
                raise ValueError(f"Launch refused for {anchor}: {error.get('code', 'claim_preflight')}: "
                                 f"{error.get('message', error)}")
            facts = check.get("ownership") or {}
            evidence = (facts.get("detail") or facts.get("error") or ((payload.get("issue") or {}).get("derived") or {}).get("error")
                        or facts.get("conflicts") or facts.get("artifacts")
                        or check.get("resume_source") or check.get("status"))
            if mode.casefold() == "read-only anchor":
                raise ValueError(f"Read-only launch state unavailable for {anchor}: {evidence}; read its full status before dispatch")
            raise ValueError(f"Launch refused for {anchor}: {check.get('status', 'unknown')}, "
                             f"{evidence}; dispatch only after the relevant fact changes. "
                             f"For review/legacy waits, read gh-plan.py --repo {repo} wait {anchor}; "
                             "preserve actual waits; use --clear --evidence only for verified absence or genuine resolution. "
                             "For another source issue, use its full issue-comment URL in Resume from")

        if mode.casefold() != "read-only anchor":
            issue = payload["issue"]
            if not isinstance(issue.get("labels"), list):
                raise ValueError(f"Launch assignment unavailable for {anchor}; read its current labels before dispatch")
            mismatch = github_agent.exclusion(issue, agent)
            override_used = override_used or bool(mismatch and agent_override)
            if mismatch and not agent_override:
                names = ", ".join(mismatch["agent_labels"])
                raise ValueError(f"Launch refused for {anchor}: issue carries {names}; intended command is {agent or 'unknown'}. "
                                 "Use a command file for the assigned codex or claude family with its matching --account-provider, "
                                 "or resolve conflicting assignment labels. Only an explicit Director override permits "
                                 "--agent-override REASON; the worker must pass that same reason to its own claim.")
    return override_used


def prepare_launches(args: argparse.Namespace) -> tuple[list[str], list[dict | None]]:
    try:
        return prepare_launch_batch(args)
    except PreparationExpired:
        progress = {"phase": "prepare_launches", "window_id": getattr(args, "window_id", None),
                    "backend": getattr(args, "backend", None),
                    "tmux_socket": getattr(args, "tmux_socket", None),
                    "resume_session_id": getattr(args, "resume_session_id", None),
                    "readback_required": True}
        for name in ("command_file", "brief_file", "brief_issue", "ledger"):
            paths = getattr(args, name, None)
            progress[name] = [str(path) for path in paths] if isinstance(paths, list) else str(paths) if paths else None
        error = LaunchFailure([], progress, ValueError(
            f"launch preparation unavailable after {LAUNCH_TIMEOUT:g}s; a pending macOS file-access prompt "
            "or missing disk access may be blocking worktree-volume reads"))
        error.detail.update(status="preparation_unavailable", next_action=(
            "Preserve this attempt and inspect its files, target terminals and any pending macOS file-access prompt; "
            "do not relaunch, change permissions or restart the server automatically."))
        raise error from None


def validate_computer_use_launch(args: argparse.Namespace, commands: list[str], briefs: list[str]) -> None:
    mode = getattr(args, "computer_use", None)
    for command, brief in zip(commands, briefs):
        app = gui_launch.declared_app(brief)
        if mode == "required" and not app:
            raise ValueError("--computer-use required needs GUI task: <app-bundle-id> as the brief's first nonblank line")
        if mode == "unused" and app:
            raise ValueError("--computer-use unused conflicts with GUI task; use --computer-use required for screen work")
        if app and mode != "required":
            raise ValueError("GUI task needs --computer-use required")
        if mode:
            continue
        task = " ".join(brief.split()).replace(" ".join(brief_rules_block().split()), "")
        if re.search(r"\bcomputer[\s-]+use\b", task, re.IGNORECASE) and launch_agent(command) == "codex":
            raise ValueError("Computer Use brief needs --computer-use required and a first-line GUI task: <app-bundle-id> "
                             "for local Codex with the selected home's plugin; "
                             "use --computer-use unused for source-only mentions")


def fresh_claude_session(text: str) -> tuple[str, str]:
    import session_liveness
    words = launch_words(text)
    if (launch_agent(text) != "claude" or session_liveness.claude_invocation(words).kind is not None
            or "--" in words or any(word.startswith("--session-id") for word in words)):
        raise ValueError("fresh Claude --ledger registration needs a fresh claude launch without --session-id, "
                         "resume or a prompt in the run file")
    session = str(uuid.uuid4())
    return f"{text} --session-id {session}", session


def prepare_launch_batch(args: argparse.Namespace) -> tuple[list[str], list[dict | None]]:
    """Validate the full batch and prepare accounts before creating terminals."""
    if getattr(args, "resume_session_id", None):
        return prepare_resume(args)
    override: str | None = getattr(args, "agent_override", None)
    if override is not None:
        if not override.strip() or any(character in override for character in "\n\r"):
            raise ValueError("--agent-override needs the explicit Director decision or instruction on one nonempty line")
        validate_text(override)
        override = override.strip()
    provider = getattr(args, "account_provider", None)
    if getattr(args, "ledger", None) and provider not in account_choice.PROVIDERS:
        raise ValueError("fresh --ledger registration needs --account-provider")
    if not getattr(args, "command_file", None):
        raise ValueError("new launches require --command-file or --resume-session-id")
    if getattr(args, "require_browser", False) and getattr(args, "without_browser", False):
        raise ValueError("--require-browser and --without-browser cannot be used together")
    if (getattr(args, "require_browser", False)
            and getattr(args, "account_provider", None) not in {"anthropic", "openai"}):
        raise ValueError("--require-browser needs --account-provider anthropic or openai")
    files = args.command_file if isinstance(args.command_file, list) else [args.command_file]
    command_texts = [read_launch_text(path).rstrip("\n") for path in files]
    claude_sessions = []
    if getattr(args, "ledger", None):
        args.ledger.parent.mkdir(parents=True, exist_ok=True)
        read_launch_ledger(args.ledger)
        if provider == "anthropic":
            command_texts, claude_sessions = zip(*map(fresh_claude_session, command_texts))
            command_texts = list(command_texts)
        elif provider == "google":
            for text in command_texts:
                if any(word.split("=", 1)[0] in {"--conversation", "--continue", "-c", "--log-file", "--print", "-p"}
                       for word in launch_words(text)):
                    raise ValueError("fresh AGY --ledger registration needs a fresh interactive launch without conversation or log overrides")
    for text in command_texts:
        validate_text(text)
    brief_input: Path | list[Path] = getattr(args, "brief_file", None) or []
    if not brief_input:
        raise ValueError("new launches require --brief-file; put the prompt in that file")
    brief_files = [brief_input] if isinstance(brief_input, Path) else brief_input
    if len(brief_files) != len(files):
        raise ValueError("provide one --brief-file per --command-file, in launch order")
    headers = [read_launch_text(path) for path in brief_files]
    brief_issues = getattr(args, "brief_issue", None) or []
    resolutions = [launch_wait_resolution(header) for header in headers] if brief_issues else [None] * len(headers)
    if brief_issues:
        if len(brief_issues) != len(files):
            raise ValueError("provide one --brief-issue per --command-file, in launch order")
        briefs = [read_issue_brief(issue, header, getattr(args, "lead_session_id", None), resolution)
                  for issue, header, resolution in zip(brief_issues, headers, resolutions)]
    else:
        briefs = headers
    for brief in briefs:
        if not brief.strip():
            raise ValueError("brief must be nonempty")
        validate_text(brief, allow_tabs=True)
    for index, brief in enumerate(headers):
        validate_brief_rules(brief)
        override_used = check_launch_issue(brief, wait_resolved=resolutions[index], command_text=command_texts[index], agent_override=override)
        if override and override_used:
            instruction = "\n\nFor this issue's own-identity gh-plan.py claim, pass the explicit Director override:\n"
            briefs[index] += instruction + shlex.join(["--agent-override", override]) + "\n"
    validate_computer_use_launch(args, command_texts, briefs)
    apps = [gui_launch.declared_app(brief) for brief in briefs]
    if (getattr(args, "ledger", None) and provider == "openai" and not any(apps)
            and any(not codex_daemon_without_ingress(text) for text in command_texts)):
        raise ValueError("fresh --ledger registration needs managed Codex --remote launches")
    if any(apps):
        if len(files) != 1 or getattr(args, "account_provider", None) != "openai":
            raise ValueError("GUI tasks require one local Codex launch with --account-provider openai")
        words = launch_words(command_texts[0])
        if (Path(words[0]).name != "codex" or "--" in words
                or any(word == "--remote" or word.startswith("--remote=") for word in words)):
            raise ValueError("GUI tasks need local Codex; remove --remote and any prompt from the run file; put the prompt in --brief-file")
        gui_launch.require_unlocked()
        briefs[0] += ("\n\nGUI safety: Use only the named app " + apps[0] +
                      ". Never target the Director's terminals or other windows. Check screen lock "
                      "before each GUI action and stop if locked or unknown; never unlock. "
                      "Use app-scoped computer-use operations, never global keyboard/focus fallbacks. "
                      "Missing permissions or app approvals require the Director; do not change them.\n")
    choices = [None] * len(files)
    if getattr(args, "account_provider", None):
        if len(files) == 1:
            choices = [account_choice.select(args.account_provider, args.account_config, args.account)]
        else:
            choices = account_choice.select_batch(
                args.account_provider, args.account_config, args.account, count=len(files)
            )
        trust_writes = []
        probes = {}
        # Validate command/account/trust inputs for the whole batch first.
        # Live preflight follows; its reusable marketplace links are persistent.
        for text, choice, brief, header in zip(command_texts, choices, briefs, headers):
            choice.update(ledger_anchor(header))
            with preparation_read():
                with_account(text, choice, brief)
                check_codex_project(text, choice)
                trust_writes += folder_trust_writes(text, choice, args.account_config)
        for text, choice in zip(command_texts, choices):
            check_claude_tools(text, choice, getattr(args, "without_browser", False), probes,
                               getattr(args, "require_browser", False))
        command_texts = [prepare_codex_tools(text, choice, getattr(args, "require_browser", False), gui=bool(apps[index]))
                         for index, (text, choice) in enumerate(zip(command_texts, choices))]
        claude_trust.apply(trust_writes)
        if apps[0]:
            home = Path(choices[0]["env"]["CODEX_HOME"]).expanduser()
            if not home.is_absolute() or not home.is_dir():
                raise ValueError("GUI launch needs the selected account's existing absolute CODEX_HOME")
            source_path = home / gui_launch.BUNDLED_MARKETPLACE
            override = "marketplaces.openai-bundled.source=" + json.dumps(str(source_path))
            if choices[0].get("tools", {}).get("route") != "local":
                command_texts[0] += " --no-daemon -c " + shlex.quote(override)
        for choice, session in zip(choices, claude_sessions):
            home = choice["env"].get("CLAUDE_CONFIG_DIR", str(Path.home() / ".claude"))
            choice["file_native"] = {"harness": "claude", "session_id": session, "home": str(Path(home).expanduser())}
        if getattr(args, "ledger", None) and provider == "google":
            native_commands = []
            for text, choice in zip(command_texts, choices):
                log = args.ledger.parent / f".native-launch-{uuid.uuid4()}.log"
                choice["file_native"] = {"harness": "agy", "home": str(claim_history.AGY_HOME.expanduser()), "log": str(log)}
                native_commands.append(f"{text} --log-file {shlex.quote(str(log))}")
            command_texts = native_commands
        if getattr(args, "ledger", None) and provider == "openai":
            if not any(apps) and any(choice.get("tools", {}).get("route") == "local" for choice in choices):
                raise ValueError("fresh --ledger registration needs the managed remote route")
            for choice in choices:
                if any(apps):
                    choice["file_native"] = {"harness": "codex", "home": str(Path(choice["env"]["CODEX_HOME"]).expanduser().resolve())}
                else:
                    choice["native_receipt"] = str(args.ledger.parent / f".native-launch-{uuid.uuid4()}.json")
        command_texts = [with_account(text, choice, brief,
                                     coordinate=not app and choice.get("tools", {}).get("route") != "local")
                         for text, choice, brief, app in zip(command_texts, choices, briefs, apps)]
    elif getattr(args, "account", None):
        raise ValueError("--account needs --account-provider")
    elif any(account_settings(text, account_choice.ACCOUNT_VARIABLES.values())
             for text in command_texts):
        raise ValueError("account settings need --account-provider; remove them from the launch file "
                         "and use --account for an explicit override")
    elif any(codex_daemon_without_ingress(text) for text in command_texts):
        raise ValueError("Codex --remote launches need --account-provider openai, so the launcher's "
                         "ingress can start the thread with memory generation off")
    else:
        command_texts = [scoped_environment(append_brief(text, brief), "DISCORD_BLUE_SESSION_KIND=spawned")
                         for text, brief in zip(command_texts, briefs)]
    if choices[0]:
        for choice in choices:
            if choice.get("tools", {}).get("route") != "local":
                check_codex_daemon(choice)
        account_choice.prepare_launch(choices[0])
    if apps[0]:
        reservation = gui_launch.reserve(apps[0])
        try:
            market = choices[0].get("tools", {}).get("marketplace") or gui_launch.marketplace(home, Path.home() / ".codex")
            choices[0]["gui"] = {**reservation, "marketplace": market,
                                  "override": override, "screen": "unlocked"}
            command_file = gui_launch.stage_command(reservation, command_texts[0])
            command_texts[0] = shlex.join([
                sys.executable, str(Path(gui_launch.__file__).resolve()), "run",
                "--state", reservation["state_path"], "--token", reservation["token"],
                "--command-file", str(command_file),
            ])
        except Exception as error:
            try:
                gui_launch.release(Path(reservation["state_path"]), reservation["token"])
            except (OSError, ValueError) as rollback:
                reason = str(error) if isinstance(error, ValueError) else type(error).__name__
                raise ValueError(f"GUI preparation failed: {reason}; reservation {reservation['token']} "
                                 f"retained after rollback failed ({type(rollback).__name__}); "
                                 "inspect shared GUI state before release") from error
            raise
    if ledger := getattr(args, "ledger", None):
        command_texts = [scoped_environment(text, f"{LAUNCH_LEDGER_ENV}={shlex.quote(str(ledger.resolve()))}")
                         for text in command_texts]
    return command_texts, choices


def resume_input(text):
    return "\n" not in text and re.match(r"^\s*/resume(?:\s|$)", text, re.IGNORECASE)


def validate_resume_input(text, *, tty=None):
    if resume_input(text):
        if isinstance(tty, str) and tty:
            from session_liveness import inventory
            commands = [command.split() for _, terminal, command in inventory()
                        if terminal == tty.removeprefix("/dev/")]
            # A positively identified Claude-only target keeps its own resume
            # command. Unknown or mixed targets retain the conservative route.
            claude = any(argv and (Path(argv[0]).name in {"claude", "claude.js"} or
                         len(argv) > 1 and Path(argv[0]).name in {"node", "nodejs", "bun"} and Path(argv[1]).name in {"claude", "claude.js"}) for argv in commands)
            codex = any(Path(arg).name.startswith("codex") for argv in commands for arg in argv)
            if claude and not codex:
                return
        raise ValueError("Run codex-session.py resume --session-id <native-id> --codex-home <source-home> instead; TUI resume bypasses ownership coordination")


def claude_resume_metadata(result: dict, choice: dict) -> dict:
    import session_liveness
    import tmux_terminal

    source = choice["resume_source"]
    home, _directory = claude_resume_identity(source)
    session = choice["resume_session_id"]
    if (
        source["session_id"] != session
        or choice["provider"] != "anthropic"
        or choice.get("name") != source["account"].get("name")
        or source["account"].get("account_id")
        and choice.get("account_id") != source["account"]["account_id"]
        or Path(choice["env"].get("CLAUDE_CONFIG_DIR", str(Path.home() / account_choice.DEFAULT_HOMES["anthropic"])))
        .expanduser()
        .resolve()
        != home
    ):
        raise ValueError("resumed Claude account or native identity differs from its source")
    if "native_session_id" in result and result["native_session_id"] != session:
        raise ValueError("retained Claude native identity differs from its source")
    native = choice.get("file_native")
    if native is not None and (
        not isinstance(native, dict)
        or native.get("harness") != "claude"
        or native.get("session_id") != session
        or not isinstance(native.get("home"), str)
        or Path(native["home"]).expanduser().resolve() != home
    ):
        raise ValueError("retained Claude account metadata differs from its source")
    if result.get("transcript") and Path(result["transcript"]).resolve() != Path(source["transcript"]).resolve():
        raise ValueError("resumed Claude transcript differs from its source")
    tty = result.get("tty")
    if not isinstance(tty, str) or not tty or not isinstance(result.get("session_id"), str):
        raise ValueError("Claude resume terminal identity is unavailable")
    if result.get("backend") == "tmux":
        socket_name = result.get("tmux_socket", "supervisor")
        if not isinstance(socket_name, str) or not re.fullmatch(r"tmux:" + re.escape(socket_name) + r":[0-9a-f]{32}", result["session_id"]):
            raise ValueError("Claude resume registration requires its retained managed launch nonce")
    matches = []
    for pid, terminal, command in session_liveness.inventory():
        argv, bounded = session_liveness.process_arguments(pid, command)
        candidates, kind, exact = session_liveness.invocation(argv, bounded=bounded)
        if session not in {session_liveness.native_uuid(value) or value for value in candidates}:
            continue
        if (
            not bounded
            or not argv
            or session_liveness.harness_family(argv[0]) != "claude"
            or exact != session
            or kind != "resume"
            or terminal != tty.removeprefix("/dev/")
        ):
            raise ValueError("Claude resume client is ambiguous or belongs to another terminal")
        incarnation = session_liveness.native_process_details(pid)
        if session_liveness.process_arguments(pid, command) != (argv, bounded):
            raise ValueError("Claude resume client changed during native identification")
        matches.append((pid, incarnation))
    if len(matches) != 1:
        raise ValueError("Claude resume client is not unique on the source terminal")
    pid, incarnation = matches[0]
    parent = result.get("pid")
    if (
        type(parent) is not int
        or parent <= 0
        or pid != parent
        and not tmux_terminal.belongs_to(pid, parent, tmux_terminal.process_parents())
    ):
        raise ValueError("Claude resume client is outside its managed launch")
    generation = {
        "pid": pid,
        "launch_pid": pid,
        "launch_generation": result["session_id"],
        "launch_started_at": session_liveness.process_started_at(pid).isoformat(),
    }
    current_terminals = [terminal for current, terminal, _command in session_liveness.inventory() if current == pid]
    if (
        current_terminals != [tty.removeprefix("/dev/")]
        or session_liveness.native_process_details(pid) != incarnation
        or any(result[key] != generation[key] for key in generation if key.startswith("launch_") and key in result)
    ):
        raise ValueError("Claude resume process generation changed")
    result.update(generation, native_session_id=session, transcript=source["transcript"])
    result.pop("launch_identity_unavailable", None)
    return result


def source_launch_metadata(result, choice):
    if choice and choice.get("provider") == "anthropic" and choice.get("resume_session_id"):
        try:
            return claude_resume_metadata(result, choice)
        except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
            result["launch_identity_unavailable"] = True
            return result
    if not choice or choice.get("provider") != "openai":
        return result
    result.pop("launch_identity_unavailable", None)
    home = choice["env"]["CODEX_HOME"]
    result["codex_home"] = str(Path(home).expanduser().resolve())
    if choice.get("resume_session_id"):
        result["native_session_id"] = choice["resume_session_id"]
    try:
        from session_liveness import harness_arguments, inventory
        github = str(Path(__file__).resolve().parents[2] / "github/scripts")
        if github not in sys.path:
            sys.path.append(github)
        import github_plan_closure
        tty = result.get("tty")
        if not isinstance(tty, str) or not tty:
            raise ValueError("launch TTY is unavailable")
        if choice.get("resume_session_id"):
            session = choice["resume_session_id"]
            rows = [row for row in github_plan_closure.log_rows() if row.get("session_id") == session]
            if len(rows) != 1:
                raise ValueError("resumed native generation is not unique; read codex-session.py status")
            generation = rows[0].get("resumed_generation")
            if (not isinstance(generation, dict) or not isinstance(generation.get("tty"), str)
                    or type(generation.get("pid")) is not int or generation["pid"] <= 0
                    or not isinstance(generation.get("launch_generation"), str) or not generation["launch_generation"]
                    or generation.get("codex_home") != result["codex_home"]
                    or generation["tty"].removeprefix("/dev/") != tty.removeprefix("/dev/")
                    or generation.get("pid") != generation.get("launch_pid")
                    or github_plan_closure.process_started_at(generation.get("pid")).isoformat()
                    != generation.get("launch_started_at")):
                raise ValueError("resumed generation does not match this terminal")
            result.update(generation)
            return result
        candidates = []
        for pid, terminal, command in inventory():
            argv = harness_arguments(command)
            if terminal == tty.removeprefix("/dev/") and argv and Path(argv[0]).name.casefold().startswith("codex"):
                candidates.append((pid, command.split()[0] == argv[0]))
        try:
            registrations = github_plan_closure.log_rows()
        except FileNotFoundError:
            registrations = []
        proxies = {r.get("launch_pid"): r for r in registrations
                   if r.get("record_kind") == "managed_proxy" and r.get("codex_home") == result["codex_home"]}
        matches = [pid for pid, _ in candidates if pid in proxies and
                   github_plan_closure.process_started_at(pid).isoformat() == proxies[pid].get("launch_started_at")]
        if matches:
            if len(matches) != 1 or not proxies[matches[0]].get("launch_generation"):
                raise ValueError("guarded launch generation is not unique on the launch TTY")
            result.update({key: proxies[matches[0]][key] for key in (
                "codex_home", "launch_pid", "launch_generation", "launch_started_at")})
        else:
            matches = [pid for pid, direct in candidates if direct]
            if len(matches) == 1:
                result.update(github_plan_closure.launch_metadata(matches[0], result["session_id"], home))
        if len(matches) != 1:
            raise ValueError("native client PID is not unique on the launch TTY")
        result["pid"] = matches[0]
    except (OSError, ValueError, ImportError, subprocess.SubprocessError):
        result["launch_identity_unavailable"] = True
    return result


def read_launch_ledger(path: Path) -> list[dict]:
    entries = read_ledger(path)
    if not isinstance(entries, list) or not all(isinstance(row, dict) for row in entries):
        raise ValueError("launch ledger must contain session objects")
    return entries


def lead_metadata(args: argparse.Namespace) -> dict:
    return {name: value for name in ("lead_session_id", "lead_launch_id", "worker_cap")
            if (value := getattr(args, name, None)) is not None}


def build_launch_result(args: argparse.Namespace, identity: dict, choice: dict | None) -> dict:
    result = {**lead_metadata(args), **identity}
    if choice:
        result["account"] = account_choice.public(choice)
        for key in ("native_receipt", "file_native", "claude_native", "resume_source", "repository", "issue"):
            if key in choice:
                result[key] = choice[key]
        if choice.get("provider") == "openai":
            result["codex_home"] = str(Path(choice["env"]["CODEX_HOME"]).expanduser().resolve())
    return result


def lead_row(rows: list[dict], session: str) -> dict:
    leads = [row for row in rows if row.get("session_id") == session and row.get("supervisor_owned") is True]
    lead = leads[0] if len(leads) == 1 else {}
    cap = lead.get("worker_cap")
    pending = lead.setdefault("worker_launches", {})
    if (type(cap) is not int or cap <= 0 or not isinstance(pending, dict)
            or any(not isinstance(key, str) or not key or type(value) is not int or value <= 0
                   for key, value in pending.items())):
        raise ValueError("lead worker cap unavailable in the shared ledger; ask the Supervisor to assign it")
    return lead


def settle_lead_launch(args: argparse.Namespace, remaining: int) -> None:
    from check_changes import save_state
    from check_operation import closure
    with closure.store_lock(args.ledger, create=True):
        rows = read_launch_ledger(args.ledger)
        pending = lead_row(rows, args.lead_session_id)["worker_launches"]
        count = min(pending.pop(args.lead_launch_id, 0), remaining)
        if count:
            pending[args.lead_launch_id] = count
        save_state(args.ledger, rows)


def guard_lead_launch(operation: Callable[..., Coroutine[Any, Any, Any]]) -> Callable[..., Coroutine[Any, Any, Any]]:
    @wraps(operation)
    async def guarded(*arguments: Any) -> Any:
        args = arguments[-1]
        if args.command != "new":
            return await operation(*arguments)
        metadata = lead_metadata(args)
        if not metadata:
            if getattr(args, "resume_session_id", None) and getattr(args, "account_provider", None) == "anthropic":
                from check_operation import closure

                with closure.ownership(args.resume_session_id, create=True):
                    return await operation(*arguments)
            return await operation(*arguments)
        ledger = getattr(args, "ledger", None)
        if not isinstance(ledger, Path) or getattr(args, "resume_session_id", None):
            raise ValueError("lead launch settings need a fresh launch with --ledger")
        if "worker_cap" in metadata:
            if "lead_session_id" in metadata or type(metadata["worker_cap"]) is not int or metadata["worker_cap"] <= 0:
                raise ValueError("--worker-cap needs a positive cap assigned by the Supervisor to a lead")
            return await operation(*arguments)
        from check_changes import save_state
        from check_operation import closure
        with closure.store_lock(ledger, create=True):
            rows = read_launch_ledger(ledger)
            lead = lead_row(rows, metadata["lead_session_id"])
            cap, pending = lead["worker_cap"], lead["worker_launches"]
            files = getattr(args, "command_file", None) or []
            count = len(files) if isinstance(files, list) else 1
            active = sum(row.get("lead_session_id") == metadata["lead_session_id"] for row in rows)
            if active + sum(pending.values()) + count > cap:
                raise ValueError(f"lead worker cap {cap} exceeded: {active} active, {sum(pending.values())} pending and {count} requested")
            if not count:
                raise ValueError("lead launches need --command-file")
            args.lead_launch_id = str(uuid.uuid4())
            pending[args.lead_launch_id] = count
            save_state(ledger, rows)
        args.lead_launch_started = False
        try:
            return await operation(*arguments)
        except Exception as error:
            failure = error if isinstance(error, LaunchFailure) else LaunchFailure([], {
                **lead_metadata(args), "mutation_started": args.lead_launch_started,
                "submission": "unknown" if args.lead_launch_started else "not_attempted"}, error)
            try:
                settle_lead_launch(args, int(args.lead_launch_started and
                    failure.detail["failed_launch"].get("submission") != "not_attempted"))
            except Exception as settlement_error:
                failure.detail.update(reservation_settled=False, reservation_error=str(settlement_error))
            if not args.lead_launch_started and not isinstance(error, LaunchFailure) and "reservation_settled" not in failure.detail:
                raise
            raise failure
    return guarded


@contextmanager
def closed_registration_source(path: Path, entry: dict) -> Iterator[dict | None]:
    import session_record
    from check_operation import closure, release
    from codex_session_proxy import source_endpoint

    session = entry["session_id"]
    if session not in closure.source_records({session}):
        yield None
        return
    with closure.ownership(session, create=True):
        source = dict(closure.source_records({session}).get(session) or {})
        if source != session_record.normalize_ledger_entry(path, entry):
            raise ValueError("restoration requires the unchanged canonical closed source")
        if source["harness"] != "codex":
            raise ValueError("closed-source restoration requires the original Codex source")
        release.validate_closure({**source, "_transcript_roots": release.transcript_roots("codex", None, [], source)},
                                 source.get("lead_session_id", ""))
        source_endpoint(session, Path(source["codex_home"]).expanduser().resolve(),
                        transcript=source["transcript"], for_resume=True)
        yield source


def append_launch_ledger(path: Path, entry: dict) -> None:
    from check_changes import save_state
    from check_operation import closure
    if (entry.get("harness") not in {"codex", "claude", "agy"} or entry.get("supervisor_owned") is not True
            or not isinstance(entry.get("session_id"), str) or not entry["session_id"].strip()):
        raise ValueError("launch ledger append needs a native identity and explicit Supervisor ownership")
    with closed_registration_source(path, entry) as source, closure.store_lock(path, create=True):
        entries = read_launch_ledger(path)
        if any(row.get("session_id") == entry["session_id"] for row in entries):
            raise ValueError("native session is already in the launch ledger; inspect before retry")
        if entry.get("lead_session_id") is not None:
            lead = lead_row(entries, entry["lead_session_id"])
            pending = lead["worker_launches"]
            launch = entry.get("lead_launch_id")
            if source is not None:
                active = sum(row.get("lead_session_id") == entry["lead_session_id"] for row in entries)
                if active + sum(pending.values()) + 1 > lead["worker_cap"]:
                    raise ValueError(f"lead worker cap {lead['worker_cap']} exceeded by closed-source restoration")
            else:
                if launch not in pending:
                    raise ValueError("lead worker registration needs its retained launch reservation; preserve the receipt")
                count = pending.pop(launch) - 1
                if count:
                    pending[launch] = count
        save_state(path, [*entries, source if source is not None else entry])


async def observe_resume_terminal(result: dict) -> None:
    command = ["uv", "run", str(Path(__file__).resolve()), "--backend", result.get("backend", "iterm")]
    if result.get("backend") == "tmux":
        command += ["--tmux-socket", result["tmux_socket"]]
    response = await asyncio.to_thread(subprocess.run, [*command, "list"], capture_output=True, text=True, check=True, timeout=30)
    matches = [row for row in json.loads(response.stdout) if row["session_id"] == result["session_id"]]
    if len(matches) != 1:
        raise ValueError("retained resume terminal is not unique; preserve the launch")
    for key in ("tty", "window_id", "tab_id"):
        actual = matches[0][key]
        if not isinstance(actual, str) or not actual:
            raise ValueError("retained resume terminal identity is unavailable; preserve the launch")
        expected = result.get(key)
        if isinstance(expected, str) and expected and (expected.removeprefix("/dev/") if key == "tty" else expected) != (
                actual.removeprefix("/dev/") if key == "tty" else actual):
            raise ValueError("retained resume terminal changed; preserve both generations")
        result[key] = actual


async def register_resumed_launch(path: Path, result: dict, choice: dict) -> None:
    from check_operation import closure as github_plan_closure

    session, source = choice["resume_session_id"], choice["resume_source"]
    provider = choice.get("provider")
    harness = "codex" if provider == "openai" else "claude" if provider == "anthropic" else None
    if not harness or source.get("harness") != harness or source.get("supervisor_owned") is not True:
        raise ValueError("resume registration requires the original Supervisor-owned source")
    if "resume_source" in result and result["resume_source"] != source:
        raise ValueError("retained resume source differs from its verified choice")
    result["resume_source"] = source
    if not all(result.get(key) for key in ("tty", "window_id", "tab_id")):
        await observe_resume_terminal(result)
    deadline = time.monotonic() + LAUNCH_TIMEOUT
    last_error: Exception | None = None
    while True:
        try:
            with github_plan_closure.ownership(session, create=True):
                if harness == "claude":
                    saved = github_plan_closure.resume_record(
                        session, github_plan_closure.log_rows() if github_plan_closure.closed_log().exists() else []
                    )
                    if saved is not None or github_plan_closure.action_pending(session):
                        raise ValueError("Claude registration has closed or unresolved source authority")
                source_launch_metadata(result, choice)
                if not result.get("launch_identity_unavailable"):
                    refresh_resume_ledger(path, result, source, session)
                    return
        except github_plan_closure.LeaseBusy as error:
            last_error = error
        if time.monotonic() >= deadline:
            raise ValueError("resume registration pending; retain the launch and use register --receipt-file without relaunching") from last_error
        await asyncio.sleep(0.2)


def refresh_resume_ledger(path: Path, result: dict, source: dict, session: str) -> None:
    import session_liveness
    import session_record
    from check_changes import save_state
    from check_operation import closure as github_plan_closure

    if result.get("native_session_id") != session or source["session_id"] != session:
        raise ValueError("resume native identity differs from its source")
    if not session_liveness.generation_ended(source):
        raise ValueError("original resume source process remains; preserve both generations")
    with github_plan_closure.store_lock(path, create=True):
        rows = read_launch_ledger(path)
        matches = [row for row in rows if row.get("session_id") == session]
        if len(matches) != 1:
            raise ValueError("resume source is not unique in the ledger")
        entry = dict(source)
        entry.pop("handoff_url", None)
        if Path(result["transcript"]).resolve() != Path(source["transcript"]).resolve():
            raise ValueError("resumed account or transcript differs from the source")
        for key in ("pid", "tty", "transcript", "launch_pid", "launch_generation", "launch_started_at", "window_id", "tab_id"):
            entry[key] = result[key]
        if source["harness"] == "codex":
            entry["codex_home"] = result["codex_home"]
        for key in ("tmux_session_id", "iterm_session_id", "tmux_socket"):
            entry.pop(key, None)
        entry["backend"] = result.get("backend", "iterm")
        entry["tmux_session_id" if entry["backend"] == "tmux" else "iterm_session_id"] = result["session_id"]
        if entry["backend"] == "tmux":
            entry["tmux_socket"] = result["tmux_socket"]
        current = session_record.normalize_ledger_entry(path, matches[0])
        intended = session_record.normalize_ledger_entry(path, entry)
        if current != intended:
            if current != source:
                raise ValueError("resume source changed before ledger refresh; preserve both generations")
            rows[rows.index(matches[0])] = entry
            save_state(path, rows)
    result["ledger_recorded"] = True


async def register_fresh_launch(args: argparse.Namespace, result: dict, choice: dict | None) -> None:
    path = getattr(args, "ledger", None)
    if not isinstance(path, Path):
        return
    result.update(lead_metadata(args))
    retained = not choice and bool(result.get("account", {}).get("resume_session_id"))
    if retained:
        source = result["resume_source"]
        if source.get("harness") == "claude":
            home, _directory = claude_resume_identity(source)
            environment = {"CLAUDE_CONFIG_DIR": str(home)}
        else:
            environment = {"CODEX_HOME": source["codex_home"]}
        choice = {**result["account"], "resume_source": result["resume_source"], "env": environment}
        await observe_resume_terminal(result)
    if getattr(args, "resume_session_id", None) or retained:
        if not choice or choice.get("resume_session_id") != getattr(args, "resume_session_id", choice["resume_session_id"]):
            raise ValueError("resume registration needs the verified source choice")
        await register_resumed_launch(path, result, choice)
        return
    native = (result.get("file_native") or (choice or {}).get("file_native")
              or result.get("claude_native") or (choice or {}).get("claude_native"))
    if isinstance(native, dict):
        result["file_native"] = native
        entry = await asyncio.to_thread(register_file_launch, result, native, path)
        result.update(native_session_id=entry["session_id"], transcript=entry["transcript"], ledger_recorded=True)
        return
    from codex_session_proxy import read_launch_receipt
    if choice is None:
        choice = {"provider": "openai", "env": {"CODEX_HOME": result["codex_home"]}}
    receipt_path = result.get("native_receipt") or (choice or {}).get("native_receipt")
    if not isinstance(receipt_path, str) or not receipt_path:
        raise ValueError("registration needs the retained native launch receipt")
    receipt = Path(receipt_path)
    result["native_receipt"] = str(receipt)
    deadline = time.monotonic() + LAUNCH_TIMEOUT
    while True:
        try:
            if not result.get("launch_generation"):
                source_launch_metadata(result, choice)
            native = read_launch_receipt(receipt)
            if any(native[key] != result[key] for key in ("launch_pid", "launch_generation", "launch_started_at", "codex_home")):
                raise ValueError("native launch metadata differs from this terminal generation")
            if native["tty"].removeprefix("/dev/") != result["tty"].removeprefix("/dev/"):
                raise ValueError("native launch TTY differs from this terminal")
            break
        except (KeyError, FileNotFoundError, json.JSONDecodeError) as error:
            if time.monotonic() >= deadline:
                raise ValueError("launch submitted but native identity unavailable; retain this receipt and use register after inspection: " + str(error)) from error
            await asyncio.sleep(0.2)
    entry = {**result, **native, "harness": "codex", "supervisor_owned": True,
             "tmux_session_id" if result.get("backend") == "tmux" else "iterm_session_id": result["session_id"]}
    entry.pop("launch_identity_unavailable", None)
    append_launch_ledger(path, entry)
    result.update(native_session_id=native["session_id"], transcript=native["transcript"], ledger_recorded=True)
    result.pop("launch_identity_unavailable", None)



def local_codex_native(launch: dict, native: dict) -> dict:
    import session_liveness
    import session_record
    import tmux_terminal

    home = Path(native["home"]).resolve(strict=True)
    if home != Path(launch["codex_home"]).resolve(strict=True):
        raise ValueError("local Codex account differs from its retained launch")
    gui = launch.get("account", {}).get("gui", {})
    reservation = gui_launch.matching(gui_launch.state_path(), gui.get("token"))
    if (not gui.get("token") or reservation.get("phase") != "running" or reservation.get("app") != gui.get("app")
            or type(reservation.get("pid")) is not int):
        raise ValueError("local Codex registration needs its running GUI reservation")
    expected = {key: launch[key] for key in ("pid", "launch_pid", "launch_generation", "launch_started_at")
                if key in launch and launch.get("launch_pid") and not launch.get("launch_identity_unavailable")}
    source_launch_metadata(launch, {"provider": "openai", "env": {"CODEX_HOME": str(home)}})
    if (launch.get("launch_identity_unavailable") or launch.get("pid") != launch.get("launch_pid")
            or any(launch.get(key) != value for key, value in expected.items())):
        raise ValueError("local Codex process identity unavailable; preserve its terminal")
    pid = launch["pid"]
    wrapper = session_liveness.native_arguments(reservation["pid"])
    required = {"--token": gui["token"], "--state": str(gui_launch.state_path()),
                "--command-file": str(gui_launch.command_path(gui_launch.state_path(), gui["token"]))}
    if (len(wrapper) < 3 or Path(wrapper[1]).resolve() != Path(__file__).with_name("gui_launch.py").resolve() or wrapper[2] != "run"
            or any(wrapper.count(option) != 1 or wrapper.index(option) + 1 >= len(wrapper)
                   or wrapper[wrapper.index(option) + 1] != value for option, value in required.items())
            or not tmux_terminal.belongs_to(pid, reservation["pid"], tmux_terminal.process_parents())):
        raise ValueError("local Codex process is outside its GUI wrapper")
    before = session_liveness.native_process_details(pid)
    argv = session_liveness.native_arguments(pid)
    options = argv[:argv.index("--")] if "--" in argv else argv
    if (not argv or session_liveness.harness_family(argv[0]) != "codex" or "--no-daemon" not in options
            or any(word.split("=", 1)[0] == "--remote" for word in options)
            or session_liveness.invocation(argv)[1] is not None):
        raise ValueError("file registration requires the fresh local Codex GUI client")
    started = session_liveness.process_started_at(pid)
    if started.isoformat() != launch["launch_started_at"]:
        raise ValueError("local Codex process generation changed")
    opened = subprocess.run(["lsof", "-a", "-p", str(pid), "-Fpfnia"],
                            capture_output=True, text=True, check=True, timeout=10).stdout
    paths, inode, process, access = {}, None, None, None
    for line in opened.splitlines():
        if line.startswith("p"):
            process = line[1:]
        elif line.startswith("f"):
            inode, access = None, None
        elif line.startswith("a"):
            access = line[1:]
        elif line.startswith("i"):
            inode = int(line[1:])
        elif line.startswith("n") and process == str(pid) and inode is not None and access in {"u", "w"}:
            path = Path(line[1:])
            if path.is_absolute() and path.suffix == ".jsonl" and path.resolve().is_relative_to((home / "sessions").resolve()):
                paths[path.resolve(strict=True)] = inode
    if len(paths) != 1:
        raise ValueError("exact local Codex open transcript unavailable; preserve its terminal")
    path, inode = next(iter(paths.items()))
    identity = path.stat()
    if not stat.S_ISREG(identity.st_mode) or identity.st_ino != inode:
        raise ValueError("local Codex open transcript identity changed")
    with path.open(encoding="utf-8") as stream:
        header = json.loads(stream.readline())
    session_record.validate_record(header)
    meta = header.get("payload", {}) if header.get("type") == "session_meta" else {}
    session = meta.get("id")
    if (session_liveness.native_uuid(session) != session or not session or meta.get("source") != "cli"
            or meta.get("forked_from_id")
            or datetime.fromisoformat(meta["timestamp"]) < started):
        raise ValueError("local Codex transcript lacks a fresh native root identity")
    current = path.stat()
    if ((current.st_dev, current.st_ino) != (identity.st_dev, identity.st_ino)
            or session_liveness.native_process_details(pid) != before
            or gui_launch.matching(gui_launch.state_path(), gui["token"]) != reservation):
        raise ValueError("local Codex identity changed during registration")
    return {**native, "session_id": session, "transcript": str(path)}


def register_file_launch(launch: dict, native: dict, ledger: Path) -> dict:
    import session_liveness
    import session_record
    harness = native.get("harness", "claude")
    deadline = time.monotonic() + LAUNCH_TIMEOUT
    while harness == "codex":
        try:
            native = local_codex_native(launch, native)
            break
        except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as error:
            if time.monotonic() >= deadline:
                raise ValueError("local Codex registration pending; retain the receipt and use register after inspection") from error
            time.sleep(0.2)
    while harness == "agy":
        try:
            identities = claim_history.agy_conversations(Path(native["log"]).read_text())
        except FileNotFoundError:
            identities = []
        if len(identities) == 1:
            native = {**native, "session_id": identities[0]}
            break
        if len(identities) > 1 or time.monotonic() >= deadline:
            raise ValueError("exact fresh AGY conversation is unavailable; preserve its terminal and log")
        time.sleep(0.2)
    terminal = "tmux_session_id" if launch.get("backend") == "tmux" else "iterm_session_id"
    ledger.parent.mkdir(parents=True, exist_ok=True)
    existing = [row for row in session_record.load_ledger(ledger) if row["session_id"] == native["session_id"]]
    if existing:
        entry = session_record.terminal_entry(ledger, terminal, launch["session_id"])
        if (len(existing) != 1 or entry["session_id"] != native["session_id"] or entry["harness"] != harness
                or entry["tty"] != launch["tty"].removeprefix("/dev/")):
            raise ValueError(f"native {harness} identity belongs to another terminal")
        return entry
    while True:
        if harness == "codex":
            paths = [Path(native["transcript"])]
        elif harness == "agy":
            paths = list((Path(native["home"]) / "conversations").glob(native["session_id"] + ".db"))
        else:
            paths = list((Path(native["home"]) / "projects").glob("*/" + native["session_id"] + ".jsonl"))
        if paths or time.monotonic() >= deadline:
            break
        time.sleep(0.2)
    if len(paths) != 1:
        raise ValueError(f"exact fresh {harness} transcript is unavailable; preserve its terminal")
    processes = [row for row in session_liveness.inventory() if row[1] == launch["tty"].removeprefix("/dev/")
                 and session_liveness.harness_family((session_liveness.process_arguments(row[0], row[2])[0] or [""])[0]) == harness]
    if launch.get("pid"):
        exact = [row for row in processes if row[0] == launch["pid"]]
        if not exact:
            import tmux_terminal
            parents = tmux_terminal.process_parents()
            exact = [row for row in processes if tmux_terminal.belongs_to(row[0], launch["pid"], parents)]
        processes = exact
    if len(processes) != 1:
        raise ValueError(f"fresh {harness} process identity is ambiguous")
    entry = {**launch, "session_id": native["session_id"], terminal: launch["session_id"],
             "transcript": str(paths[0]), "pid": processes[0][0], "harness": harness, "supervisor_owned": True}
    entry.pop("claude_native", None)
    entry.pop("file_native", None)
    entry["launch_started_at"] = session_liveness.process_started_at(entry["pid"]).isoformat()
    if harness == "agy":
        entry["agy_log"] = native["log"]
    while True:
        try:
            records = session_record.read_jsonl(paths[0])
            claim_history.root_records(paths[0], harness, native["session_id"], records)
            break
        except ValueError:
            if harness != "agy" or time.monotonic() >= deadline:
                raise
            time.sleep(0.2)
    append_launch_ledger(ledger, entry)
    return entry


def cancel_unsubmitted_gui(choice, progress):
    if choice and "gui" in choice and progress["submission"] == "not_attempted":
        gui = choice["gui"]
        try:
            gui_launch.release(Path(gui["state_path"]), gui["token"])
            progress["gui_reservation"] = "released_unsubmitted"
        except (OSError, ValueError) as error:
            progress["gui_reservation"] = "retained; inspect before release: " + str(error)


async def close_session(app, session_id, ledger):
    """Close one owned, unsplit tab only with current idle-shell/input proof."""
    import session_liveness
    import session_record
    import iterm2

    entry = session_record.terminal_entry(ledger, "iterm_session_id", session_id)

    async def verify():
        await app.async_refresh()
        session = select_session(app, session_id)
        tabs = [(w, t) for w in app.terminal_windows for t in w.tabs
                if any(s.session_id == session_id for s in t.sessions)]
        if len(tabs) != 1 or len(tabs[0][1].sessions) != 1:
            raise ValueError("split or ambiguous tab; tab kept")
        window, tab = tabs[0]
        for key, value in (("window_id", window.window_id), ("tab_id", tab.tab_id)):
            if key in entry and entry[key] != value:
                raise ValueError("terminal location differs from launch ledger")
        live_tty = await session.async_get_variable("tty")
        expected_tty = entry.get("tty")
        if not isinstance(live_tty, str) or not isinstance(expected_tty, str):
            raise ValueError("terminal TTY is missing or invalid")
        tty = live_tty.removeprefix("/dev/")
        if not tty or tty != expected_tty.removeprefix("/dev/"):
            raise ValueError("terminal TTY differs from launch ledger")
        rows = session_liveness.inventory()
        jobs = [row for row in rows if row[1] == tty]
        session_liveness.verify_process_exit(entry, rows=rows, require_tty=True, scope="terminal")
        prompt = await iterm2.async_get_last_prompt(app.connection, session_id)
        if prompt is None or prompt.state != iterm2.PromptState.EDITING:
            raise ValueError("empty input cannot be proved; shell integration must report an editing prompt")
        if prompt.command != "":
            raise ValueError("input line is not empty; tab kept")
        return session, (window.window_id, tab.tab_id, tty, jobs, prompt.unique_id)

    _, before = await verify()
    closing_session, after = await verify()
    if after != before:
        raise ValueError("terminal state changed during verification; tab kept")
    try:
        await closing_session.async_close(force=False)
    except Exception as error:
        raise CloseUncertain("native close may have been sent; inspect the exact terminal without replay") from error
    return {"session_id": session_id, "close_requested": True, "readback_required": True}


async def read_session(session: Any) -> dict[str, Any]:
    screen = await session.async_get_screen_contents()
    return {"session_id": session.session_id,
            "screen": [screen.line(i).string for i in range(screen.number_of_lines)],
            "input_line": iterm_input_line(screen)}


@guard_lead_launch
async def operate(app, args):
    if args.command == "close":
        return await close_session(app, args.session_id, args.ledger)
    if args.command == "list":
        result = []
        for window in app.terminal_windows:
            for tab in window.tabs:
                for session in tab.sessions:
                    result.append(
                        {
                            "window_id": window.window_id,
                            "tab_id": tab.tab_id,
                            "session_id": session.session_id,
                            "title": session.name,
                            "tty": await session.async_get_variable("tty"),
                        }
                    )
        return result
    if args.command in {"send", "read", "clear"}:
        with input_preflight():
            session = select_session(app, args.session_id)
        if args.command == "read":
            return await read_session(session)
        if not args.verified_target:
            raise InputRefused(
                "verify the target, input line and prompt before --verified-target"
            )
        if args.command == "clear":
            await session.async_send_text("\x15", suppress_broadcast=True)
        else:
            with input_preflight():
                text = (
                    args.text_file.read_text(encoding="utf-8")
                    if args.text_file
                    else args.text
                )
                ended = exit_observer(text, await session.async_get_variable("tty")) if (
                    not args.no_submit and text in {"/quit", "/exit"}) else None
            await send(session, close_codex_slash_popup(text), submit=False)

            async def read_message() -> dict[str, Any]:
                return await read_session(select_session(app, args.session_id))

            async def press_message(key: str) -> None:
                if select_session(app, args.session_id) is not session:
                    raise SendFailure(args.session_id, "not_attempted", "terminal state changed after text")
                await session.async_send_text(key, suppress_broadcast=True)

            return await submit_message(args.session_id, text, not args.no_submit, read_message, press_message, ended)
        return {
            "session_id": session.session_id,
            "sent": True,
            "readback_required": True,
        }
    import iterm2

    previous = app.current_terminal_window
    previous_tab = previous.current_tab if previous else None
    if args.command == "window":
        window = await iterm2.Window.async_create(app.connection)
        result = {"window_id": window.window_id}
    else:
        windows = [
            window
            for window in app.terminal_windows
            if window.window_id == args.window_id
        ]
        if len(windows) != 1:
            raise ValueError("window id does not identify one window")
        command_texts, choices = prepare_launches(args)
        args.lead_launch_started = True
        results = []
        for command_text, choice in zip(command_texts, choices):
            progress = {**lead_metadata(args), "window_id": windows[0].window_id, "tab_id": None,
                        "session_id": None, "receipt_written": False,
                        "submission": "not_attempted", "phase": "write_receipt", "mutation_started": False}
            if choice:
                progress["account"] = account_choice.public(choice)
            try:
                if choice:
                    progress["receipt_written"] = account_choice.record_launch(choice) is not None
                progress.update(phase="create_tab", mutation_started=True)
                tab = await windows[0].async_create_tab(select=False)
                progress.update(tab_id=tab.tab_id if tab else None, phase="wait_for_session")
                session = await wait_for_session(app, tab)
                progress.update(session_id=session.session_id)
                result = build_launch_result(args, {"window_id": windows[0].window_id,
                          "tab_id": tab.tab_id, "session_id": session.session_id}, choice)
                if choice and (choice.get("provider") == "openai" or choice.get("file_native")):
                    try:
                        result["tty"] = await session.async_get_variable("tty")
                    except (AttributeError, OSError, ValueError):
                        result["launch_identity_unavailable"] = True
                progress["launch"] = result
                progress.update(submission="unknown", phase="submit_command")
                await submit_iterm_launch(app, session, command_text, prompt_window=startup_prompt_window(choice))
                progress.update(submission="submitted", phase="startup_observed")
            except Exception as error:
                cancel_unsubmitted_gui(choice, progress)
                if isinstance(error, StartupFailure):
                    progress.update(submission="submitted", phase="verify_startup")
                raise LaunchFailure(results, progress, error) from error
            if choice and choice.get("provider") == "openai":
                source_launch_metadata(result, choice)
            try:
                await register_fresh_launch(args, result, choice)
            except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as error:
                raise LaunchFailure(results, {**progress, "phase": "register_ledger", "launch": result}, error) from error
            results.append(result)
        return results[0] if len(results) == 1 else results
    if args.command == "window" and previous_tab:
        await previous_tab.async_select()
    return result


def view_state_path():
    return Path(os.environ.get("CODE_HOME", str(Path.home() / ".code"))) / "skill-data" / "supervisor-view.json"


def remember_view_window(path, identity):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as handle:
        temporary = Path(handle.name)
        try:
            json.dump({"iterm_window_id": identity}, handle)
            handle.flush()
            os.replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)


async def open_tmux_view(connection, terminal, container, *, window_id=None, window_number=None, state_path=None):
    """Create a gateway with its command; never send input to an iTerm session."""
    import iterm2

    command = terminal.view_command(container)
    # Serialize hierarchy lookup and creation across simultaneous launchers.
    # The gateway's creation-time command also identifies a pending attachment.
    # iTerm's create-window RPC does not complete inside an API transaction.
    with terminal.view_lock(container) as acquired:
        if not acquired:
            return {"status": "pending_elsewhere", "readback_required": True,
                    "next_action": "Another opener holds the view lock. Inspect iTerm, then use view --window-id if needed."}
        app = await iterm2.async_get_app(connection)
        await app.async_refresh()
        state_path = state_path or view_state_path()
        if window_number is not None:
            matches = [w for w in app.terminal_windows if w.window_number == window_number]
            if len(matches) != 1:
                raise ValueError("chosen iTerm window number does not identify one window")
            window_id = matches[0].window_id
        if window_id is None and state_path.exists():
            try:
                window_id = json.loads(state_path.read_text(encoding="utf-8"))["iterm_window_id"]
                if not isinstance(window_id, str) or not window_id:
                    raise ValueError()
            except (ValueError, KeyError, TypeError, OSError):
                raise ValueError("saved iTerm window is unreadable; choose again with --iterm-window-number or --iterm-window-id") from None
        chosen = None
        if window_id is not None:
            matches = [w for w in app.terminal_windows if w.window_id == window_id]
            if len(matches) != 1:
                raise ValueError("chosen or remembered iTerm window is gone; choose another with --iterm-window-number or --iterm-window-id")
            chosen = matches[0]
        clients = terminal.control_clients(container)
        candidates = sessions(app) + app.buried_sessions
        for session in candidates:
            tty = await session.async_get_variable("tty")
            if any(tty and tty.removeprefix("/dev/") == client.removeprefix("/dev/")
                   for client in clients):
                return {"status": "attached", "session_id": session.session_id}
            profile = await session.async_get_profile()
            if terminal.view_command_matches(profile.command, command):
                return {"status": "opening", "session_id": session.session_id,
                        "readback_required": True}

        preference = await iterm2.preferences.async_get_preference(
            connection, iterm2.preferences.PreferenceKey.OPEN_TMUX_WINDOWS_IN)
        # The SDK has no named setter for Initial Text; its public constructor
        # accepts creation-time profile properties. Suppress inherited input.
        profile = iterm2.LocalWriteOnlyProfile({"Initial Text": ""})
        profile.set_send_code_when_idle(False)
        profile.set_triggers([])
        profile.set_name("Supervised agents")
        profile.set_use_custom_command(iterm2.Profile.USE_CUSTOM_COMMAND_ENABLED)
        profile.set_command(command)
        profile.set_use_custom_window_title(True)
        profile.set_custom_window_title("Supervised agents")
        # These overrides belong only to this newly created gateway. They never
        # save a profile or change preferences, and its exit leaves tmux running.
        profile.set_close_sessions_on_end(True)
        memory_failed = False
        if chosen is None:
            window = await iterm2.Window.async_create(connection, profile_customizations=profile)
            created = window is not None
        else:
            window = chosen
            tab = await chosen.async_create_tab(profile_customizations=profile, select=False)
            created = tab is not None
        if created:
            try:
                remember_view_window(state_path, window.window_id)
            except OSError:
                memory_failed = True
        result = {"status": "opening" if created else "unavailable",
                  "window_id": window.window_id if window else None,
                  "readback_required": True, "restore_windows_as": preference,
                  "focus_warning": "Explicit view requested: iTerm may move focus when restoring tmux tabs. Use Detach before background launches if this is disruptive.",
                  "close_view": "Shell > tmux > Detach, or close only the gateway. Cmd-W on an agent tab kills that agent."}
        if memory_failed:
            result["window_memory_warning"] = "View created, but its window id could not be saved; use --iterm-window-id with this receipt's window_id."
        if not created:
            result["next_action"] = "Inspect iTerm, then use view --window-id; do not relaunch agents."
        if type(preference) is not int or preference != 2:
            result["warning"] = (
                'iTerm Settings > General > tmux > "When attaching, restore windows as" '
                'is not "tabs in the attaching window". The view may use other windows; '
                'only the Director changes this setting.')
        return result


def print_terminal_result(args: argparse.Namespace, result: dict | list) -> None:
    if args.command != "new" or args.details:
        print(json.dumps(result, indent=2))
        return
    rows = result if isinstance(result, list) else [result]
    output = []
    for index, row in enumerate(rows):
        registered = row.get("ledger_recorded")
        item = {key: row[key] for key in ("session_id", "native_session_id", "ledger_recorded") if key in row} if registered else dict(row)
        view = row.get("view") or {}
        if view.get("status") in {"unsupported", "unavailable"}:
            item["view"] = view
        account = row.get("account")
        if isinstance(account, dict):
            item["account"] = account_choice.account_summary(account, shared=index == 0)
            if not registered:
                item["account"].update({key: account[key] for key in ("account_id", "account_binding", "source", "resume_session_id",
                                                                      "env_keys", "tools") if key in account})
        output.append(item)
    print(json.dumps(output if isinstance(result, list) else output[0]))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--backend", choices=("iterm", "tmux"), default="iterm")
    parser.add_argument("--tmux-socket", default="supervisor",
                        help="dedicated tmux -L server; used only with --backend tmux")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("list")
    commands.add_parser("window")
    view = commands.add_parser("view", help="open the Supervisor tmux view after unlocking")
    view.add_argument("--window-id", required=True)
    target = view.add_mutually_exclusive_group()
    target.add_argument("--iterm-window-id", help="choose and remember an exact stable iTerm window id")
    target.add_argument("--iterm-window-number", type=int, help="resolve the current iTerm window number once, then remember its stable id")
    close = commands.add_parser("close")
    close.add_argument("--session-id", required=True)
    close.add_argument("--ledger", type=Path, required=True,
                       help="private Supervisor launch ledger; Director-owned entries refuse")
    new = commands.add_parser("new")
    new.add_argument("--details", action="store_true", help="return the full launch receipt and account report")
    new.add_argument("--window-id", required=True)
    new.add_argument("--command-file", type=Path, action="append",
                     help="one agent invocation and settings, without its prompt; repeat for a batch")
    new.add_argument("--brief-file", type=Path, action="append",
                     help="nonempty prompt to append as one argument; one per command file, in launch order")
    new.add_argument("--brief-issue", action="append",
                     help="child issue URL; append its Current Status Brief verbatim to --brief-file's standard header")
    new.add_argument("--agent-override", metavar="REASON",
                     help="explicit Director family exception; forwards the same reason to the worker claim")
    new.add_argument("--resume-session-id", help="resume one exact exited Supervisor-owned Codex or Claude source from --ledger")
    new.add_argument("--ledger", type=Path, help="private source ledger for exact resume or atomic fresh registration")
    new.add_argument("--lead-session-id", help="launch workers for this lead's native session in the shared ledger")
    new.add_argument("--worker-cap", type=int, help="Supervisor-assigned concurrent worker cap for a new milestone lead")
    new.add_argument(
        "--account-provider",
        required=True,
        choices=sorted(TERMINAL_AGENTS),
        help="launch on Context Panel's use-next account or ranked batch order; "
        "Grok has no terminal launch and runs read-only through model-review",
    )
    new.add_argument("--without-browser", action="store_true",
                     help="launch Claude without the connected-browser check, for briefs that need no browser")
    new.add_argument("--require-browser", action="store_true",
                     help="require a working browser route before launching a browser brief")
    new.add_argument("--computer-use", choices=("required", "unused"),
                     help="required: use the app-scoped local Codex route and check its plugin; "
                          "unused: source-only brief mentions Computer Use but uses no screen tools")
    new.add_argument("--account", help="use this configured account by name")
    new.add_argument("--account-config", type=Path)
    for name in ("send", "read", "clear"):
        sub = commands.add_parser(name)
        sub.add_argument("--session-id", required=True)
        if name != "read":
            sub.add_argument("--verified-target", action="store_true")
        if name == "send":
            source = sub.add_mutually_exclusive_group(required=True)
            source.add_argument("--text")
            source.add_argument("--text-file", type=Path)
            sub.add_argument("--no-submit", action="store_true")
    register = commands.add_parser("register", help="register a submitted launch from its retained receipt, without launching")
    source = register.add_mutually_exclusive_group(required=True)
    source.add_argument("--receipt-file", type=Path)
    source.add_argument("--entry-file", type=Path, help="append another supported launch mode's existing ledger entry")
    register.add_argument("--ledger", type=Path, required=True)
    args = parser.parse_args()
    if args.command == "register":
        try:
            if args.entry_file:
                import session_record
                result = session_record.normalize_ledger_entry(args.ledger, json.loads(args.entry_file.read_text()))
                session_record.session_status(result)
                append_launch_ledger(args.ledger, result)
                print(json.dumps({"session_id": result["session_id"], "ledger_recorded": True}))
                return
            result = json.loads(args.receipt_file.read_text())
            if "failed_launch" in result:
                result = result["failed_launch"]["launch"]
            asyncio.run(register_fresh_launch(args, result, None))
            print(json.dumps(result))
        except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as error:
            parser.exit(1, f"registration failed; preserve the launch and receipt: {error}\n")
        return
    if args.command == "view":
        if args.backend != "tmux":
            parser.error("view requires --backend tmux")
        if args.tmux_socket != "supervisor":
            print(json.dumps({"status": "skipped", "reason": "not the Supervisor tmux server"}))
            return
        import iterm2
        import tmux_terminal

        terminal = tmux_terminal.Terminal(args.tmux_socket)
        try:
            terminal.verify_container(args.window_id)
            terminal.require_readonly_view(args.window_id)
        except (ValueError, OSError, subprocess.SubprocessError) as error:
            parser.exit(1, f"refused: {error}\n")

        async def view_connected(connection):
            try:
                print(json.dumps(await open_tmux_view(connection, terminal, args.window_id,
                    window_id=args.iterm_window_id, window_number=args.iterm_window_number)))
            except Exception as error:
                # A view failure never changes a launch's submission outcome.
                print(json.dumps({"status": "unavailable", "reason": str(error) if isinstance(error, ValueError) else type(error).__name__,
                                  "readback_required": True,
                                  "next_action": "Inspect iTerm after unlocking, then use view --window-id; do not relaunch agents."}))

        iterm2.run_until_complete(view_connected)
        return
    if args.backend == "tmux":
        import tmux_terminal

        try:
            print_terminal_result(args, asyncio.run(tmux_terminal.operate(args)))
        except LaunchFailure as error:
            print(json.dumps(error.detail, indent=2))
            parser.exit(1, "launch failed; inspect the reported terminals before retrying\n")
        except SendFailure as error:
            print(json.dumps(error.detail, indent=2))
            parser.exit(1, f"SEND FAILED: {error}; read and clear verified input before another send\n")
        except (ValueError, OSError, subprocess.SubprocessError) as error:
            if args.command in {"new", "close"} or isinstance(error, InputRefused):
                print(json.dumps({"ok": False, "mutation_started": isinstance(error, CloseUncertain), "error": str(error)}))
            parser.exit(1, f"refused: {error}\n")
        return
    import iterm2

    async def connected(connection):
        try:
            with input_preflight():
                app = await iterm2.async_get_app(connection)
            print_terminal_result(args, await operate(app, args))
        except LaunchFailure as error:
            print(json.dumps(error.detail, indent=2))
            parser.exit(1, "launch failed; inspect the reported tabs before retrying\n")
        except SendFailure as error:
            print(json.dumps(error.detail, indent=2))
            parser.exit(1, f"SEND FAILED: {error}; read and clear verified input before another send\n")
        except (ValueError, OSError, subprocess.SubprocessError) as error:
            if args.command in {"new", "close"} or isinstance(error, InputRefused):
                print(json.dumps({"ok": False, "mutation_started": isinstance(error, CloseUncertain), "error": str(error)}))
            parser.exit(1, f"refused: {error}\n")
        except iterm2.rpc.RPCException:
            if args.command == "close":
                print(json.dumps({"ok": False, "mutation_started": False, "error": "native preflight read failed"}))
            parser.exit(1, "iTerm RPC failed; preserve the target and read list before any retry\n")

    iterm2.run_until_complete(connected)


if __name__ == "__main__":
    sys.modules["iterm_tab"] = sys.modules[__name__]
    main()
