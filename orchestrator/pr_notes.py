"""Text the task spec asks the PR to state: its place in the PR body, and the check for it (#661).

The implementer writes the text (``pr_notes``), and it reaches the PR description inside one
marked block. The markers are what let a later DELIVER replace the block in a PR that is already
open without touching the rest of the description. Pure functions, shared by the DELIVER prompt
and the engine-lane DELIVER runner.
"""

from __future__ import annotations

import re

_START = "<!-- orchestrator:pr-notes:start -->"
_END = "<!-- orchestrator:pr-notes:end -->"

# The whole words, ignoring case: without the boundaries "in the project" would match too.
DEFAULT_PR_ASK_PATTERN = r"\bin\s+the\s+PR\b"
_MAX_ASK = 200


def render_notes_section(notes: str) -> str:
    """The marked ``## Notes`` block for a PR description."""
    # Text copied back out of a PR can carry the markers, and a nested one would end the block
    # early on the next update.
    text = notes.replace(_START, "").replace(_END, "").strip()
    return f"{_START}\n## Notes\n\n{text}\n{_END}"


def upsert_notes_section(body: str, notes: str) -> str:
    """``body`` with its notes block replaced, or with one appended when it has none.

    The last block is the one replaced, because the issue text quoted above it may contain the
    markers."""
    section = render_notes_section(notes)
    start = body.rfind(_START)
    end = body.find(_END, start) if start != -1 else -1
    if end != -1:
        return body[:start] + section + body[end + len(_END):]
    return f"{body.rstrip()}\n\n{section}" if body.strip() else section


def resolve_ask_pattern(declared: object) -> tuple[re.Pattern[str] | None, str | None]:
    """The compiled pattern for a project's ``pr_notes_pattern``, and why it was rejected.

    ``None`` means undeclared and gives the default. A blank string turns the check off. A value
    that is not a valid regex gives the default plus a reason for the caller to event."""
    default = re.compile(DEFAULT_PR_ASK_PATTERN, re.IGNORECASE)
    if declared is None:
        return default, None
    if not isinstance(declared, str):
        return default, f"not a string: {declared!r}"[:_MAX_ASK]
    if not declared.strip():
        return None, None
    try:
        return re.compile(declared, re.IGNORECASE), None
    except re.error as exc:
        return default, f"invalid regex {declared!r}: {exc}"[:_MAX_ASK]


def find_pr_ask(text: str, pattern: re.Pattern[str] | None) -> str | None:
    """The line of ``text`` that asks the PR to state something, or None when none does."""
    match = pattern.search(text) if pattern is not None else None
    if match is None:
        return None
    line_start = text.rfind("\n", 0, match.start()) + 1
    line_end = text.find("\n", match.end())
    line = " ".join(text[line_start:line_end if line_end != -1 else None].split())
    return line if len(line) <= _MAX_ASK else f"{line[:_MAX_ASK]} … [truncated]"
