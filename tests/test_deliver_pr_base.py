"""#667 — DELIVER's PR must target the project's base branch, never another task's branch.

On ``pred-1780-1785`` a dependent task's worktree was cut from its dependency's branch, and the
model opened the PR with ``base=task/1781``. Merging it updated only that branch and closed no
issue, while the PR read MERGED. The engine now names the base for both DELIVER lanes, reads the
PR's base back after the stage, and fails the stage on any other branch.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from adapters.execution.deterministic_deliver import DeterministicDeliverRunner
from orchestrator.base_sync import base_branch_name
from orchestrator.cost_ledger import CostLedger
from orchestrator.engine import Engine
from orchestrator.schemas.enums import (
    ExecutionMode,
    Provider,
    ResultStatus,
    Stage,
)
from orchestrator.schemas.work import LanePolicy, WorkItem
from orchestrator.stages import render_prompt
from orchestrator.state_machine import deliver_base_mismatch
from orchestrator.status_store import StatusStore
from tests.conftest import make_result

PR = "https://github.com/o/r/pull/77"
BRANCH = "task/1783"
DEP_BRANCH = "task/1781"


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-c", "user.name=T", "-c", "user.email=t@example.com", *args],
        cwd=cwd, check=True, capture_output=True, text=True,
    ).stdout.strip()


@pytest.fixture
def worktree(tmp_path) -> Path:
    """A task branch cut from a dependency's pushed branch, as in the incident."""
    origin = tmp_path / "origin.git"
    _git(tmp_path, "init", "-q", "--bare", "-b", "main", str(origin))
    seed = tmp_path / "seed"
    _git(tmp_path, "init", "-q", "-b", "main", str(seed))
    _git(seed, "remote", "add", "origin", str(origin))
    _git(seed, "commit", "-q", "--allow-empty", "-m", "seed")
    _git(seed, "push", "-q", "origin", "main", "main:release", f"main:{DEP_BRANCH}")
    work = tmp_path / "work"
    _git(tmp_path, "clone", "-q", str(origin), str(work))
    _git(work, "checkout", "-q", "-b", BRANCH, f"origin/{DEP_BRANCH}")
    return work


def _engine(tmp_path, project) -> Engine:
    return Engine(
        StatusStore(tmp_path / "store"), CostLedger(tmp_path / "stage-costs.jsonl"), project
    )


def _events(eng: Engine, etype: str) -> list[dict]:
    return [e for e in eng.store.read_events("r1") if e["type"] == etype]


def _to_deliver(eng: Engine, worktree: Path | str, **task) -> WorkItem:
    eng.create_run("r1")
    eng.add_task("r1", "t1", **task)
    intake = {"branch": BRANCH, "baseline_captured": True, "worktree": str(worktree)}
    eng.record("r1", make_result(eng.next_work("r1", "t1"), structured_output=intake))
    while (work := eng.next_work("r1", "t1")).stage is not Stage.DELIVER:
        eng.record("r1", make_result(work))
    return work


def _record(eng: Engine, work: WorkItem) -> dict:
    return eng.record(
        "r1", make_result(work, structured_output={"pr_number": 77, "pr_url": PR})
    )


# --- resolving the base -----------------------------------------------------------------


def test_base_branch_name_is_the_default_branch_not_the_one_the_task_was_cut_from(
    worktree,
) -> None:
    assert _git(worktree, "rev-parse", "--abbrev-ref", "@{u}") == f"origin/{DEP_BRANCH}"
    assert base_branch_name(str(worktree)) == "main"


def test_a_declared_base_branch_wins(worktree) -> None:
    assert base_branch_name(str(worktree), "release") == "release"
    assert base_branch_name(str(worktree), "origin/release") == "release"


def test_base_branch_name_is_none_when_there_is_nothing_to_read(tmp_path, worktree) -> None:
    _git(worktree, "remote", "remove", "origin")
    assert base_branch_name(str(worktree)) is None
    assert base_branch_name(str(tmp_path / "absent")) is None
    assert base_branch_name("") is None


# --- the engine's check after DELIVER ---------------------------------------------------


def test_mismatch_text_names_both_branches_and_the_fix() -> None:
    assert deliver_base_mismatch("main", "main", PR) is None
    reason = deliver_base_mismatch("main", DEP_BRANCH, PR)
    assert reason is not None and DEP_BRANCH in reason
    assert f"gh pr edit {PR} --base main" in reason


