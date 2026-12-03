"""#671: a base merged in before DELIVER is measured, so a task is not charged for what is
already red on it.

INTAKE's baselines describe the base the task started from. The pre-DELIVER sync (#585) merges
a newer trunk, and a lint error or red test there used to cost every open task a fix cycle.
These tests use real git repos and the real TEST runner. A file in the checkout stands for a
result: ``x.bad`` is a failing test, ``x.flaky`` a test that fails only in a full run, and each
line of ``x.lint`` one lint finding.
"""

from __future__ import annotations

import shlex
import subprocess
from dataclasses import replace
from pathlib import Path

import pytest

from adapters.execution import deterministic_deliver, deterministic_setup
from adapters.execution.deterministic_setup import DeterministicSetupRunner
from adapters.execution.test_verdict import verify_test_verdict
from adapters.execution.transport import RawResult, to_stage_result
from orchestrator.failure_classifier import Failure
from orchestrator.policy_gate import gate_output_fields, union_baselines
from orchestrator.schemas.enums import (
    ExecutionLane,
    ExecutionMode,
    Provider,
    ResultStatus,
    Stage,
)
from orchestrator.schemas.status import BaselineRefreshRequest, Task
from orchestrator.schemas.work import BaselineRefresh, LanePolicy, RefreshedHalf
from orchestrator.state_machine import _MAX_BASELINE_LINT, _MAX_LIST, _absorb_baseline_refresh
from tests import test_base_sync as sync
from tests.conftest import REVIEW_PROOF, FakeProject, make_result

repos = sync.repos
_git, _commit = sync._git, sync._commit


class _Classifier:
    def classify(self, test_output: str) -> list[Failure]:
        return [Failure(test=line.split(" ", 1)[1], kind="unit")
                for line in test_output.splitlines() if line.startswith("FAILED ")]


class _Project(FakeProject):
    """``log`` gets one ``<kind> <directory>`` line per command that ran."""

    def __init__(self, log: Path) -> None:
        super().__init__()
        self._classifier = _Classifier()
        self.log = log

    def _sh(self, kind: str, body: str) -> list[str]:
        return ["sh", "-c", f'echo "{kind} $(pwd -P)" >> {shlex.quote(str(self.log))}; '
                            f"rc=0; {body}; exit $rc"]

    def install_cmd(self):
        return ["true"]

    def test_unit_cmd(self, files=None):
        kind = "rerun" if files else "suite"
        names = " ".join(shlex.quote(f) for f in files if f.endswith(".bad")) if files \
            else "*.bad *.flaky"
        return self._sh(kind, f'for f in {names}; do [ -e "$f" ] && '
                              '{ echo "FAILED $f"; rc=1; }; done')

    def test_e2e_cmd(self, files=None):
        return ["true"]

    test_shell_cmd = test_e2e_cmd

    def typecheck_cmd(self, kind="lint"):
        return self._sh(kind, 'for f in *.lint; do [ -e "$f" ] && while read -r m; do '
                                'echo "$f:1:1: $m"; rc=1; done < "$f"; done')

    def review_findings(self, *, worktree=None):
        # Logged apart from "lint", which counts what the baseline refresh ran.
        proc = subprocess.run(self.typecheck_cmd("gate"), cwd=worktree, capture_output=True, text=True)
        if proc.returncode == 0:
            return []
        return [{"description": "lint gate is RED", "severity": "critical", "blocking": True,
                 **gate_output_fields("lint", proc)}]

    def ran(self, kind: str, *, outside: Path | None = None) -> list[str]:
        lines = self.log.read_text().splitlines() if self.log.exists() else []
        dirs = [line.split(" ", 1)[1] for line in lines if line.startswith(f"{kind} ")]
        return [d for d in dirs if outside is None or Path(d) != outside.resolve()]


@pytest.fixture
def proj(tmp_path) -> _Project:
    return _Project(tmp_path / "commands.log")


def _trunk(seed: Path, **files: str) -> str:
    """Push one commit to trunk. ``old_lint="E1 x"`` writes ``old.lint``."""
    for name, text in files.items():
        (seed / name.replace("_", ".")).write_text(text + "\n" if text else "")
    _git(seed, "add", "-A")
    _git(seed, "commit", "-q", "-m", "trunk moved")
    _git(seed, "push", "-q", "origin", "main")
    return _git(seed, "rev-parse", "HEAD")


