"""Retry a failed task in its own run (#698).

A task that failed used to be a dead end: no command re-opened it, and the dependents its
failure blocked went with it, so recovering meant building a new run. ``Engine.retry_task``
re-opens it at the stage that failed. These tests pin what a retry keeps (the branch, its
commits, finished stages), what it renews (every retry budget), whom it unblocks, when it
refuses, and that the finalize steps which already ran happen again for the larger batch.
"""

from __future__ import annotations

import json
import os
import socket
import subprocess
from pathlib import Path

import pytest

from adapters.execution.transport import RawResult, checkpointing_transport
from orchestrator.cli import main
from orchestrator.cost_ledger import CostLedger
from orchestrator.dag import Dag
from orchestrator.dashboard import event_sentence
from orchestrator.driver_log import DriverLog
from orchestrator.engine import Engine
from orchestrator.errors import ContractError
from orchestrator.learnings_kb import read_entries, resolve_kb_path
from orchestrator.port_registry import ENV_PORT_BASE, registry_for_project
from orchestrator.render import render_progress
from orchestrator.scheduler import Scheduler
from orchestrator.schemas.enums import (
    ExecutionLane,
    Provider,
    ResultStatus,
    RunState,
    Stage,
    StageStatus,
    TaskState,
)
from orchestrator.schemas.status import Run, RunDriver, Task
from orchestrator.status_store import StatusStore
from orchestrator.stream_probe import prompt_filename
from tests.conftest import FakeProject, make_result


def _engine(tmp_path, project, **kw) -> Engine:
    root = tmp_path / "run"
    return Engine(StatusStore(root), CostLedger(root / "stage-costs.jsonl"), project, **kw)


def _output(work, tmp_path) -> dict | None:
    """INTAKE must name a worktree that exists; every other stage takes the default output."""
    if work.stage is not Stage.INTAKE:
        return None
    worktree = tmp_path / "wt" / work.task_id
    worktree.mkdir(parents=True, exist_ok=True)
    return {"branch": f"task/{work.task_id}", "worktree": str(worktree),
            "baseline_captured": True}


def _advance(eng: Engine, tmp_path, task: str, until: Stage) -> None:
    """Record successes until ``until`` is the next stage."""
    for _ in range(20):
        doc = eng.store.load_task("r1", task)
        if next(s for s in doc.pipeline
                if doc.stages[s].status is not StageStatus.COMPLETED) is until:
            return
        work = eng.next_work("r1", task)
        assert work is not None
        eng.record("r1", make_result(work, structured_output=_output(work, tmp_path)))
    raise AssertionError(f"{task} never reached {until}")


def _fail(eng: Engine, task: str, *, error: str = "boom") -> Stage:
    """Fail the current stage until the task is FAILED (the breaker trips on the second)."""
    for _ in range(10):
        work = eng.next_work("r1", task)
        assert work is not None
        eng.record("r1", make_result(work, status=ResultStatus.FAILURE, error=error))
        if _state(eng, task) is TaskState.FAILED:
            return work.stage
    raise AssertionError(f"{task} never failed")


def _finish(eng: Engine, tmp_path, task: str) -> None:
    while (work := eng.next_work("r1", task)) is not None:
        eng.record("r1", make_result(work, structured_output=_output(work, tmp_path)))
    assert _state(eng, task) is TaskState.COMPLETED


def _state(eng: Engine, task: str) -> TaskState:
    """The task's state, checked to be the same in its document and in the run's ref."""
    doc = eng.store.load_task("r1", task)
    ref = next(r for r in eng.store.load_run("r1").task_refs if r.task_id == task)
    assert ref.state is doc.state
    return doc.state


def _events(eng: Engine, type_: str) -> list[dict]:
    return [e for e in eng.store.read_events("r1") if e.get("type") == type_]


def _snapshot(eng: Engine) -> dict[str, str]:
    """Every durable document of the run (lock files aside)."""
    return {
        str(p.relative_to(eng.store.root)): p.read_text(encoding="utf-8")
        for p in sorted(eng.store.root.rglob("*"))
        if p.is_file() and ".lock" not in p.name
    }


def _claim(eng: Engine, *, pid: int = 999_999, host: str | None = None,
           claimed_at: str = "2026-12-01T00:00:00+00:00") -> None:
    def _set(run: Run) -> None:
        run.driver = RunDriver(
            host=host or socket.gethostname(), pid=pid, claimed_at=claimed_at
        )

    eng.store.update_run("r1", _set)


@pytest.fixture
def eng(tmp_path, project) -> Engine:
    """Run r1 with one full-lane task, t1."""
    engine = _engine(tmp_path, project)
    engine.create_run("r1")
    engine.add_task("r1", "t1")
    return engine


# --- what is re-opened, kept and renewed ------------------------------------------------


def test_an_intake_failure_restarts_at_intake_and_can_complete(eng, tmp_path) -> None:
    assert _fail(eng, "t1", error="leftover branch") is Stage.INTAKE
    assert eng.store.load_run("r1").state is RunState.FAILED

    out = eng.retry_task("r1", "t1", reason="deleted the branch", retried_by="craig")

    assert (out["stage"], out["run_state"], out["retry"]) == ("intake", "running", 1)
    assert _state(eng, "t1") is TaskState.PENDING
    (event,) = _events(eng, "task_retried")
    assert event["kept_commit"] is None and "kept_commit_unknown" not in event  # no branch yet
    work = eng.next_work("r1", "t1")
    assert (work.stage, work.attempt, work.reset_to) == (Stage.INTAKE, 0, None)
    eng.record("r1", make_result(work, structured_output=_output(work, tmp_path)))
    _finish(eng, tmp_path, "t1")
    assert eng.store.load_run("r1").state is RunState.COMPLETED


