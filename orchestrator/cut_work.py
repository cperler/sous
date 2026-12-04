"""Work a task deliberately leaves undone, as data the engine files (#604).

SCOPE and IMPLEMENT return it as ``cut_work``. The fold keeps it on ``Task.cut_work`` and the
engine opens one issue per item when the task finishes. Pure functions: nothing here files an
issue or emits an event; each returns what it did for the engine to report.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Literal

from .review_workflow import issue_fingerprint
from .schemas.enums import Stage
from .schemas.status import CutWork, Task

# Bounded because the task doc is rewritten on every update. ``why`` holds the steps of a
# human_step, so its limit is sized to keep them whole.
MAX_ITEMS = 20
MAX_TITLE = 200
MAX_WHY = 4000
_MAX_REPORTED = 200  # an unusable value, quoted in its event


def _clean_title(value: object) -> str:
    """One line, because an issue title is one line."""
    title = " ".join(str(value or "").split())
    return title if len(title) <= MAX_TITLE else title[: MAX_TITLE - 1].rstrip() + "…"


def _first_line(text: str) -> str:
    return text.splitlines()[0] if text else ""


def _as_list(value: object) -> list[object]:
    """A lone item counts as a list of one; the interactive lane validates no schema."""
    if value is None:
        return []
    return value if isinstance(value, list) else [value]


def _parse(raw: object, stage: Stage) -> CutWork | None:
    """One reported item, or None when it names nothing. Losing the item is the failure this
    feature exists to stop, so anything with text in it is kept."""
    if isinstance(raw, str):
        raw = {"title": _first_line(raw.strip()), "why": raw}
    if not isinstance(raw, dict):
        return None
    why = str(raw.get("why") or "").strip()
    title = _clean_title(raw.get("title")) or _clean_title(_first_line(why))
    if not title:
        return None
    named = str(raw.get("kind") or "").strip().casefold().replace("-", "_").replace(" ", "_")
    kind: Literal["deferred", "human_step"] = (
        "human_step" if named == "human_step" else "deferred"
    )
    return CutWork(title=title, why=why, kind=kind, stage=stage,
                   fingerprint=issue_fingerprint(title))


def _combine(a: CutWork, b: CutWork) -> CutWork:
    """Two items of one result that share a fingerprint, as one item that keeps both texts.

    A human step wins the kind, and its text goes first so the length limit cuts the other."""
    first, second = filing_order([a, b])
    extra = second.why
    if second.title.casefold() != first.title.casefold():  # alike only as far as the fingerprint
        extra = f"{second.title}\n\n{extra}".rstrip()
    if extra in first.why:
        why = first.why
    elif first.why in extra:
        why = extra
    else:
        why = f"{first.why}\n\n{extra}"
    return first.model_copy(update={"why": why})


def absorb(
    task: Task, stage: Stage, out: dict, truncations: list[dict[str, object]]
) -> list[dict[str, object]]:
    """Fold one SCOPE or IMPLEMENT result into ``task.cut_work``.

    A SCOPE result replaces what an earlier SCOPE recorded, because its plan replaces that plan.
    An IMPLEMENT result only adds or updates: a fix cycle starts a fresh session and has no
    reason to repeat the list, so leaving an item out must not erase it. ``cut_work_done``
    removes one, whichever stage recorded it.

    Returns one notice per item recorded, withdrawn or dropped, each naming its event ``type``."""
    notices: list[dict[str, object]] = []

    def withdraw(item: CutWork, reason: str) -> None:
        notices.append({"type": "cut_work_withdrawn", "title": item.title,
                        "kind": item.kind, "reason": reason})

    def drop(reason: str, **what: object) -> None:
        notices.append({"type": "cut_work_dropped", "level": "warning", "reason": reason, **what})

    items = {c.fingerprint: c for c in task.cut_work}
    reported: dict[str, CutWork] = {}
    for raw in _as_list(out.get("cut_work")):
        item = _parse(raw, stage)
        if item is None:
            drop("no title or text", value=repr(raw)[:_MAX_REPORTED])
            continue
        twin = reported.get(item.fingerprint)
        reported[item.fingerprint] = _combine(twin, item) if twin else item
    for item in reported.values():
        if len(item.why) > MAX_WHY:
            truncations.append({"field": "cut_work", "part": item.title, "kept_chars": MAX_WHY,
                                "dropped_chars": len(item.why) - MAX_WHY})
            item.why = item.why[:MAX_WHY] + " … [truncated]"

    if stage is Stage.SCOPE:
        for old in [c for c in items.values() if c.stage is Stage.SCOPE]:
            del items[old.fingerprint]
            if old.fingerprint not in reported:
                withdraw(old, "a later SCOPE pass did not list it")
    else:
        for raw in _as_list(out.get("cut_work_done")):
            title = _clean_title(raw)
            if not title:
                continue
            done = items.pop(issue_fingerprint(title), None)
            if done is None:
                drop("cut_work_done names no recorded item", title=title)
            elif done.fingerprint not in reported:  # listed as both: still cut
                withdraw(done, "IMPLEMENT reported it done")

    known = {c.fingerprint for c in task.cut_work}
    for fingerprint, item in reported.items():
        previous = items.get(fingerprint)
        if previous is None and len(items) >= MAX_ITEMS:
            drop(f"over the {MAX_ITEMS}-item limit", title=item.title, why=item.why)
            continue
        if previous is not None and not item.why:
            item.why = previous.why
        items[fingerprint] = item
        if fingerprint not in known:
            notices.append({"type": "cut_work_recorded", "title": item.title, "kind": item.kind})
    task.cut_work = list(items.values())
    return notices


def filing_order(items: Sequence[CutWork]) -> list[CutWork]:
    """Human steps first: the filing cap must not spend itself on code work and leave out the
    step only a person can do."""
    return sorted(items, key=lambda c: c.kind != "human_step")


def issue_body(item: CutWork, *, run_id: str, task_id: str, pr_url: str | None) -> str:
    """The body of the issue filed for ``item``.

    The ``**Source:**`` line is what the ``triage-followups`` skill matches on."""
    source = (f"**Source:** {task_id} — reported by its {item.stage.value.upper()} stage in run "
              f"`{run_id}` ({pr_url or 'no PR'})")
    if item.kind == "human_step":
        lead = ("**This step is for a person.** It acts on live data or systems the harness may "
                "not touch, so no run can do it.")
        heading = "## Steps"
    else:
        lead = "The task left this work out on purpose."
        heading = "## Why it was left out"
    return (f"{source}\n\n{lead}\n\n{heading}\n\n{item.why or '(none given)'}\n\n"
            f"_Filed automatically from the {task_id} cut work (#604)._")