def _synced(tmp_path, proj, repos, lane=ExecutionLane.FULL, docs_only=False, **trunk: str):
    """A task whose trunk gained ``trunk`` after INTAKE: ``(engine, the stage after the sync)``."""
    seed, work, base = repos
    if not docs_only:  # the fixture's own change is a .txt file, which skips the suite
        _commit(work, "own.py", "x = 1\n", "own code")
    eng = sync._engine(tmp_path, proj)
    sync._start(eng, work, base, lane=lane)
    if lane is ExecutionLane.MICRO:
        eng.record("r1", make_result(eng.next_work("r1", "t1")))
    else:
        sync._past_test(eng)
    _trunk(seed, **trunk)
    return eng, eng.next_work("r1", "t1")


def _run(proj, w, **kw):
    return DeterministicSetupRunner(proj, **kw).dispatch(w)


def _events(eng, kind: str) -> list[dict]:
    return [e for e in eng.store.read_events("r1") if e["type"] == kind]


def _task(eng) -> Task:
    return eng.store.load_task("r1", "t1")


def _review(eng) -> dict:
    """Record DELIVER, then an approving REVIEW, and return the engine's verdict."""
    w = eng.next_work("r1", "t1")
    assert w.stage is Stage.DELIVER
    eng.record("r1", make_result(w))
    w = eng.next_work("r1", "t1")
    assert w.stage is Stage.REVIEW
    return eng.record("r1", make_result(
        w, structured_output={"approved": True, "issues": [], **REVIEW_PROOF}))


# --- lint ---------------------------------------------------------------------------------


def test_a_lint_error_from_the_synced_base_does_not_block_review(tmp_path, proj, repos) -> None:
    eng, w = _synced(tmp_path, proj, repos, old_lint="F841 unused lambda")
    assert w.stage is Stage.TEST
    eng.record("r1", _run(proj, w))

    assert _task(eng).baseline_lint == ["old.lint: F841 unused lambda"]
    assert _task(eng).baseline_refresh is None
    [event] = _events(eng, "baseline_refreshed")
    assert event["lint"] == "measured" and event["tests"] == "not_needed"
    assert event["lint_added"] == 1 and event["base_sha"] == _git(repos[0], "rev-parse", "HEAD")

    assert _review(eng)["outcome"] == "task_completed"
    review = _task(eng).stages[Stage.REVIEW].output
    assert review["approved"] is True and not review["issues"]
    [note] = [n for n in review["non_blocking"] if "already at base" in n["title"]]
    assert "F841" in note["detail"] and note["disposition"] == "drop"


def test_an_error_the_task_added_still_blocks_after_the_refresh(tmp_path, proj, repos) -> None:
    eng, w = _synced(tmp_path, proj, repos, old_lint="F841 unused lambda")
    _commit(repos[1], "own.lint", "E722 bare except\n", "own error")
    assert eng.record("r1", _run(proj, w))["outcome"] == "policy_gate_fix_cycle"
    learning = _task(eng).learning_texts[-1]
    assert "E722" in learning and "F841" not in learning


def test_a_second_copy_of_an_error_known_at_both_bases_still_blocks(
    tmp_path, proj, repos
) -> None:
    """INTAKE and the new base both report the same error. The task adds one more of it."""
    seed, work, _ = repos
    _trunk(seed, old_lint="E1 x")
    _git(work, "pull", "-q", "--no-rebase", "--no-edit", "origin", "main")
    eng = sync._engine(tmp_path, proj)
    eng.create_run("r1", ExecutionLane.FULL)
    eng.add_task("r1", "t1")
    eng.record("r1", make_result(eng.next_work("r1", "t1"), structured_output={
        "branch": "task/t1", "worktree": str(work), "base_sha": _git(seed, "rev-parse", "HEAD"),
        "baseline_captured": True, "baseline_lint": ["old.lint: E1 x"],
    }))
    sync._past_test(eng)
    _commit(work, "old.lint", "E1 x\nE1 x\n", "own copy")
    _trunk(seed, c_txt="c")
    out = eng.record("r1", _run(proj, eng.next_work("r1", "t1")))

    assert _events(eng, "baseline_refreshed")[0]["lint"] == "measured"
    assert _task(eng).baseline_lint == ["old.lint: E1 x"]
    assert out["outcome"] == "policy_gate_fix_cycle"


