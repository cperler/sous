"""#688: the project's policy gate runs before REVIEW, so a red one costs no model review.

The gate runs on a real git worktree here, because both halves of the behaviour (when it runs
early, and when REVIEW may reuse its answer) depend on which commit is checked out.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from orchestrator.cost_ledger import CostLedger
from orchestrator.engine import Engine
from orchestrator.schemas.enums import (
    ExecutionLane,
    ExecutionMode,
    Provider,
    ResultStatus,
    Stage,
    StageStatus,
    TaskState,
)
from orchestrator.schemas.status import BaselineRefreshRequest, Task
from orchestrator.state_machine import policy_gate_stage
from orchestrator.status_store import StatusStore
from tests.conftest import FakeProject, make_result
from tests.test_base_sync import _commit, _git

ADVISORY = {"description": "lint gate could not run (FileNotFoundError). UNVERIFIED.",
            "severity": "important", "blocking": False}


def _red(output: str = "a.py:7:1: F401 unused\n") -> dict:
    return {"description": f"lint gate is RED. Output:\n{output}", "severity": "critical",
            "blocking": True, "gate_leg": "lint", "gate_output": output}


class _Gated(FakeProject):
    """``findings`` is what the gate reports now; ``calls`` is the commits it ran on."""

    def __init__(self, findings=()) -> None:
        super().__init__()
        self.findings: list | Exception = list(findings)
        self.calls: list[str] = []

    def review_findings(self, *, worktree=None):
        is_repo = worktree and (Path(worktree) / ".git").exists()
        self.calls.append(_git(Path(worktree), "rev-parse", "HEAD") if is_repo else "")
        if isinstance(self.findings, Exception):
            raise self.findings
        return self.findings


@pytest.fixture
def work(tmp_path, monkeypatch) -> Path:
    """The task worktree: one base commit and one commit of the task's own."""
    cfg = tmp_path / "gitconfig"
    cfg.write_text("[user]\n\tname = T\n\temail = t@example.com\n")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(cfg))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    repo = tmp_path / "work"
    repo.mkdir()
    _git(repo, "init", "-q")
    _commit(repo, "a.py", "x = 1\n", "base")
    _commit(repo, "a.py", "x = 2\n", "task change")
    return repo


def _engine(tmp_path, project, **kw) -> Engine:
    return Engine(StatusStore(tmp_path / "store"), CostLedger(tmp_path / "costs.jsonl"),
                  project, **kw)


def _start(eng: Engine, work: Path, lane=ExecutionLane.FULL, *, baseline=(), **task) -> None:
    eng.create_run("r1", lane)
    eng.add_task("r1", "t1", **task)
    eng.record("r1", make_result(eng.next_work("r1", "t1"), structured_output={
        "branch": "task/t1", "worktree": str(work), "base_sha": _git(work, "rev-parse", "HEAD~1")
        if (work / ".git").exists() else "", "baseline_captured": True,
        "baseline_lint": list(baseline),
    }))


def _until(eng: Engine, stage: Stage):
    """Record green stages up to ``stage`` and return its undelivered WorkItem."""
    while True:
        w = eng.next_work("r1", "t1")
        assert w is not None
        if w.stage is stage:
            return w
        eng.record("r1", make_result(w))


def _pass(eng: Engine, stage: Stage) -> str:
    return eng.record("r1", make_result(_until(eng, stage)))["outcome"]


def _task(eng: Engine) -> Task:
    return eng.store.load_task("r1", "t1")


def _events(eng: Engine, kind: str) -> list[dict]:
    return [e for e in eng.store.read_events("r1") if e["type"] == kind]


def _dispatched(eng: Engine) -> list[str]:
    return [e["stage"] for e in _events(eng, "stage_dispatched")]


# --- red ----------------------------------------------------------------------------------