def test_completed_stages_and_context_survive(eng, tmp_path) -> None:
    _advance(eng, tmp_path, "t1", Stage.IMPLEMENT)
    before = eng.store.load_task("r1", "t1")
    _fail(eng, "t1")
    failed = eng.store.load_task("r1", "t1")

    eng.retry_task("r1", "t1", reason="fixed")

    after = eng.store.load_task("r1", "t1")
    for stage in (Stage.INTAKE, Stage.SCOPE):
        assert after.stages[stage] == before.stages[stage]
        assert after.stages[stage].status is StageStatus.COMPLETED
    assert after.context == failed.context
    assert after.last_checkpoint == failed.last_checkpoint
    assert after.learnings == failed.learnings  # the retry is told what went wrong
    assert after.stages[Stage.IMPLEMENT].status is StageStatus.PENDING
    work = eng.next_work("r1", "t1")
    assert (work.stage, work.attempt) == (Stage.IMPLEMENT, 0)
    assert "boom" in work.prompt


def test_the_retry_event_says_what_happened(eng, tmp_path) -> None:
    _advance(eng, tmp_path, "t1", Stage.IMPLEMENT)
    _fail(eng, "t1", error="the disk was full")
    eng.retry_task("r1", "t1", reason="freed space", retried_by="craig")
    (event,) = _events(eng, "task_retried")
    assert event["stage"] == "implement"
    assert event["failed_attempt"] == 1
    assert event["previous_error"] == "the disk was full"
    assert (event["reason"], event["retried_by"], event["retry"]) == ("freed space", "craig", 1)
    # The fake worktree is not a git repository, and the event says the commit is unknown.
    assert event["kept_commit"] is None and event["kept_commit_unknown"]
    (reopened,) = _events(eng, "run_reopened")
    assert (reopened["previous_state"], reopened["retried"]) == ("failed", "t1")


def test_the_whole_attempt_budget_is_back(tmp_path, project) -> None:
    eng = _engine(tmp_path, project, breaker_threshold=99)
    eng.create_run("r1")
    eng.add_task("r1", "t1")

    def attempts() -> list[int]:
        seen = []
        while (work := eng.next_work("r1", "t1")) is not None:
            seen.append(work.attempt)
            eng.record("r1", make_result(work, status=ResultStatus.FAILURE, error="x"))
        return seen

    assert attempts() == [0, 1, 2]
    eng.retry_task("r1", "t1", reason="again")
    assert attempts() == [0, 1, 2]


def test_the_breaker_does_not_remember_the_failure_before_the_retry(eng) -> None:
    _fail(eng, "t1", error="same")
    eng.retry_task("r1", "t1", reason="again")
    work = eng.next_work("r1", "t1")
    out = eng.record("r1", make_result(work, status=ResultStatus.FAILURE, error="same"))
    assert out["outcome"] == "stage_failed_will_retry"


def test_every_spent_budget_and_stale_hold_is_cleared(eng, tmp_path) -> None:
    _advance(eng, tmp_path, "t1", Stage.IMPLEMENT)
    _fail(eng, "t1")

    def _spend(t: Task) -> None:
        t.error_signatures = ["a", "b"]
        t.infra_resets = t.rate_limit_waits = t.salvage_count = t.base_sync_conflicts = 2
        t.test_fix_cycles = 2
        t.review_cycles = t.base_sync_cycles = 1
        t.salvage_in_place = t.test_wait_for_quiet = True
        t.not_before = "2999-01-01T00:00:00+00:00"
        t.pending_fallback_model = "claude-haiku-5-5"
        t.session_ref, t.session_provider, t.session_stage = "s", Provider.CLAUDE, Stage.SCOPE
        t.last_error = "boom"
        t.file_claim_acquired_at = "2026-12-01T00:00:00+00:00"
        t.file_contention_deferred_on = ["other"]

    old_cycle = eng.store.update_task("r1", "t1", _spend).log_cycle
    eng.retry_task("r1", "t1", reason="again")
    doc = eng.store.load_task("r1", "t1")
    assert doc.error_signatures == []
    assert (doc.infra_resets, doc.rate_limit_waits, doc.salvage_count, doc.base_sync_conflicts,
            doc.test_fix_cycles) == (0, 0, 0, 0, 0)
    assert (doc.salvage_in_place, doc.test_wait_for_quiet) == (False, False)
    assert (doc.not_before, doc.pending_fallback_model, doc.last_error) == (None, None, None)
    assert (doc.session_ref, doc.session_provider, doc.session_stage) == (None, None, None)
    assert (doc.file_claim_acquired_at, doc.file_contention_deferred_on) == (None, [])
    # History, not budget: these stay, and the log numbering still moves forward.
    assert (doc.review_cycles, doc.base_sync_cycles) == (1, 1)
    assert doc.log_cycle == old_cycle + 1


