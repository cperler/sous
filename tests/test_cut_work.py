"""#604 — work a task leaves undone on purpose becomes an issue the engine files.

On ``ff-v1-b45`` a plan said DELIVER would file a follow-up, which no stage does, and a bug ticket
included a repair of live data that IMPLEMENT may not touch. Both reached an issue only because
REVIEW happened to raise them.
"""

from __future__ import annotations

import pytest

from adapters.project.selfhost.task_source import LocalFileTaskSource
from orchestrator.cost_ledger import CostLedger
from orchestrator.cut_work import MAX_ITEMS, MAX_WHY, absorb
from orchestrator.engine import Engine
from orchestrator.schemas.enums import ExecutionLane, Stage, TaskState
from orchestrator.schemas.status import Task
from orchestrator.stages import render_prompt, render_review_plan
from orchestrator.status_store import StatusStore
from tests.conftest import REVIEW_PROOF, make_result
from tests.test_decomposition import CreatingSource
from tests.test_no_change_needed import WorktreeProject, _no_change
from tests.test_review_plan import _panel_engine

REPAIR = {"title": "Repair the live ledger", "why": "1. Back it up.\n2. Run `repair.py`.",
          "kind": "human_step"}
EXPORT = {"title": "Export to CSV", "why": "Needs its own format decision.", "kind": "deferred"}
IMPORT = {"title": "Import from CSV", "why": "Depends on the export.", "kind": "deferred"}
APPROVED = {"approved": True, "issues": [], **REVIEW_PROOF}


def _engine(tmp_path, project, *, lane=ExecutionLane.FULL, run_cap=None, **task) -> Engine:
    eng = Engine(
        StatusStore(tmp_path / "store"), CostLedger(tmp_path / "stage-costs.jsonl"), project
    )
    eng.create_run("r1", max_filed_followups=run_cap)
    eng.add_task("r1", "t1", lane=lane, **task)
    return eng


def _implemented(*cut, **extra) -> dict:
    return {"files_changed": ["a.py"], "summary": "s", "committed": True,
            **({"cut_work": list(cut)} if cut else {}), **extra}


def _scoped(*cut) -> dict:
    return {"feasible": True, "plan": ["do it"], "cut_work": list(cut)}


def _run_to(eng: Engine, stage: Stage, **outputs):
    """Advance to ``stage``, answering ``scope=``/``implement=``/... with the given outputs."""
    while (work := eng.next_work("r1", "t1")).stage is not stage:
        eng.record("r1", make_result(work, structured_output=outputs.get(work.stage.value)))
    return work


def _finish(eng: Engine, review: dict | None = None, **outputs) -> str:
    """Run the task to completion; returns the published completion note."""
    work = _run_to(eng, Stage.REVIEW, **outputs)
    out = eng.record("r1", make_result(work, structured_output=review or APPROVED))
    assert out["outcome"] == "task_completed"
    (note,) = eng.project.task_source.notes
    return note["body"]


def _events(eng: Engine, etype: str) -> list[dict]:
    return [e for e in eng.store.read_events("r1") if e["type"] == etype]


def _cut(eng: Engine) -> dict[str, str]:
    return {c.title: c.stage.value for c in eng.store.load_task("r1", "t1").cut_work}


def _filed(eng: Engine) -> list[str]:
    return [f["title"] for f in eng.project.task_source.followups]


# --- filing ------------------------------------------------------------------------------


