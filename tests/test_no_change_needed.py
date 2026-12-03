"""IMPLEMENT's "already done on the base" ends the task as NO_CHANGE_NEEDED (#682).

Before this, such a task went on to DELIVER, which refused to open an empty PR, and the
breaker failed the task. The engine now confirms the claim with git, so these tests use real
worktrees: whether a branch is empty is a fact about commits, not about the stage's output.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import jsonschema
import pytest

from adapters.project.email_sink import render_body, render_subject
from orchestrator.alerting import NOTIFY_RUN_FINALIZED, NOTIFY_TASK_BLOCKED, NOTIFY_TASK_COMPLETED
from orchestrator.batch_plan import apply_plan
from orchestrator.cost_ledger import CostLedger
from orchestrator.engine import Engine
from orchestrator.render import no_change_summary, render_no_change_note
from orchestrator.scheduler import Scheduler
from orchestrator.schemas.enums import (
    ExecutionLane,
    ResultStatus,
    RunState,
    Stage,
    StageStatus,
    TaskState,
)
from orchestrator.schemas.stage_schemas import load_stage_schema
from orchestrator.schemas.status import Learning
from orchestrator.stages import render_prompt
from orchestrator.status_store import StatusStore
from tests.conftest import FakeProject, make_result

FINDING = "No change needed: commit 4699e018 already fixed this on main."
NO_CHANGE = {"files_changed": [], "summary": FINDING, "committed": False}


def _git(cwd: Path | str, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=cwd, check=True, capture_output=True, text=True
    ).stdout.strip()


class WorktreeProject(FakeProject):
    """Intake cuts a real worktree per task, off ``start`` (default ``main``)."""

    def __init__(self, root: Path) -> None:
        super().__init__()
        self.repo = root / "repo"
        self.repo.mkdir()
        self.repo_root = str(self.repo)
        _git(self.repo, "init", "-q", "-b", "main")
        _git(self.repo, "config", "user.name", "Test User")
        _git(self.repo, "config", "user.email", "test@example.invalid")
        (self.repo / "shared.txt").write_text("base\n")
        _git(self.repo, "add", ".")
        _git(self.repo, "commit", "-qm", "base")
        self.notified: list[dict] = []

    def worktree(self, task_id: str) -> Path:
        return self.repo.parent / "wt" / task_id

    def setup_task(self, task_id: str) -> dict:
        wt = self.worktree(task_id)
        _git(self.repo, "worktree", "add", "-q", "-b", f"task/{task_id}", str(wt), "main")
        return {"branch": f"task/{task_id}", "worktree": str(wt), "baseline_captured": True,
                "base_sha": _git(wt, "rev-parse", "HEAD")}

    def commit(self, task_id: str, name: str = "work.txt") -> str:
        wt = self.worktree(task_id)
        (wt / name).write_text(task_id)
        _git(wt, "add", ".")
        _git(wt, "commit", "-qm", f"{task_id} {name}")
        return _git(wt, "rev-parse", "HEAD")

    def notify(self, kind: str, payload: dict) -> None:
        self.notified.append(payload)


@pytest.fixture
def wt_project(tmp_path) -> WorktreeProject:
    return WorktreeProject(tmp_path)


@pytest.fixture
def eng(tmp_path, wt_project) -> Engine:
    root = tmp_path / "run"
    engine = Engine(StatusStore(root), CostLedger(root / "stage-costs.jsonl"), wt_project)
    engine.create_run("r1", ExecutionLane.FULL)
    return engine


def _to_implement(eng: Engine, task_id: str):
    """Record INTAKE (through the project's real worktree setup) and SCOPE; return the
    IMPLEMENT WorkItem."""
    while (work := eng.next_work("r1", task_id)) is not None:
        if work.stage is Stage.IMPLEMENT:
            return work
        out = eng.project.setup_task(task_id) if work.stage is Stage.INTAKE else None
        eng.record("r1", make_result(work, structured_output=out))
    raise AssertionError("task never reached IMPLEMENT")


def _no_change(eng: Engine, task_id: str, **output) -> dict:
    work = _to_implement(eng, task_id)
    return eng.record("r1", make_result(work, structured_output={**NO_CHANGE, **output}))


def _finish(eng: Engine, task_id: str) -> list[Stage]:
    stages = []
    while (work := eng.next_work("r1", task_id)) is not None:
        stages.append(work.stage)
        out = eng.project.setup_task(task_id) if work.stage is Stage.INTAKE else None
        if work.stage is Stage.IMPLEMENT:
            eng.project.commit(task_id)  # the default output claims a file (#590)
        eng.record("r1", make_result(work, structured_output=out))
    return stages


def _events(eng: Engine, kind: str) -> list[dict]:
    return [e for e in eng.store.read_events("r1") if e["type"] == kind]


def _assert_continued(eng: Engine, out: dict, task_id: str = "t1") -> None:
    assert out["outcome"] == "stage_completed"
    assert eng.store.load_task("r1", task_id).state is TaskState.RUNNING
    assert eng.next_work("r1", task_id).stage is Stage.TEST
    assert not _events(eng, "task_no_change_needed")


# --- the ending itself ---------------------------------------------------------------------


def test_a_confirmed_no_change_ends_the_task_without_test_deliver_or_review(eng) -> None:
    eng.add_task("r1", "t1")
    out = _no_change(eng, "t1")

    assert out["outcome"] == "task_no_change_needed"
    assert out["task_state"] == "no_change_needed" and out["next_stage"] is None
    task = eng.store.load_task("r1", "t1")
    assert task.is_terminal
    assert task.stages[Stage.IMPLEMENT].status is StageStatus.COMPLETED
    for stage in (Stage.TEST, Stage.DELIVER, Stage.REVIEW):
        assert task.stages[stage].status is StageStatus.SKIPPED
    assert eng.next_work("r1", "t1") is None
    assert {e["stage"] for e in _events(eng, "stage_dispatched")} == {
        "intake", "scope", "implement"
    }
    run = eng.store.load_run("r1")
    assert run.state is RunState.COMPLETED
    assert run.progress().no_change_needed == 1 and run.progress().completed == 0


def test_the_finding_is_posted_on_the_issue_which_stays_open(eng, wt_project) -> None:
    eng.add_task("r1", "t1")
    _no_change(eng, "t1")

    source = wt_project.task_source
    [note] = source.notes
    assert note["task_id"] == "t1" and note["pr_url"] is None  # no PR: lands on the issue
    assert FINDING in note["body"] and "issue stays open" in note["body"]
    assert "No review confirmed" in note["body"]
    assert source.completed == []  # mark_complete would say "Implemented."
    assert source.followups == []
    assert [e["summary"] for e in _events(eng, "task_no_change_needed")] == [FINDING]
    assert not _events(eng, "task_completed")
    assert FINDING in (eng.store.root / "stages" / "t1" / "completion-note.md").read_text()


def test_the_completion_alert_and_mail_carry_the_finding(eng, wt_project) -> None:
    eng.add_task("r1", "t1")
    _no_change(eng, "t1")

    [done] = [p for p in wt_project.notified if p["kind"] == NOTIFY_TASK_COMPLETED]
    assert done["task_state"] == "no_change_needed"
    assert done["no_change_summary"] == FINDING
    assert "NO CHANGE NEEDED" in done["summary"]
    assert render_subject(NOTIFY_TASK_COMPLETED, done).startswith(
        "[orchestrator] NO CHANGE NEEDED t1"
    )
    body = render_body(NOTIFY_TASK_COMPLETED, done)
    assert body.startswith("Next: check the finding below, then close the issue.")
    assert body.count(FINDING) == 1
    [final] = [p for p in wt_project.notified if p["kind"] == NOTIFY_RUN_FINALIZED]
    assert final["state"] == "completed"
    assert final["summary"].endswith("0/1 tasks completed, 1 needed no change")


def test_a_failing_tracker_does_not_stop_the_run_finalizing(eng, wt_project) -> None:
    def boom(*a, **k):
        raise RuntimeError("gh is down")

    wt_project.task_source.publish_note = boom
    eng.add_task("r1", "t1")
    _no_change(eng, "t1")
    assert eng.store.load_run("r1").state is RunState.COMPLETED
    assert len(_events(eng, "completion_note_failed")) == 1
    assert len(_events(eng, "task_no_change_needed")) == 1


def test_the_retrospective_lists_the_task_and_its_finding(eng) -> None:
    eng.add_task("r1", "t1")
    _no_change(eng, "t1")
    retro = eng.retrospective("r1")
    assert retro["totals"]["no_change_needed"] == 1
    assert [t["summary"] for t in retro["no_change_tasks"]] == [FINDING]
    text = (eng.store.root / "retrospective.md").read_text()
    assert text.startswith("# Run retrospective") and "1 no change needed of 1" in text
    assert FINDING in text


def test_a_blank_or_huge_summary_is_stated_not_silent(eng) -> None:
    eng.add_task("r1", "t1")
    _no_change(eng, "t1", summary="  ")
    task = eng.store.load_task("r1", "t1")
    assert no_change_summary(task) is None
    assert "gave no summary" in render_no_change_note(task)
    task.stages[Stage.IMPLEMENT].output = {"summary": "x" * 9000}
    bounded = no_change_summary(task)
    assert bounded is not None and len(bounded) < 4200 and "truncated at 4000" in bounded


# --- when the claim is not taken -----------------------------------------------------------


def test_a_branch_with_its_own_commits_keeps_todays_path(eng, wt_project) -> None:
    """#168: a fix cycle that had nothing to add, on a branch that already holds the work."""
    eng.add_task("r1", "t1")
    work = _to_implement(eng, "t1")
    wt_project.commit("t1")
    _assert_continued(eng, eng.record("r1", make_result(work, structured_output=NO_CHANGE)))
    assert not _events(eng, "no_change_unconfirmed")


@pytest.mark.parametrize("field", [{"pr_url": "https://github.com/x/y/pull/1"}, {"pr_number": 1}])
def test_a_task_with_a_pr_keeps_todays_path(eng, field) -> None:
    eng.add_task("r1", "t1")
    work = _to_implement(eng, "t1")
    for name, value in field.items():
        eng.store.update_task("r1", "t1", lambda t, n=name, v=value: setattr(t, n, v))
    _assert_continued(eng, eng.record("r1", make_result(work, structured_output=NO_CHANGE)))
    assert not _events(eng, "no_change_unconfirmed")


@pytest.mark.parametrize("committed", [True, None, "false", 0])
def test_only_an_explicit_false_is_a_no_change_claim(eng, committed) -> None:
    eng.add_task("r1", "t1")
    _assert_continued(eng, _no_change(eng, "t1", committed=committed))


def test_a_failed_implement_is_never_a_no_change(eng) -> None:
    eng.add_task("r1", "t1")
    work = _to_implement(eng, "t1")
    out = eng.record("r1", make_result(
        work, status=ResultStatus.FAILURE, structured_output=NO_CHANGE, error="boom"
    ))
    assert out["outcome"] == "stage_failed_will_retry"


def test_a_pipeline_without_deliver_is_left_alone(eng) -> None:
    eng.add_task("r1", "t1", pipeline=[Stage.INTAKE, Stage.IMPLEMENT, Stage.REVIEW])
    assert _no_change(eng, "t1")["outcome"] == "stage_completed"


@pytest.mark.parametrize("name", ["shared.txt", "new.txt"])
def test_uncommitted_work_is_not_published_as_already_done(eng, wt_project, name) -> None:
    eng.add_task("r1", "t1")
    work = _to_implement(eng, "t1")
    (wt_project.worktree("t1") / name).write_text("real work, never committed\n")
    _assert_continued(eng, eng.record("r1", make_result(work, structured_output=NO_CHANGE)))
    [event] = _events(eng, "no_change_unconfirmed")
    assert event["level"] == "warning" and "uncommitted changes" in event["reason"]


@pytest.mark.parametrize(("key", "value", "why"), [
    ("base_sha", "", "no base_sha"),
    ("base_sha", "deadbeef" * 5, "git rev-list failed"),
    ("worktree", "/nonexistent/wt", "worktree missing"),
])
def test_an_unreadable_branch_is_not_taken_as_empty(eng, key, value, why) -> None:
    eng.add_task("r1", "t1")
    work = _to_implement(eng, "t1")
    eng.store.update_task("r1", "t1", lambda t: t.context.__setitem__(key, value))
    _assert_continued(eng, eng.record("r1", make_result(work, structured_output=NO_CHANGE)))
    [event] = _events(eng, "no_change_unconfirmed")
    assert why in event["reason"]


def test_a_git_call_that_hangs_is_not_taken_as_empty(eng, monkeypatch) -> None:
    eng.add_task("r1", "t1")
    work = _to_implement(eng, "t1")

    def hang(cwd, *args):
        raise subprocess.TimeoutExpired(["git", *args], 60)

    monkeypatch.setattr("orchestrator.engine.run_git", hang)
    out = eng.record("r1", make_result(work, structured_output=NO_CHANGE))
    assert out["outcome"] == "stage_completed"
    assert "TimeoutExpired" in _events(eng, "no_change_unconfirmed")[0]["reason"]


def test_composed_dependency_commits_are_not_the_tasks_own(eng, wt_project) -> None:
    """INTAKE merges a dependency's branch in and takes ``base_sha`` above it (#216), so the
    branch is ahead of main while holding nothing of the task's own."""
    eng.add_task("r1", "t1")
    work = _to_implement(eng, "t1")
    dep_tip = wt_project.commit("t1", "dep.txt")
    eng.store.update_task("r1", "t1", lambda t: t.context.__setitem__("base_sha", dep_tip))
    assert _git(wt_project.worktree("t1"), "rev-list", "--count", "main..HEAD") == "1"
    out = eng.record("r1", make_result(work, structured_output=NO_CHANGE))
    assert out["outcome"] == "task_no_change_needed"


# --- the rest of the run -------------------------------------------------------------------


def test_a_dependent_runs_and_still_gets_the_branch(eng) -> None:
    eng.add_task("r1", "t1")
    eng.add_task("r1", "t2", depends_on=["t1"])
    assert eng.dispatchable("r1") == ["t1"]
    _no_change(eng, "t1")
    assert eng.store.load_run("r1").state is RunState.RUNNING
    assert eng.dispatchable("r1") == ["t2"]
    work = eng.next_work("r1", "t2")
    # The no-change branch can carry its own composed dependencies, so it is still merged.
    assert work.stage is Stage.INTAKE and work.context["dep_branches"] == ["task/t1"]
    assert not _events(eng, "cascade_blocked")


def test_a_stale_ref_does_not_hide_a_satisfied_dependency(eng) -> None:
    """The run's ref states are a cache written after the task doc."""
    eng.add_task("r1", "t1")
    eng.add_task("r1", "t2", depends_on=["t1"])
    _no_change(eng, "t1")
    eng._set_ref_state("r1", "t1", TaskState.RUNNING)
    run = eng.store.load_run("r1")
    assert not eng._awaits_dependency(run, eng.store.load_task("r1", "t2"))


def test_later_edges_to_a_no_change_task_are_accepted(eng) -> None:
    eng.add_task("r1", "t1")
    eng.add_task("r1", "t2")
    _no_change(eng, "t1")
    _, changed = eng.add_dependency("r1", "t2", "t1")
    assert changed
    apply_plan(eng, "r1", {"tasks": [{"task_id": "t3", "depends_on": ["t1"]}]})
    assert eng.store.load_run("r1").dependency_graph["t3"] == ["t1"]
    assert set(eng.dispatchable("r1")) == {"t2", "t3"}


def test_an_umbrella_with_a_no_change_leaf_completes(eng) -> None:
    for tid in ("leaf1", "leaf2"):
        eng.add_task("r1", tid)
    eng.add_task("r1", "parent", depends_on=["leaf1", "leaf2"])
    eng.store.update_task(
        "r1", "parent", lambda t: setattr(t, "decomposition_children", ["leaf1", "leaf2"])
    )
    _finish(eng, "leaf1")
    _no_change(eng, "leaf2")
    assert eng.store.load_task("r1", "parent").state is TaskState.COMPLETED
    assert eng.store.load_run("r1").state is RunState.COMPLETED


def test_a_real_failure_still_fails_the_run(eng) -> None:
    eng.add_task("r1", "t1")
    eng.add_task("r1", "t2")
    _no_change(eng, "t1")
    while (work := eng.next_work("r1", "t2")) is not None:
        eng.record("r1", make_result(work, status=ResultStatus.FAILURE, error="same error"))
    assert eng.store.load_run("r1").state is RunState.FAILED


def test_the_integration_gate_skips_the_empty_branch(eng) -> None:
    eng.add_task("r1", "t1")
    eng.add_task("r1", "t2")
    _finish(eng, "t2")
    _no_change(eng, "t1")
    gate = eng.batch_integration_gate("r1")
    assert gate["green"] and [b["task_id"] for b in gate["branches"]] == ["t2"]
    assert {"task_id": "t1", "reason": "state_no_change_needed"} in gate["skipped_tasks"]


@pytest.mark.parametrize(("failing", "state"), [
    (set(), "completed"),            # no-change endings never advance the breaker
    ({"t1"}, "failed"),              # nor add to a single failure's streak
    ({"t1", "t3"}, "paused"),        # nor reset a streak of real failures
])
def test_the_batch_breaker_ignores_no_change_endings(eng, wt_project, failing, state) -> None:
    for tid in ("t1", "t2", "t3", "t4"):
        eng.add_task("r1", tid)

    def dispatch(work):
        if work.stage is Stage.INTAKE:
            return make_result(work, structured_output=wt_project.setup_task(work.task_id))
        if work.stage is not Stage.IMPLEMENT:
            return make_result(work)
        if work.task_id in failing:
            return make_result(work, status=ResultStatus.FAILURE, error="same error")
        return make_result(work, structured_output=NO_CHANGE)

    Scheduler(eng, max_concurrent=1, batch_failure_threshold=2).run(
        "r1", lambda items: [dispatch(w) for w in items]
    )
    assert eng.store.load_run("r1").state.value == state


# --- blocked is not "already done" (#707) ----------------------------------------------------

BLOCKED = "The spec needs the v2 export API, which does not exist. Decide: build it or drop it."


def _blocked(eng: Engine, task_id: str, **output) -> dict:
    return _no_change(eng, task_id, **{"blocked_reason": BLOCKED, **output})


def test_a_blocked_implement_on_the_lite_lane_parks_and_holds_its_dependents(
    tmp_path, wt_project
) -> None:
    """Lite has no SCOPE to say ``feasible: false``, so this is its only way to say "I can't".
    The branch is empty and clean: without the reason, git would confirm a no-change ending."""
    root = tmp_path / "lite"
    eng = Engine(StatusStore(root), CostLedger(root / "stage-costs.jsonl"), wt_project)
    eng.create_run("r1", ExecutionLane.LITE)
    eng.add_task("r1", "t1")
    eng.add_task("r1", "t2", depends_on=["t1"])
    out = _blocked(eng, "t1")

    task = eng.store.load_task("r1", "t1")
    assert Stage.SCOPE not in task.pipeline
    assert out["outcome"] == "implement_blocked_held"
    assert out["task_state"] == "blocked_on_human"
    assert task.stages[Stage.TEST].status is StageStatus.PENDING
    assert eng.next_work("r1", "t1") is None
    assert eng.dispatchable("r1") == []
    assert eng.store.load_run("r1").state is RunState.RUNNING
    assert [e["blocked_reason"] for e in _events(eng, "implement_blocked")] == [BLOCKED]
    assert not _events(eng, "task_no_change_needed")
    assert not _events(eng, "no_change_unconfirmed")
    assert wt_project.task_source.notes == []
    [alert] = [p for p in wt_project.notified if p["kind"] == NOTIFY_TASK_BLOCKED]
    assert alert["gate"] == "implement_blocked_held" and alert["reason"] == BLOCKED


def test_approving_a_blocked_implement_runs_it_again_in_the_same_worktree(eng) -> None:
    eng.add_task("r1", "t1")
    work = _to_implement(eng, "t1")
    # An earlier checkpoint is what a FAILED stage's retry would normally reset to.
    eng.store.update_task(
        "r1", "t1", lambda t: setattr(t, "last_checkpoint", {"tag": "good", "sha": "abc"})
    )
    eng.record("r1", make_result(
        work, structured_output={**NO_CHANGE, "blocked_reason": BLOCKED}, session_ref="s-blocked"
    ))
    eng.approve("r1", "t1", approved_by="craig")

    again = eng.next_work("r1", "t1")
    assert again.stage is Stage.IMPLEMENT and again.attempt == 1
    assert BLOCKED in again.prompt and "A human has since released it" in again.prompt
    assert again.reset_to is None  # a human may have fixed the blocker in the worktree
    assert again.session_ref is None
    _assert_continued(eng, eng.record("r1", make_result(again)))


def test_a_blocked_implement_settles_no_learning_until_its_rerun_succeeds(eng, wt_project) -> None:
    """#666 retires learnings when a stage succeeds. A blocked IMPLEMENT reports SUCCESS but
    did not do the work, so the re-run must still see them, and then retire the blocker too."""
    eng.add_task("r1", "t1")
    work = _to_implement(eng, "t1")
    eng.store.update_task("r1", "t1", lambda t: t.learnings.extend([
        Learning(kind="base_conflict", stage=Stage.DELIVER, text="resolve the conflict"),
        Learning(kind="review_rejection", stage=Stage.REVIEW, text="fix the finding"),
    ]))
    sha = wt_project.commit("t1", "scrap.txt")
    eng.record("r1", make_result(
        work, structured_output={**NO_CHANGE, "blocked_reason": BLOCKED},
        checkpoint={"tag": "blocked", "sha": sha},
    ))
    conflict, finding, blocker = eng.store.load_task("r1", "t1").learnings
    assert (conflict.resolved, finding.applied_sha, blocker.resolved) == (False, None, False)

    eng.approve("r1", "t1", approved_by="craig")
    again = eng.next_work("r1", "t1")
    assert "resolve the conflict" in again.prompt and BLOCKED in again.prompt
    wt_project.commit("t1")
    eng.record("r1", make_result(again))
    conflict, _, blocker = eng.store.load_task("r1", "t1").learnings
    assert conflict.resolved and blocker.resolved


def test_rejecting_a_blocked_implement_blocks_its_dependents(eng) -> None:
    eng.add_task("r1", "t1")
    eng.add_task("r1", "t2", depends_on=["t1"])
    _blocked(eng, "t1")
    eng.reject("r1", "t1", rejected_by="craig", reason="drop it")
    assert eng.store.load_task("r1", "t1").state is TaskState.CLOSED_INFEASIBLE
    assert eng.store.load_task("r1", "t2").state is TaskState.CASCADE_BLOCKED


@pytest.mark.parametrize("reason", [None, "", "  \n", False, ["x"]])
def test_only_a_stated_reason_parks(eng, reason) -> None:
    eng.add_task("r1", "t1")
    assert _blocked(eng, "t1", blocked_reason=reason)["outcome"] == "task_no_change_needed"
    assert not _events(eng, "implement_blocked")


@pytest.mark.parametrize("committed", [True, False])
def test_a_blocked_fix_cycle_parks_whatever_the_branch_holds(eng, wt_project, committed) -> None:
    eng.add_task("r1", "t1")
    work = _to_implement(eng, "t1")
    sha = wt_project.commit("t1")
    good = {"tag": "good", "sha": "abc"}

    def delivered(t) -> None:
        t.pr_number, t.last_checkpoint = 1, good

    eng.store.update_task("r1", "t1", delivered)
    out = eng.record("r1", make_result(
        work,
        structured_output={**NO_CHANGE, "committed": committed, "blocked_reason": BLOCKED},
        checkpoint={"tag": "blocked", "sha": sha},
    ))
    assert out["outcome"] == "implement_blocked_held"
    # A blocked attempt's commits are not a known-good state to reset to.
    assert eng.store.load_task("r1", "t1").last_checkpoint == good


def test_a_blocked_implement_with_scraps_is_not_also_an_unconfirmed_no_change(
    eng, wt_project
) -> None:
    eng.add_task("r1", "t1")
    work = _to_implement(eng, "t1")
    (wt_project.worktree("t1") / "scrap.txt").write_text("an abandoned try\n")
    out = eng.record("r1", make_result(
        work, structured_output={**NO_CHANGE, "blocked_reason": BLOCKED}
    ))
    assert out["outcome"] == "implement_blocked_held"
    assert not _events(eng, "no_change_unconfirmed")


def test_a_failed_implement_with_a_reason_still_retries(eng) -> None:
    eng.add_task("r1", "t1")
    work = _to_implement(eng, "t1")
    out = eng.record("r1", make_result(
        work, status=ResultStatus.FAILURE, error="boom",
        structured_output={**NO_CHANGE, "blocked_reason": BLOCKED},
    ))
    assert out["outcome"] == "stage_failed_will_retry"
    assert not _events(eng, "implement_blocked")


def test_the_implement_contract_names_blocked_reason() -> None:
    schema = load_stage_schema("implement")
    for extra in ({}, {"blocked_reason": None}, {"blocked_reason": BLOCKED}):
        jsonschema.validate({**NO_CHANGE, **extra}, schema)
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate({**NO_CHANGE, "blocked_reason": 3}, schema)
    assert "`blocked_reason`" in render_prompt(Stage.IMPLEMENT, task_id="t1", title="x", body="")
    repo = Path(__file__).resolve().parent.parent
    for persona in (".claude/agents/generic-implementer.md",
                    ".codex/agents/generic-implementer.toml",
                    "templates/project-default/agents/generic-implementer.md"):
        assert "set `blocked_reason`" in (repo / persona).read_text()