def test_a_red_test_gets_its_fix_cycles_back(eng, tmp_path) -> None:
    """A red ENGINE-lane TEST spends ``test_fix_cycles``, not attempts, so renewing attempts
    alone would fail the task again on the first red."""
    red = {"passed": False, "failures": ["t::x"], "validation_notes": "red"}

    def run_until_failed() -> int:
        cycles = 0
        while (work := eng.next_work("r1", "t1")) is not None:
            if work.stage is Stage.TEST:
                # A different failure each time, so the breaker is not what stops it.
                out = eng.record("r1", make_result(
                    work, status=ResultStatus.FAILURE, error="red",
                    structured_output={**red, "failures": [f"t::{work.review_cycle}"]}))
                cycles += out["outcome"] == "test_failed_fix_cycle"
            else:
                eng.record("r1", make_result(work, structured_output=_output(work, tmp_path)))
        assert _state(eng, "t1") is TaskState.FAILED
        return cycles

    assert run_until_failed() == 2
    eng.retry_task("r1", "t1", reason="again")
    assert run_until_failed() == 2


def test_prompt_files_of_the_failed_round_are_not_overwritten(eng, tmp_path) -> None:
    _advance(eng, tmp_path, "t1", Stage.IMPLEMENT)
    seen: set[str] = set()
    for _ in range(3):
        while (work := eng.next_work("r1", "t1")) is not None:
            name = prompt_filename(work.stage.value, work.attempt, cycle=work.review_cycle)
            assert name not in seen
            seen.add(name)
            eng.record("r1", make_result(work, status=ResultStatus.FAILURE, error="x"))
        eng.retry_task("r1", "t1", reason="again")
    assert len(seen) == 6
    on_disk = {p.name for p in eng.store.root.rglob("implement-*.prompt.txt")}
    assert seen == on_disk


def test_an_invocation_rejected_task_can_be_retried(eng) -> None:
    work = eng.next_work("r1", "t1")
    eng.record("r1", make_result(work, status=ResultStatus.INVOCATION_ERROR, error="bad flag"))
    assert _state(eng, "t1") is TaskState.FAILED
    assert eng.retry_task("r1", "t1", reason="fixed the flag")["stage"] == "intake"


def test_an_abandoned_task_can_be_retried(eng, tmp_path) -> None:
    _advance(eng, tmp_path, "t1", Stage.SCOPE)
    eng.next_work("r1", "t1")
    eng.abandon("r1", "t1", reason="killed", force=True)
    assert eng.retry_task("r1", "t1", reason="back")["stage"] == "scope"
    assert eng.next_work("r1", "t1").attempt == 0


def test_the_retry_survives_a_rebuilt_engine(eng, tmp_path, project) -> None:
    _fail(eng, "t1")
    eng.retry_task("r1", "t1", reason="again")
    fresh = _engine(tmp_path, project)
    doc = fresh.store.load_task("r1", "t1")
    assert (doc.retries, doc.retired_cycles) == (1, 1)
    _finish(fresh, tmp_path, "t1")


# --- the committed work -----------------------------------------------------------------


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args],
        cwd=cwd, check=True, capture_output=True, text=True,
    ).stdout.strip()


def _commit(worktree: Path, name: str) -> str:
    (worktree / name).write_text(name, encoding="utf-8")
    _git(worktree, "add", name)
    _git(worktree, "commit", "-qm", name)
    return _git(worktree, "rev-parse", "HEAD")


@pytest.fixture
def worktree(tmp_path) -> Path:
    main_repo = tmp_path / "main"
    main_repo.mkdir()
    _git(main_repo, "init", "-q", "-b", "main")
    _commit(main_repo, "base.txt")
    path = tmp_path / "wt" / "t1"
    _git(main_repo, "worktree", "add", "-q", str(path), "-b", "task/t1")
    return path


def _intake_with_checkpoint(eng: Engine, worktree: Path) -> None:
    work = eng.next_work("r1", "t1")
    _git(worktree, "tag", "-f", work.checkpoint_tag)
    sha = _git(worktree, "rev-parse", "HEAD")
    eng.record("r1", make_result(
        work, checkpoint={"tag": work.checkpoint_tag, "sha": sha},
        structured_output={"branch": "task/t1", "worktree": str(worktree), "base_sha": sha,
                           "baseline_captured": True}))


def test_commits_on_the_branch_survive_the_retry_and_its_own_failed_attempts(
    eng, tmp_path, worktree
) -> None:
    _intake_with_checkpoint(eng, worktree)
    _advance(eng, tmp_path, "t1", Stage.IMPLEMENT)
    _fail(eng, "t1")
    kept = _commit(worktree, "kept.txt")
    eng.retry_task("r1", "t1", reason="finish it")
    (event,) = _events(eng, "task_retried")
    assert event["kept_commit"] == kept
    assert "uncommitted_changes" not in event

    first = eng.next_work("r1", "t1")
    assert (first.attempt, first.reset_to, first.salvage_anchor) == (0, None, kept)
    _commit(worktree, "bad.txt")
    eng.record("r1", make_result(first, status=ResultStatus.FAILURE, error="new failure"))

    second = eng.next_work("r1", "t1")
    assert (second.attempt, second.reset_to) == (1, kept)
    checkpointing_transport(lambda w: RawResult({"ok": True}))(second)  # does the real reset
    assert (worktree / "kept.txt").exists()
    assert not (worktree / "bad.txt").exists()