def test_scope_and_implement_items_are_each_filed(tmp_path, project) -> None:
    eng = _engine(tmp_path, project)
    note = _finish(eng, scope=_scoped(EXPORT), implement=_implemented(REPAIR))

    step, code = project.task_source.followups  # the person's step is filed first
    assert (step["title"], code["title"]) == (REPAIR["title"], EXPORT["title"])
    for issue, stage in ((step, "IMPLEMENT"), (code, "SCOPE")):
        assert issue["labels"] is None
        assert issue["idempotency_key"].startswith("cut-work:r1:t1:")
        assert issue["body"].startswith(f"**Source:** t1 — reported by its {stage} stage")
    assert step["idempotency_key"] != code["idempotency_key"]
    assert "This step is for a person" in step["body"] and REPAIR["why"] in step["body"]
    assert "for a person" not in code["body"] and EXPORT["why"] in code["body"]

    assert f"### Steps a person must do\n- {REPAIR['title']} → {step['ref']}" in note
    assert f"### Work this task left out\n- {EXPORT['title']} → {code['ref']}" in note
    assert EXPORT["why"] not in note  # the issue has it
    assert [e["title"] for e in _events(eng, "cut_work_filed")] == [step["title"], code["title"]]
    assert _events(eng, "task_completed")[0]["cut_work_filed"] == 2


def test_a_lite_task_has_no_scope_and_still_files(tmp_path, project) -> None:
    eng = _engine(tmp_path, project, lane=ExecutionLane.LITE)
    _finish(eng, implement=_implemented(REPAIR, EXPORT))
    assert _filed(eng) == [REPAIR["title"], EXPORT["title"]]


def test_a_task_that_cuts_nothing_is_unchanged(tmp_path, project) -> None:
    eng = _engine(tmp_path, project)
    note = _finish(eng)
    assert _filed(eng) == []
    assert "a person must do" not in note and "left out" not in note
    assert not [e for e in eng.store.read_events("r1") if e["type"].startswith("cut_work")]


def test_no_change_needed_still_files(tmp_path) -> None:
    project = WorktreeProject(tmp_path)  # the engine confirms "no change" against real git
    eng = _engine(tmp_path, project)
    _no_change(eng, "t1", cut_work=[REPAIR])
    assert eng.store.load_task("r1", "t1").state is TaskState.NO_CHANGE_NEEDED
    (issue,) = project.task_source.followups
    (note,) = project.task_source.notes
    assert f"- {REPAIR['title']} → {issue['ref']}" in note["body"]
    assert _events(eng, "task_no_change_needed")[0]["cut_work_filed"] == 1


def test_a_decomposed_task_files_its_scope_items_when_the_children_finish(
    tmp_path, project
) -> None:
    project._task_source = CreatingSource()
    eng = _engine(tmp_path, project, pipeline=[Stage.SCOPE, Stage.IMPLEMENT])
    work = eng.next_work("r1", "t1")
    eng.record("r1", make_result(work, structured_output={
        **_scoped(REPAIR, EXPORT),
        "subtasks": [{"id": "a", "description": "A"}, {"id": "b", "description": "B"}]}))
    children = eng.store.load_task("r1", "t1").decomposition_children
    assert len(children) == 2
    for child in children:
        assert _filed(eng) == []
        while (work := eng.next_work("r1", child)) is not None:
            eng.record("r1", make_result(work))
    eng.dispatchable("r1")
    assert eng.store.load_task("r1", "t1").state is TaskState.COMPLETED
    # The batch integration gate may file its own issue here; the fake branches are not real.
    assert [f["title"] for f in project.task_source.followups
            if f["idempotency_key"].startswith("cut-work:")] == [REPAIR["title"], EXPORT["title"]]


def test_the_local_file_source_takes_the_keyed_call(tmp_path, project) -> None:
    source = LocalFileTaskSource(tmp_path / "tasks.json")
    eng = _engine(tmp_path, project, lane=ExecutionLane.LITE)
    _run_to(eng, Stage.REVIEW, implement=_implemented(REPAIR))
    task = eng.store.load_task("r1", "t1")
    for _ in range(2):  # a repeat looks the issue up instead of filing another
        (filing,) = eng._file_cut_work("r1", task, source).values()
        assert filing == {"ref": f"local:{REPAIR['title']}", "reason": None}
    assert (tmp_path / "followups.log").read_text().count("**Source:** t1") == 1


