from __future__ import annotations

import re
from collections import Counter
from collections.abc import Iterable
from datetime import datetime
from typing import Any

QUESTION = re.compile(r"\bQ([1-9][0-9]*)\b")
QUESTION_HEADING = re.compile(r"^\s*\**(?:Owner|Director) question:[ \t*]*")
COMMENT_URL = re.compile(r"https://github\.com/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)/(?:issues|pull)/([1-9][0-9]*)#issuecomment-([1-9][0-9]*)")


def heading_id(body: str) -> str | None:
    heading = QUESTION_HEADING.match(body)
    match = QUESTION.match(body, heading.end()) if heading else None
    if not match:
        return None
    if int(match[1]) > 4:
        return match[0]
    suffix = body[match.end():].lstrip(" *\t")
    return match[0] if not suffix or suffix[0] in ".—–" else None

QUESTION_PREFIXES = ("Director question:", "Owner question:")
DECISION_DATE = r"[A-Z][a-z]+ [0-9]{1,2}, [0-9]{4}(?:, (?:about )?[0-9]{1,2}:[0-9]{2} [AP]M ET)?"
DECISION_NUMBER = (
    r"(?: \[?(?P<number>Q[1-9][0-9]*)]?(?:\(https://[^)\s]*\))?| \((?P<parenthetical_number>Q[1-9][0-9]*)\))?"
)
DECISION_END = r"(?: \([^\n)]*\))?(?:\s*[:,]|\*\*| (?=https://))"
DECISION_HEADING = re.compile(r"^(?:Director|Owner) (?:decision(?: on)?|answer to)" + DECISION_NUMBER + DECISION_END)
LINKED_DECISION = re.compile(
    rf"^(?:Director|Owner) (?:decision on|answer on){DECISION_NUMBER}"
    rf" [^\n(]*?\((?P<source>{COMMENT_URL.pattern})[ \t]*\), "
    rf"[^\n:]*?\bsession\b[^\n:,]*, {DECISION_DATE}:[ \t]*(?=[\"“])"
)
HISTORICAL_DECISION = re.compile(
    rf"^(?:Director|Owner) (?:decision \([^\n)]*{DECISION_DATE}[^\n)]*\), on (?=Q[1-9][0-9]*:)"
    r"|answered (?=Q[1-9][0-9]* [\"“]))"
)
DECISION_PREAMBLE = re.compile(
    rf"^{DECISION_DATE}(?: \([^\n)]*\))?:[ \t]*"
    r"(?:(?:The )?(?:Director|Owner) answered (?=Q[1-9][0-9]* [\"“](?:yes|no)[\"”]:))?"
)
DECISION_REFERENCE = re.compile(
    r"^Q[1-9][0-9]* is answered by this decision\."
    r"|\bwhich settles Q[1-9][0-9]* with no change\.",
    re.MULTILINE,
)
DECISION_ENTRY = re.compile(
    rf"^- \**(?P<number>Q[1-9][0-9]*)\** \([ \t]*(?P<url>{COMMENT_URL.pattern})[ \t]*\)"
    r"[^:\n]*:[ \t]*(?P<content>[^\n]+)",
    re.MULTILINE,
)


def decision_text(body: str) -> str:
    return re.sub(r"^## Agent Comments\r?\n[ \t]*\r?\n", "", body.lstrip()).lstrip("*")


def recorded_decision(body: str, question_url: str | None = None) -> re.Match[str] | None:
    if question_url is None:
        return DECISION_HEADING.match(body.lstrip().lstrip("*"))
    text = decision_text(body)
    decision = LINKED_DECISION.match(text) or HISTORICAL_DECISION.match(text) or DECISION_HEADING.match(text)
    if decision or not re.match(r"^(?:Director|Owner) decisions \([^\n)]+\):", text):
        return decision
    entry = next((entry for entry in DECISION_ENTRY.finditer(text) if entry["url"] == question_url), None)
    return DECISION_HEADING.match(f"Director decision {entry['number']}: {entry['content']}") if entry else None


