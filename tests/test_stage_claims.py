"""A committing stage's reported work must be on the branch (#590, #543).

A model stage can report a change that never landed: its edit did not apply, its commit printed
"nothing to commit", or the commit is on a history the branch does not have. The engine checks
the structured claims with git, so these tests use real worktrees.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import jsonschema
import pytest

from adapters.execution.transport import _tag_head
from orchestrator.cost_ledger import CostLedger
from orchestrator.engine import _CLAIMED_SHA_CAP, Engine
from orchestrator.failure_classifier import Failure, FailureKind
from orchestrator.schemas.enums import ExecutionLane, ResultStatus, Stage, TaskState
from orchestrator.schemas.stage_schemas import load_stage_schema
from orchestrator.stages import render_prompt
from orchestrator.state_machine import empty_range_reason, stage_claims
from orchestrator.status_store import StatusStore
from tests.conftest import FakeProject, make_result

MISSING_SHA = "deadbeef" * 5
PIPELINE = [Stage.INTAKE, Stage.IMPLEMENT, Stage.SIMPLIFY, Stage.OPTIMIZE, Stage.TEST,
            Stage.DELIVER, Stage.REVIEW]
CLAIMING = [Stage.IMPLEMENT, Stage.SIMPLIFY, Stage.OPTIMIZE, Stage.TEST]


def _git(cwd: Path | str, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=cwd, check=True, capture_output=True, text=True
    ).stdout.strip()


class InfraClassifier:
    """Reads any TEST output that mentions a port as an environment problem."""

    def classify(self, test_output: str) -> list[Failure]:
        return [Failure(test="env", kind=FailureKind.INFRA)] if "port" in test_output else []

    def impacted_tests(self, changed_files: list[str]) -> list[str]:
        return []


class Project(FakeProject):
    non_code_globs: tuple[str, ...] = ()  # every diff counts as code, so OPTIMIZE always runs

    def __init__(self, root: Path) -> None:
        super().__init__()
        self._classifier = InfraClassifier()
        self.repo, self.wt = root / "repo", root / "wt"
        self.repo.mkdir()
        _git(self.repo, "init", "-q", "-b", "main")
        _git(self.repo, "config", "user.name", "Test User")
        _git(self.repo, "config", "user.email", "test@example.invalid")
        self.commit("base.txt", self.repo)
        _git(self.repo, "worktree", "add", "-q", "-b", "task/t1", str(self.wt), "main")

    def agent_for(self, stage: Stage, role: str | None = None):
        return "performance-optimizer" if role == "optimize" else super().agent_for(stage, role)

    def commit(self, name: str, cwd: Path | None = None) -> str:
        cwd = cwd or self.wt
        (cwd / name).write_text(name)
        _git(cwd, "add", ".")
        _git(cwd, "commit", "-qm", f"add {name}")
        return _git(cwd, "rev-parse", "HEAD")


@pytest.fixture
def project(tmp_path) -> Project:
    return Project(tmp_path)


@pytest.fixture
def eng(tmp_path, project) -> Engine:
    root = tmp_path / "run"
    engine = Engine(StatusStore(root), CostLedger(root / "stage-costs.jsonl"), project)
    engine.create_run("r1", ExecutionLane.FULL)
    # ``[]`` puts TEST on the model lane, which is the one that can make claims.
    engine.add_task("r1", "t1", pipeline=PIPELINE, deterministic_stages=[])
    return engine


def _stamp(eng: Engine, work) -> dict | None:
    """What the runner-side wrapper does after a successful stage: tag HEAD."""
    return _tag_head(str(eng.project.wt), work.checkpoint_tag) if work.checkpoint_tag else None


def _to(eng: Engine, stage: Stage):
    """Drive truthful stages up to ``stage`` and return its WorkItem. IMPLEMENT makes the
    task's one commit; every other stage changes nothing."""
    while (work := eng.next_work("r1", "t1")) is not None and work.stage is not stage:
        out: dict | None = None
        if work.stage is Stage.INTAKE:
            out = {"branch": "task/t1", "worktree": str(eng.project.wt),
                   "baseline_captured": True, "base_sha": _git(eng.project.wt, "rev-parse", "HEAD")}
        elif work.stage is Stage.IMPLEMENT:
            out = _claim(work.stage, files=["a.py"], commits=[eng.project.commit("a.py")])
        elif work.stage in (Stage.SIMPLIFY, Stage.OPTIMIZE):
            out = _claim(work.stage, committed=False)
        result = make_result(work, structured_output=out, checkpoint=_stamp(eng, work))
        assert eng.record("r1", result)["outcome"] == "stage_completed"
    assert work is not None
    return work


