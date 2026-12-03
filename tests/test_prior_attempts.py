"""#666: the "Prior attempts" block leaves out what has been resolved.

Every ``Task.learnings`` entry records where it came from. A failed attempt stops rendering once
its stage succeeds; a review finding reaches only the IMPLEMENT that fixes it and the REVIEW that
re-checks it, marked applied once a commit answered it. The entries themselves are never removed,
and every dispatch events how many it left out."""

from __future__ import annotations

import json

import pytest

from orchestrator.cost_ledger import CostLedger
from orchestrator.engine import Engine
from orchestrator.learnings_kb import read_entries
from orchestrator.schemas.enums import ExecutionMode, Provider, ResultStatus, Stage
from orchestrator.schemas.status import Learning, Task
from orchestrator.state_machine import render_learnings, resolve_learnings
from orchestrator.status_store import StatusStore
from tests.conftest import REVIEW_PROOF, make_result
from tests.test_review_plan import _panel_engine

HEADING = "## Prior attempts (learn from these)"
PIPELINE = (
    Stage.INTAKE, Stage.SCOPE, Stage.IMPLEMENT, Stage.SIMPLIFY, Stage.OPTIMIZE, Stage.TEST,
    Stage.DELIVER, Stage.REVIEW,
)
BETWEEN = (Stage.SIMPLIFY, Stage.OPTIMIZE, Stage.TEST, Stage.DELIVER)
FIXUP = {"title": "Rename the echo flag", "detail": "Use --quiet instead.",
         "disposition": "fixup"}


def _engine(tmp_path, project, **kw) -> Engine:
    return Engine(StatusStore(tmp_path), CostLedger(tmp_path / "stage-costs.jsonl"), project, **kw)


def _start(eng: Engine, **run_kw) -> None:
    eng.create_run("r1", **run_kw)
    eng.add_task("r1", "t1")

    def _full(t: Task) -> None:
        t.pipeline = PIPELINE

    eng.store.update_task("r1", "t1", _full)


def _task(eng: Engine) -> Task:
    return eng.store.load_task("r1", "t1")


def _green(eng: Engine, work, *, sha: str | None = None, output: dict | None = None) -> dict:
    checkpoint = {"tag": f"cp-{sha}", "sha": sha} if sha else None
    return eng.record("r1", make_result(work, checkpoint=checkpoint, structured_output=output))


def _until(eng: Engine, stage: Stage):
    """Record green stages until ``stage`` is dispatched. Returns it and the prompts passed."""
    prompts: dict[Stage, str] = {}
    while (work := eng.next_work("r1", "t1")) is not None:
        if work.stage is stage:
            return work, prompts
        prompts[work.stage] = work.prompt
        _green(eng, work)
    raise AssertionError(f"never reached {stage}")


def _reject(text: str) -> dict:
    return {"approved": False,
            "issues": [{"severity": "critical", "file": "a.py", "line": 1, "description": text}]}


def _withheld(eng: Engine) -> list[tuple[str, int]]:
    return [(e["stage"], e["learnings_withheld"]) for e in eng.store.read_events("r1")
            if e["type"] == "stage_dispatched"]


def test_a_failed_implement_is_retried_with_it_then_dropped_from_later_prompts(
    tmp_path, project
) -> None:
    eng = _engine(tmp_path, project)
    _start(eng)
    work, _ = _until(eng, Stage.IMPLEMENT)
    eng.record("r1", make_result(work, status=ResultStatus.FAILURE, error="first boom"))
    retry = eng.next_work("r1", "t1")
    assert "first boom" in retry.prompt
    eng.record("r1", make_result(retry, status=ResultStatus.FAILURE, error="second crash"))
    retry = eng.next_work("r1", "t1")
    assert "first boom" in retry.prompt and "second crash" in retry.prompt
    [first, second] = _task(eng).learnings
    assert (first.kind, first.stage, first.attempt) == ("failed_attempt", Stage.IMPLEMENT, 0)
    assert second.attempt == 1
    _green(eng, retry, sha="a" * 40)

    review, prompts = _until(eng, Stage.REVIEW)
    assert set(prompts) == set(BETWEEN)
    for prompt in (*prompts.values(), review.prompt):
        assert HEADING not in prompt and "first boom" not in prompt
    assert _withheld(eng)[-6:] == [
        ("implement", 0), ("simplify", 2), ("optimize", 2), ("test", 2), ("deliver", 2),
        ("review", 2),
    ]

    # The record keeps both, and the cross-run KB still harvests them at completion.
    assert _green(eng, review)["outcome"] == "task_completed"
    assert len(_task(eng).learnings) == 2
    harvested = [e["text"] for e in read_entries(tmp_path / "learnings-kb.jsonl")]
    assert harvested == _task(eng).learning_texts