# --- what cannot be filed goes on the note -----------------------------------------------


@pytest.mark.parametrize(("run_cap", "task_cap", "filed"), [
    (None, None, 2), (1, None, 1), (None, 1, 1), (0, 3, 3), (None, 0, 0),
])
def test_items_over_the_cap_are_written_out_on_the_note(
    tmp_path, project, run_cap, task_cap, filed
) -> None:
    eng = _engine(tmp_path, project, run_cap=run_cap, max_filed_followups=task_cap)
    # The human step is reported last and still comes first.
    note = _finish(eng, scope=_scoped(EXPORT, IMPORT), implement=_implemented(REPAIR))
    ordered = [REPAIR, EXPORT, IMPORT]
    assert _filed(eng) == [i["title"] for i in ordered[:filed]]
    over = ordered[filed:]
    for item in over:
        assert f"- {item['title']} — no issue filed (over per-task cap)" in note
        for line in item["why"].splitlines():
            assert line in note
    events = _events(eng, "cut_work_not_filed")
    assert [(e["title"], e["reason"]) for e in events] == [
        (i["title"], "over per-task cap") for i in over]
    assert _events(eng, "completion_note_published")[0]["unfiled_count"] == len(over)


def test_unfiled_items_survive_a_note_that_cannot_be_published(tmp_path, project) -> None:
    def _raise(*_a, **_k):
        raise RuntimeError("gh down")

    project.task_source.publish_note = _raise
    eng = _engine(tmp_path, project, max_filed_followups=1)
    work = _run_to(eng, Stage.REVIEW, scope=_scoped(EXPORT), implement=_implemented(REPAIR))
    eng.record("r1", make_result(work, structured_output=APPROVED))
    (note,) = eng.completion_notes_audit("r1")["notes"]
    assert note["unfiled"] == [{
        "title": EXPORT["title"], "disposition": "deferred", "reason": "over per-task cap",
        "detail": EXPORT["why"]}]


def test_a_source_without_the_keyed_hook_uses_the_plain_one(tmp_path, project) -> None:
    project.task_source.file_followup_keyed = None
    eng = _engine(tmp_path, project)
    _finish(eng, implement=_implemented(REPAIR))
    (issue,) = project.task_source.followups
    assert (issue["title"], issue["idempotency_key"]) == (REPAIR["title"], None)


def test_a_source_that_cannot_file_leaves_everything_on_the_note(tmp_path, project) -> None:
    project.task_source.file_followup_keyed = project.task_source.file_followup = None
    eng = _engine(tmp_path, project)
    note = _finish(eng, implement=_implemented(REPAIR, EXPORT))
    assert note.count("no issue filed (the task source cannot file issues)") == 2
    assert "2. Run `repair.py`." in note
    assert len(_events(eng, "cut_work_not_filed")) == 2


@pytest.mark.parametrize("failure", ["raises", "returns nothing"])
def test_one_failed_filing_does_not_stop_the_next(tmp_path, project, failure) -> None:
    real = project.task_source.file_followup_keyed

    def _flaky(title, body, labels=None, *, idempotency_key):
        if title != REPAIR["title"]:
            return real(title, body, labels, idempotency_key=idempotency_key)
        if failure == "raises":
            raise RuntimeError("gh down")
        return None

    project.task_source.file_followup_keyed = _flaky
    eng = _engine(tmp_path, project)
    note = _finish(eng, implement=_implemented(REPAIR, EXPORT))
    assert _filed(eng) == [EXPORT["title"]]
    assert f"- {REPAIR['title']} — no issue filed (filing failed)" in note
    assert "2. Run `repair.py`." in note
    (event,) = _events(eng, "cut_work_failed")
    assert (event["title"], event["level"]) == (REPAIR["title"], "warning")