def _claim(stage: Stage, *, files=(), commits=(), committed=True, **extra) -> dict:
    claims = {"files_changed": list(files), "commits": list(commits), **extra}
    if stage is Stage.TEST:
        return {"passed": True, "failures": [], "validation_notes": "fixed test_a", **claims}
    return {"summary": "done", "committed": committed, **claims}


def _record(eng: Engine, work, *, checkpoint: dict | None = None, **claim) -> dict:
    return eng.record("r1", make_result(
        work, structured_output=_claim(work.stage, **claim),
        checkpoint=checkpoint or _stamp(eng, work),
    ))


def _events(eng: Engine, kind: str) -> list[dict]:
    return [e for e in eng.store.read_events("r1") if e["type"] == kind]


def _assert_accepted(eng: Engine, out: dict) -> None:
    assert out["outcome"] == "stage_completed"
    assert not _events(eng, "stage_claim_false")


# --- files reported, nothing committed -------------------------------------------------------


@pytest.mark.parametrize("stage", CLAIMING)
def test_files_over_an_empty_range_fail_the_stage_and_the_retry_is_told(eng, stage) -> None:
    """cperler/prediction batch-6 #131 (TEST): the edit never applied, the commit printed
    "nothing to commit", and the stage reported the fix as done."""
    work = _to(eng, stage)
    before = eng.store.load_task("r1", "t1").last_checkpoint
    out = _record(eng, work, files=["tests/test_a.py"])

    assert out["outcome"] == "stage_failed_will_retry" and out["next_stage"] == stage.value
    [event] = _events(eng, "stage_claim_false")
    assert event["level"] == "warning" and event["reason"] == "empty_range"
    assert event["stage"] == stage.value and event["files"] == ["tests/test_a.py"]
    assert event["range"] == f"{before['sha']}..{event['head']}"
    # Nothing from the rejected attempt becomes the state a retry resets to.
    assert eng.store.load_task("r1", "t1").last_checkpoint == before

    again = eng.next_work("r1", "t1")
    assert again.stage is stage and again.attempt == 1
    assert "tests/test_a.py" in again.prompt and "none of that work landed" in again.prompt
    sha = eng.project.commit("tests_a.py")
    retried = _record(eng, again, files=["tests_a.py"], commits=[sha])
    assert retried["outcome"] == "stage_completed"
    assert len(_events(eng, "stage_claim_false")) == 1


def test_the_first_committing_stage_is_measured_from_base_sha_without_a_checkpoint(eng) -> None:
    work = _to(eng, Stage.IMPLEMENT)
    eng.store.update_task("r1", "t1", lambda t: setattr(t, "last_checkpoint", None))
    assert _record(eng, work, files=["a.py"])["outcome"] == "stage_failed_will_retry"


def test_uncommitted_work_reported_as_changed_is_a_false_claim(eng) -> None:
    work = _to(eng, Stage.IMPLEMENT)
    (eng.project.wt / "a.py").write_text("never committed\n")
    out = _record(eng, work, files=["a.py"], committed=False)
    assert out["outcome"] == "stage_failed_will_retry"
    assert _events(eng, "stage_claim_false")[0]["reason"] == "empty_range"


def test_the_engines_own_base_merge_does_not_stand_in_for_tests_commit(eng) -> None:
    """The pre-DELIVER sync merges trunk and re-runs TEST, so TEST's range starts non-empty."""
    work = _to(eng, Stage.TEST)
    eng.project.commit("trunk.txt", eng.project.repo)
    _git(eng.project.wt, "merge", "-q", "--no-edit", "main")
    assert _record(eng, work, files=["a.py"])["outcome"] == "stage_failed_will_retry"


def test_an_implement_that_resolves_a_base_conflict_lands_a_merge_commit(eng) -> None:
    """Unlike TEST's, an IMPLEMENT merge commit is the stage's own work (#585)."""
    work = _to(eng, Stage.IMPLEMENT)
    eng.project.commit("trunk.txt", eng.project.repo)
    _git(eng.project.wt, "merge", "-q", "--no-ff", "--no-edit", "main")
    _assert_accepted(eng, _record(eng, work, files=["trunk.txt"]))