def test_a_vetoed_success_does_not_retire_the_failure(tmp_path, project) -> None:
    """An approving REVIEW without proof is turned into a failure by the engine, so it is not the
    success that settles an earlier failed REVIEW."""
    eng = _engine(tmp_path, project)
    _start(eng)
    work, _ = _until(eng, Stage.REVIEW)
    eng.record("r1", make_result(work, status=ResultStatus.FAILURE, error="reviewer crashed"))
    _green(eng, eng.next_work("r1", "t1"), output={"approved": True, "issues": []})
    assert "reviewer crashed" in eng.next_work("r1", "t1").prompt


def test_a_review_rejection_reaches_only_implement_and_the_re_review(tmp_path, project) -> None:
    eng = _engine(tmp_path, project)
    _start(eng)
    work, _ = _until(eng, Stage.IMPLEMENT)
    _green(eng, work, sha="a" * 40)
    review, _ = _until(eng, Stage.REVIEW)
    _green(eng, review, output=_reject("the guard is missing"))

    # A fresh engine on the same store: origin and resolution live on the task doc.
    eng = _engine(tmp_path, project)
    fix = eng.next_work("r1", "t1")
    assert fix.stage is Stage.IMPLEMENT
    assert "the guard is missing" in fix.prompt and "applied in" not in fix.prompt
    [entry] = _task(eng).learnings
    assert (entry.kind, entry.stage, entry.attempt, entry.review_cycle) == (
        "review_rejection", Stage.REVIEW, 0, 1
    )
    _green(eng, fix, sha="b" * 40)

    eng = _engine(tmp_path, project)
    rereview, prompts = _until(eng, Stage.REVIEW)
    assert set(prompts) == set(BETWEEN)
    assert all("the guard is missing" not in p and HEADING not in p for p in prompts.values())
    # REVIEW reads the finding twice, as a folded context key and as a learning. Neither is open.
    issues, line = [ln for ln in rereview.prompt.splitlines() if "the guard is missing" in ln]
    assert issues.startswith("- issues: applied in bbbbbbbbb (")
    assert line.startswith("applied in bbbbbbbbb (") and "bbbbbbbbbb" not in line
    assert len(_task(eng).context["issues"]) == 1  # the stored context is untouched

    # A second rejection retires the first: only the new finding is open work.
    _green(eng, rereview, output=_reject("the log line leaks"))
    fix = eng.next_work("r1", "t1")
    assert fix.stage is Stage.IMPLEMENT
    assert "the log line leaks" in fix.prompt and "the guard is missing" not in fix.prompt
    assert "applied in" not in fix.prompt
    assert [e.review_cycle for e in _task(eng).learnings] == [1, 2]
    assert _withheld(eng)[-1] == ("implement", 1)


@pytest.mark.parametrize("sha", [None, "a" * 40])
def test_an_implement_that_committed_nothing_is_not_called_applied(
    tmp_path, project, sha
) -> None:
    """No checkpoint, or one still naming the commit the review rejected."""
    eng = _engine(tmp_path, project)
    _start(eng)
    work, _ = _until(eng, Stage.IMPLEMENT)
    _green(eng, work, sha="a" * 40)
    review, _ = _until(eng, Stage.REVIEW)
    _green(eng, review, output=_reject("the guard is missing"))
    _green(eng, eng.next_work("r1", "t1"), sha=sha)
    rereview, prompts = _until(eng, Stage.REVIEW)
    assert "the guard is missing" in rereview.prompt and "applied in" not in rereview.prompt
    assert all("the guard is missing" not in p for p in prompts.values())


@pytest.mark.parametrize("rejected", [False, True])
def test_a_review_fixup_is_not_an_open_request_once_it_landed(
    tmp_path, project, rejected
) -> None:
    """#608: the bare request used to ride into TEST, which then validated only that line. Both
    ways a fixup is scheduled: by an approving review, and alongside a rejection's own cycle."""
    eng = _engine(tmp_path, project)
    _start(eng)
    review, _ = _until(eng, Stage.REVIEW)
    verdict = (_reject("the guard is missing") if rejected
               else {"approved": True, "issues": [], **REVIEW_PROOF})
    _green(eng, review, output={**verdict, "improvement": FIXUP})
    fix = eng.next_work("r1", "t1")
    assert fix.stage is Stage.IMPLEMENT and FIXUP["title"] in fix.prompt
    entry = _task(eng).learnings[-1]
    assert (entry.kind, entry.stage, entry.attempt, entry.review_cycle) == (
        "review_fixup", Stage.REVIEW, 0, 1
    )
    _green(eng, fix, sha="c" * 40)
    rereview, prompts = _until(eng, Stage.REVIEW)
    assert FIXUP["title"] not in prompts[Stage.TEST]
    [line] = [ln for ln in rereview.prompt.splitlines() if FIXUP["title"] in ln]
    assert line.startswith("applied in ccccccccc (")