def test_a_pr_against_a_dependency_branch_fails_deliver_and_retries(
    tmp_path, project, worktree
) -> None:
    project.task_source.pr_info["base_ref"] = DEP_BRANCH
    eng = _engine(tmp_path, project)
    work = _to_deliver(eng, worktree)

    assert _record(eng, work)["outcome"] != "stage_completed"

    (event,) = _events(eng, "deliver_base_mismatch")
    assert event["level"] == "warning"
    assert (event["expected_base_ref"], event["base_ref"], event["pr_url"]) == (
        "main", DEP_BRANCH, PR)
    task = eng.store.load_task("r1", "t1")
    assert any("--base main" in entry for entry in task.learning_texts)
    retry = eng.next_work("r1", "t1")
    assert (retry.stage, retry.attempt) == (Stage.DELIVER, work.attempt + 1)

    project.task_source.pr_info["base_ref"] = "main"  # the retry retargeted it
    assert _record(eng, retry)["outcome"] == "stage_completed"


def test_a_pr_against_the_base_passes_with_a_receipt(tmp_path, project, worktree) -> None:
    eng = _engine(tmp_path, project)
    assert _record(eng, _to_deliver(eng, worktree))["outcome"] == "stage_completed"
    (event,) = _events(eng, "deliver_base_verified")
    assert event["base_ref"] == "main"


def test_the_check_follows_the_projects_declared_base(tmp_path, project, worktree) -> None:
    project.base_branch = "release"
    eng = _engine(tmp_path, project)  # the fake PR targets main
    assert _record(eng, _to_deliver(eng, worktree))["outcome"] != "stage_completed"
    (event,) = _events(eng, "deliver_base_mismatch")
    assert event["expected_base_ref"] == "release"


def test_a_wrong_base_is_reported_before_the_keep_open_check(
    tmp_path, project, worktree
) -> None:
    """GitHub lists no closing references for such a PR, so that check would pass blindly."""
    project.task_source.pr_info["base_ref"] = DEP_BRANCH
    project.task_source.closing_issue_numbers = lambda pr_url: []
    eng = _engine(tmp_path, project)
    _record(eng, _to_deliver(eng, worktree, keep_issue_open=True))
    assert len(_events(eng, "deliver_base_mismatch")) == 1
    assert _events(eng, "deliver_keep_open_verified") == []


def _raises(pr_url: str) -> dict:
    raise RuntimeError("gh is down")


@pytest.mark.parametrize(
    ("hook", "problem"),
    [(None, "no describe_pr hook"), (_raises, "gh is down"), (lambda url: {}, "no base branch")],
)
def test_an_unreadable_pr_passes_but_says_nobody_checked(
    tmp_path, project, worktree, hook, problem
) -> None:
    project.task_source.describe_pr = hook
    eng = _engine(tmp_path, project)
    assert _record(eng, _to_deliver(eng, worktree))["outcome"] == "stage_completed"
    (event,) = _events(eng, "deliver_base_unverified")
    assert event["level"] == "warning" and problem in event["error"]
    assert _events(eng, "deliver_base_verified") == []


def test_an_unresolvable_base_is_unverified(tmp_path, project) -> None:
    eng = _engine(tmp_path, project)
    work = _to_deliver(eng, tmp_path / "absent")
    assert _record(eng, work)["outcome"] == "stage_completed"
    (event,) = _events(eng, "deliver_base_unverified")
    assert event["expected_base_ref"] is None


def test_completion_reports_a_pr_retargeted_after_deliver(tmp_path, project, worktree) -> None:
    project.task_source.pr_info["head_ref"] = BRANCH
    eng = _engine(tmp_path, project)
    _record(eng, _to_deliver(eng, worktree))
    project.task_source.pr_info["base_ref"] = DEP_BRANCH
    while (work := eng.next_work("r1", "t1")) is not None:
        eng.record("r1", make_result(work))
    (event,) = _events(eng, "completion_pr_invalid")
    assert event["base_ref"] == DEP_BRANCH and event["expected_base_ref"] == "main"
    assert f"targets `{DEP_BRANCH}`" in event["error"]


# --- telling both lanes which base to use -----------------------------------------------


def test_the_model_prompt_names_the_base(tmp_path, project, worktree) -> None:
    eng = _engine(tmp_path, project)
    assert "`gh pr create --base main`" in _to_deliver(eng, worktree).prompt


def test_the_prompt_without_a_resolved_base_still_rules_out_a_task_branch() -> None:
    prompt = render_prompt(Stage.DELIVER, task_id="#42", title="t", body="b")
    assert "default branch, never another task's branch" in prompt
    assert "--base" not in prompt