def test_a_raising_mark_complete_does_not_lose_the_items(tmp_path, project) -> None:
    def _raise(*_a, **_k):
        raise RuntimeError("gh down")

    project.task_source.mark_complete = _raise
    eng = _engine(tmp_path, project)
    note = _finish(eng, implement=_implemented(REPAIR))
    assert _filed(eng) == [REPAIR["title"]]
    assert f"- {REPAIR['title']} → " in note


def test_a_crash_in_the_filing_step_still_leaves_the_items_on_the_note(
    tmp_path, project, monkeypatch
) -> None:
    eng = _engine(tmp_path, project)
    work = _run_to(eng, Stage.REVIEW, implement=_implemented(REPAIR))

    def _raise(*_a):
        raise RuntimeError("unreadable run doc")

    monkeypatch.setattr(eng, "_followup_cap", _raise)
    eng.record("r1", make_result(work, structured_output=APPROVED))
    (note,) = project.task_source.notes
    assert f"- {REPAIR['title']} — no issue filed (not filed)" in note["body"]
    assert "2. Run `repair.py`." in note["body"]
    assert _events(eng, "evidence_out_failed")


# --- REVIEW raising the same thing makes one issue, not two ------------------------------


def _finding(item: dict, **extra) -> dict:
    return {"title": item["title"].upper(), "detail": "seen in review", "disposition": "file",
            **extra}


def test_a_finding_for_filed_cut_work_is_not_filed_again(tmp_path, project) -> None:
    other = {"title": "Retries block the loop", "detail": "d", "disposition": "file"}
    second = {"title": "The log is unbounded", "detail": "d", "disposition": "file"}
    eng = _engine(tmp_path, project)
    note = _finish(eng, {**APPROVED, "non_blocking": [_finding(EXPORT), other, second]},
                   scope=_scoped(EXPORT))
    # The duplicate does not use up one of the two review filings.
    assert _filed(eng) == [EXPORT["title"], other["title"], second["title"]]
    assert [e["title"] for e in _events(eng, "followup_deduped")] == [EXPORT["title"].upper()]
    assert f"- {EXPORT['title'].upper()} — already filed as cut work" in note


def test_a_carried_finding_for_filed_cut_work_is_not_filed_again(tmp_path, project) -> None:
    eng = _engine(tmp_path, project)
    work = _run_to(eng, Stage.REVIEW, scope=_scoped(EXPORT))
    eng.record("r1", make_result(work, structured_output={
        "approved": False, "issues": [{"severity": "important", "description": "broken"}],
        "non_blocking": [_finding(EXPORT)]}))
    assert eng.store.load_task("r1", "t1").carried_review_filings
    note = _finish(eng)
    assert _filed(eng) == [EXPORT["title"]]
    assert len(_events(eng, "followup_deduped")) == 1
    assert f"- {EXPORT['title'].upper()} — already filed as cut work" in note


def test_an_improvement_for_filed_cut_work_is_not_filed_again(tmp_path, project) -> None:
    eng = _engine(tmp_path, project)
    _finish(eng, {**APPROVED, "improvement": _finding(EXPORT)}, scope=_scoped(EXPORT))
    assert _filed(eng) == [EXPORT["title"]]
    assert len(_events(eng, "improvement_deduped")) == 1


def test_an_optimize_suggestion_for_filed_cut_work_is_not_filed_again(tmp_path, project) -> None:
    eng = _engine(tmp_path, project, pipeline=[
        Stage.INTAKE, Stage.IMPLEMENT, Stage.OPTIMIZE, Stage.DELIVER, Stage.REVIEW])
    _finish(eng, implement=_implemented(EXPORT), optimize={
        "impact": "none", "files_changed": [], "summary": "s", "committed": False, "changes": [],
        "suggestions": [{"description": EXPORT["title"], "rationale": "r",
                         "disposition": "file"}]})
    assert _filed(eng) == [EXPORT["title"]]
    assert len(_events(eng, "optimize_suggestion_deduped")) == 1