def test_the_next_checkpoint_replaces_the_retry_anchor(eng, tmp_path, worktree) -> None:
    _intake_with_checkpoint(eng, worktree)
    _advance(eng, tmp_path, "t1", Stage.IMPLEMENT)
    _fail(eng, "t1")
    eng.retry_task("r1", "t1", reason="again")
    work = eng.next_work("r1", "t1")
    sha = _commit(worktree, "a.py")
    eng.record("r1", make_result(work, checkpoint={"tag": work.checkpoint_tag, "sha": sha}))
    doc = eng.store.load_task("r1", "t1")
    assert doc.retry_anchor is None
    assert doc.last_checkpoint["sha"] == sha
    assert eng.next_work("r1", "t1").salvage_anchor == work.checkpoint_tag


def test_uncommitted_changes_are_left_alone_and_reported(eng, tmp_path, worktree) -> None:
    _intake_with_checkpoint(eng, worktree)
    _advance(eng, tmp_path, "t1", Stage.IMPLEMENT)
    _fail(eng, "t1")
    (worktree / "wip.txt").write_text("mine", encoding="utf-8")
    eng.retry_task("r1", "t1", reason="again")
    assert _events(eng, "task_retried")[0]["uncommitted_changes"] is True
    assert eng.next_work("r1", "t1").reset_to is None
    assert (worktree / "wip.txt").exists()


# --- dependents -------------------------------------------------------------------------


def _batch(tmp_path, project, graph: dict[str, list[str]], **kw) -> Engine:
    eng = _engine(tmp_path, project, **kw)
    project.task_source.deps = graph
    eng.create_run("r1", lane=ExecutionLane.LITE)
    for task in graph:
        eng.add_task("r1", task)
    return eng


def test_every_transitive_dependent_is_unblocked(tmp_path, project) -> None:
    eng = _batch(tmp_path, project, {"a": [], "b": ["a"], "c": ["b"], "x": []})
    _fail(eng, "a")
    assert _state(eng, "c") is TaskState.CASCADE_BLOCKED
    out = eng.retry_task("r1", "a", reason="again")
    assert (out["unblocked"], out["still_blocked"]) == (["b", "c"], {})
    assert [_state(eng, t) for t in "abc"] == [TaskState.PENDING] * 3
    assert [e["task_id"] for e in _events(eng, "cascade_unblocked")] == ["b", "c"]
    # The run never finalized (x is still open), so there was nothing to re-open.
    assert _events(eng, "run_reopened") == []
    assert eng.dispatchable("r1") == ["a", "x"]  # b and c still wait their turn
    _finish(eng, tmp_path, "a")
    assert eng.dispatchable("r1") == ["b", "x"]


@pytest.mark.parametrize("order", [("a", "b"), ("b", "a")])
def test_a_dependent_of_two_failures_waits_for_both_retries(tmp_path, project, order) -> None:
    """Its ``cascade_blocked`` event names only the first failure, so the decision cannot
    rest on that event."""
    eng = _batch(tmp_path, project, {"a": [], "b": [], "c": ["a", "b"], "d": ["c"]})
    _fail(eng, "a")
    _fail(eng, "b")
    first, second = order
    out = eng.retry_task("r1", first, reason="again")
    assert (out["unblocked"], out["still_blocked"]) == ([], {"c": [second], "d": [second]})
    assert _state(eng, "c") is TaskState.CASCADE_BLOCKED
    out = eng.retry_task("r1", second, reason="again")
    assert (out["unblocked"], out["still_blocked"]) == (["c", "d"], {})


def test_release_decisions_for_every_dead_state() -> None:
    dag = Dag({"a": [], "b": [], "c": ["a", "b"], "d": ["c"], "e": ["a"]})
    blocked = {"c": TaskState.CASCADE_BLOCKED, "d": TaskState.CASCADE_BLOCKED,
               "e": TaskState.CASCADE_BLOCKED}
    for dead in (TaskState.FAILED, TaskState.CLOSED_INFEASIBLE, TaskState.SUPERSEDED):
        assert dag.release_on_retry("a", {"a": TaskState.FAILED, "b": dead, **blocked}) == (
            ["e"], {"c": ["b"], "d": ["b"]})
    for fine in (TaskState.COMPLETED, TaskState.NO_CHANGE_NEEDED, TaskState.RUNNING):
        assert dag.release_on_retry("a", {"a": TaskState.FAILED, "b": fine, **blocked}) == (
            ["c", "d", "e"], {})


def test_a_held_dependent_returns_to_its_hold(tmp_path, project) -> None:
    eng = _batch(tmp_path, project, {"a": [], "b": ["a"], "c": ["a"]})
    eng.hold_for_approval("r1", "b", "wait for the vendor")
    _fail(eng, "a")
    assert _state(eng, "b") is TaskState.CASCADE_BLOCKED
    eng.retry_task("r1", "a", reason="again")
    assert _state(eng, "b") is TaskState.BLOCKED_ON_HUMAN
    assert _state(eng, "c") is TaskState.PENDING
    eng.approve("r1", "b", approved_by="craig")
    assert _state(eng, "b") is TaskState.PENDING


def test_a_decomposition_umbrella_waits_for_its_children_again(tmp_path, project) -> None:
    eng = _batch(tmp_path, project, {"child": [], "parent": ["child"]})
    eng.store.update_task(
        "r1", "parent", lambda t: setattr(t, "decomposition_children", ["child"]))
    _fail(eng, "child")
    eng.retry_task("r1", "child", reason="again")
    assert _state(eng, "parent") is TaskState.BLOCKED
    _finish(eng, tmp_path, "child")
    assert _state(eng, "parent") is TaskState.COMPLETED