def test_a_fix_cycle_does_not_bring_back_an_old_failure(tmp_path, project) -> None:
    """The cycle resets IMPLEMENT's stage record, which must not read as "not succeeded yet"."""
    eng = _engine(tmp_path, project)
    _start(eng)
    work, _ = _until(eng, Stage.IMPLEMENT)
    eng.record("r1", make_result(work, status=ResultStatus.FAILURE, error="first boom"))
    review, _ = _until(eng, Stage.REVIEW)
    _green(eng, review, output=_reject("the guard is missing"))
    fix = eng.next_work("r1", "t1")
    assert fix.stage is Stage.IMPLEMENT
    assert "the guard is missing" in fix.prompt and "first boom" not in fix.prompt


def test_a_red_engine_lane_test_reaches_implement_until_test_is_green(tmp_path, project) -> None:
    """The entry's own stage is TEST, so the IMPLEMENT it re-opens succeeding does not retire it."""
    eng = _engine(tmp_path, project)
    _start(eng)
    work, _ = _until(eng, Stage.TEST)
    out = eng.record("r1", make_result(
        work, status=ResultStatus.FAILURE, error="1 failed", mode=ExecutionMode.ENGINE,
        provider=Provider.NONE,
        structured_output={"passed": False, "failures": ["tests/test_a.py::test_x"],
                           "failure_kinds": ["unit"]},
    ))
    assert out["outcome"] == "test_failed_fix_cycle"
    fix = eng.next_work("r1", "t1")
    assert fix.stage is Stage.IMPLEMENT and "tests/test_a.py::test_x" in fix.prompt
    _green(eng, fix)
    retest, _ = _until(eng, Stage.TEST)
    assert "tests/test_a.py::test_x" in retest.prompt
    _green(eng, retest)
    assert "tests/test_a.py::test_x" not in eng.next_work("r1", "t1").prompt


def test_a_legacy_string_entry_renders_in_every_stage(tmp_path, project) -> None:
    eng = _engine(tmp_path, project)
    _start(eng)
    path = next(p for p in tmp_path.rglob("*.json")
                if json.loads(p.read_text()).get("task_id") == "t1")
    doc = json.loads(path.read_text())
    doc["learnings"] = ["implement (attempt 0): old failure", "review rejected (cycle 1): old"]
    path.write_text(json.dumps(doc))

    seen = []
    while (work := eng.next_work("r1", "t1")) is not None:
        seen.append(work.stage)
        assert work.prompt.endswith(
            f"{HEADING}\nimplement (attempt 0): old failure\nreview rejected (cycle 1): old"
        )
        _green(eng, work, sha=f"{len(seen)}" * 40)
    assert seen == list(PIPELINE)
    assert {n for _, n in _withheld(eng)} == {0}


def test_panel_finders_read_the_same_filtered_block(tmp_path, project) -> None:
    eng = _panel_engine(tmp_path, project)
    _start(eng, review_workflow=True)
    work, _ = _until(eng, Stage.IMPLEMENT)
    eng.record("r1", make_result(work, status=ResultStatus.FAILURE, error="first boom"))
    review, _ = _until(eng, Stage.REVIEW)
    _green(eng, review, output=_reject("the guard is missing"))
    _green(eng, eng.next_work("r1", "t1"), sha="d" * 40)
    rereview, _ = _until(eng, Stage.REVIEW)
    block = rereview.prompt.split(HEADING)[1]
    assert block.startswith("\napplied in ddddddddd (") and "first boom" not in block
    assert rereview.plan is not None and rereview.plan.finders
    assert all(f.prompt.split(HEADING)[1] == block for f in rereview.plan.finders)
    assert all("- issues: applied in ddddddddd (" in f.prompt for f in rereview.plan.finders)


def test_a_base_conflict_is_retired_by_the_implement_that_resolves_it() -> None:
    task = Task(task_id="t1", run_id="r1", created_at="x", updated_at="x", learnings=[
        Learning(kind="base_conflict", stage=Stage.DELIVER, text="conflict in a.txt"),
    ])
    resolve_learnings(task, Stage.TEST)
    assert render_learnings(task, Stage.IMPLEMENT) == ("conflict in a.txt", 0)
    resolve_learnings(task, Stage.IMPLEMENT)
    assert render_learnings(task, Stage.DELIVER) == ("", 1)


def test_the_first_commit_to_answer_a_finding_is_the_one_named() -> None:
    """A red TEST can re-open IMPLEMENT after the finding was already fixed."""
    task = Task(task_id="t1", run_id="r1", created_at="x", updated_at="x", learnings=[
        Learning(kind="review_rejection", stage=Stage.REVIEW, attempt=0, text="finding"),
    ])
    resolve_learnings(task, Stage.IMPLEMENT, new_sha="1" * 40)
    resolve_learnings(task, Stage.IMPLEMENT, new_sha="2" * 40)
    assert task.learnings[0].applied_sha == "1" * 40