@pytest.mark.parametrize("kind", ["non_blocking", "improvement"])
def test_cut_work_that_got_no_issue_does_not_suppress_the_reviewers(
    tmp_path, project, kind
) -> None:
    """REVIEW's issue is then the only one, and the note points the cut item at it."""
    def _raise(*_a, **_k):
        raise RuntimeError("gh down")

    project.task_source.file_followup_keyed = _raise
    eng = _engine(tmp_path, project)
    finding = _finding(EXPORT)
    note = _finish(eng, {**APPROVED, kind: [finding] if kind == "non_blocking" else finding},
                   scope=_scoped(EXPORT))
    (issue,) = project.task_source.followups
    assert issue["title"] == finding["title"]
    assert f"- {EXPORT['title']} → {issue['ref']}" in note
    assert "no issue filed" not in note
    assert _events(eng, "task_completed")[0]["cut_work_filed"] == 0


# --- the fold ----------------------------------------------------------------------------


def _reject(eng: Engine, work) -> None:
    out = eng.record("r1", make_result(work, structured_output={
        "approved": False, "issues": [{"severity": "important", "description": "broken"}]}))
    assert out["outcome"] == "review_rejected_fix_cycle"


@pytest.mark.parametrize("second", [{}, {"cut_work": None}, {"cut_work": []}])
def test_a_fix_cycle_with_nothing_new_keeps_the_items(tmp_path, project, second) -> None:
    eng = _engine(tmp_path, project)
    _reject(eng, _run_to(eng, Stage.REVIEW, scope=_scoped(EXPORT),
                         implement=_implemented(REPAIR)))
    _finish(eng, implement=_implemented(**second))
    assert _filed(eng) == [REPAIR["title"], EXPORT["title"]]


def test_a_fix_cycle_that_does_a_cut_item_withdraws_it(tmp_path, project) -> None:
    eng = _engine(tmp_path, project)
    _reject(eng, _run_to(eng, Stage.REVIEW, scope=_scoped(EXPORT, IMPORT),
                         implement=_implemented(REPAIR)))
    _finish(eng, implement=_implemented(
        cut_work_done=[EXPORT["title"].lower(), REPAIR["title"], "Never recorded"]))
    assert _filed(eng) == [IMPORT["title"]]
    assert [e["title"] for e in _events(eng, "cut_work_withdrawn")] == [
        EXPORT["title"], REPAIR["title"]]
    (dropped,) = _events(eng, "cut_work_dropped")
    assert (dropped["title"], dropped["level"]) == ("Never recorded", "warning")


def test_a_blocked_implement_records_and_withdraws_nothing(tmp_path, project) -> None:
    eng = _engine(tmp_path, project)
    work = _run_to(eng, Stage.IMPLEMENT, scope=_scoped(EXPORT))
    eng.record("r1", make_result(work, structured_output=_implemented(
        REPAIR, cut_work_done=[EXPORT["title"]], blocked_reason="needs a key")))
    assert _cut(eng) == {EXPORT["title"]: "scope"}


def test_the_items_survive_a_rebuilt_engine(tmp_path, project) -> None:
    eng = _engine(tmp_path, project)
    _run_to(eng, Stage.TEST, scope=_scoped(EXPORT), implement=_implemented(REPAIR))
    fresh = StatusStore(tmp_path / "store").load_task("r1", "t1")
    assert [(c.title, c.why, c.kind) for c in fresh.cut_work] == [
        (i["title"], i["why"], i["kind"]) for i in (EXPORT, REPAIR)]
    assert [(e["title"], e["stage"]) for e in _events(eng, "cut_work_recorded")] == [
        (EXPORT["title"], "scope"), (REPAIR["title"], "implement")]


def _task() -> Task:
    return Task(task_id="t1", run_id="r1", created_at="x", updated_at="x")