@pytest.mark.parametrize("lane", [ExecutionLane.FULL, ExecutionLane.LITE])
def test_a_red_gate_after_test_reopens_implement_and_dispatches_no_review(
    tmp_path, work, lane
) -> None:
    project = _Gated([_red()])
    eng = _engine(tmp_path, project)
    _start(eng, work, lane)
    assert _pass(eng, Stage.TEST) == "policy_gate_fix_cycle"

    task = _task(eng)
    assert task.state is TaskState.RETRYING and task.policy_gate_receipt is None
    assert (task.test_fix_cycles, task.review_cycles) == (1, 0)
    assert task.session_ref is None
    entry = task.learnings[-1]
    assert (entry.kind, entry.stage, entry.resolved) == ("failed_attempt", Stage.TEST, False)
    [event] = _events(eng, "policy_gate_fix_cycle")
    assert event["sha"] == _git(work, "rev-parse", "HEAD") and event["stage"] == "test"
    assert (event["cycles_used"], event["cycles_budget"]) == (1, 2)
    assert "F401" in event["findings"][0]

    w = eng.next_work("r1", "t1")
    assert w.stage is Stage.IMPLEMENT and w.attempt == 0 and w.reset_to is None
    assert "a.py:7:1: F401 unused" in w.prompt
    assert "review" not in _dispatched(eng) and "deliver" not in _dispatched(eng)

    # Fixed: the finding is retired and the task runs through with one review.
    _commit(work, "a.py", "x = 3\n", "fix lint")
    project.findings = []
    eng.record("r1", make_result(w))
    assert _pass(eng, Stage.TEST) == "stage_completed"
    assert _task(eng).learnings[-1].resolved is True
    assert _pass(eng, Stage.REVIEW) == "task_completed"
    assert _dispatched(eng).count("review") == 1
    assert len(project.calls) == 2


def test_micro_runs_the_gate_after_implement(tmp_path, work) -> None:
    project = _Gated([_red()])
    eng = _engine(tmp_path, project)
    _start(eng, work, ExecutionLane.MICRO)
    assert _pass(eng, Stage.IMPLEMENT) == "policy_gate_fix_cycle"
    w = eng.next_work("r1", "t1")
    assert w.stage is Stage.IMPLEMENT and "F401" in w.prompt
    project.findings = []
    eng.record("r1", make_result(w))
    assert _pass(eng, Stage.REVIEW) == "task_completed"


def test_the_gate_and_a_red_test_share_one_budget(tmp_path, work) -> None:
    eng = _engine(tmp_path, _Gated([_red()]), max_attempts=3)
    _start(eng, work)
    out = eng.record("r1", make_result(
        _until(eng, Stage.TEST), status=ResultStatus.FAILURE, error="red",
        structured_output={"passed": False, "failures": ["t::x"], "failure_kinds": ["unit"]},
        mode=ExecutionMode.ENGINE, provider=Provider.NONE,
    ))
    assert out["outcome"] == "test_failed_fix_cycle"
    assert _pass(eng, Stage.TEST) == "policy_gate_fix_cycle"
    assert _pass(eng, Stage.TEST) == "task_failed_max_attempts"

    task = _task(eng)
    assert task.state is TaskState.FAILED and task.test_fix_cycles == 2
    assert task.stages[Stage.TEST].status is StageStatus.FAILED
    assert "policy gate is RED" in task.stages[Stage.TEST].error
    [alert] = [e for e in _events(eng, "notification") if e["kind"] == "task_failed"]
    assert "policy gate is RED" in alert["reason"]


# --- only what the task caused ------------------------------------------------------------


def test_a_finding_already_at_base_does_not_block(tmp_path, work) -> None:
    project = _Gated([_red()])
    eng = _engine(tmp_path, project)
    _start(eng, work, baseline=["a.py: F401 unused"])
    assert _pass(eng, Stage.TEST) == "stage_completed"
    # The tool's raw output is not stored on the doc, only the note about it.
    [note] = _task(eng).policy_gate_receipt.findings
    assert "already at base" in note["description"] and "gate_output" not in note
    assert _pass(eng, Stage.REVIEW) == "task_completed"
    assert len(project.calls) == 1 and project.task_source.followups == []


def _due(eng: Engine) -> None:
    def mark(t: Task) -> None:
        t.baseline_refresh = BaselineRefreshRequest(base_ref="origin/main", base_tip="f" * 40)
    eng.store.update_task("r1", "t1", mark)