def test_a_task_without_a_test_stage_is_refreshed_by_deliver(
    tmp_path, proj, repos, monkeypatch
) -> None:
    monkeypatch.setattr(deterministic_deliver.DeterministicDeliverRunner, "dispatch",
                        lambda self, work: make_result(work))
    eng, w = _synced(tmp_path, proj, repos, lane=ExecutionLane.MICRO, old_lint="F841 unused")
    assert w.stage is Stage.DELIVER and w.context["baseline_refresh"]["tests_due"] is False
    eng.record("r1", _run(proj, w))
    assert _task(eng).baseline_lint == ["old.lint: F841 unused"]
    assert _task(eng).baseline_refresh is None
    assert proj.ran("suite") == []
    assert not _events(eng, "baseline_refresh_failed")


def test_a_docs_only_task_still_gets_the_lint_half(tmp_path, proj, repos) -> None:
    eng, w = _synced(tmp_path, proj, repos, docs_only=True, old_lint="F841 unused", old_bad="")
    result = _run(proj, w)
    assert result.structured_output["skipped"] == "docs-only"
    eng.record("r1", result)
    assert _task(eng).baseline_lint == ["old.lint: F841 unused"]
    assert proj.ran("suite") == []


# --- tests --------------------------------------------------------------------------------


def test_a_test_red_on_the_synced_base_does_not_fail_the_task(tmp_path, proj, repos) -> None:
    eng, w = _synced(tmp_path, proj, repos, old_bad="")
    result = _run(proj, w)
    assert result.status is ResultStatus.SUCCESS
    eng.record("r1", result)
    assert _task(eng).context["baseline_failures"] == ["old.bad"]
    assert _task(eng).baseline_refresh is None
    [event] = _events(eng, "baseline_refreshed")
    assert event["tests"] == "measured" and event["failures_added"] == 1
    assert eng.next_work("r1", "t1").stage is Stage.DELIVER
    # The merged tree ran once, and the base once in a checkout that is gone again.
    assert len(proj.ran("suite")) == 2
    [scratch] = proj.ran("suite", outside=repos[1])
    assert not Path(scratch).exists()
    assert _git(repos[1], "worktree", "list", "--porcelain").count("worktree ") == 1


def test_only_the_tasks_own_failure_is_caused_and_the_base_is_still_recorded(
    tmp_path, proj, repos
) -> None:
    _commit(repos[1], "own.bad", "", "own red test")
    eng, w = _synced(tmp_path, proj, repos, old_bad="")
    result = _run(proj, w)
    assert result.status is ResultStatus.FAILURE
    assert result.structured_output["failures"] == ["own.bad"]
    # The stage failed, and the fix cycle it opens must still know about the base.
    assert eng.record("r1", result)["outcome"] == "test_failed_fix_cycle"
    assert _task(eng).context["baseline_failures"] == ["old.bad"]
    assert _task(eng).baseline_refresh is None


def test_a_test_flaky_on_the_synced_base_is_recorded_as_flaky(tmp_path, proj, repos) -> None:
    _commit(repos[1], "own.bad", "", "own red test")
    eng, w = _synced(tmp_path, proj, repos, old_flaky="")
    result = _run(proj, w)
    assert result.structured_output["failures"] == ["own.bad"]
    assert result.structured_output["flaky_failures"] == ["old.flaky"]
    [notice] = [n for n in result.execution_notices
                if n["notice"] == "test_flaky_failures_cleared"]
    assert notice["reason"] == "known_flaky_at_base"
    eng.record("r1", result)
    assert _task(eng).context["baseline_flaky"] == ["old.flaky"]
    assert "baseline_failures" not in _task(eng).context


def test_a_flaky_test_beside_a_red_base_test_is_cleared_by_the_first_rerun(
    tmp_path, proj, repos
) -> None:
    """The re-run failed only on the base's red test, which was not known yet."""
    _commit(repos[1], "own.flaky", "", "own flaky test")
    _, w = _synced(tmp_path, proj, repos, old_bad="")
    result = _run(proj, w)
    assert result.status is ResultStatus.SUCCESS
    assert result.structured_output["flaky_failures"] == ["own.flaky"]
    assert len(proj.ran("rerun")) == 2  # one on the merged tree, one on the base