def decision_parts(decision: re.Match[str], *, historical: bool = False) -> tuple[str | None, str]:
    content = decision.string[decision.end():].replace("*", "").strip(" ,:\t\r\n")
    if historical:
        content = DECISION_PREAMBLE.sub("", content)
    leading = QUESTION.match(content)
    content = re.sub(r"^Q[1-9][0-9]*\s*[:=,.—-]?\s*", "", content)
    if historical:
        content = re.sub(rf'^("[^"\n]+"|“[^”\n]+”) \({DECISION_DATE}\)\.?', r"\1", content)
        reference = DECISION_REFERENCE.search(content)
        leading = leading or (QUESTION.search(reference[0]) if reference else None)
    return leading[0] if leading else None, re.sub(r"https://\S+", "", content).strip()


def numbered_decision_id(heading_number: str | None, leading_number: str | None, content: str, text: str) -> str | None:
    if not content.strip(".,:;= -"):
        return None
    if heading_number:
        return heading_number
    if leading_number and {match[0] for match in QUESTION.finditer(text)} == {leading_number}:
        return leading_number
    return None


def validate_decision_heading(body: str) -> None:
    text = decision_text(body)
    if not re.match(r"^(?:Director|Owner) decisions?\b", text):
        return
    decision = recorded_decision(text)
    if decision:
        leading, content = decision_parts(decision)
        numbered_heading = decision["number"] or decision["parenthetical_number"]
        heading = decision[0] if numbered_heading else text.partition("\n")[0]
        if (len(QUESTION.findall(heading)) == 1
                and not (numbered_heading and decision[0].endswith(",") and leading)
                and numbered_decision_id(numbered_heading, leading, content, text)):
            return
    raise ValueError(
        "Link the Director's own comment for a standalone approval. "
        "For a question drafted after a chat decision, record the existing answer against its new Q ID. "
        "Post one decision comment per question using its Q ID and the Director's exact answer:\n"
        'Director decision Q1234:\n\n> "The Director\'s exact answer."'
    )


def deferred(content: str) -> bool:
    paragraph = re.split(r"\r?\n(?:[ \t]*\r?\n|[ \t]*(?:Question:|<!--))", content, maxsplit=1)[0]
    return re.fullmatch(r"(?i)[\"'“”]*(?:later|not now|not yet|waiting|pending)[\"'“”\s.;!—-]*", paragraph) is not None


def edit_option(body: str, question_url: str | None = None) -> str | None:
    decision = recorded_decision(body, question_url)
    if decision is None:
        return None
    return selected_edit(decision_parts(decision, historical=question_url is not None)[1])


def selected_edit(content: str) -> str | None:
    content = content.partition("\n")[0]
    if len(re.findall(r'\boption ["“]', content, re.I)) != 1:
        return None
    selection = re.match(
        r'(?:\(Q[1-9][0-9]*\),?\s*)?option ["“](Edit(?: the (?:message|question|draft))?)["”]\.(?:\s|$)', content, re.I
    )
    return selection[1] if selection else None


def substantive_decision(body: str) -> bool:
    decision = recorded_decision(body)
    return decision is not None and not deferred(decision_parts(decision)[1]) and edit_option(body) is None