def test_micro_waits_for_deliver_to_measure_a_merged_base(tmp_path, work) -> None:
    """IMPLEMENT merged a conflicting base, and only DELIVER can say what was red on it."""
    project = _Gated([_red()])
    eng = _engine(tmp_path, project)
    _start(eng, work, ExecutionLane.MICRO)
    w = _until(eng, Stage.IMPLEMENT)
    _due(eng)
    assert eng.record("r1", make_result(w))["outcome"] == "stage_completed"
    assert project.calls == []
    [event] = _events(eng, "pre_review_gate_skipped")
    assert "origin/main" in event["reason"]


def test_a_red_gate_is_left_to_review_when_test_did_not_measure_the_base(tmp_path, work) -> None:
    eng = _engine(tmp_path, _Gated([_red()]))
    _start(eng, work)
    w = _until(eng, Stage.TEST)
    _due(eng)
    assert eng.record("r1", make_result(w))["outcome"] == "stage_completed"
    assert _task(eng).policy_gate_receipt is None and _task(eng).test_fix_cycles == 0
    assert len(_events(eng, "pre_review_gate_skipped")) == 1


# --- the receipt --------------------------------------------------------------------------


def test_review_reuses_a_green_gate_for_the_same_commit_across_a_restart(tmp_path, work) -> None:
    record = {"leg": "benchmark", "verdict": "passed", "runs": []}
    project = _Gated([{"gate_record": record}])
    eng = _engine(tmp_path, project)
    _start(eng, work)
    assert _pass(eng, Stage.TEST) == "stage_completed"
    head = _git(work, "rev-parse", "HEAD")
    receipt = _task(eng).policy_gate_receipt
    assert (receipt.sha, receipt.stage, receipt.findings) == (head, Stage.TEST, [])

    fresh = _engine(tmp_path, project)  # a new driver: nothing in memory
    assert _pass(fresh, Stage.REVIEW) == "task_completed"
    assert project.calls == [head]
    [used] = _events(fresh, "policy_gate_receipt_used")
    assert used["sha"] == head and used["gate_stage"] == "test"
    [result] = _events(fresh, "policy_gate_result")
    assert result["stage"] == "test" and result["verdict"] == "passed"


@pytest.mark.parametrize("committed", [True, False])
def test_the_gate_runs_again_when_the_code_changed_since(tmp_path, work, committed) -> None:
    project = _Gated()
    eng = _engine(tmp_path, project)
    _start(eng, work)
    w = _until(eng, Stage.DELIVER)
    if committed:
        _commit(work, "a.py", "x = 4\n", "docstrings")
    else:
        (work / "new.py").write_text("y = 1\n")
    eng.record("r1", make_result(w))
    project.findings = [_red()]
    # Red on the second run still overrides the reviewer, on the review's own budget.
    assert _pass(eng, Stage.REVIEW) == "review_rejected_fix_cycle"
    assert len(project.calls) == 2 and not _events(eng, "policy_gate_receipt_used")
    assert (_task(eng).test_fix_cycles, _task(eng).review_cycles) == (0, 1)


def test_uncommitted_files_at_the_gate_leave_no_receipt(tmp_path, work) -> None:
    project = _Gated()
    eng = _engine(tmp_path, project)
    _start(eng, work)
    (work / "new.py").write_text("y = 1\n")
    _pass(eng, Stage.TEST)
    assert _task(eng).policy_gate_receipt is None
    (work / "new.py").unlink()  # the commit is now clean, but it is not what was checked
    assert _pass(eng, Stage.REVIEW) == "task_completed"
    assert len(project.calls) == 2


def test_an_unrunnable_leg_is_advisory_and_reaches_the_review(tmp_path, work) -> None:
    project = _Gated([ADVISORY])
    eng = _engine(tmp_path, project)
    _start(eng, work)
    assert _pass(eng, Stage.TEST) == "stage_completed"
    assert _pass(eng, Stage.REVIEW) == "task_completed"
    [note] = _task(eng).stages[Stage.REVIEW].output["non_blocking"]
    assert "UNVERIFIED" in note["title"] and note["disposition"] == "file"
    assert len(project.calls) == 1
    [merged] = _events(eng, "policy_findings_merged")
    assert (merged["blocking"], merged["advisory"]) == (0, 1)