def test_nothing_red_means_no_checkout_and_no_second_suite(
    tmp_path, proj, repos, monkeypatch
) -> None:
    def refuse(*_a, **_kw):
        raise AssertionError("no checkout is needed")

    monkeypatch.setattr("adapters.execution.baseline_refresh.scratch_checkout", refuse)
    eng, w = _synced(tmp_path, proj, repos, c_txt="c")
    eng.record("r1", _run(proj, w))
    [event] = _events(eng, "baseline_refreshed")
    assert event["lint"] == event["tests"] == "not_needed"
    assert len(proj.ran("suite")) == len(proj.ran("lint")) == 1
    assert _task(eng).baseline_refresh is None


def test_a_green_impacted_run_leaves_the_test_half_due(tmp_path, proj, repos) -> None:
    proj.impacted_tests = lambda changed: ["a.bad"]
    eng, w = _synced(tmp_path, proj, repos, old_bad="")
    result = _run(proj, w)
    assert result.structured_output["test_scope"] == "impacted"
    eng.record("r1", result)
    due = _task(eng).baseline_refresh
    assert due is not None and due.tests_due and not due.lint_due
    assert not _events(eng, "baseline_refresh_failed")


def test_the_base_suite_takes_a_machine_slot_and_is_shared(
    tmp_path, proj, repos, monkeypatch
) -> None:
    """With the default limit of one, a nested slot would hang here."""
    taken: list[str] = []
    real = deterministic_setup.suite_slot

    def spy(limit, user, **kw):
        taken.append(f"{limit} {kw['command']} {user.stage}")
        return real(limit, user, **kw)

    monkeypatch.setattr(deterministic_setup, "suite_slot", spy)
    _, w = _synced(tmp_path, proj, repos, old_bad="", old_lint="E1 x")
    cache = tmp_path / "run"
    first = _run(proj, w, baseline_cache_dir=cache)
    assert taken == ["1 baseline test"]
    second = _run(proj, w.model_copy(update={"task_id": "t2"}), baseline_cache_dir=cache)
    assert second.baseline_refresh == first.baseline_refresh
    assert second.baseline_refresh.failures == ("old.bad",)
    assert len(proj.ran("suite", outside=repos[1])) == 1
    assert len(proj.ran("lint", outside=repos[1])) == 1


def test_a_stopped_driver_ends_the_base_run(tmp_path, proj, repos, monkeypatch) -> None:
    from orchestrator.host_slots import SuiteSlotCancelled

    def cancelled(*_a, **_kw):
        raise SuiteSlotCancelled("driver stopped")

    _, w = _synced(tmp_path, proj, repos, old_bad="")
    monkeypatch.setattr(deterministic_setup, "suite_slot", cancelled)
    result = _run(proj, w)
    assert result.status is ResultStatus.FAILURE and "driver stopped" in result.error
    assert result.baseline_refresh.tests.outcome == "not_measured"


# --- the base cannot be measured -----------------------------------------------------------


class _ScratchInstallFails(_Project):
    def install_cmd(self):
        return ["sh", "-c", "exit 3"]


def test_an_unusable_checkout_warns_and_keeps_the_old_baseline(tmp_path, repos) -> None:
    proj = _ScratchInstallFails(tmp_path / "commands.log")
    eng, w = _synced(tmp_path, proj, repos, old_lint="F841 unused", old_bad="")
    result = _run(proj, w)
    assert result.structured_output["failures"] == ["old.bad"]  # charged, as before #671
    eng.record("r1", result)
    failed = {e["half"]: e for e in _events(eng, "baseline_refresh_failed")}
    assert set(failed) == {"lint", "tests"}
    for event in failed.values():
        assert event["level"] == "warning" and "install failed (rc=3)" in event["reason"]
    task = _task(eng)
    assert task.baseline_lint == [] and "baseline_failures" not in task.context
    assert task.baseline_refresh.lint_due and task.baseline_refresh.tests_due  # tried again
    assert not _events(eng, "baseline_refreshed")


def test_an_unmeasurable_lint_leg_does_not_fail_a_green_test_stage(tmp_path, repos) -> None:
    proj = _ScratchInstallFails(tmp_path / "commands.log")
    eng, w = _synced(tmp_path, proj, repos, old_lint="F841 unused")
    result = _run(proj, w)
    assert result.status is ResultStatus.SUCCESS
    eng.record("r1", result)
    assert [e["half"] for e in _events(eng, "baseline_refresh_failed")] == ["lint"]