# --- refusals ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "state", [s for s in TaskState if s not in (TaskState.FAILED, TaskState.CASCADE_BLOCKED)]
)
def test_a_task_that_is_not_failed_is_refused(eng, state) -> None:
    eng.store.update_task("r1", "t1", lambda t: setattr(t, "state", state))
    eng._set_ref_state("r1", "t1", state)
    before = _snapshot(eng)
    with pytest.raises(ContractError, match=f"is not failed .state {state.value}"):
        eng.retry_task("r1", "t1", reason="x")
    assert _snapshot(eng) == before


def test_a_blocked_dependent_is_refused_and_names_the_failed_tasks(tmp_path, project) -> None:
    eng = _batch(tmp_path, project, {"a": [], "z": [], "b": ["a", "z"], "c": ["b"]})
    _fail(eng, "a")
    _fail(eng, "z")
    before = _snapshot(eng)
    with pytest.raises(ContractError, match="blocked by a, z, so retry that instead"):
        eng.retry_task("r1", "c", reason="x")
    assert _snapshot(eng) == before


def test_an_unknown_task_is_refused(eng) -> None:
    with pytest.raises(ContractError, match="not registered"):
        eng.retry_task("r1", "nope", reason="x")


def test_a_retired_run_is_refused(tmp_path, project) -> None:
    eng = _batch(tmp_path, project, {"a": [], "b": []})
    _fail(eng, "a")
    eng.retire("r1", reason="rebuilt", retired_by="craig")
    before = _snapshot(eng)
    with pytest.raises(ContractError, match="retired as superseded"):
        eng.retry_task("r1", "a", reason="x")
    assert _snapshot(eng) == before


def test_a_missing_worktree_is_refused_until_restored(eng, tmp_path) -> None:
    _advance(eng, tmp_path, "t1", Stage.IMPLEMENT)
    _fail(eng, "t1")
    path = tmp_path / "wt" / "t1"
    path.rmdir()
    before = _snapshot(eng)
    with pytest.raises(ContractError, match="git worktree add .*wt/t1 task/t1"):
        eng.retry_task("r1", "t1", reason="x")
    assert _snapshot(eng) == before
    path.mkdir()
    assert eng.retry_task("r1", "t1", reason="x")["stage"] == "implement"


def test_a_live_driver_is_refused_and_a_dead_one_is_not(eng) -> None:
    _fail(eng, "t1")
    _claim(eng)
    before = _snapshot(eng)
    with pytest.raises(ContractError, match="still has a driver .pid 999999"):
        eng.retry_task("r1", "t1", reason="x", alive=lambda pid: True)
    assert _snapshot(eng) == before
    assert eng.retry_task("r1", "t1", reason="x", alive=lambda pid: False)["retry"] == 1


def test_a_driver_on_another_machine_is_refused(eng) -> None:
    _fail(eng, "t1")
    _claim(eng, host="some-other-machine")
    before = _snapshot(eng)
    with pytest.raises(ContractError, match="foreign_host"):
        eng.retry_task("r1", "t1", reason="x", alive=lambda pid: False)
    assert _snapshot(eng) == before


@pytest.mark.parametrize("host", [None, "some-other-machine"])
def test_a_driver_that_logged_its_exit_no_longer_owns_the_run(eng, host) -> None:
    """Its process can outlive its run: a queue driver goes on to the next one."""
    _fail(eng, "t1")
    _claim(eng, host=host)
    log = DriverLog(eng.store.root, "r1")
    log.start(settings={})
    with pytest.raises(ContractError, match="still has a driver"):
        eng.retry_task("r1", "t1", reason="x", alive=lambda pid: True)
    log.exit("nothing_dispatchable")
    assert eng.retry_task("r1", "t1", reason="x", alive=lambda pid: True)["retry"] == 1


def test_an_earlier_drivers_exit_does_not_excuse_a_new_claim(eng) -> None:
    """A driver claims the run before it logs its start, so in between the log still ends
    with the previous driver's exit."""
    _fail(eng, "t1")
    log = DriverLog(eng.store.root, "r1")
    log.start(settings={})
    log.exit("nothing_dispatchable")
    _claim(eng, claimed_at="2999-01-01T00:00:00+00:00")
    with pytest.raises(ContractError, match="still has a driver"):
        eng.retry_task("r1", "t1", reason="x", alive=lambda pid: True)


# --- a crash halfway --------------------------------------------------------------------