def test_repeated_false_claims_fail_the_task_under_the_ordinary_budget(eng) -> None:
    for i in range(10):
        work = _to(eng, Stage.IMPLEMENT)
        # A different file each time, so the attempt budget ends it and not the breaker.
        out = _record(eng, work, files=[f"file_{'abcdefghij'[i]}.py"])
        if out["task_state"] == "failed":
            break
    assert out["outcome"] == "task_failed_max_attempts"
    task = eng.store.load_task("r1", "t1")
    assert task.state is TaskState.FAILED
    assert len(_events(eng, "stage_claim_false")) == task.max_attempts == i + 1


# --- a reported commit that is not on the branch ---------------------------------------------


@pytest.mark.parametrize("stage", CLAIMING)
def test_a_commit_dropped_from_the_branch_fails_the_stage(eng, stage) -> None:
    """Run batch-418-419-377-386-388, task #418 (OPTIMIZE): the PR was built from a history
    without the reported commit. ``files_changed`` is empty, so only the SHA shows it."""
    work = _to(eng, stage)
    lost = eng.project.commit("lost.py")
    _git(eng.project.wt, "reset", "-q", "--hard", "HEAD~1")
    out = _record(eng, work, commits=[lost[:9]])

    assert out["outcome"] == "stage_failed_will_retry"
    [event] = _events(eng, "stage_claim_false")
    assert event["reason"] == "sha_not_on_branch" and event["sha"] == lost[:9]
    assert event["level"] == "warning" and event["head"] != lost
    assert lost[:9] in eng.next_work("r1", "t1").prompt


@pytest.mark.parametrize("sha", [MISSING_SHA, MISSING_SHA[:7]])
def test_a_commit_that_does_not_exist_is_a_false_claim_not_an_unreadable_git(eng, sha) -> None:
    work = _to(eng, Stage.OPTIMIZE)
    real = eng.project.commit("fast.py")
    out = _record(eng, work, files=["fast.py"], commits=[real, sha])
    assert out["outcome"] == "stage_failed_will_retry"
    assert _events(eng, "stage_claim_false")[0]["sha"] == sha
    assert not _events(eng, "stage_claim_unverified")


@pytest.mark.parametrize("stage", [Stage.TEST, Stage.DELIVER])
def test_a_stamped_checkpoint_off_the_branch_fails_a_stage_that_claims_nothing(eng, stage) -> None:
    work = _to(eng, stage)
    lost = eng.project.commit("lost.py")
    _git(eng.project.wt, "reset", "-q", "--hard", "HEAD~1")
    out = eng.record("r1", make_result(work, checkpoint={"tag": "x", "sha": lost}))
    assert out["outcome"] == "stage_failed_will_retry"
    assert _events(eng, "stage_claim_false")[0]["sha"] == lost


# --- claims that hold, and results that claim nothing ----------------------------------------


@pytest.mark.parametrize("stage", CLAIMING)
def test_a_real_commit_passes_silently(eng, stage) -> None:
    work = _to(eng, stage)
    sha = eng.project.commit("real.py")
    _assert_accepted(eng, _record(eng, work, files=["real.py"], commits=[sha[:8], sha]))
    assert not _events(eng, "stage_claim_unverified")


def test_a_test_stage_that_only_ran_tests_passes(eng) -> None:
    """The prose says "fixed", but only a structured field is a claim."""
    work = _to(eng, Stage.TEST)
    out = eng.record("r1", make_result(
        work, checkpoint=_stamp(eng, work),
        structured_output={"passed": True, "failures": [], "validation_notes": "fixed test_a"},
    ))
    _assert_accepted(eng, out)
    assert not _events(eng, "stage_claim_unverified")


@pytest.mark.parametrize("files", [[], ["a.py"]])
def test_a_fix_cycle_with_nothing_to_add_is_not_a_false_claim(eng, files) -> None:
    """``["a.py"]`` is the whole task's list repeated; ``committed: false`` over a clean tree
    still says this pass added nothing."""
    eng.record("r1", make_result(_to(eng, Stage.REVIEW), structured_output={
        "approved": False,
        "issues": [{"severity": "critical", "file": "a.py", "description": "fix it"}],
    }))
    work = eng.next_work("r1", "t1")
    assert work.stage is Stage.IMPLEMENT
    _assert_accepted(eng, _record(eng, work, files=files, committed=False))
    assert not _events(eng, "stage_claim_unverified")