def questions(comments: list[dict[str, Any]], owner: str, decision_authors: Iterable[str],
              related_comments: Iterable[dict[str, Any]] = (), *, recorded_decisions_only: bool = False,
              include_edit_requests: bool = False) -> list[dict[str, Any]]:
    owner = owner.casefold()
    decision_authors = {author.casefold() for author in decision_authors}
    numbers = Counter(heading_id(comment.get("body", "")) for comment in comments)
    results = []
    for i, question in enumerate(comments):
        body = question.get("body", "").strip()
        if not body.lstrip("*").startswith(QUESTION_PREFIXES):
            continue
        number = heading_id(body)
        answers = []
        for answer in [*comments[i + 1 :], *related_comments]:
            author = (answer.get("author") or "").casefold()
            text = decision_text(answer.get("body", ""))
            decision = recorded_decision(text, question["url"])
            recorded = decision is not None
            fields = decision.groupdict() if decision else {}
            if fields.get("source") and fields["source"] != question["url"]:
                continue
            heading_number = fields.get("number") or fields.get("parenthetical_number")
            if heading_number and heading_number != number:
                continue
            authorized = author == owner or (
                author in decision_authors and recorded
            )
            if recorded_decisions_only and not recorded:
                continue
            leading_number, content = decision_parts(decision, historical=True) if decision else (None, "")
            if recorded and deferred(content):
                continue
            if not include_edit_requests and recorded and selected_edit(content) is not None:
                continue
            numbered = (
                recorded and number is not None and numbers[number] == 1
                and numbered_decision_id(heading_number, leading_number, content, text) == number
            )
            linked = question["url"] in text or re.search(
                rf"(?<!\d){question['id']}(?!\d)", text
            )
            if authorized and (linked or numbered) and not text.startswith(QUESTION_PREFIXES):
                answers.append(answer["url"])
        results.append(
            {
                "url": question["url"],
                "question": body,
                "status": "answered" if answers else "needs_review",
                "answers": answers,
                "created_at": question.get("created_at"),
            }
        )
    return results


SUPERVISOR_SETTLEMENT = re.compile(
    r"^(?:Supervisor answer to (?P<answered>Q[1-9][0-9]*)\b(?P<from_record> from the record\b[^:\n]*)?"
    r"(?:[ \t]*\([^)\n]*\))?[ \t]*[.:][ \t]*"
    r"(?i:(?:yes|no)(?=[,.:!?]|$)|this is already decided\b)"
    r"|(?P<notice>Supervisor:[ \t]*)?(?P<withdrawn>Q[1-9][0-9]*)(?(notice) is withdrawn| withdrawn by the Supervisor)\b)"
)


def settlement_time(value: Any) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None
    return parsed if parsed.tzinfo else None


def supervisor_settled_questions(comments: list[dict[str, Any]], trusted: set[str], *,
                                asker_only: bool = False) -> set[str]:
    """With asker_only, only what the asking identity may close: its withdrawal or its question's cited Director decision."""
    def author(source: dict[str, Any]) -> str:
        return str((source.get("user") or {}).get("login") or source.get("author") or "").casefold()

    decisions = {comment.get("html_url") or comment.get("url") for comment in comments
                 if author(comment) in trusted and substantive_decision(str(comment.get("body") or ""))}
    settlements: dict[str, list[dict[str, Any]]] = {}
    for comment in comments:
        if author(comment) not in trusted:
            continue
        body = str(comment.get("body") or "")
        heading = body.strip().partition("\n")[0].replace("*", "")
        match = SUPERVISOR_SETTLEMENT.match(heading)
        when = settlement_time(comment.get("created_at"))
        if not match or not when:
            continue
        cited_threads = {(link[1], link[2]) for link in COMMENT_URL.finditer(body) if link[0] in decisions}
        if not asker_only or match["withdrawn"] or match["from_record"]:
            settlements.setdefault(match["answered"] or match["withdrawn"], []).append(
                {"when": when, "author": author(comment), "needs_citation": bool(match["from_record"]), "cited_threads": cited_threads})
    sources = {comment.get("html_url") or comment["url"]: comment for comment in comments}
    numbers = Counter(heading_id(str(comment.get("body") or "").strip()) for comment in sources.values())
    settled = set()
    for comment in sources.values():
        question = heading_id(str(comment.get("body") or "").strip())
        asked = settlement_time(comment.get("created_at"))
        if not question or not asked or (asker_only and numbers[question] != 1):
            continue
        own = COMMENT_URL.fullmatch(comment.get("html_url") or comment["url"])
        if any(entry["when"] > asked and (not asker_only or entry["author"] == author(comment))
               and (not entry["needs_citation"] or (own is not None and (own[1], own[2]) in entry["cited_threads"]))
               for entry in settlements.get(question, [])):
            settled.add(comment.get("html_url") or comment["url"])
    return settled