class _Unparsed(_Project):
    """The base's suite crashes without naming a test."""

    def test_unit_cmd(self, files=None):
        argv = super().test_unit_cmd(files)
        return ["sh", "-c", "[ -e a.ok ] || { echo crashed; exit 2; }; " + argv[2]]


def test_a_base_suite_that_names_no_test_is_not_a_baseline(tmp_path, repos) -> None:
    _commit(repos[1], "a.ok", "", "only the task's tree can run its suite")
    _commit(repos[1], "own.bad", "", "own red test")
    proj = _Unparsed(tmp_path / "commands.log")
    eng, w = _synced(tmp_path, proj, repos, c_txt="c")
    eng.record("r1", _run(proj, w))
    [event] = _events(eng, "baseline_refresh_failed")
    assert event["half"] == "tests" and "failures unparsed" in event["reason"]


def test_a_stage_that_measures_nothing_is_reported(tmp_path, proj, repos) -> None:
    """A model cannot supply the measurement through its structured output either."""
    eng, w = _synced(tmp_path, proj, repos, old_lint="F841 unused")
    claim = {"base_tip": _task(eng).baseline_refresh.base_tip, "lint_entries": ["x: E1"]}
    eng.record("r1", make_result(
        w, mode=ExecutionMode.HEADLESS, provider=Provider.CLAUDE,
        structured_output={"passed": True, "failures": [], "baseline_refresh": claim,
                           "baseline_lint": ["x: E1"], "baseline_failures": ["x"]},
    ))
    events = _events(eng, "baseline_refresh_failed")
    assert [e["half"] for e in events] == ["lint", "tests"]
    assert "headless:claude" in events[0]["reason"]
    assert _task(eng).baseline_lint == [] and "baseline_failures" not in _task(eng).context


class _Crashes(_Project):
    def test_unit_cmd(self, files=None):
        return ["sh", "-c", "echo crashed; exit 2"]


class _NoUnit(_Project):
    def test_unit_cmd(self, files=None):
        return ["true"]


def test_a_merged_tree_that_names_no_test_leaves_the_half_unmeasured(tmp_path, repos) -> None:
    eng, w = _synced(tmp_path, _Crashes(tmp_path / "log"), repos, c_txt="c")
    eng.record("r1", _run(eng.project, w))
    [event] = _events(eng, "baseline_refresh_failed")
    assert event["half"] == "tests" and "without naming a test" in event["reason"]


def test_a_project_without_a_unit_command_settles_the_test_half(tmp_path, repos) -> None:
    eng, w = _synced(tmp_path, _NoUnit(tmp_path / "log"), repos, c_txt="c")
    eng.record("r1", _run(eng.project, w))
    assert _task(eng).baseline_refresh is None


def test_an_unreadable_base_commit_is_reported(tmp_path, proj, repos) -> None:
    _, w = _synced(tmp_path, proj, repos, old_lint="E1 x")
    context = {**w.context,
               "baseline_refresh": {**w.context["baseline_refresh"], "base_tip": "0" * 40}}
    refresh = _run(proj, w.model_copy(update={"context": context})).baseline_refresh
    for half in (refresh.lint, refresh.tests):
        assert half.outcome == "not_measured" and "could not say" in half.reason


class _ReadableOnlyInTheTask(_Project):
    """The lint tool crashes on the base, which lacks the task's ``own.py``."""

    def typecheck_cmd(self):
        return ["sh", "-c", "[ -e own.py ] || { echo boom; exit 2; }; " + super().typecheck_cmd()[2]]


def test_a_lint_leg_that_crashes_on_the_base_is_not_measured(tmp_path, repos) -> None:
    proj = _ReadableOnlyInTheTask(tmp_path / "log")
    eng, w = _synced(tmp_path, proj, repos, old_lint="E1 x")
    eng.record("r1", _run(proj, w))
    [event] = _events(eng, "baseline_refresh_failed")
    assert event["half"] == "lint" and "could not be read" in event["reason"]
    assert _task(eng).baseline_refresh.lint_due