def _fold(task: Task, stage: Stage, **out) -> list[tuple]:
    return [(n["type"], n.get("title")) for n in absorb(task, stage, out, [])]


def test_a_later_scope_replaces_only_what_scope_recorded() -> None:
    task = _task()
    _fold(task, Stage.SCOPE, cut_work=[EXPORT, IMPORT])
    _fold(task, Stage.IMPLEMENT, cut_work=[REPAIR])
    assert _fold(task, Stage.SCOPE, cut_work=[IMPORT]) == [("cut_work_withdrawn", EXPORT["title"])]
    assert {c.title for c in task.cut_work} == {IMPORT["title"], REPAIR["title"]}


def test_the_same_title_updates_an_item_and_folding_twice_changes_nothing() -> None:
    task = _task()
    _fold(task, Stage.SCOPE, cut_work=[EXPORT, IMPORT])
    update = {"title": " export  to csv ", "why": "", "kind": "human_step"}
    for _ in range(2):
        assert _fold(task, Stage.IMPLEMENT, cut_work=[update]) == []
        assert [(c.title, c.why, c.kind) for c in task.cut_work] == [
            ("export to csv", EXPORT["why"], "human_step"),
            (IMPORT["title"], IMPORT["why"], "deferred")]


@pytest.mark.parametrize("human_first", [True, False])
def test_two_items_with_one_title_in_a_result_keep_both_texts(human_first) -> None:
    step = {"title": "Repair ledger", "why": "1. Run `repair.py`.", "kind": "human_step"}
    code = {"title": "repair  Ledger", "why": "Guard the writer.", "kind": "deferred"}
    pair = [step, code] if human_first else [code, step]
    task = _task()
    for _ in range(2):  # a repeat of the result adds nothing
        _fold(task, Stage.IMPLEMENT, cut_work=[*pair, EXPORT, pair[0]])
        assert [(c.title, c.why, c.kind) for c in task.cut_work] == [
            (step["title"], "1. Run `repair.py`.\n\nGuard the writer.", "human_step"),
            (EXPORT["title"], EXPORT["why"], "deferred")]


def test_titles_alike_only_as_far_as_the_fingerprint_are_both_kept() -> None:
    task = _task()
    first, second = "t" * 160 + " reads", "t" * 160 + " writes"
    _fold(task, Stage.SCOPE, cut_work=[{"title": first, "why": "one", "kind": "deferred"},
                                       {"title": second, "why": "two", "kind": "deferred"}])
    (item,) = task.cut_work
    assert (item.title, item.why) == (first, f"one\n\n{second}\n\ntwo")


def test_combined_text_is_cut_once_and_the_human_steps_are_what_is_kept() -> None:
    task = _task()
    truncations: list[dict] = []
    absorb(task, Stage.IMPLEMENT, {"cut_work": [
        {"title": "Repair", "why": "c" * MAX_WHY, "kind": "deferred"},
        {"title": "Repair", "why": "the steps", "kind": "human_step"}]}, truncations)
    (item,) = task.cut_work
    assert item.why.startswith("the steps\n\nccc")
    assert len(item.why) == MAX_WHY + len(" … [truncated]")
    assert [t["dropped_chars"] for t in truncations] == [len("the steps\n\n")]


def test_an_item_reported_as_both_cut_and_done_is_still_cut() -> None:
    task = _task()
    _fold(task, Stage.SCOPE, cut_work=[EXPORT])
    assert _fold(task, Stage.IMPLEMENT, cut_work=[EXPORT], cut_work_done=[EXPORT["title"]]) == []
    assert [c.title for c in task.cut_work] == [EXPORT["title"]]


