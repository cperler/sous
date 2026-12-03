"""The deterministic ENGINE-lane intake runner: worktree/baseline in
shell, no model call. Real-git-in-tmp coverage (mirrors tests/test_checkpoint.py)."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

from adapters.execution.deterministic_setup import DeterministicSetupRunner
from orchestrator.schemas.enums import ExecutionMode, Provider, ResultStatus, Stage
from orchestrator.schemas.work import LanePolicy, WorkItem

_ENGINE = LanePolicy(execution_mode=ExecutionMode.ENGINE, provider=Provider.NONE, allow_fallback=False)


class _Proj:
    """A project WITHOUT setup_task -> exercises the built-in git logic. Noop install,
    fast real unit-test command (so the baseline is genuinely captured)."""

    def install_cmd(self) -> list[str]:
        return ["true"]

    def test_unit_cmd(self, files=None) -> list[str]:
        return ["sh", "-c", "exit 0"]


def _wi(task: str = "#7", context: dict | None = None) -> WorkItem:
    return WorkItem.create(
        id="wi-1", run_id="r1", task_id=task, stage=Stage.INTAKE, prompt="p",
        schema_ref="intake", model="engine", lane_policy=_ENGINE, created_at="now",
        checkpoint_tag="task/r1/-7/intake/0", context=context,
    )


def _git_repo(path: Path) -> None:
    subprocess.run(["git", "init", "-q"], cwd=path, check=True)
    subprocess.run(["git", "-c", "user.email=t@t", "-c", "user.name=t",
                    "commit", "--allow-empty", "-qm", "init"], cwd=path, check=True)


def _commit(path: Path, name: str, content: str, msg: str) -> None:
    (path / name).write_text(content)
    subprocess.run(["git", "add", name], cwd=path, check=True)
    subprocess.run(["git", "-c", "user.email=t@t", "-c", "user.name=t",
                    "commit", "-qm", msg], cwd=path, check=True)


def _head(path: Path) -> str:
    return subprocess.run(["git", "rev-parse", "HEAD"], cwd=path,
                          capture_output=True, text=True).stdout.strip()


def _branch(path: Path) -> str:
    return subprocess.run(["git", "rev-parse", "--abbrev-ref", "HEAD"], cwd=path,
                          capture_output=True, text=True).stdout.strip()


def test_real_git_setup_creates_worktree_and_tags(tmp_path, monkeypatch) -> None:
    _git_repo(tmp_path)
    monkeypatch.chdir(tmp_path)

    res = DeterministicSetupRunner(_Proj()).dispatch(_wi())

    assert res.status is ResultStatus.SUCCESS
    assert res.model == "engine"  # the $0 sentinel, not a real model
    assert (res.lane_used.execution_mode, res.lane_used.provider) == (
        ExecutionMode.ENGINE, Provider.NONE)
    out = res.structured_output
    assert out["branch"] == "task/7" and out["baseline_captured"] is True
    assert out["baseline_failures"] == [] and "green at base" in out["baseline"]
    wt = Path(out["worktree"])
    assert wt.exists() and (wt / ".git").exists()  # a real linked worktree
    branches = subprocess.run(["git", "branch"], cwd=tmp_path, capture_output=True, text=True).stdout
    assert "task/7" in branches
    assert res.checkpoint and res.checkpoint["tag"] == "task/r1/-7/intake/0"  # baseline anchor


def test_explicit_repo_root_used_instead_of_cwd(tmp_path, monkeypatch) -> None:
    """#42: when the project exposes ``repo_root``, intake discovers the repo from that
    explicit path — NOT process CWD. Proven by chdir'ing to a NON-git dir: a CWD-bound
    lookup would fail 'not inside a git repository', so success can only come from the
    explicit path."""
    repo = tmp_path / "product"
    repo.mkdir()
    _git_repo(repo)
    elsewhere = tmp_path / "not-a-repo"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)  # process CWD is deliberately NOT the (or any) git repo

    class P(_Proj):
        repo_root = str(repo)

    res = DeterministicSetupRunner(P()).dispatch(_wi())

    assert res.status is ResultStatus.SUCCESS
    out = res.structured_output
    assert out["branch"] == "task/7"
    # the worktree was created under the EXPLICIT repo, not under CWD.
    wt = Path(out["worktree"])
    assert wt.exists() and str(wt).startswith(str(repo))
    assert not (elsewhere / ".worktrees").exists()


def test_reuse_existing_worktree_is_idempotent(tmp_path, monkeypatch) -> None:
    _git_repo(tmp_path)
    monkeypatch.chdir(tmp_path)
    runner = DeterministicSetupRunner(_Proj())

    first = runner.dispatch(_wi())
    second = runner.dispatch(_wi())  # retry: reuse the same worktree, no error

    assert first.status is second.status is ResultStatus.SUCCESS
    assert first.structured_output["worktree"] == second.structured_output["worktree"]


def test_non_git_dir_fails_cleanly(tmp_path, monkeypatch) -> None:
    monkeypatch.chdir(tmp_path)  # a bare tmp dir, not a git repo

    res = DeterministicSetupRunner(_Proj()).dispatch(_wi())

    assert res.status is ResultStatus.FAILURE  # a classifiable failure, not a schema_violation
    assert "git" in (res.error or "").lower()


def test_dispatch_yields_failure_when_setup_task_raises(tmp_path, monkeypatch) -> None:
    # Every dispatch MUST yield a StageResult — a raising setup_task (or a _git timeout)
    # must become FAILURE, never an escaped exception that leaves the lease held.
    monkeypatch.chdir(tmp_path)

    class P:
        def install_cmd(self) -> list[str]:
            return ["true"]

        def setup_task(self, task_id: str) -> dict:
            raise RuntimeError("boom")

    res = DeterministicSetupRunner(P()).dispatch(_wi())

    assert res.status is ResultStatus.FAILURE
    assert "boom" in (res.error or "")


def test_baseline_not_fabricated_without_test_command(tmp_path, monkeypatch) -> None:
    """The old stub reported baseline_captured=True without running anything. Honest
    now: no unit-test command (or the ["true"] no-op sentinel) => captured False."""
    _git_repo(tmp_path)
    monkeypatch.chdir(tmp_path)

    class P:
        def install_cmd(self) -> list[str]:
            return ["true"]

        def test_unit_cmd(self, files=None) -> list[str]:
            return ["true"]  # the no-op sentinel: nothing actually runs

    res = DeterministicSetupRunner(P()).dispatch(_wi())

    assert res.status is ResultStatus.SUCCESS  # setup itself is fine
    out = res.structured_output
    assert out["baseline_captured"] is False
    assert "no unit-test command" in out["baseline"]


def test_red_baseline_records_classified_failures(tmp_path, monkeypatch) -> None:
    _git_repo(tmp_path)
    monkeypatch.chdir(tmp_path)

    class _Classifier:
        def classify(self, test_output):
            from orchestrator.failure_classifier import Failure

            return [
                Failure(test=line.split(" ", 1)[1], kind="unit")
                for line in test_output.splitlines()
                if line.startswith("FAILED ")
            ]

        def impacted_tests(self, changed_files):
            return []

    class P:
        classifier = _Classifier()

        def install_cmd(self) -> list[str]:
            return ["true"]

        def test_unit_cmd(self, files=None) -> list[str]:
            return ["sh", "-c", "echo 'FAILED tests/test_x.py::t1'; exit 1"]

    res = DeterministicSetupRunner(P()).dispatch(_wi())

    out = res.structured_output
    assert out["baseline_captured"] is True  # the suite RAN — red is still a baseline
    assert out["baseline_failures"] == ["tests/test_x.py::t1"]
    assert "RED at base" in out["baseline"] and "1 known-failing" in out["baseline"]


def test_dep_branch_composed_into_dependent_worktree(tmp_path, monkeypatch) -> None:
    """#216: a dependent's worktree provably CONTAINS its dependency's shared-signature
    change (the reduced #161/#194 ModelId scenario), so its gate runs against composed
    code — not pre-dep trunk. The base_sha the TEST stage will diff from is captured AFTER
    the merge, and the merged branch is recorded in composed_deps + the baseline note."""
    _git_repo(tmp_path)
    monkeypatch.chdir(tmp_path)
    # The pre-#161 world: a shared module typed permissively as ``str``.
    _commit(tmp_path, "shared.py", "model: str = 'x'\n", "add shared")
    base = _head(tmp_path)
    default = _branch(tmp_path)
    # A DEPENDENCY branch tightens the shared signature (the #161 ModelId retype).
    subprocess.run(["git", "checkout", "-q", "-b", "task/dep"], cwd=tmp_path, check=True)
    _commit(tmp_path, "shared.py", "ModelId = str\nmodel: ModelId = 'x'\n", "retype (#161)")
    subprocess.run(["git", "checkout", "-q", default], cwd=tmp_path, check=True)

    res = DeterministicSetupRunner(_Proj()).dispatch(
        _wi(context={"dep_branches": ["task/dep"]})
    )

    assert res.status is ResultStatus.SUCCESS
    out = res.structured_output
    wt = Path(out["worktree"])
    # The dependency's change is physically present in the dependent's worktree.
    assert "ModelId" in (wt / "shared.py").read_text()
    assert out["composed_deps"] == ["task/dep"]
    assert "composed deps: task/dep" in out["baseline"]
    # base_sha advanced past the run base (it reflects the composed HEAD).
    assert out["base_sha"] and out["base_sha"] != base


def test_dep_branch_merge_conflict_fails_loudly(tmp_path, monkeypatch) -> None:
    """#216: a conflict between a dependency and the dependent's base surfaces as a setup
    FAILURE naming the conflicting branch — never a silent green pass on a half-composed
    tree. The worktree is rolled back (merge --abort) so a retry starts clean."""
    _git_repo(tmp_path)
    monkeypatch.chdir(tmp_path)
    _commit(tmp_path, "shared.py", "v = 1\n", "base A")
    default = _branch(tmp_path)
    subprocess.run(["git", "branch", "task/dep"], cwd=tmp_path, check=True)  # branch at A
    subprocess.run(["git", "checkout", "-q", "task/dep"], cwd=tmp_path, check=True)
    _commit(tmp_path, "shared.py", "v = 2\n", "dep edit")
    subprocess.run(["git", "checkout", "-q", default], cwd=tmp_path, check=True)
    _commit(tmp_path, "shared.py", "v = 3\n", "base B (diverged)")  # conflicts with dep

    res = DeterministicSetupRunner(_Proj()).dispatch(
        _wi(context={"dep_branches": ["task/dep"]})
    )

    assert res.status is ResultStatus.FAILURE
    err = (res.error or "").lower()
    assert "conflict" in err and "task/dep" in (res.error or "")


def test_no_dep_branches_is_byte_identical_base_only(tmp_path, monkeypatch) -> None:
    """#216: a task with no dep_branches (single-task run / disjoint batch) behaves exactly
    as before — base_sha is the run base, and no dep is composed."""
    _git_repo(tmp_path)
    monkeypatch.chdir(tmp_path)
    _commit(tmp_path, "f.py", "x = 1\n", "seed")
    head = _head(tmp_path)

    res = DeterministicSetupRunner(_Proj()).dispatch(_wi())  # no context / no deps

    assert res.status is ResultStatus.SUCCESS
    out = res.structured_output
    assert out["base_sha"] == head  # worktree HEAD == run base, unchanged
    assert out["composed_deps"] == []
    assert "composed deps" not in out["baseline"]


def test_project_setup_task_override_skips_git(tmp_path, monkeypatch) -> None:
    monkeypatch.chdir(tmp_path)  # NOT a git repo — the override must not touch git
    worktree = tmp_path / "custom-worktree"
    worktree.mkdir()

    class P:
        def install_cmd(self) -> list[str]:
            return ["true"]

        def setup_task(self, task_id: str) -> dict:
            return {"branch": f"b/{task_id.lstrip('#')}", "worktree": str(worktree),
                    "baseline_captured": True}

    res = DeterministicSetupRunner(P()).dispatch(_wi())

    assert res.status is ResultStatus.SUCCESS
    assert res.structured_output["branch"] == "b/7"
    assert not (tmp_path / ".worktrees").exists()


def test_project_setup_task_override_repairs_sibling_environment_before_baseline(
    tmp_path, monkeypatch
) -> None:
    """Custom provisioning cannot carry a sibling environment into baseline tests."""
    monkeypatch.chdir(tmp_path)  # NOT a git repo — setup_task remains the provisioning seam
    worktree = tmp_path / "review"
    sibling = tmp_path / "sibling" / ".venv"
    (worktree / ".venv").mkdir(parents=True)
    sibling.mkdir(parents=True)
    (worktree / ".venv" / "origin").write_text(f"{sibling}\n")

    class P:
        def install_cmd(self) -> list[str]:
            return ["sh", "-c", "mkdir -p .venv && pwd > .venv/origin"]

        def test_unit_cmd(self, files=None) -> list[str]:
            return [
                "sh", "-c",
                'test "$(cat .venv/origin)" = "$PWD" && touch baseline-ran',
            ]

        def fresh_install_paths(self) -> list[str]:
            return [".venv"]

        def worktree_origin_probes(self) -> list[tuple[str, list[str]]]:
            return [("environment source", ["sh", "-c", "cat .venv/origin"])]

        def setup_task(self, task_id: str) -> dict:
            return {
                "branch": f"b/{task_id.lstrip('#')}",
                "worktree": str(worktree),
                # These unverified claims must be replaced by the harness-owned baseline.
                "baseline_captured": True,
                "baseline_failures": ["bogus"],
            }

    res = DeterministicSetupRunner(P()).dispatch(_wi())

    assert res.status is ResultStatus.SUCCESS
    assert res.structured_output["baseline_captured"] is True
    assert res.structured_output["baseline_failures"] == []
    assert (worktree / "baseline-ran").exists()
    assert (worktree / ".venv" / "origin").read_text().strip() == str(worktree)
    # Since #381 the inherited environment is discarded on provisioning grounds alone, so the
    # sibling is gone BEFORE any probe could report a mismatch. The discard is the record.
    reset = next(
        notice for notice in res.execution_notices
        if notice["notice"] == "worktree_environment_reset"
    )
    assert reset["expected_worktree"] == str(worktree.resolve())
    assert not any(
        notice["notice"] == "worktree_origin_mismatch" for notice in res.execution_notices
    )
    assert not sibling.joinpath("origin").exists()  # cleanup never escaped the worktree


def test_probeless_override_still_discards_inherited_environment(
    tmp_path, monkeypatch
) -> None:
    """Declaring fresh_install_paths without probes must not trust an inherited environment.

    worktree_origin_probes is optional by contract, so verification returns a trusted SKIP.
    Before #381's fix that let a copied .venv survive an installer which preserves stale
    launchers — the false green this whole mechanism exists to prevent.
    """
    monkeypatch.chdir(tmp_path)
    worktree = tmp_path / "review"
    sibling = tmp_path / "sibling" / ".venv"
    (worktree / ".venv").mkdir(parents=True)
    sibling.mkdir(parents=True)
    # A stale launcher an incremental `uv sync`-style install would leave untouched.
    (worktree / ".venv" / "origin").write_text(f"{sibling}\n")

    class P:
        def install_cmd(self) -> list[str]:
            # Incremental: only writes origin when the environment was actually removed.
            return ["sh", "-c", "mkdir -p .venv && [ -f .venv/origin ] || pwd > .venv/origin"]

        def test_unit_cmd(self, files=None) -> list[str]:
            return ["sh", "-c", 'test "$(cat .venv/origin)" = "$PWD" && touch baseline-ran']

        def fresh_install_paths(self) -> list[str]:
            return [".venv"]

        # NOTE: no worktree_origin_probes — the supported, unverifiable configuration.

        def setup_task(self, task_id: str) -> dict:
            return {"branch": f"b/{task_id.lstrip('#')}", "worktree": str(worktree)}

    res = DeterministicSetupRunner(P()).dispatch(_wi())

    assert res.status is ResultStatus.SUCCESS
    # The sibling-pointing launcher is gone: the install rebuilt it in THIS worktree.
    assert (worktree / ".venv" / "origin").read_text().strip() == str(worktree)
    assert (worktree / "baseline-ran").exists()
    assert res.structured_output["baseline_captured"] is True
    # The discard is auditable even though no probe reported a mismatch.
    reset = next(
        notice for notice in res.execution_notices
        if notice["notice"] == "worktree_environment_reset"
    )
    assert reset["expected_worktree"] == str(worktree.resolve())
    assert reset["reason"] == "freshly provisioned worktree"


def test_project_setup_task_override_refuses_unrepairable_sibling_environment(
    tmp_path, monkeypatch
) -> None:
    """A stale override environment cannot retain a fabricated green baseline claim."""
    monkeypatch.chdir(tmp_path)
    worktree = tmp_path / "review"
    sibling = tmp_path / "sibling" / ".venv"
    (worktree / ".venv").mkdir(parents=True)
    sibling.mkdir(parents=True)
    (worktree / ".venv" / "origin").write_text(f"{sibling}\n")

    class P:
        def install_cmd(self) -> list[str]:
            return ["true"]  # cannot recreate the removed environment

        def test_unit_cmd(self, files=None) -> list[str]:
            return ["sh", "-c", "touch should-not-run"]

        def fresh_install_paths(self) -> list[str]:
            return [".venv"]

        def worktree_origin_probes(self) -> list[tuple[str, list[str]]]:
            return [("environment source", ["sh", "-c", "cat .venv/origin"])]

        def setup_task(self, task_id: str) -> dict:
            return {
                "branch": f"b/{task_id.lstrip('#')}",
                "worktree": str(worktree),
                "baseline_captured": True,
            }

    res = DeterministicSetupRunner(P()).dispatch(_wi())

    assert res.status is ResultStatus.FAILURE
    assert not (worktree / "should-not-run").exists()
    # The stale environment is discarded first; the installer cannot rebuild it, so the
    # post-install probe has nothing to resolve and fails closed rather than passing.
    assert not (worktree / ".venv").exists()
    failed = next(
        notice for notice in res.execution_notices
        if notice["notice"] == "worktree_origin_probe_failed"
    )
    assert failed["expected_worktree"] == str(worktree)
    assert failed["probe"] == "environment source"


# --- #385: uncommitted work inherited from a previous, dead run ---------------------------


def _dirty(path: Path) -> None:
    """Leave a staged, an unstaged, and an untracked change behind — the shape a run that
    died mid-flight (rate-limited at DELIVER) leaves in its worktree."""
    _commit(path, "tracked.txt", "base\n", "tracked")
    (path / "tracked.txt").write_text("edited by a dead run\n")  # unstaged
    (path / "staged.txt").write_text("staged\n")
    subprocess.run(["git", "add", "staged.txt"], cwd=path, check=True)
    (path / "untracked.txt").write_text("untracked\n")  # untracked


def test_reused_dirty_worktree_is_reported_and_evented(tmp_path, monkeypatch) -> None:
    """The near-miss this exists for: a dead run left finished work uncommitted, the next
    run REUSES that worktree, and intake must SAY SO — in its output, in the folded context,
    and in the event stream — instead of letting IMPLEMENT discover it by overwriting it."""
    _git_repo(tmp_path)
    monkeypatch.chdir(tmp_path)
    runner = DeterministicSetupRunner(_Proj())

    first = runner.dispatch(_wi())
    worktree = Path(first.structured_output["worktree"])
    assert first.structured_output["inherited_changes_count"] == 0  # fresh: explicitly clean
    _dirty(worktree)  # a previous run dies here, leaving work uncommitted

    second = runner.dispatch(_wi())  # a NEW run picks the task back up

    out = second.structured_output
    assert second.status is ResultStatus.SUCCESS  # reporting it is not a failure
    assert out["inherited_changes_count"] == 3
    entries = out["inherited_changes"]
    assert {line.split()[-1] for line in entries} == {
        "tracked.txt", "staged.txt", "untracked.txt"}
    assert "did not make them" in out["inherited_changes_note"]
    notice = next(n for n in second.execution_notices
                  if n["notice"] == "worktree_inherited_changes")
    assert notice["count"] == 3 and notice["expected_worktree"] == str(worktree)
    # Report, don't act: the inherited work is still there, untouched.
    assert (worktree / "untracked.txt").exists()
    assert (worktree / "tracked.txt").read_text() == "edited by a dead run\n"


def test_clean_reused_worktree_reports_clean_without_a_notice(tmp_path, monkeypatch) -> None:
    """An ordinary in-run retry must stay quiet: an explicit clean signal (so 'clean' and
    'never looked' don't read alike) and no warning event."""
    _git_repo(tmp_path)
    monkeypatch.chdir(tmp_path)
    runner = DeterministicSetupRunner(_Proj())

    runner.dispatch(_wi())
    second = runner.dispatch(_wi())

    out = second.structured_output
    assert out["inherited_changes"] == [] and out["inherited_changes_count"] == 0
    assert out["inherited_changes_note"].startswith("clean")
    assert not any(n["notice"] == "worktree_inherited_changes"
                   for n in second.execution_notices)


def test_install_artifacts_are_not_reported_as_inherited(tmp_path, monkeypatch) -> None:
    """The read happens BEFORE install, so this run's own dependency artifacts can never be
    mistaken for a dead run's leftovers."""
    _git_repo(tmp_path)
    monkeypatch.chdir(tmp_path)

    class P(_Proj):
        def install_cmd(self) -> list[str]:
            return ["sh", "-c", "echo junk > installed-artifact.txt"]

    res = DeterministicSetupRunner(P()).dispatch(_wi())

    out = res.structured_output
    assert (Path(out["worktree"]) / "installed-artifact.txt").exists()  # install really ran
    assert out["inherited_changes"] == [] and out["inherited_changes_count"] == 0


def test_large_inherited_diff_is_truncated_but_the_count_is_true(tmp_path, monkeypatch) -> None:
    """A 2,400-line rewrite starts as a few dozen files: the LIST is bounded for the prompt,
    while the COUNT stays honest so nobody reads the cap as the size of the loss."""
    _git_repo(tmp_path)
    monkeypatch.chdir(tmp_path)
    runner = DeterministicSetupRunner(_Proj())

    worktree = Path(runner.dispatch(_wi()).structured_output["worktree"])
    for i in range(25):
        (worktree / f"f{i:02d}.txt").write_text("x\n")

    out = runner.dispatch(_wi()).structured_output

    assert out["inherited_changes_count"] == 25  # the truth
    assert len(out["inherited_changes"]) == 21  # 20 entries + the explicit tail
    assert out["inherited_changes"][-1] == "… (5 more)"


def test_unreadable_status_never_reports_clean(tmp_path, monkeypatch) -> None:
    """A git that cannot answer must yield UNKNOWN, not a fabricated clean tree: the note
    says unreadable, the count is absent (absent = unknown), and it is evented."""
    _git_repo(tmp_path)
    monkeypatch.chdir(tmp_path)
    import adapters.execution.deterministic_setup as ds

    real_git = ds._git

    def flaky_git(cwd: str, *args: str):
        if args[:1] == ("status",):
            raise subprocess.TimeoutExpired(cmd="git status", timeout=1)
        return real_git(cwd, *args)

    monkeypatch.setattr(ds, "_git", flaky_git)
    res = DeterministicSetupRunner(_Proj()).dispatch(_wi())

    out = res.structured_output
    assert res.status is ResultStatus.SUCCESS  # never fatal
    assert out["inherited_changes_note"].startswith("unreadable: TimeoutExpired")
    assert "inherited_changes_count" not in out  # absent = unknown, never 0
    assert any(n["notice"] == "worktree_status_unreadable" for n in res.execution_notices)


def test_non_git_override_worktree_reports_n_a_without_a_warning(tmp_path, monkeypatch) -> None:
    """A project ``setup_task`` may legitimately provision a non-git worktree; that is an
    honest n/a, not a fault — so it must not cry wolf on every dispatch."""
    monkeypatch.chdir(tmp_path)  # deliberately NOT a git repo
    worktree = tmp_path / "custom"
    worktree.mkdir()

    class P(_Proj):
        def setup_task(self, task_id: str) -> dict:
            return {"branch": "b/7", "worktree": str(worktree), "baseline_captured": False}

    res = DeterministicSetupRunner(P()).dispatch(_wi())

    out = res.structured_output
    assert out["inherited_changes_note"] == "n/a (not a git worktree)"
    assert not any(n["notice"] in ("worktree_inherited_changes", "worktree_status_unreadable")
                   for n in res.execution_notices)


def test_override_worktree_reports_inherited_changes(tmp_path, monkeypatch) -> None:
    """The provisioning override is a seam, not an exemption (the #381 review lesson): a
    dirty directory handed back by ``setup_task`` is reported the same way, and the
    engine-verified fields override whatever the project claimed."""
    repo = tmp_path / "product"
    repo.mkdir()
    _git_repo(repo)
    monkeypatch.chdir(tmp_path)
    _dirty(repo)

    class P(_Proj):
        def setup_task(self, task_id: str) -> dict:
            return {
                "branch": "b/7",
                "worktree": str(repo),
                "inherited_changes": ["a lie the project told"],  # must not survive
                "inherited_changes_note": "clean",
            }

    out = DeterministicSetupRunner(P()).dispatch(_wi()).structured_output

    assert out["inherited_changes_count"] == 3
    assert "a lie the project told" not in out["inherited_changes"]
    assert "did not make them" in out["inherited_changes_note"]


def test_inherited_changes_survive_a_failed_intake(tmp_path, monkeypatch) -> None:
    """A FAILED intake is exactly when a human most needs to know the tree was already
    dirty, so the report must not be swallowed when install/origin verification aborts."""
    monkeypatch.chdir(tmp_path)
    repo = tmp_path / "product"
    repo.mkdir()
    _git_repo(repo)
    _dirty(repo)
    (repo / ".venv").mkdir()
    (repo / ".venv" / "origin").write_text(f"{tmp_path / 'sibling'}\n")

    class P(_Proj):
        def fresh_install_paths(self) -> list[str]:
            return [".venv"]

        def worktree_origin_probes(self) -> list[tuple[str, list[str]]]:
            return [("environment source", ["sh", "-c", "cat .venv/origin"])]

        def setup_task(self, task_id: str) -> dict:
            return {"branch": "b/7", "worktree": str(repo), "baseline_captured": True}

    res = DeterministicSetupRunner(P()).dispatch(_wi())

    assert res.status is ResultStatus.FAILURE  # the origin refusal still stands
    inherited = next(n for n in res.execution_notices
                     if n["notice"] == "worktree_inherited_changes")
    assert inherited["count"] == 4  # the three dirty entries plus the stale .venv


# --- #591: what lint and typecheck already report at base ------------------------------

_RED_LINT = ["sh", "-c", "echo 'a.py:3:1: E722 bare'; echo 'Found 1 error.'; exit 1"]


class _LintProj(_Proj):
    """Lint is red at base, typecheck is green, and each run is counted in a file."""

    def __init__(self, counter: Path, lint: list[str] | None = None) -> None:
        self.counter = counter
        self.lint = lint or _RED_LINT

    def typecheck_cmd(self) -> list[str]:
        return ["sh", "-c", f"echo lint >> {self.counter}; " + self.lint[2]]

    def types_cmd(self) -> list[str]:
        return ["sh", "-c", "exit 0"]


def test_intake_records_lint_findings_at_base(tmp_path, monkeypatch) -> None:
    _git_repo(tmp_path)
    monkeypatch.chdir(tmp_path)
    out = DeterministicSetupRunner(_LintProj(tmp_path / ".git" / "n")).dispatch(_wi())
    assert out.status is ResultStatus.SUCCESS
    assert out.structured_output["baseline_lint"] == ["a.py: E722 bare"]
    note = out.structured_output["baseline_lint_note"]
    assert "lint: 1 finding(s)" in note and "typecheck: green" in note


def test_intake_without_lint_commands_records_an_empty_baseline(tmp_path, monkeypatch) -> None:
    _git_repo(tmp_path)
    monkeypatch.chdir(tmp_path)
    out = DeterministicSetupRunner(_Proj()).dispatch(_wi())
    assert out.structured_output["baseline_lint"] == []
    assert out.structured_output["baseline_lint_note"].startswith("n/a")


def test_noop_lint_command_is_not_run(tmp_path, monkeypatch) -> None:
    class _Noop(_Proj):
        def typecheck_cmd(self) -> list[str]:
            return ["true"]

    _git_repo(tmp_path)
    monkeypatch.chdir(tmp_path)
    out = DeterministicSetupRunner(_Noop()).dispatch(_wi())
    assert out.structured_output["baseline_lint_note"].startswith("n/a")


def test_lint_baseline_is_shared_across_same_tree_tasks(tmp_path, monkeypatch) -> None:
    _git_repo(tmp_path)
    monkeypatch.chdir(tmp_path)
    counter = tmp_path / ".git" / "lint-runs"
    runner = DeterministicSetupRunner(_LintProj(counter), baseline_cache_dir=tmp_path / ".git" / "c")
    first = runner.dispatch(_wi("#7"))
    second = runner.dispatch(_wi("#8"))
    assert first.structured_output["baseline_lint"] == ["a.py: E722 bare"]
    assert second.structured_output["baseline_lint"] == ["a.py: E722 bare"]
    assert "reused from #7" in second.structured_output["baseline_lint_note"]
    assert counter.read_text().splitlines() == ["lint"]  # one machine, one run


def test_dirty_worktree_records_no_lint_baseline(tmp_path, monkeypatch) -> None:
    """A dead run's lint error must not be recorded as pre-existing."""
    _git_repo(tmp_path)
    monkeypatch.chdir(tmp_path)
    counter = tmp_path / ".git" / "lint-runs"
    project = _LintProj(counter)
    assert DeterministicSetupRunner(project).dispatch(_wi()).status is ResultStatus.SUCCESS
    counter.unlink()
    (tmp_path / ".worktrees" / "7" / "leftover.py").write_text("x = 1\n")
    out = DeterministicSetupRunner(project).dispatch(_wi())
    assert out.structured_output["baseline_lint"] == []
    assert "not verifiably clean" in out.structured_output["baseline_lint_note"]
    assert not counter.exists()


def test_unreadable_lint_output_never_fabricates_a_baseline(tmp_path, monkeypatch) -> None:
    _git_repo(tmp_path)
    monkeypatch.chdir(tmp_path)
    project = _LintProj(tmp_path / ".git" / "n", ["sh", "-c", "echo crashed; exit 2"])
    out = DeterministicSetupRunner(project).dispatch(_wi())
    assert out.status is ResultStatus.SUCCESS  # never fatal
    assert out.structured_output["baseline_lint"] == []
    assert any(n.get("notice") == "lint_baseline_not_captured" and n["leg"] == "lint"
               for n in out.execution_notices)


def test_unrunnable_lint_command_never_fails_intake(tmp_path, monkeypatch) -> None:
    class _Missing(_Proj):
        def typecheck_cmd(self) -> list[str]:
            return ["/no/such/linter"]

    _git_repo(tmp_path)
    monkeypatch.chdir(tmp_path)
    out = DeterministicSetupRunner(_Missing()).dispatch(_wi())
    assert out.status is ResultStatus.SUCCESS
    assert out.structured_output["baseline_lint"] == []
    assert "FileNotFoundError" in out.structured_output["baseline_lint_note"]
    assert "lint_baseline_not_captured" in [n["notice"] for n in out.execution_notices]


def test_lint_leg_timeout_is_recorded_not_raised(tmp_path, monkeypatch) -> None:
    def timed_out(*_args, **_kwargs):
        raise subprocess.TimeoutExpired("ruff", 300)

    monkeypatch.setattr(subprocess, "run", timed_out)
    result = DeterministicSetupRunner._run_lint_leg(tmp_path, ["ruff"])
    assert result["captured"] is False and "TimeoutExpired" in result["note"]


def test_setup_task_override_records_the_lint_baseline(tmp_path) -> None:
    worktree = tmp_path / "wt"
    worktree.mkdir()
    _git_repo(worktree)

    class _Override(_LintProj):
        def setup_task(self, task_id: str) -> dict:
            return {"branch": f"task/{task_id}", "worktree": str(worktree)}

    out = DeterministicSetupRunner(_Override(tmp_path / "n")).dispatch(_wi())
    assert out.status is ResultStatus.SUCCESS
    assert out.structured_output["baseline_lint"] == ["a.py: E722 bare"]


def test_setup_task_override_on_a_non_git_directory_skips_the_lint_baseline(tmp_path) -> None:
    worktree = tmp_path / "wt"
    worktree.mkdir()

    class _Override(_LintProj):
        def setup_task(self, task_id: str) -> dict:
            return {"branch": f"task/{task_id}", "worktree": str(worktree)}

    out = DeterministicSetupRunner(_Override(tmp_path / "n")).dispatch(_wi())
    assert out.structured_output["baseline_lint"] == []


# --- #643/#599: a reused branch is measured from below its own commits ------------------


class _LineClassifier:
    def classify(self, test_output):
        from orchestrator.failure_classifier import Failure

        return [Failure(test=line.split(" ", 1)[1], kind="unit")
                for line in test_output.splitlines() if line.startswith("FAILED ")]


class _ContentProj(_Proj):
    """Tests and lint read the checkout: each ``*.bad`` file is one failing test and each
    ``*.lint`` file one lint finding. ``runs`` records the directory of every suite run."""

    classifier = _LineClassifier()

    def __init__(self, runs: Path) -> None:
        self.runs = runs

    def test_unit_cmd(self, files=None) -> list[str]:
        return ["sh", "-c", f"pwd -P >> {self.runs}; rc=0; for f in *.bad; do "
                            '[ -e "$f" ] && { echo "FAILED $f"; rc=1; }; done; exit $rc']

    def typecheck_cmd(self) -> list[str]:
        return ["sh", "-c", "rc=0; for f in *.lint; do "
                            '[ -e "$f" ] && { echo "$f:1:1: E722 bare"; rc=1; }; done; exit $rc']


def _run_git(path: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-c", "user.email=t@t", "-c", "user.name=t", *args],
        cwd=path, check=True, capture_output=True, text=True,
    ).stdout.strip()


def _reused_repo(tmp_path: Path, monkeypatch) -> tuple[Path, Path, _ContentProj]:
    """A repo with one commit, set up once for #7: ``(repo, task worktree, project)``."""
    repo = tmp_path / "repo"
    repo.mkdir()
    _git_repo(repo)
    _run_git(repo, "config", "user.email", "t@t")
    _run_git(repo, "config", "user.name", "t")
    _commit(repo, "seed.txt", "x\n", "seed")
    monkeypatch.chdir(repo)
    project = _ContentProj(tmp_path / "runs")
    assert DeterministicSetupRunner(project).dispatch(_wi()).status is ResultStatus.SUCCESS
    return repo, repo / ".worktrees" / "7", project


def _reuse_notice(res) -> dict:
    return next(n for n in res.execution_notices if n["notice"] == "setup_reused_branch")


def _changed(worktree: Path, base: str) -> list[str]:
    return _run_git(worktree, "diff", "--name-only", base).splitlines()


@pytest.mark.parametrize("worktree_removed", [False, True])
@pytest.mark.parametrize("trunk_advanced", [False, True])
def test_reused_branch_is_measured_from_its_fork_point(
    tmp_path, monkeypatch, worktree_removed, trunk_advanced
) -> None:
    repo, wt, project = _reused_repo(tmp_path, monkeypatch)
    fork = _head(repo)
    _commit(wt, "own.bad", "", "break a test")
    _commit(wt, "own.lint", "", "add a lint error")
    tip = _head(wt)
    if trunk_advanced:
        _commit(repo, "later.txt", "", "trunk moved on")
    if worktree_removed:  # the branch outlives its worktree, so setup re-creates one
        _run_git(repo, "worktree", "remove", "--force", str(wt))
    project.runs.unlink()

    res = DeterministicSetupRunner(project).dispatch(_wi())

    assert res.status is ResultStatus.SUCCESS
    out = res.structured_output
    assert out["base_sha"] == fork == _run_git(wt, "merge-base", _head(repo), "HEAD")
    assert out["baseline_captured"] is True and out["baseline_failures"] == []
    assert out["baseline_lint"] == [] and "lint: green" in out["baseline_lint_note"]
    assert f"carrying 2 earlier commit(s) off {fork[:12]}" in out["baseline"]
    notice = _reuse_notice(res)
    assert notice["count"] == 2 and notice["base_sha"] == fork and notice["head"] == tip
    assert notice["commits"][1].endswith(" break a test")
    assert notice["commits"][0] == f"{tip} add a lint error"
    # The suite ran once, outside the task worktree, and the scratch checkout is gone.
    (ran_in,) = project.runs.read_text().splitlines()
    assert Path(ran_in) != wt.resolve() and not Path(ran_in).exists()
    assert _run_git(repo, "worktree", "list", "--porcelain").count("worktree ") == 2
    # The task's own work is untouched, and the checkpoint is still its tip.
    assert _head(wt) == tip and _run_git(wt, "status", "--porcelain") == ""
    assert res.checkpoint["sha"] == tip


def test_reused_branch_still_records_what_was_red_at_the_fork_point(
    tmp_path, monkeypatch
) -> None:
    repo, wt, project = _reused_repo(tmp_path, monkeypatch)
    _run_git(repo, "worktree", "remove", "--force", str(wt))
    _run_git(repo, "branch", "-D", "task/7")
    _commit(repo, "old.bad", "", "already broken on trunk")
    _commit(repo, "old.lint", "", "already a lint error on trunk")
    runner = DeterministicSetupRunner(project)
    runner.dispatch(_wi())
    _commit(wt, "own.bad", "", "break another test")

    out = runner.dispatch(_wi()).structured_output

    assert out["baseline_failures"] == ["old.bad"]
    assert out["baseline_lint"] == ["old.lint: E722 bare"]


def test_reused_branch_shares_the_baseline_of_a_sibling_at_the_same_base(
    tmp_path, monkeypatch
) -> None:
    repo, wt, project = _reused_repo(tmp_path, monkeypatch)
    _commit(wt, "own.bad", "", "break a test")
    runner = DeterministicSetupRunner(project, baseline_cache_dir=tmp_path / "cache")
    runner.dispatch(_wi("#8"))  # a fresh sibling, at the commit #7 forked from
    project.runs.unlink()

    out = runner.dispatch(_wi()).structured_output

    assert out["baseline_reused_from"] == "#8" and out["baseline_failures"] == []
    assert not project.runs.exists()


@pytest.mark.parametrize("merged_earlier", [False, True])
@pytest.mark.parametrize("trunk_advanced", [False, True])
def test_reused_branch_base_includes_composed_deps(
    tmp_path, monkeypatch, merged_earlier, trunk_advanced
) -> None:
    """#216 still holds: base_sha..worktree is the task's own change, without dep code."""
    repo, wt, project = _reused_repo(tmp_path, monkeypatch)
    if trunk_advanced:  # the dep forks later than the task, so its merge is a real one
        _commit(repo, "later.txt", "", "trunk moved on")
    _run_git(repo, "worktree", "add", "-q", "-b", "task/dep", str(tmp_path / "dep"))
    _commit(tmp_path / "dep", "dep.bad", "", "dependency work")
    if merged_earlier:
        _run_git(wt, "merge", "--no-edit", "task/dep")
    _commit(wt, "own.bad", "", "own work")

    res = DeterministicSetupRunner(project).dispatch(_wi(context={"dep_branches": ["task/dep"]}))

    out = res.structured_output
    assert _changed(wt, out["base_sha"]) == ["own.bad"]
    assert out["baseline_failures"] == ["dep.bad"]  # the dependency's red, not the task's
    assert out["composed_deps"] == ["task/dep"]
    notice = _reuse_notice(res)
    assert [c.split(" ", 1)[1] for c in notice["commits"]] == ["own work"]


def test_hand_resolved_deps_fall_back_to_the_plain_fork_point(tmp_path, monkeypatch) -> None:
    """Two deps that conflict with each other merge only with the branch's own resolution,
    so the base cannot contain them. Intake goes on, and the notice says so."""
    repo, wt, project = _reused_repo(tmp_path, monkeypatch)
    fork = _head(repo)
    for name in ("a", "b"):
        _run_git(repo, "worktree", "add", "-q", "-b", f"task/{name}", str(tmp_path / name))
        _commit(tmp_path / name, "shared.txt", f"{name}\n", f"dep {name}")
    _commit(tmp_path / "a", "a.bad", "", "dep a breaks a test")
    _run_git(wt, "merge", "--no-edit", "task/a")
    subprocess.run(["git", "merge", "task/b"], cwd=wt, capture_output=True)  # conflicts
    (wt / "shared.txt").write_text("a and b\n")
    _run_git(wt, "commit", "-qam", "merge b by hand")
    _commit(wt, "own.bad", "", "own work")

    res = DeterministicSetupRunner(project).dispatch(
        _wi(context={"dep_branches": ["task/a", "task/b"]})
    )

    assert res.status is ResultStatus.SUCCESS
    out = res.structured_output
    assert out["base_sha"] == fork
    # Measured at the fork point itself, not with the first dep half-composed.
    assert out["baseline_captured"] is True and out["baseline_failures"] == []
    detail = _reuse_notice(res)["detail"]
    assert "dependencies not included in the base" in detail and "task/b" in detail


def test_branch_without_own_commits_keeps_the_worktree_head_as_base(
    tmp_path, monkeypatch
) -> None:
    """Fresh, retried, and dep-only branches take the ordinary path: no scratch checkout."""
    repo, wt, project = _reused_repo(tmp_path, monkeypatch)
    _commit(repo, "later.txt", "", "trunk moved on")  # trunk ahead of the branch is no reuse
    _run_git(repo, "worktree", "add", "-q", "-b", "task/dep", str(tmp_path / "dep"))
    _commit(tmp_path / "dep", "dep.txt", "", "dependency work")
    _run_git(repo, "commit", "--allow-empty", "-qm", "so the dep merge is a real merge")
    runner = DeterministicSetupRunner(project)
    deps = {"dep_branches": ["task/dep"]}
    project.runs.unlink()

    for task, context in (("#7", None), ("#8", None), ("#9", deps), ("#9", deps)):
        res = runner.dispatch(_wi(task, context))
        worktree = repo / ".worktrees" / task[1:]
        assert res.structured_output["base_sha"] == _head(worktree)
        assert res.structured_output["baseline"].startswith("isolated worktree off ")
        assert "setup_reused_branch" not in [n["notice"] for n in res.execution_notices]
        assert Path(project.runs.read_text().splitlines()[-1]) == worktree.resolve()


class _ScratchInstallFails(_ContentProj):
    """The install works in the task worktree and fails anywhere else."""

    def install_cmd(self) -> list[str]:
        return ["sh", "-c", 'case "$(pwd -P)" in */.worktrees/*) exit 0;; *) exit 3;; esac']


class _ScratchOriginFails(_ContentProj):
    """Outside the task worktree the toolchain resolves to someone else's directory."""

    def worktree_origin_probes(self) -> list[tuple[str, list[str]]]:
        return [("source", ["sh", "-c",
                            'case "$(pwd -P)" in */.worktrees/*) pwd -P;; *) echo /usr;; esac'])]


@pytest.mark.parametrize(("failing", "reason"), [
    (_ScratchInstallFails, "install failed (rc=3)"),
    (_ScratchOriginFails, "origin could not be verified"),
    (None, "git worktree add failed"),
])
def test_unusable_scratch_checkout_records_no_baseline(
    tmp_path, monkeypatch, failing, reason
) -> None:
    """Never fall back to the carried code: its failures would read as pre-existing."""
    from adapters.execution import deterministic_setup

    repo, wt, project = _reused_repo(tmp_path, monkeypatch)
    fork = _head(repo)
    _commit(wt, "own.bad", "", "break a test")
    project.runs.unlink()
    if failing is not None:
        project = failing(project.runs)
    else:
        real_git = deterministic_setup._git

        def no_scratch(cwd: str, *args: str):
            if args[:3] == ("worktree", "add", "--detach"):
                return subprocess.CompletedProcess(args, 128, "", "disk full")
            return real_git(cwd, *args)

        monkeypatch.setattr(deterministic_setup, "_git", no_scratch)

    res = DeterministicSetupRunner(project).dispatch(_wi())

    assert res.status is ResultStatus.SUCCESS
    out = res.structured_output
    assert out["base_sha"] == fork  # the diff range is still right
    assert out["baseline_captured"] is False and out["baseline_failures"] == []
    assert reason in out["baseline"] and reason in _reuse_notice(res)["detail"]
    assert out["baseline_lint"] == [] and reason in out["baseline_lint_note"]
    assert [n["leg"] for n in res.execution_notices
            if n["notice"] == "lint_baseline_not_captured"] == ["lint"]
    assert not project.runs.exists()  # no suite run at all
    assert _run_git(repo, "worktree", "list", "--porcelain").count("worktree ") == 2


@pytest.mark.parametrize(("command", "notice_name"), [
    ("merge-base", "setup_reused_branch"), ("log", "setup_base_unreadable"),
])
def test_unreadable_base_is_reported_never_guessed(
    tmp_path, monkeypatch, command, notice_name
) -> None:
    from adapters.execution import deterministic_setup

    _, wt, project = _reused_repo(tmp_path, monkeypatch)
    _commit(wt, "own.bad", "", "break a test")
    project.runs.unlink()
    real_git = deterministic_setup._git

    def failing_git(cwd: str, *args: str):
        if args[0] == command:
            raise subprocess.TimeoutExpired("git", 60)
        return real_git(cwd, *args)

    monkeypatch.setattr(deterministic_setup, "_git", failing_git)

    res = DeterministicSetupRunner(project).dispatch(_wi())

    assert res.status is ResultStatus.SUCCESS
    out = res.structured_output
    assert out["base_sha"] == "" and out["baseline_captured"] is False
    assert not project.runs.exists()
    notice = next(n for n in res.execution_notices if n["notice"] == notice_name)
    assert "TimeoutExpired" in notice["detail"]


def test_carried_commits_are_reported_when_intake_fails(tmp_path, monkeypatch) -> None:
    repo, wt, project = _reused_repo(tmp_path, monkeypatch)
    for i in range(22):
        _commit(wt, "own.txt", f"{i}\n", f"own {i}")

    class P(_ContentProj):
        def worktree_origin_probes(self) -> list[tuple[str, list[str]]]:
            return [("source", ["echo", "/usr"])]

    res = DeterministicSetupRunner(P(project.runs)).dispatch(_wi())

    assert res.status is ResultStatus.FAILURE
    notice = _reuse_notice(res)
    assert notice["base_sha"] == _head(repo)
    assert notice["count"] == 22 and len(notice["commits"]) == 21  # 20 listed, then "more"
    assert notice["commits"][-1] == "… (2 more)"


# --- #592: the base a task starts from, and leftover task branches ------------------------


@pytest.fixture
def remote(tmp_path, monkeypatch):
    """``(checkout, push)``: a checkout of a bare origin, and a function that commits to the
    origin from another clone, so the checkout is behind and has not fetched it."""
    cfg = tmp_path / "gitconfig"
    cfg.write_text("[user]\n\tname = t\n\temail = t@t\n[init]\n\tdefaultBranch = main\n")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(cfg))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    origin, other, repo = tmp_path / "origin.git", tmp_path / "other", tmp_path / "repo"
    _run_git(tmp_path, "init", "-q", "--bare", "-b", "main", str(origin))
    _run_git(tmp_path, "clone", "-q", str(origin), str(other))

    def push(name: str, branch: str = "main") -> str:
        _run_git(other, "checkout", "-q", "-B", branch)
        _commit(other, name, "", f"add {name}")
        _run_git(other, "push", "-q", "origin", branch)
        return _head(other)

    push("seed.txt")
    _run_git(tmp_path, "clone", "-q", str(origin), str(repo))
    (repo / ".git" / "info" / "exclude").write_text(".worktrees/\n")
    monkeypatch.chdir(repo)
    return repo, push


def _setup(project=None, context: dict | None = None):
    return DeterministicSetupRunner(project or _Proj()).dispatch(_wi(context=context))


def _notices(res) -> list[str]:
    """Setup's own notices, without the toolchain-origin ones these projects also raise."""
    return [n["notice"] for n in res.execution_notices if n["notice"].startswith("setup_")]


def _leftover(res) -> dict:
    (notice,) = [n for n in res.execution_notices if n["notice"] == "setup_leftover_branch"]
    return notice


def test_task_starts_from_the_remote_tip_not_the_stale_checkout(remote, tmp_path) -> None:
    repo, push = remote
    stale = _head(repo)
    tip = push("new.bad")

    res = _setup(_ContentProj(tmp_path / "runs"))

    out, wt = res.structured_output, repo / ".worktrees" / "7"
    assert out["base_sha"] == tip == _head(wt) and _branch(wt) == "task/7"
    assert out["baseline_failures"] == ["new.bad"]  # measured on the remote's code
    assert f"isolated worktree off {tip[:12]} (origin/main)" in out["baseline"]
    assert _notices(res) == []
    assert _head(repo) == stale and _branch(repo) == "main"  # the checkout is not touched
    # An upstream of origin/main would be DELIVER's first choice of base.
    assert _run_git(repo, "for-each-ref", "--format=%(upstream)", "refs/heads/task/7") == ""


@pytest.mark.parametrize("declared", [False, True])
def test_base_branch_other_than_main(remote, declared) -> None:
    repo, push = remote
    tip = push("release.txt", "release")

    class P(_Proj):
        base_branch = "release" if declared else None

    if not declared:
        _run_git(repo, "fetch", "-q")
        _run_git(repo, "remote", "set-head", "origin", "release")

    out = _setup(P()).structured_output
    assert out["base_sha"] == tip and "(origin/release)" in out["baseline"]


def test_explicit_base_ref_is_used_without_a_fetch(remote) -> None:
    repo, push = remote
    push("new.txt")
    res = DeterministicSetupRunner(_Proj(), base_ref="HEAD").dispatch(_wi())
    assert res.structured_output["base_sha"] == _head(repo) == _run_git(
        repo, "rev-parse", "origin/main"
    )


def test_without_a_remote_the_checkout_head_is_used_quietly(remote) -> None:
    repo, _ = remote
    _run_git(repo, "remote", "remove", "origin")
    _commit(repo, "local.txt", "", "local only")
    res = _setup()
    assert res.structured_output["base_sha"] == _head(repo)
    assert "(local HEAD)" in res.structured_output["baseline"] and _notices(res) == []


@pytest.mark.parametrize("fetched_before", [True, False])
def test_failed_fetch_is_reported(remote, tmp_path, fetched_before) -> None:
    repo, push = remote
    cached = _head(repo)
    push("new.txt")
    _run_git(repo, "remote", "set-url", "origin", str(tmp_path / "gone.git"))
    _commit(repo, "local.txt", "", "local only")
    if not fetched_before:
        _run_git(repo, "symbolic-ref", "-d", "refs/remotes/origin/HEAD")
        _run_git(repo, "update-ref", "-d", "refs/remotes/origin/main")

    res = _setup()

    assert res.status is ResultStatus.SUCCESS
    assert res.structured_output["base_sha"] == (cached if fetched_before else _head(repo))
    notice = next(n for n in res.execution_notices if n["notice"] == "setup_base_not_fetched")
    assert notice["base_ref"] == ("origin/main" if fetched_before else "HEAD")
    assert "git fetch failed" in notice["reason"]


def test_unpushed_local_commits_are_left_out_and_reported(remote) -> None:
    repo, push = remote
    tip = push("new.txt")
    _commit(repo, "a.txt", "", "local one")
    _commit(repo, "b.txt", "", "local two")
    res = _setup()
    assert res.structured_output["base_sha"] == tip
    assert _notices(res) == ["setup_local_commits_excluded"]
    assert res.execution_notices[0]["count"] == 2


def test_base_notices_survive_a_failed_intake(remote) -> None:
    repo, push = remote
    _run_git(repo, "branch", "task/7")
    push("new.txt")
    _commit(repo, "local.txt", "", "local only")
    res = _setup(context={"dep_branches": ["task/missing"]})
    assert res.status is ResultStatus.FAILURE and "task/missing" in res.error
    assert _notices(res) == ["setup_local_commits_excluded", "setup_leftover_branch"]


@pytest.mark.parametrize("leftover", ["branch only", "deleted worktree", "clean worktree"])
def test_merged_leftover_branch_is_moved_up_to_the_base(remote, leftover) -> None:
    repo, push = remote
    old, wt = _head(repo), repo / ".worktrees" / "7"
    if leftover == "branch only":
        _run_git(repo, "branch", "task/7")
    else:
        _run_git(repo, "worktree", "add", "-q", "-b", "task/7", str(wt))
    if leftover == "deleted worktree":  # git still has it registered
        shutil.rmtree(wt)
    tip = push("new.txt")

    res = _setup()

    assert res.status is ResultStatus.SUCCESS, res.error
    assert res.structured_output["base_sha"] == tip == _head(wt) and _branch(wt) == "task/7"
    assert (wt / "new.txt").exists()
    assert _notices(res) == ["setup_leftover_branch"]
    notice = _leftover(res)
    assert notice["action"] == "moved_up"
    assert (notice["old_tip"], notice["base_sha"]) == (old, tip)
    assert _notices(_setup()) == []  # already at the base: nothing to report


@pytest.mark.parametrize("worktree_exists", [False, True])
def test_merged_branch_checked_out_elsewhere_is_moved_aside(
    remote, tmp_path, worktree_exists
) -> None:
    repo, push = remote
    old, held, wt = _head(repo), tmp_path / "held", repo / ".worktrees" / "7"
    _run_git(repo, "worktree", "add", "-q", "-b", "task/7", str(held))
    _run_git(repo, "branch", f"task/7-merged-{old[:8]}")  # the first name is taken
    if worktree_exists:
        _run_git(repo, "worktree", "add", "-q", "--detach", str(wt))
    tip = push("new.txt")

    res = _setup()

    assert res.status is ResultStatus.SUCCESS, res.error
    assert _head(wt) == tip and _branch(wt) == "task/7"
    aside = [n for n in res.execution_notices if n.get("action") == "moved_aside"]
    assert aside[0]["renamed_to"] == f"task/7-merged-{old[:8]}-2"
    assert _head(held) == old and _branch(held) == aside[0]["renamed_to"]


def test_dirty_worktree_on_a_merged_branch_is_left_behind(remote) -> None:
    repo, push = remote
    old, wt = _head(repo), repo / ".worktrees" / "7"
    _run_git(repo, "worktree", "add", "-q", "-b", "task/7", str(wt))
    (wt / "seed.txt").write_text("half an edit\n")
    tip = push("new.txt")

    res = _setup()

    assert _head(wt) == old and (wt / "seed.txt").read_text() == "half an edit\n"
    assert res.structured_output["base_sha"] == old
    assert f"off {old[:12]} (base: origin/main at {tip[:12]})" in (
        res.structured_output["baseline"]
    )
    notice = _leftover(res)
    assert notice["action"] == "left_behind" and "uncommitted" in notice["reason"]


def test_unmerged_branch_checked_out_elsewhere_fails_and_keeps_its_commits(
    remote, tmp_path
) -> None:
    repo, push = remote
    held = tmp_path / "held"
    _run_git(repo, "worktree", "add", "-q", "-b", "task/7", str(held))
    _commit(held, "own.txt", "", "unmerged work")
    own = _head(held)
    push("new.txt")

    res = _setup()

    assert res.status is ResultStatus.FAILURE
    assert "task/7" in res.error and str(held.resolve()) in res.error
    assert _run_git(repo, "rev-parse", "task/7") == own and _branch(held) == "task/7"


def test_unmerged_leftover_branch_is_reused_and_measured_against_the_remote(remote) -> None:
    repo, push = remote
    fork = push("new.txt")  # the branch was cut from here; the local main never was
    _run_git(repo, "fetch", "-q")
    wt = repo / ".worktrees" / "7"
    _run_git(repo, "worktree", "add", "-q", "--no-track", "-b", "task/7", str(wt), "origin/main")
    _commit(wt, "own.txt", "", "own work")
    own = _head(wt)
    _run_git(repo, "worktree", "remove", "--force", str(wt))
    push("later.txt")

    res = _setup()

    assert _head(wt) == own and res.structured_output["base_sha"] == fork
    assert _notices(res) == ["setup_reused_branch"]
    assert _reuse_notice(res)["commits"] == [f"{own} own work"]


def test_commits_in_a_worktree_without_a_branch_are_kept(remote) -> None:
    repo, push = remote
    wt = repo / ".worktrees" / "7"
    _run_git(repo, "worktree", "add", "-q", "--detach", str(wt))
    _commit(wt, "own.txt", "", "own work")
    own = _head(wt)
    push("new.txt")
    res = _setup()
    assert _head(wt) == own and _branch(wt) == "task/7"
    assert _notices(res) == ["setup_reused_branch"]