@pytest.mark.parametrize("survives", [0, 1, 2])
def test_running_the_command_again_repairs_an_interrupted_retry(
    tmp_path, project, monkeypatch, survives
) -> None:
    """Die after the run document and ``survives`` of the task documents were written."""
    eng = _batch(tmp_path, project, {"a": [], "b": ["a"], "c": ["b"]})
    _fail(eng, "a")
    assert eng.store.load_run("r1").state is RunState.FAILED
    real, written = eng.store.commit_task_events, []

    def dying(run_id, task_id, *args):
        if len(written) == survives:
            raise OSError("killed")
        written.append(task_id)
        return real(run_id, task_id, *args)

    monkeypatch.setattr(eng.store, "commit_task_events", dying)
    with pytest.raises(OSError, match="killed"):
        eng.retry_task("r1", "a", reason="again")
    assert written == ["b", "c"][:survives]
    monkeypatch.setattr(eng.store, "commit_task_events", real)
    assert eng.store.load_task("r1", "a").state is TaskState.FAILED  # so it can be run again

    eng.retry_task("r1", "a", reason="again")

    assert [_state(eng, t) for t in "abc"] == [TaskState.PENDING] * 3
    assert eng.store.load_task("r1", "a").retries == 1
    assert eng.store.load_run("r1").state is RunState.RUNNING
    assert len(_events(eng, "run_reopened")) == 1
    assert sorted(e["task_id"] for e in _events(eng, "cascade_unblocked")) == ["b", "c"]
    for task in "abc":
        _finish(eng, tmp_path, task)


# --- finalize runs again ----------------------------------------------------------------


class _GateProject(FakeProject):
    """Real task branches in a real repository, so the integration gate composes them."""

    def __init__(self, repo: Path, test_command: str = "true") -> None:
        super().__init__()
        self.repo_root = str(repo)
        self.test_command = test_command

    def install_cmd(self):
        return ["true"]

    def test_unit_cmd(self, files=None):
        return ["sh", "-c", self.test_command]

    def test_e2e_cmd(self, files=None):
        return ["true"]

    test_shell_cmd = test_e2e_cmd

    def typecheck_cmd(self):
        return ["true"]


@pytest.fixture
def repo(tmp_path) -> Path:
    path = tmp_path / "repo"
    path.mkdir()
    _git(path, "init", "-q", "-b", "main")
    _commit(path, "base.txt")
    for task in ("a", "b", "c", "d"):
        _git(path, "checkout", "-q", "-b", f"task/{task}", "main")
        _commit(path, f"{task}.txt")
    _git(path, "checkout", "-q", "main")
    return path


class _Runner:
    """A scheduler lane that fails every stage of the tasks in ``failing``."""

    def __init__(self, tmp_path, *failing: str) -> None:
        self.tmp_path = tmp_path
        self.failing = set(failing)

    def __call__(self, items):
        return [
            make_result(w, status=ResultStatus.FAILURE, error="boom")
            if w.task_id in self.failing
            else make_result(w, structured_output=_output(w, self.tmp_path))
            for w in items
        ]


def _gate_artifact(eng: Engine) -> dict:
    return json.loads((eng.store.root / "batch-integration-gate.json").read_text("utf-8"))


def test_a_finalized_run_is_retried_to_completion(tmp_path, repo) -> None:
    project = _GateProject(repo)
    eng = _batch(tmp_path, project, {"a": [], "b": [], "c": [], "d": ["c"]})
    runner = _Runner(tmp_path, "c")
    Scheduler(eng).run("r1", runner)
    assert eng.store.load_run("r1").state is RunState.FAILED
    assert [b["task_id"] for b in _gate_artifact(eng)["branches"]] == ["a", "b"]
    assert "`c`" in (eng.store.root / "retrospective.md").read_text("utf-8")
    notes = [n["task_id"] for n in project.task_source.notes]
    assert sorted(notes) == ["a", "b"]

    eng.retry_task("r1", "c", reason="fixed")
    runner.failing.clear()
    Scheduler(eng).run("r1", runner)

    assert eng.store.load_run("r1").state is RunState.COMPLETED
    assert [b["task_id"] for b in _gate_artifact(eng)["branches"]] == ["a", "b", "c", "d"]
    assert len(_events(eng, "batch_integration_gate_ran")) == 2
    assert [e["state"] for e in _events(eng, "run_finalized")] == ["failed", "completed"]
    assert [e["run_state"] for e in _events(eng, "retrospective_emitted")] == [
        "failed", "completed"]
    retro = (eng.store.root / "retrospective.md").read_text("utf-8")
    assert "Run state: **completed** — 4 completed · 0 failed · 0 cascade-blocked" in retro
    alerts = [e for e in _events(eng, "notification") if e.get("kind") == "run_finalized"]
    assert len(alerts) == 2
    # The siblings' completion steps happened once; the retried pair now has its own.
    assert sorted(n["task_id"] for n in project.task_source.notes) == ["a", "b", "c", "d"]
    assert sorted(t for t, _ in project.task_source.completed) == ["a", "b", "c", "d"]


def test_the_gate_still_runs_only_once_when_nothing_is_retried_again(tmp_path, repo) -> None:
    eng = _batch(tmp_path, _GateProject(repo), {"a": [], "b": [], "c": []})
    runner = _Runner(tmp_path, "c")
    Scheduler(eng).run("r1", runner)
    assert eng.batch_integration_gate("r1")["deduped"] is True
    eng.retry_task("r1", "c", reason="fixed")
    runner.failing.clear()
    Scheduler(eng).run("r1", runner)
    assert eng.batch_integration_gate("r1")["deduped"] is True
    eng._maybe_finalize_run("r1")
    assert len(_events(eng, "batch_integration_gate_ran")) == 2
    assert len(_events(eng, "retrospective_emitted")) == 2