def test_the_engine_lane_context_carries_the_base_for_deliver_only(
    tmp_path, project, worktree
) -> None:
    eng = _engine(tmp_path, project)
    _to_deliver(eng, worktree)
    task = eng.store.load_task("r1", "t1")
    assert eng._deterministic_context(task, stage=Stage.DELIVER)["pr_base"] == "main"
    assert "pr_base" not in eng._deterministic_context(task, stage=Stage.TEST)


# --- the engine-lane DELIVER runner -----------------------------------------------------


class _Gh:
    """Fake git/gh. ``viewed`` answers ``gh pr view``; ``listed`` answers ``gh pr list``."""

    def __init__(self, *, viewed=None, listed=None, commits: str = "2", edit_rc: int = 0):
        self.viewed, self.listed = viewed, listed
        self.commits, self.edit_rc = commits, edit_rc
        self.calls: list[list[str]] = []

    def __call__(self, argv, cwd=None, **_kw):
        self.calls.append(list(argv))
        rc, out = 0, ""
        if argv[:2] == ["git", "rev-parse"]:
            out = BRANCH
        elif "rev-list" in argv:
            out = self.commits
        elif argv[:3] == ["gh", "pr", "list"]:
            out = json.dumps([self.listed] if self.listed else [])
        elif argv[:3] == ["gh", "pr", "view"]:
            out = json.dumps(self.viewed)
        elif argv[:3] == ["gh", "pr", "create"]:
            out = "https://github.com/o/r/pull/78"
        elif argv[:3] == ["gh", "pr", "edit"]:
            rc = self.edit_rc
        return subprocess.CompletedProcess(argv, rc, out, "refused" if rc else "")

    def pr_calls(self, verb: str) -> list[list[str]]:
        return [c for c in self.calls if c[:3] == ["gh", "pr", verb]]


def _pr(*, state: str = "OPEN", base: str = DEP_BRANCH) -> dict:
    return {"number": 77, "url": PR, "state": state, "headRefName": BRANCH, "baseRefName": base}


def _deliver(gh: _Gh, **context):
    work = WorkItem.create(
        id="wi-1", run_id="r1", task_id="#1783", stage=Stage.DELIVER, prompt="p",
        schema_ref="deliver", model="engine", created_at="now", cwd="/wt/1783",
        lane_policy=LanePolicy(
            execution_mode=ExecutionMode.ENGINE, provider=Provider.NONE, allow_fallback=False
        ),
        context={"task_id": "#1783", "title": "T", "issue_number": 1783, **context},
    )
    return DeterministicDeliverRunner(object(), runner=gh).dispatch(work)


def test_runner_opens_a_first_pr_against_the_named_base() -> None:
    gh = _Gh()
    assert _deliver(gh, pr_base="main").status is ResultStatus.SUCCESS
    (create,) = gh.pr_calls("create")
    assert create[create.index("--base") + 1] == "main"


def test_runner_leaves_the_base_to_gh_when_none_was_resolved() -> None:
    gh = _Gh()
    assert _deliver(gh).status is ResultStatus.SUCCESS
    assert "--base" not in gh.pr_calls("create")[0]


@pytest.mark.parametrize("commits", ["2", "0"])
def test_runner_retargets_a_reused_pr(commits) -> None:
    gh = _Gh(viewed=_pr(), listed=_pr(), commits=commits)
    res = _deliver(gh, pr_base="main")
    assert res.status is ResultStatus.SUCCESS and res.structured_output["reused"] is True
    assert gh.pr_calls("edit") == [["gh", "pr", "edit", PR, "--base", "main"]]
    assert gh.pr_calls("create") == []


def test_runner_leaves_a_correctly_based_pr_alone() -> None:
    gh = _Gh(viewed=_pr(base="main"), listed=_pr(base="main"))
    assert _deliver(gh, pr_base="main").status is ResultStatus.SUCCESS
    assert gh.pr_calls("edit") == []


def test_runner_fails_when_the_retarget_is_refused() -> None:
    res = _deliver(_Gh(viewed=_pr(), listed=_pr(), edit_rc=1), pr_base="main")
    assert res.status is ResultStatus.FAILURE
    assert DEP_BRANCH in res.error and "refused" in res.error


def test_runner_replaces_a_pr_merged_into_a_task_branch_against_the_real_base() -> None:
    """The stale PR's own base is the wrong branch, so it must not be copied."""
    gh = _Gh(viewed=_pr(state="MERGED"))
    res = _deliver(gh, pr_base="main", pr_url=PR, pr_number=77)
    assert res.status is ResultStatus.SUCCESS
    (create,) = gh.pr_calls("create")
    assert create[create.index("--base") + 1] == "main"
    assert ["git", "merge-base", "--is-ancestor", "origin/main", "HEAD"] in gh.calls