def test_a_confirmed_no_change_still_ends_the_task(eng) -> None:
    work = _to(eng, Stage.IMPLEMENT)
    out = _record(eng, work, files=["a.py"], committed=False)
    assert out["outcome"] == "task_no_change_needed"
    assert not _events(eng, "stage_claim_false")


def test_a_blocked_implement_still_parks(eng) -> None:
    work = _to(eng, Stage.IMPLEMENT)
    out = _record(eng, work, files=["a.py"], commits=[MISSING_SHA], blocked_reason="no API")
    assert out["outcome"] == "implement_blocked_held"
    assert not _events(eng, "stage_claim_false") and not _events(eng, "stage_claim_unverified")


def test_a_commit_the_engine_itself_reverts_is_not_a_false_claim(eng, monkeypatch) -> None:
    work = _to(eng, Stage.OPTIMIZE)
    sha = eng.project.commit("slow.py")

    def revert(run_id, task, result, *, prior_checkpoint_sha):
        _git(eng.project.wt, "reset", "-q", "--hard", prior_checkpoint_sha)
        return result.model_copy(update={"checkpoint": None})

    monkeypatch.setattr(eng, "_optimize_benchmark_gate", revert)
    _assert_accepted(eng, _record(eng, work, files=["slow.py"], commits=[sha]))
    # The next stage starts from the reverted tree and is not blamed for it either.
    _assert_accepted(eng, eng.record("r1", make_result(
        eng.next_work("r1", "t1"), checkpoint={"tag": "x", "sha": _git(eng.project.wt, "rev-parse", "HEAD")},
    )))


# --- git cannot answer: warn and continue ----------------------------------------------------


@pytest.mark.parametrize(("key", "value", "why"), [
    ("worktree", "/nonexistent/wt", "is not a directory"),
    ("worktree", "", "(unset)"),
    ("base_sha", "", "no earlier checkpoint or base_sha"),
    ("base_sha", MISSING_SHA, "git could not count"),
])
def test_an_unreadable_check_warns_and_continues(eng, key, value, why) -> None:
    work = _to(eng, Stage.IMPLEMENT)

    def break_context(t) -> None:
        t.last_checkpoint = None
        t.context[key] = value

    eng.store.update_task("r1", "t1", break_context)
    _assert_accepted(eng, _record(eng, work, files=["a.py"]))
    [event] = _events(eng, "stage_claim_unverified")
    assert event["level"] == "warning" and why in event["detail"]


def test_a_directory_that_is_not_a_repo_warns_and_continues(eng, tmp_path) -> None:
    work = _to(eng, Stage.IMPLEMENT)
    (tmp_path / "plain").mkdir()
    eng.store.update_task(
        "r1", "t1", lambda t: t.context.__setitem__("worktree", str(tmp_path / "plain"))
    )
    _assert_accepted(eng, _record(eng, work, files=["a.py"]))
    assert "could not read HEAD" in _events(eng, "stage_claim_unverified")[0]["detail"]


def test_a_git_call_that_hangs_warns_and_continues(eng, monkeypatch) -> None:
    work = _to(eng, Stage.SIMPLIFY)

    def hang(cwd, *args):
        raise subprocess.TimeoutExpired(["git", *args], 60)

    monkeypatch.setattr("orchestrator.engine.run_git", hang)
    _assert_accepted(eng, _record(eng, work, files=["a.py"]))
    assert "TimeoutExpired" in _events(eng, "stage_claim_unverified")[0]["detail"]


@pytest.mark.parametrize("junk", ["--all", "the fix commit", "abc", 7])
def test_a_reported_commit_that_is_not_a_sha_warns_and_continues(eng, junk) -> None:
    work = _to(eng, Stage.SIMPLIFY)
    sha = eng.project.commit("a2.py")
    _assert_accepted(eng, _record(eng, work, files=["a2.py"], commits=[junk, sha]))
    assert "is not a commit SHA" in _events(eng, "stage_claim_unverified")[0]["detail"]


def test_a_malformed_sha_does_not_hide_a_confirmed_false_claim(eng) -> None:
    work = _to(eng, Stage.SIMPLIFY)
    assert _record(eng, work, files=["a.py"], commits=["n/a"])["outcome"] == (
        "stage_failed_will_retry"
    )