def test_each_retry_gets_its_own_finalize(tmp_path, repo) -> None:
    eng = _batch(tmp_path, _GateProject(repo), {"a": [], "b": [], "c": []})
    runner = _Runner(tmp_path, "c")
    Scheduler(eng).run("r1", runner)
    for _ in range(2):  # the first retry fails again and finalizes the run again
        eng.retry_task("r1", "c", reason="again")
        Scheduler(eng).run("r1", runner)
        runner.failing.clear()
    assert [e["state"] for e in _events(eng, "run_finalized")] == [
        "failed", "failed", "completed"]
    assert len(_events(eng, "batch_integration_gate_ran")) == 3
    assert len(_events(eng, "retrospective_emitted")) == 3
    assert [b["task_id"] for b in _gate_artifact(eng)["branches"]] == ["a", "b", "c"]


def test_a_paused_run_stays_paused_and_its_old_gate_receipt_does_not_count(
    tmp_path, repo
) -> None:
    """The batch breaker can pause a run right after it finalized, so the retry re-opens
    nothing. The receipt from before it is out of date all the same."""
    eng = _batch(tmp_path, _GateProject(repo), {"a": [], "b": [], "c": []})
    runner = _Runner(tmp_path, "c")
    Scheduler(eng).run("r1", runner)
    eng.pause_run("r1", "batch circuit breaker")
    assert eng.retry_task("r1", "c", reason="fixed")["run_state"] == "paused"
    assert _events(eng, "run_reopened") == []
    assert eng.dispatchable("r1") == []
    eng.unpause_run("r1")
    runner.failing.clear()
    Scheduler(eng).run("r1", runner)
    assert eng.store.load_run("r1").state is RunState.COMPLETED
    assert [b["task_id"] for b in _gate_artifact(eng)["branches"]] == ["a", "b", "c"]


def test_a_gate_red_for_the_same_reason_keeps_its_bug(tmp_path, repo) -> None:
    project = _GateProject(repo, "test ! -f a.txt || test ! -f b.txt")
    eng = _batch(tmp_path, project, {"a": [], "b": [], "c": []})
    runner = _Runner(tmp_path, "c")
    Scheduler(eng).run("r1", runner)
    (bug,) = project.task_source.followups
    assert bug["idempotency_key"] == "batch-integration-gate-fix:r1"  # unchanged by #698

    eng.retry_task("r1", "c", reason="fixed")
    runner.failing.clear()
    Scheduler(eng).run("r1", runner)

    assert _gate_artifact(eng)["green"] is False
    assert _gate_artifact(eng)["filed"] == bug["ref"]
    assert project.task_source.followups == [bug]
    (reused,) = _events(eng, "batch_integration_gate_fix_reused")
    assert (reused["ref"], reused["retry_round"]) == (bug["ref"], 1)


def test_a_gate_red_for_a_new_reason_files_its_own_bug(tmp_path, repo) -> None:
    project = _GateProject(repo, "test ! -f a.txt || test ! -f b.txt")
    eng = _batch(tmp_path, project, {"a": [], "b": [], "c": []})
    runner = _Runner(tmp_path, "c")
    Scheduler(eng).run("r1", runner)
    eng.retry_task("r1", "c", reason="fixed")
    project.test_command = "true"
    project.typecheck_cmd = lambda: ["false"]
    runner.failing.clear()
    Scheduler(eng).run("r1", runner)
    first, second = project.task_source.followups
    assert second["idempotency_key"] == "batch-integration-gate-fix:r1:retry1"
    assert _gate_artifact(eng)["filed"] == second["ref"] != first["ref"]


# --- other records the failure left behind ----------------------------------------------


def test_the_file_claim_must_be_won_again(tmp_path, project) -> None:
    """While the task was failed, another one took the file they both declared."""
    eng = _engine(tmp_path, project)
    eng.create_run("r1")
    for task in ("a", "b"):
        eng.add_task("r1", task)
        _advance(eng, tmp_path, task, Stage.SCOPE)
        eng.record("r1", make_result(eng.next_work("r1", task), structured_output={
            "feasible": True, "plan": ["x"], "files": ["shared.py"]}))
    assert eng.dispatchable("r1") == ["a"]
    _fail(eng, "a")
    assert eng.dispatchable("r1") == ["b"]
    eng.retry_task("r1", "a", reason="again")
    assert eng.dispatchable("r1") == ["b"]
    assert eng.next_work("r1", "a") is None
    _finish(eng, tmp_path, "b")
    assert eng.dispatchable("r1") == ["a"]


class _PortProject(FakeProject):
    needs_ports = True
    port_range = (42300, 42399)
    port_block_size = 10

    def __init__(self, registry: Path) -> None:
        super().__init__()
        self.port_registry_path = str(registry)


def _failed_with_ports(tmp_path) -> tuple[Engine, _PortProject]:
    project = _PortProject(tmp_path / "ports.json")
    eng = _engine(tmp_path, project)
    eng.create_run("r1")
    eng.add_task("r1", "t1")
    base = registry_for_project(project).allocate("r1", "t1")
    work = eng.next_work("r1", "t1")
    eng.record("r1", make_result(work, structured_output={
        **_output(work, tmp_path), "port_base": base, "port_count": 10}))
    _fail(eng, "t1")
    assert registry_for_project(project).allocation_for("r1", "t1") is None
    return eng, project