def test_a_model_deliver_warns_about_lint_only(tmp_path, proj, repos) -> None:
    """DELIVER never runs tests, so it cannot owe the test half."""
    _, w = _synced(tmp_path, proj, repos, c_txt="c")
    due = BaselineRefreshRequest(base_ref="origin/main", base_tip="tip")
    task = Task(task_id="t", run_id="r", created_at="x", updated_at="x", baseline_refresh=due)
    result = make_result(w, mode=ExecutionMode.HEADLESS, provider=Provider.CLAUDE)
    notices = _absorb_baseline_refresh(
        task, result.model_copy(update={"stage": Stage.DELIVER}))
    assert [n["half"] for n in notices.baseline_refreshes] == ["lint"]


def test_every_runner_shares_the_runs_baseline_cache(tmp_path, proj) -> None:
    from adapters.execution.runners import build_registry

    reg = build_registry(setup_project=proj, run_log_root=tmp_path)
    for mode, provider in ((ExecutionMode.ENGINE, Provider.NONE),
                           (ExecutionMode.HEADLESS, Provider.CLAUDE),
                           (ExecutionMode.HEADLESS, Provider.CODEX)):
        assert reg.resolve(
            LanePolicy(execution_mode=mode, provider=provider))._baseline_cache_dir == tmp_path


# --- other ways the base arrives, and other lanes --------------------------------------------


def test_a_conflict_resolved_by_implement_is_measured_at_the_next_test(
    tmp_path, proj, repos
) -> None:
    seed, work, _ = repos
    eng, w = _synced(tmp_path, proj, repos, a_txt="trunk", old_lint="F841 unused", old_bad="")
    assert w.stage is Stage.IMPLEMENT
    assert "baseline_refresh" not in (w.context or {})
    subprocess.run(["git", "merge", "-q", "origin/main"], cwd=work, capture_output=True)
    (work / "a.txt").write_text("both\n")
    _git(work, "commit", "-q", "-am", "resolve")
    eng.record("r1", make_result(w))
    w = eng.next_work("r1", "t1")
    assert w.stage is Stage.TEST
    result = _run(proj, w)
    assert result.status is ResultStatus.SUCCESS
    eng.record("r1", result)
    assert _task(eng).baseline_lint == ["old.lint: F841 unused"]
    assert _task(eng).context["baseline_failures"] == ["old.bad"]


def test_an_unmerged_conflict_measures_nothing_and_stays_due(tmp_path, proj, repos) -> None:
    eng, w = _synced(tmp_path, proj, repos, a_txt="trunk", old_lint="F841 unused")
    eng.record("r1", make_result(w))  # IMPLEMENT did not merge
    eng.record("r1", _run(proj, eng.next_work("r1", "t1")))
    due = _task(eng).baseline_refresh
    assert due is not None and due.lint_due and due.tests_due
    assert proj.ran("lint") == []


def test_the_measured_base_is_the_one_the_branch_contains(tmp_path, proj, repos) -> None:
    """Trunk moved again before IMPLEMENT merged it; the later commit is what is in the tree."""
    seed, work, _ = repos
    eng, w = _synced(tmp_path, proj, repos, a_txt="trunk")
    tip = _trunk(seed, late_lint="E1 x")
    _git(work, "fetch", "-q", "origin")
    subprocess.run(["git", "merge", "-q", "origin/main"], cwd=work, capture_output=True)
    (work / "a.txt").write_text("both\n")
    _git(work, "add", "-A")
    _git(work, "commit", "-q", "-m", "resolve")
    eng.record("r1", make_result(w))
    result = _run(proj, eng.next_work("r1", "t1"))
    assert result.baseline_refresh.base_sha == tip
    assert result.baseline_refresh.lint_entries == ("late.lint: E1 x",)


def test_the_request_survives_a_new_engine(tmp_path, proj, repos) -> None:
    _synced(tmp_path, proj, repos, old_lint="F841 unused")
    fresh = sync._engine(tmp_path, proj)
    w = fresh.next_work("r1", "t1", resume=True)
    assert w.stage is Stage.TEST
    assert w.context["baseline_refresh"]["base_tip"] == _git(repos[0], "rev-parse", "HEAD")