def test_malformed_items_are_recovered_or_reported() -> None:
    """The interactive lane validates no schema, and a lost item is the bug being fixed."""
    task = _task()
    notices = _fold(task, Stage.IMPLEMENT, cut_work=[
        "Rotate the key\nthen restart", {"why": "Only a reason\nand more"},
        {"title": "Odd kind", "why": "w", "kind": "later"},
        {"title": "Hyphen", "why": "w", "kind": "Human-Step"}, {}, 7,
    ])
    assert [(c.title, c.kind) for c in task.cut_work] == [
        ("Rotate the key", "deferred"), ("Only a reason", "deferred"), ("Odd kind", "deferred"),
        ("Hyphen", "human_step")]
    assert "then restart" in task.cut_work[0].why
    assert [t for t, _ in notices].count("cut_work_dropped") == 2
    _fold(task, Stage.IMPLEMENT, cut_work=EXPORT)  # a lone item, not a list
    assert task.cut_work[-1].title == EXPORT["title"]


def test_the_task_doc_stays_bounded_and_says_what_it_cut() -> None:
    task = _task()
    truncations: list[dict] = []
    notices = absorb(task, Stage.IMPLEMENT, {"cut_work": [
        {"title": f"{n} " + "t" * 300, "why": "w" * (MAX_WHY + 5 if n == 0 else 5),
         "kind": "deferred"} for n in range(MAX_ITEMS + 2)]}, truncations)
    assert len(task.cut_work) == MAX_ITEMS
    assert all(len(c.title) <= 200 for c in task.cut_work)
    (cut,) = truncations
    assert (cut["field"], cut["dropped_chars"]) == ("cut_work", 5)
    over = [n for n in notices if n["type"] == "cut_work_dropped"]
    assert [n["why"] for n in over] == ["wwwww", "wwwww"]


# --- prompts -----------------------------------------------------------------------------


def test_the_engine_shows_the_items_to_implement_and_review(tmp_path, project) -> None:
    eng = _engine(tmp_path, project)
    work = _run_to(eng, Stage.IMPLEMENT, scope=_scoped(EXPORT, REPAIR))
    for item in (EXPORT, REPAIR):
        assert f"- [{item['kind']}] {item['title']} — " in work.prompt
    assert "put its exact title in `cut_work_done`" in work.prompt
    eng.record("r1", make_result(work))
    work = _run_to(eng, Stage.REVIEW)
    for item in (EXPORT, REPAIR):
        assert f"- [{item['kind']}] {item['title']} — " in work.prompt
    assert "Being listed does not make a cut acceptable" in work.prompt


def test_every_panel_finder_is_shown_the_items(tmp_path, project) -> None:
    eng = _panel_engine(tmp_path, project)
    eng.create_run("r1", review_workflow=True)
    eng.add_task("r1", "t1")
    work = _run_to(eng, Stage.REVIEW, scope=_scoped(EXPORT))
    assert work.plan is not None and len(work.plan.finders) > 1
    for finder in work.plan.finders:
        assert EXPORT["title"] in finder.prompt


def test_nothing_cut_adds_nothing_to_a_prompt() -> None:
    spec = {"task_id": "t1", "title": "T", "body": "B"}
    task = _task()
    absorb(task, Stage.SCOPE, {"cut_work": [EXPORT]}, [])
    for stage in Stage:
        plain = render_prompt(stage, **spec)
        assert render_prompt(stage, **spec, cut_work=[]) == plain
        shown = render_prompt(stage, **spec, cut_work=task.cut_work) != plain
        assert shown is (stage in (Stage.IMPLEMENT, Stage.REVIEW))
    assert render_review_plan(**spec, cut_work=[]) == render_review_plan(**spec)


def test_both_stages_are_asked_for_cut_work() -> None:
    for stage in (Stage.SCOPE, Stage.IMPLEMENT):
        prompt = render_prompt(stage, task_id="t1", title="T", body="B")
        assert "{title, why, kind: deferred|human_step}" in prompt
    scope = render_prompt(Stage.SCOPE, task_id="t1", title="T", body="B")
    assert "requirement added in an issue comment" in scope
    assert "never plan it into IMPLEMENT" in scope