def test_the_dispatch_after_a_retry_reserves_new_ports(tmp_path) -> None:
    eng, project = _failed_with_ports(tmp_path)
    # Another task took the block the failure released.
    taken = registry_for_project(project).allocate("r2", "other")
    eng.retry_task("r1", "t1", reason="again")
    assert "port_base" not in eng.store.load_task("r1", "t1").context
    assert registry_for_project(project).allocation_for("r1", "t1") is None  # not yet

    work = eng.next_work("r1", "t1")

    held = registry_for_project(project).allocation_for("r1", "t1")
    assert held.base != taken and held.pid == os.getpid()
    assert work.env[ENV_PORT_BASE] == str(held.base)
    context = eng.store.load_task("r1", "t1").context
    assert (context["port_base"], context["port_count"]) == (held.base, 10)
    assert [e["port_base"] for e in _events(eng, "ports_allocated")][-1] == held.base
    count = len(_events(eng, "ports_allocated"))
    eng.record("r1", make_result(work))
    assert eng.next_work("r1", "t1").env[ENV_PORT_BASE] == str(held.base)
    assert len(_events(eng, "ports_allocated")) == count  # reserved once


def test_no_free_ports_is_reported_and_does_not_stop_the_dispatch(tmp_path) -> None:
    eng, project = _failed_with_ports(tmp_path)
    eng.retry_task("r1", "t1", reason="again")
    project.port_range = (42300, 42305)  # too small for one block
    work = eng.next_work("r1", "t1")
    assert work is not None and work.env is None
    (event,) = _events(eng, "ports_allocation_failed")
    assert event["level"] == "warning" and "no free port block" in event["error"]


def test_the_learnings_outcome_follows_the_task(eng, tmp_path) -> None:
    _fail(eng, "t1", error="the branch was left over")
    path = resolve_kb_path(eng.store.root)
    rows = [e for e in read_entries(path) if e.get("task_outcome")]
    assert rows and {e["task_outcome"] for e in rows} == {"failed"}
    # A row of another run and one of another task must keep the outcome they have.
    others = [{**rows[0], "id": "other-run", "run_id": "r0", "text": "one"},
              {**rows[0], "id": "other-task", "task_id": "t9", "text": "two"}]
    with path.open("a", encoding="utf-8") as fh:
        fh.writelines(json.dumps(o) + "\n" for o in others)
    eng.retry_task("r1", "t1", reason="again")
    _finish(eng, tmp_path, "t1")
    after = {e["id"]: e.get("task_outcome") for e in read_entries(path)}
    assert {after[e["id"]] for e in rows} == {"completed"}
    assert (after["other-run"], after["other-task"]) == ("failed", "failed")
    (event,) = _events(eng, "learnings_outcome_amended")
    assert (event["count"], event["task_outcome"]) == (len(rows), "completed")


def test_a_second_failure_lists_each_blocked_dependent_once(tmp_path, project) -> None:
    eng = _batch(tmp_path, project, {"a": [], "b": ["a"], "c": ["a"]})
    _fail(eng, "a")
    eng.retry_task("r1", "a", reason="again")
    _fail(eng, "a")
    (report,) = eng.retrospective("r1")["failed_tasks"]
    assert report["blocked_dependents"] == ["b", "c"]


def test_the_events_and_progress_read_as_sentences(tmp_path, project) -> None:
    eng = _batch(tmp_path, project, {"a": [], "b": ["a"]})
    _fail(eng, "a")
    eng.retry_task("r1", "a", reason="fixed the disk")
    said = {t: event_sentence(_events(eng, t)[0])
            for t in ("run_reopened", "task_retried", "cascade_unblocked")}
    assert said == {
        "run_reopened": "run re-opened to retry a (was failed)",
        "task_retried": "a: re-opened at INTAKE with a fresh retry budget (fixed the disk)",
        "cascade_unblocked": "b: no longer blocked, because a is being retried",
    }
    assert "1 retry(s) after the task failed" in render_progress(
        eng.store.load_task("r1", "a"))


# --- CLI --------------------------------------------------------------------------------


def _cli(eng: Engine, *args: str) -> int:
    return main(["--root", str(eng.store.root), "--run", "r1",
                 "--project", "tests.fakeproject", *args])


def test_cli_retry(eng, capsys) -> None:
    _fail(eng, "t1")
    assert _cli(eng, "retry", "--task", "t1", "--reason", "fixed", "--by", "craig") == 0
    out = json.loads(capsys.readouterr().out)
    assert (out["ok"], out["task_id"], out["stage"]) == (True, "t1", "intake")
    assert out["next"].startswith("re-run the command that drives this run")
    (event,) = _events(eng, "task_retried")
    assert (event["reason"], event["retried_by"]) == ("fixed", "craig")


@pytest.mark.parametrize(
    ("state", "command"),
    [(RunState.PAUSED, "unpause"), (RunState.PARKED, "resume-supervisor")],
)
def test_cli_retry_names_the_command_that_releases_the_run(eng, capsys, state, command) -> None:
    _fail(eng, "t1")
    eng.store.update_run("r1", lambda r: setattr(r, "state", state))
    assert _cli(eng, "retry", "--task", "t1", "--reason", "fixed") == 0
    assert f"orchestrator --run r1 {command}`" in json.loads(capsys.readouterr().out)["next"]
    assert eng.store.load_run("r1").state is state


def test_cli_retry_refusal_exits_nonzero(eng, capsys) -> None:
    assert _cli(eng, "retry", "--task", "t1", "--reason", "x") == 1
    out = json.loads(capsys.readouterr().out)
    assert out["ok"] is False and "is not failed" in out["error"]