def test_a_task_whose_base_did_not_move_gets_no_request(tmp_path, proj, repos) -> None:
    _, work, base = repos
    eng = sync._engine(tmp_path, proj)
    sync._start(eng, work, base)
    sync._past_test(eng)
    assert eng.next_work("r1", "t1").stage is Stage.DELIVER
    task = _task(eng)
    assert task.baseline_refresh is None
    assert "baseline_refresh" not in eng._deterministic_context(task, stage=Stage.TEST)


def test_a_model_test_stage_is_refreshed_by_its_verdict_run(tmp_path, proj, repos) -> None:
    eng, w = _synced(tmp_path, proj, repos, old_lint="F841 unused", old_bad="")
    raw, status = verify_test_verdict(
        w, RawResult({"passed": True, "failures": []}), ResultStatus.SUCCESS, proj,
        baseline_cache_dir=tmp_path / "run",
    )
    assert status is ResultStatus.SUCCESS
    assert (tmp_path / "run" / "baseline-cache").is_dir()
    eng.record("r1", to_stage_result(
        w, replace(raw, invocation="x"), status,
        mode=ExecutionMode.HEADLESS, provider=Provider.CLAUDE))
    assert _task(eng).baseline_lint == ["old.lint: F841 unused"]
    assert _task(eng).context["baseline_failures"] == ["old.bad"]


# --- the fold ---------------------------------------------------------------------------------


def test_union_keeps_the_larger_count_of_each_entry() -> None:
    assert union_baselines(["b", "a"], ["a", "a", "c"]) == ["b", "a", "a", "c"]
    assert union_baselines([], ["a", "a"]) == ["a", "a"]
    assert union_baselines(["a", "a"], ["a"]) == ["a", "a"]


def _fold(task: Task, work, **fields):
    refresh = BaselineRefresh(base_tip="tip", base_sha="tip", **fields)
    return _absorb_baseline_refresh(
        task, make_result(work).model_copy(update={"baseline_refresh": refresh}))


def test_folding_twice_gives_the_same_baselines_and_reports_the_caps(
    tmp_path, proj, repos
) -> None:
    _, w = _synced(tmp_path, proj, repos, c_txt="c")
    due = BaselineRefreshRequest(base_ref="origin/main", base_tip="tip")
    task = Task(task_id="t", run_id="r", created_at="x", updated_at="x", baseline_refresh=due,
                baseline_lint=[f"old{i}" for i in range(_MAX_BASELINE_LINT)],
                context={"baseline_failures": [f"old{i}" for i in range(_MAX_LIST)]})
    measured = RefreshedHalf(outcome="measured")
    fields = {"lint": measured, "tests": measured, "lint_entries": ("new", "new"),
              "failures": ("new",), "flaky": ("f" * 600,)}
    notices = _fold(task, w, **fields)
    assert {(n["field"], n["part"]) for n in notices.truncations} == {
        ("baseline_lint", "list_tail"), ("baseline_failures", "list_tail"),
        ("baseline_flaky", "item[0]"),
    }
    # The new base's entries survive the caps.
    assert task.baseline_lint[:3] == ["new", "new", "old0"]
    assert len(task.baseline_lint) == _MAX_BASELINE_LINT
    assert task.context["baseline_failures"][:2] == ["new", "old0"]
    assert len(task.context["baseline_failures"]) == _MAX_LIST

    before = (list(task.baseline_lint), dict(task.context))
    task.baseline_refresh = due
    _fold(task, w, **fields)
    assert (task.baseline_lint, task.context) == before


def test_an_answer_to_an_older_request_or_from_an_external_lane_is_ignored(
    tmp_path, proj, repos
) -> None:
    _, w = _synced(tmp_path, proj, repos, c_txt="c")
    refresh = BaselineRefresh(base_tip="tip", base_sha="tip", lint_entries=("x",),
                              lint=RefreshedHalf(outcome="measured"))
    for tip, mode in (("newer", ExecutionMode.ENGINE), ("tip", ExecutionMode.INTERACTIVE)):
        due = BaselineRefreshRequest(base_ref="origin/main", base_tip=tip)
        task = Task(task_id="t", run_id="r", created_at="x", updated_at="x",
                    baseline_refresh=due)
        result = make_result(w, mode=mode).model_copy(update={"baseline_refresh": refresh})
        notices = _absorb_baseline_refresh(task, result)
        assert task.baseline_lint == [] and task.baseline_refresh == due
        assert {n["type"] for n in notices.baseline_refreshes} == {"baseline_refresh_failed"}