def test_commits_past_the_cap_are_reported_as_unchecked(eng) -> None:
    work = _to(eng, Stage.SIMPLIFY)
    head = _git(eng.project.wt, "rev-parse", "HEAD")
    # Distinct spellings of one real commit: the checkpoint plus this many abbreviations.
    _assert_accepted(eng, _record(eng, work, commits=[head[:n] for n in range(10, 10 + _CLAIMED_SHA_CAP)]))
    [event] = _events(eng, "stage_claim_unverified")
    assert f"only {_CLAIMED_SHA_CAP} of {_CLAIMED_SHA_CAP + 1}" in event["detail"]


# --- how the failure is handled --------------------------------------------------------------


def test_a_false_test_claim_is_never_classified_as_infra(eng) -> None:
    """The output describes a run that passed, so text about a port must not buy a free
    re-run of the same attempt."""
    work = _to(eng, Stage.TEST)
    result = make_result(
        work, structured_output=_claim(Stage.TEST, files=["a.py"]), checkpoint=_stamp(eng, work)
    ).model_copy(update={"raw_output": "port 5432 was busy, retried, all green"})
    assert eng.record("r1", result)["outcome"] == "stage_failed_will_retry"
    assert not _events(eng, "infra_reset") and not _events(eng, "failure_classified")
    assert eng.next_work("r1", "t1").attempt == 1


@pytest.mark.parametrize("kinds", [["unit"], ["infra"]])
def test_an_engine_lane_test_off_the_branch_retries_test(eng, kinds) -> None:
    """Its listed failures are inherited ones it already passed over, so they neither re-open
    IMPLEMENT nor buy an infra re-run."""
    eng.store.update_task("r1", "t1", lambda t: setattr(t, "deterministic_stages", [Stage.TEST]))
    work = _to(eng, Stage.TEST)
    lost = eng.project.commit("lost.py")
    _git(eng.project.wt, "reset", "-q", "--hard", "HEAD~1")
    out = eng.record("r1", make_result(
        work, checkpoint={"tag": "x", "sha": lost},
        structured_output={"passed": True, "failures": ["t::old"], "failure_kinds": kinds},
    ))
    assert out["outcome"] == "stage_failed_will_retry" and out["next_stage"] == "test"


def test_a_false_claim_on_a_failed_stage_is_not_looked_for(eng) -> None:
    work = _to(eng, Stage.IMPLEMENT)
    eng.record("r1", make_result(
        work, status=ResultStatus.FAILURE, error="boom",
        structured_output=_claim(Stage.IMPLEMENT, files=["a.py"]),
    ))
    assert not _events(eng, "stage_claim_false")


# --- the pure layer and the contract ---------------------------------------------------------


@pytest.mark.parametrize("output", [
    None, {}, {"files_changed": None, "commits": None}, {"files_changed": "a.py", "commits": "x"},
    {"files_changed": ["", "  ", 3, None], "commits": []},
])
def test_junk_is_not_a_claim(eng, output) -> None:
    result = make_result(_to(eng, Stage.IMPLEMENT)).model_copy(
        update={"structured_output": output}
    )
    assert stage_claims(result) == ([], [], [])


def test_the_reason_bounds_a_long_file_list() -> None:
    reason = empty_range_reason(Stage.TEST, [f"f{i}.py" for i in range(14)], "a..b")
    assert "f9.py (+4 more)" in reason and "f10.py" not in reason and "a..b" in reason


@pytest.mark.parametrize("stage", CLAIMING)
def test_the_contract_and_prompt_name_the_claims_without_requiring_commits(stage) -> None:
    schema = load_stage_schema(stage.value)
    jsonschema.validate(_claim(stage, files=["a.py"], commits=["abc1234"]), schema)
    bare = _claim(stage)
    del bare["commits"]
    if stage is Stage.TEST:
        del bare["files_changed"]
    jsonschema.validate(bare, schema)
    prompt = render_prompt(stage, task_id="t1", title="x", body="")
    assert "files_changed" in prompt and "commits (SHAs" in prompt and "THIS pass only" in prompt


def test_the_test_personas_ask_for_the_claims() -> None:
    repo = Path(__file__).resolve().parent.parent
    for persona in (".claude/agents/test-validator.md", ".codex/agents/test-validator.toml",
                    "templates/project-default/agents/test-validator.md"):
        assert "also return `files_changed` and `commits`" in (repo / persona).read_text()