# --- when it does not run early -----------------------------------------------------------


def test_a_raising_hook_does_not_block_and_review_tries_again(tmp_path, work) -> None:
    project = _Gated()
    project.findings = RuntimeError("exploded")
    eng = _engine(tmp_path, project)
    _start(eng, work)
    assert _pass(eng, Stage.TEST) == "stage_completed"
    assert _task(eng).policy_gate_receipt is None
    assert _pass(eng, Stage.REVIEW) == "task_completed"
    assert [e["stage"] for e in _events(eng, "policy_findings_failed")] == ["test", "review"]


def test_an_unreadable_commit_leaves_the_gate_to_review(tmp_path) -> None:
    project = _Gated([_red()])
    eng = _engine(tmp_path, project)
    _start(eng, tmp_path / "gone")
    assert _pass(eng, Stage.TEST) == "stage_completed"
    assert project.calls == []
    [event] = _events(eng, "pre_review_gate_skipped")
    assert event["reason"] == "task worktree missing"
    assert _pass(eng, Stage.REVIEW) == "review_rejected_fix_cycle"


def test_a_project_without_the_hook_is_untouched(tmp_path, work, project) -> None:
    eng = _engine(tmp_path, project)
    _start(eng, work)
    assert _pass(eng, Stage.REVIEW) == "task_completed"
    assert _task(eng).policy_gate_receipt is None
    assert not [e for e in eng.store.read_events("r1") if "gate" in e["type"]
                and e["type"].startswith(("policy", "pre_review"))]


def test_an_implement_with_nothing_to_change_runs_no_gate(tmp_path, work) -> None:
    _git(work, "reset", "-q", "--hard", "HEAD~1")
    _commit(work, "b.py", "", "base 2")
    project = _Gated([_red()])
    eng = _engine(tmp_path, project)
    _start(eng, work, ExecutionLane.MICRO)
    w = _until(eng, Stage.IMPLEMENT)
    _git(work, "reset", "-q", "--hard", "HEAD~1")  # no commits of the task's own
    out = eng.record("r1", make_result(w, structured_output={
        "files_changed": [], "summary": "done already", "committed": False}))
    assert out["outcome"] == "task_no_change_needed" and project.calls == []


def test_a_blocked_implement_parks_whatever_the_gate_would_say(tmp_path, work) -> None:
    """#707 on the micro lane: a human's decision is not something a lint fix can supply."""
    project = _Gated([_red()])
    eng = _engine(tmp_path, project)
    _start(eng, work, ExecutionLane.MICRO)
    out = eng.record("r1", make_result(_until(eng, Stage.IMPLEMENT), structured_output={
        "files_changed": [], "summary": "cannot", "committed": False,
        "blocked_reason": "the vendor API has no such endpoint"}))
    assert out["outcome"] == "implement_blocked_held" and project.calls == []
    assert _task(eng).state is TaskState.BLOCKED_ON_HUMAN


def test_a_pipeline_with_no_review_runs_no_gate(tmp_path, work) -> None:
    project = _Gated([_red()])
    eng = _engine(tmp_path, project)
    _start(eng, work, pipeline=[Stage.INTAKE, Stage.IMPLEMENT, Stage.TEST, Stage.DELIVER])
    assert _pass(eng, Stage.DELIVER) == "task_completed"
    assert project.calls == []


@pytest.mark.parametrize(("pipeline", "expected"), [
    ("intake implement test deliver review", Stage.TEST),
    ("intake implement simplify optimize deliver review", Stage.OPTIMIZE),
    ("intake implement deliver review", Stage.IMPLEMENT),
    ("intake implement test deliver", None),
    ("intake test review", None),
])
def test_where_the_gate_runs(pipeline, expected) -> None:
    task = Task(task_id="t", run_id="r", created_at="x", updated_at="x",
                pipeline=tuple(Stage(s) for s in pipeline.split()))
    assert policy_gate_stage(task) is expected
    # A doc written before #688 has no receipt field.
    old = task.model_dump(mode="json")
    del old["policy_gate_receipt"]
    assert Task.model_validate(old).policy_gate_receipt is None
