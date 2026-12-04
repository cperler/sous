"""A review fix cycle that changed only tests, only docs or nothing is re-run smaller (#655).

Live motivation: 49 of 82 measured review fix cycles touched no product code, yet each re-ran
SIMPLIFY, the whole suite and a review of the whole branch (prediction #416 and #917,
family-finance #366). Everything here runs against a real git worktree, because the decision is
a git read.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from adapters.execution.deterministic_test import DeterministicTestRunner
from orchestrator.cost_ledger import CostLedger
from orchestrator.engine import Engine
from orchestrator.fix_cycle import (
    DEFAULT_TEST_FILE_GLOBS,
    FixCycle,
    classify_fix_files,
    read_fix_cycle,
    resolve_test_file_globs,
)
from orchestrator.schemas.enums import ExecutionLane, ResultStatus, Stage, StageStatus, TaskState
from orchestrator.schemas.work import WorkItem
from orchestrator.stages import _FIX_CYCLE_HEADING, render_prompt, render_review_plan
from orchestrator.status_store import StatusStore
from tests.conftest import FakeProject, make_result

PIPELINE = (Stage.INTAKE, Stage.IMPLEMENT, Stage.SIMPLIFY, Stage.TEST, Stage.DELIVER, Stage.REVIEW)
STACKED = "Stacked branch: review only THIS task's own commits"


def _git(cwd, *args) -> str:
    return subprocess.run(
        ["git", *args], cwd=cwd, capture_output=True, text=True, check=True
    ).stdout.strip()


def _commit(cwd: Path, name: str, body: str = "x\n") -> str:
    path = cwd / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body)
    _git(cwd, "add", "-A")
    _git(cwd, "commit", "-qm", f"change {name}")
    return _git(cwd, "rev-parse", "HEAD")


@pytest.fixture
def repo(tmp_path):
    """``(worktree, base)``: a repo whose base commit has one source file and its test."""
    wt = tmp_path / "wt"
    wt.mkdir()
    _git(wt, "init", "-q", "-b", "main")
    _git(wt, "config", "user.email", "t@t")
    _git(wt, "config", "user.name", "t")
    _commit(wt, "src/app.py", "print('hi')\n")
    return wt, _commit(wt, "tests/test_app.py", "def test_a(): pass\n")


# --- classification -----------------------------------------------------------------------


@pytest.mark.parametrize(("files", "kind"), [
    (["tests/test_a.py"], "tests-only"),
    (["pkg/tests/helpers.py", "web/__tests__/a.ts", "src/test/java/T.java"], "tests-only"),
    (["tests/test_a.py", "README.md"], "tests-only"),
    (["tests/fixtures/page.md"], "tests-only"),  # a test may read it
    (["README.md", "docs/x.html"], "docs-only"),
    ([], "empty"),
    (["tests/test_a.py", "src/app.py"], None),
    (["README.md", "pyproject.toml"], None),
    # Product modules with test-like names.
    (["orchestrator/test_selection.py"], None),
    (["adapters/execution/deterministic_test.py"], None),
    (["conftest.py"], None),
])
def test_files_are_classified_by_directory_not_by_name(files, kind) -> None:
    assert classify_fix_files(files) == kind


def test_the_adapter_hook_replaces_the_test_globs_and_a_broken_one_is_reported() -> None:
    project = FakeProject()
    assert resolve_test_file_globs(project) == (DEFAULT_TEST_FILE_GLOBS, None)
    project.test_file_globs = lambda: ["spec/**"]
    globs, notice = resolve_test_file_globs(project)
    assert notice is None
    assert classify_fix_files(["spec/a.rb"], globs) == "tests-only"
    assert classify_fix_files(["tests/test_a.py"], globs) is None
    project.test_file_globs = []  # tests count as product code
    assert classify_fix_files(["tests/test_a.py"], resolve_test_file_globs(project)[0]) is None
    project.test_file_globs = "tests/**"
    globs, notice = resolve_test_file_globs(project)
    assert globs == DEFAULT_TEST_FILE_GLOBS and notice and "test_file_globs" in notice


def test_the_range_holds_committed_and_uncommitted_files(repo) -> None:
    wt, base = repo
    reviewed = _commit(wt, "src/app.py", "print('v1')\n")
    assert read_fix_cycle(wt, None, base) == (None, None)
    cycle, why = read_fix_cycle(wt, reviewed, base)
    assert why is None and cycle == FixCycle("empty", reviewed, reviewed, ())

    head = _commit(wt, "tests/test_app.py", "def test_b(): pass\n")
    cycle, why = read_fix_cycle(wt, reviewed, base)
    assert why is None
    assert cycle == FixCycle("tests-only", reviewed, head, ("tests/test_app.py",))

    (wt / "src/new.py").write_text("x = 1\n")  # untracked product code
    assert read_fix_cycle(wt, reviewed, base) == (None, None)


def test_a_source_file_moved_into_tests_is_product_code(repo) -> None:
    wt, base = repo
    reviewed = _commit(wt, "src/util.py", "a = 1\nb = 2\nc = 3\n")
    _git(wt, "mv", "src/util.py", "tests/util.py")
    _git(wt, "commit", "-qm", "move")
    assert read_fix_cycle(wt, reviewed, base) == (None, None)


def test_a_range_that_is_not_the_fix_alone_is_refused_with_a_reason(repo, tmp_path) -> None:
    wt, base = repo
    reviewed = _commit(wt, "src/app.py", "print('v1')\n")

    def why(*args) -> str:
        cycle, reason = read_fix_cycle(*args)
        assert cycle is None and reason
        return reason

    assert "worktree missing" in why(tmp_path / "gone", reviewed, base)
    assert "failed" in why(wt, "0" * 40, base)
    assert "base" in why(wt, reviewed, None)

    # A newer base than the review saw, whose own diff is tests only.
    newer = _commit(wt, "tests/test_trunk.py")
    assert "base" in why(wt, reviewed, newer)

    # The same arriving as a merge while base_sha stayed put.
    _git(wt, "reset", "-q", "--hard", reviewed)
    _git(wt, "checkout", "-q", "-b", "trunk", base)
    _commit(wt, "tests/test_trunk.py")
    _git(wt, "checkout", "-q", "main")
    _git(wt, "merge", "-q", "--no-edit", "trunk")
    assert "merge" in why(wt, reviewed, base)

    # Rewritten history: the reviewed commit is no longer on the branch.
    _git(wt, "reset", "-q", "--hard", base)
    _commit(wt, "src/app.py", "print('v1')\n")
    _git(wt, "commit", "-q", "--amend", "-m", "reworded")
    assert "ancestor" in why(wt, reviewed, base)


def test_a_git_read_that_raises_is_a_reason_not_a_crash(repo, monkeypatch) -> None:
    wt, base = repo

    def slow(*_a, **_k):
        raise subprocess.TimeoutExpired("git", 60)

    monkeypatch.setattr("orchestrator.fix_cycle.changed_files", slow)
    cycle, why = read_fix_cycle(wt, base, base)
    assert cycle is None and why and "TimeoutExpired" in why


# --- the engine ---------------------------------------------------------------------------


class Project(FakeProject):
    """Maps a touched test file to itself. Each unit command that RUNS appends its file
    arguments to ``log``, outside the worktree."""

    test_global_paths = ("conftest.py",)
    exit_code = 0
    log = Path()

    def impacted_tests(self, changed):
        return [f for f in changed if Path(f).name.startswith("test_")] or None

    def test_unit_cmd(self, files=None):
        script = f"echo \"$*\" >> '{self.log}'; echo bad.test; exit {self.exit_code}"
        return ["sh", "-c", script, "unit", *(files or [])]

    def test_e2e_cmd(self, files=None):
        return ["true"]

    def test_shell_cmd(self, files=None):
        return ["true"]


_REJECT = {"approved": False, "issues": [
    {"severity": "critical", "file": "src/app.py", "description": "no test for the guard"},
]}


class Run:
    """One task driven through a real worktree, with TEST run by the real ENGINE-lane runner."""

    def __init__(self, tmp_path: Path, repo, project: FakeProject | None = None, *,
                 model_test: bool = False, context: dict | None = None, **run_kw) -> None:
        self.wt, self.base = repo
        self.project = project or Project()
        self.held: WorkItem | None = None
        self.log = tmp_path / "unit.log"
        self.project.log = self.log
        root = tmp_path / "runs"
        self.eng = Engine(StatusStore(root), CostLedger(root / "c.jsonl"), self.project)
        self.eng.create_run("r1", ExecutionLane.FULL, **run_kw)
        self.eng.add_task("r1", "t1", pipeline=list(PIPELINE),
                          deterministic_stages=[] if model_test else [Stage.TEST])
        intake = {"branch": "b", "baseline_captured": True, "worktree": str(self.wt),
                  "base_sha": self.base, **(context or {})}
        self._record(make_result(self.next(), structured_output=intake))

    def next(self) -> WorkItem:
        """The outstanding work item, dispatching the next one when there is none."""
        if self.held is None:
            self.held = self.eng.next_work("r1", "t1")
        assert self.held is not None
        return self.held

    def _record(self, result) -> dict:
        self.held = None
        return self.eng.record("r1", result)

    def record(self, work: WorkItem, output: dict | None = None) -> dict:
        tag = {"tag": f"t/{work.stage.value}", "sha": _git(self.wt, "rev-parse", "HEAD")}
        return self._record(make_result(work, structured_output=output, checkpoint=tag))

    def run_test(self, work: WorkItem) -> dict:
        """Run TEST for real and return its stage output."""
        result = DeterministicTestRunner(self.project).dispatch(work)
        self._record(result)
        return result.structured_output or {}

    def until(self, *stages: Stage) -> WorkItem:
        while (work := self.next()).stage not in stages:
            if work.stage is Stage.TEST:
                self.run_test(work)
            else:
                self.record(work)
        return work

    def first_cycle(self, reject: dict = _REJECT) -> str:
        """Change src/, reach REVIEW, reject. Returns the commit that review saw."""
        self.until(Stage.IMPLEMENT)
        _commit(self.wt, "src/app.py", "print('feature')\n")
        work = self.until(Stage.REVIEW)
        assert _FIX_CYCLE_HEADING not in work.prompt
        out = self.record(work, reject)
        assert out["outcome"] == "review_rejected_fix_cycle"
        self.log.write_text("")  # only the fix cycle's runs from here on
        return _git(self.wt, "rev-parse", "HEAD")

    def fix(self, *files: str) -> None:
        """Run the fix cycle's IMPLEMENT, committing ``files``."""
        work = self.until(Stage.IMPLEMENT)
        for name in files:
            _commit(self.wt, name, f"# fixed {name}\n")
        self.record(work, None if files else {
            "files_changed": [], "commits": [], "summary": "already so", "committed": False})

    def events(self, etype: str) -> list[dict]:
        return [e for e in self.eng.store.read_events("r1") if e["type"] == etype]

    def notices(self, name: str) -> list[dict]:
        return [e for e in self.events("execution_notice") if e["notice"] == name]

    def task(self):
        return self.eng.store.load_task("r1", "t1")


def test_a_tests_only_fix_skips_simplify_and_says_why(tmp_path, repo) -> None:
    run = Run(tmp_path, repo)
    reviewed = run.first_cycle()
    assert [e["stage"] for e in run.events("stage_dispatched")].count("simplify") == 1
    assert not run.events("fix_cycle_narrowed")

    run.fix("tests/test_app.py")
    assert run.next().stage is Stage.TEST
    assert [e["stage"] for e in run.events("stage_dispatched")].count("simplify") == 1
    rec = run.task().stages[Stage.SIMPLIFY]
    assert rec.status is StageStatus.SKIPPED and rec.cost_usd == 0.0
    assert rec.output["skipped_reason"] == "review_fix_cycle"
    (event,) = run.events("fix_cycle_narrowed")
    assert (event["stage"], event["level"], event["kind"], event["action"]) == (
        "simplify", "info", "tests-only", "skipped")
    assert event["diff_from"] == reviewed
    assert event["diff_to"] == _git(run.wt, "rev-parse", "HEAD")
    assert event["changed_files"] == ["tests/test_app.py"] and event["changed_files_count"] == 1
    assert "only tests" in event["reason"]
    assert run.eng.events_audit("r1")["clean"]


def test_a_product_fix_keeps_the_full_path_even_under_a_wide_non_code_glob(tmp_path, repo) -> None:
    """``non_code_globs`` says what a benchmark cannot measure. An ops script listed there still
    needs the whole re-run."""
    project = Project()
    project.non_code_globs = ("*.md", "tests/**", "ops/**")
    run = Run(tmp_path, repo, project)
    run.first_cycle()
    run.fix("ops/deploy.py", "tests/test_app.py")
    assert run.next().stage is Stage.SIMPLIFY
    assert _FIX_CYCLE_HEADING not in run.until(Stage.REVIEW).prompt
    assert not run.events("fix_cycle_narrowed") and not run.notices("fix_cycle_narrowed")
    assert not run.events("fix_cycle_check_failed")


def test_a_hold_before_simplify_still_parks(tmp_path, repo) -> None:
    run = Run(tmp_path, repo)
    run.first_cycle()
    run.fix("tests/test_app.py")
    run.eng.store.update_task("r1", "t1", lambda t: setattr(t, "hold_before", Stage.SIMPLIFY))
    assert run.eng.next_work("r1", "t1") is None
    assert run.task().state is TaskState.BLOCKED_ON_HUMAN
    assert run.task().stages[Stage.SIMPLIFY].status is StageStatus.PENDING


def test_an_untrusted_range_runs_everything_and_is_evented(tmp_path, repo) -> None:
    run = Run(tmp_path, repo)
    run.first_cycle()
    run.eng.store.update_task(
        "r1", "t1", lambda t: setattr(t, "review_fix_base_sha", "0" * 40))
    run.fix("tests/test_app.py")
    assert run.next().stage is Stage.SIMPLIFY
    (event,) = run.events("fix_cycle_check_failed")
    assert (event["stage"], event["level"], event["diff_from"]) == ("simplify", "info", "0" * 40)


def test_a_broken_test_file_globs_is_evented_and_the_defaults_apply(tmp_path, repo) -> None:
    project = Project()
    project.test_file_globs = 7
    run = Run(tmp_path, repo, project)
    run.first_cycle()
    # Without a review fix cycle only IMPLEMENT's own check (#631) reads it.
    assert {e["stage"] for e in run.events("test_file_globs_invalid")} == {"implement"}
    run.fix("tests/test_app.py")
    work = run.next()
    assert work.stage is Stage.TEST
    (event,) = [e for e in run.events("test_file_globs_invalid") if e["stage"] == "simplify"]
    assert event["level"] == "warning"
    run.run_test(work)
    assert run.notices("test_file_globs_invalid")[0]["level"] == "warning"


# --- TEST ---------------------------------------------------------------------------------


def _fix_and_test(run: Run, *files: str) -> dict:
    run.first_cycle()
    run.fix(*files)
    return run.run_test(run.until(Stage.TEST))


def _unit_runs(run: Run) -> list[str]:
    """The file arguments of each unit command run since the rejection ("" = whole suite)."""
    return run.log.read_text().splitlines()


def test_test_runs_only_the_touched_test_file(tmp_path, repo) -> None:
    wt, _ = repo
    run = Run(tmp_path, repo)
    run.until(Stage.IMPLEMENT)
    _commit(wt, "tests/test_first_cycle.py")  # the whole task's diff would select this too
    out = _fix_and_test(run, "tests/test_app.py", "README.md")
    assert out["test_scope"] == "impacted" and out["tests_selected"] == 1
    assert _unit_runs(run) == ["tests/test_app.py"]
    assert out["change_class"] == "code"
    (notice,) = run.notices("fix_cycle_narrowed")
    assert (notice["stage"], notice["level"], notice["kind"]) == ("test", "info", "tests-only")
    assert notice["diff_from"] == run.task().review_fix_base_sha
    assert notice["tests_selected"] == 1 and "review fix cycle" in notice["reason"]


@pytest.mark.parametrize("case", ["conftest", "no hook", "ignores files"])
def test_the_full_suite_runs_when_the_adapter_cannot_narrow(tmp_path, repo, case) -> None:
    class NoHook(Project):
        impacted_tests = None

    class IgnoresFiles(Project):
        def test_unit_cmd(self, files=None):
            return super().test_unit_cmd()

    project = {"no hook": NoHook, "ignores files": IgnoresFiles}.get(case, Project)()
    files = ["tests/test_app.py"] + (["tests/conftest.py"] if case == "conftest" else [])
    run = Run(tmp_path, repo, project)
    out = _fix_and_test(run, *files)
    assert out["test_scope"] == "full" and "review fix cycle" in out["test_scope_reason"]
    assert _unit_runs(run) == [""]
    assert not run.notices("fix_cycle_narrowed")


@pytest.mark.parametrize(("files", "kind"), [(["README.md"], "docs-only"), ([], "empty")])
def test_a_docs_only_or_empty_fix_runs_no_test_and_keeps_the_code_class(
    tmp_path, repo, files, kind
) -> None:
    run = Run(tmp_path, repo)
    out = _fix_and_test(run, *files)
    assert out["passed"] is True and out["skipped"] == f"{kind} review fix cycle"
    assert (out["test_scope"], out["tests_selected"]) == ("impacted", 0)
    assert _unit_runs(run) == []
    # `docs-only` here would exempt REVIEW from proving the task's tests.
    assert out["change_class"] == "code"
    assert run.task().context["change_class"] == "code"
    (notice,) = run.notices("fix_cycle_narrowed")
    assert notice["kind"] == kind and notice["level"] == "info"


def test_a_red_touched_test_reopens_implement_and_stays_narrowed(tmp_path, repo) -> None:
    run = Run(tmp_path, repo)
    run.first_cycle()
    run.fix("tests/test_app.py")
    run.project.exit_code = 1
    assert run.run_test(run.until(Stage.TEST))["passed"] is False
    assert run.task().test_fix_cycles == 1
    run.project.exit_code = 0
    run.fix("tests/test_other.py")
    out = run.run_test(run.until(Stage.TEST))
    assert out["tests_selected"] == 2  # both fixes since the review


def test_a_test_driven_cycle_with_no_review_is_not_narrowed(tmp_path, repo) -> None:
    run = Run(tmp_path, repo)
    run.until(Stage.IMPLEMENT)
    _commit(run.wt, "src/app.py", "print('feature')\n")
    run.project.exit_code = 1
    run.run_test(run.until(Stage.TEST))
    assert run.task().test_fix_cycles == 1
    run.fix("tests/test_app.py")
    work = run.next()
    assert work.stage is Stage.SIMPLIFY
    work = run.until(Stage.TEST)
    assert "review_fix_base_sha" not in (work.context or {})


def test_the_runner_judges_the_tree_it_finds_not_the_one_dispatched(tmp_path, repo) -> None:
    """A model TEST may commit product code before the declared commands run."""
    run = Run(tmp_path, repo)
    run.first_cycle()
    run.fix("README.md")
    work = run.until(Stage.TEST)
    _commit(run.wt, "src/late.py")
    out = run.run_test(work)
    assert "skipped" not in out and _unit_runs(run) == [""]
    assert not run.notices("fix_cycle_narrowed")


@pytest.mark.parametrize("engine_reruns", [False, True])
def test_a_model_test_prompt_names_the_touched_tests(
    tmp_path, repo, monkeypatch, engine_reruns
) -> None:
    """Where the engine re-runs the declared tests, that run reports the narrowing instead."""
    wt, _ = repo
    run = Run(tmp_path, repo, model_test=True)
    monkeypatch.setattr(run.eng, "_lane_verifies_test_verdict", lambda _lane: engine_reruns)
    _commit(wt, "tests/test_first_cycle.py")
    run.until(Stage.IMPLEMENT)
    _commit(wt, "src/app.py", "print('feature')\n")
    while (work := run.next()).stage is not Stage.REVIEW:
        run.record(work)
    run.record(work, _REJECT)
    run.fix("tests/test_app.py")
    work = run.next()
    assert work.stage is Stage.TEST
    block = work.prompt.split("## Impacted tests\n")[1]
    assert "- tests/test_app.py" in block and "test_first_cycle" not in block
    assert [(e["stage"], e["action"]) for e in run.events("fix_cycle_narrowed")] == [
        ("simplify", "skipped"), *([] if engine_reruns else [("test", "touched_tests_prompt")])
    ]
    assert ("review_fix_base_sha" in (work.context or {})) is engine_reruns


# --- REVIEW -------------------------------------------------------------------------------


def test_the_re_review_reads_the_fix_range_and_must_still_prove_the_tests(tmp_path, repo) -> None:
    run = Run(tmp_path, repo, context={"composed_deps": ["task/7"]})
    survivor = "src/app.py:1: drop the guard"
    reviewed = run.first_cycle({
        **_REJECT, "mutation_checks": [{
            "mutation": survivor, "failed_tests": [], "blocking": True,
            "blocking_reason": "the spec requires the guard",
        }],
    })
    run.fix("tests/test_app.py")
    work = run.until(Stage.REVIEW)
    head = _git(run.wt, "rev-parse", "HEAD")
    block = work.prompt.split(_FIX_CYCLE_HEADING)[1]
    assert f"git diff {reviewed}..{head}" in block and "`tests/test_app.py`" in block
    assert "The proof requirement above is unchanged" in block and "PRODUCT code" in block
    assert "`task/7`" in block and STACKED not in work.prompt
    assert "no test for the guard" in work.prompt  # the finding it has to check
    assert "## Named survivors to re-check" in work.prompt and survivor in work.prompt

    event = run.events("fix_cycle_narrowed")[-1]
    assert (event["stage"], event["level"], event["action"]) == ("review", "info", "range_review")
    assert (event["diff_from"], event["diff_to"]) == (reviewed, head)
    assert event["work_item_id"] == work.id

    out = run.record(work, {"approved": True, "issues": [], "tests_meaningful": True,
                            "mutation_checks": []})
    assert out["outcome"] == "stage_failed_will_retry"
    assert "review proof gate" in run.task().stages[Stage.REVIEW].error


def test_deliver_touching_source_brings_the_full_review_back(tmp_path, repo) -> None:
    run = Run(tmp_path, repo, context={"composed_deps": ["task/7"]})
    run.first_cycle()
    run.fix("tests/test_app.py")
    work = run.until(Stage.DELIVER)
    _commit(run.wt, "src/app.py", '"""Docs."""\nprint("feature")\n')
    run.record(work)
    work = run.next()
    assert work.stage is Stage.REVIEW
    assert _FIX_CYCLE_HEADING not in work.prompt and STACKED in work.prompt
    assert "review" not in [e["stage"] for e in run.events("fix_cycle_narrowed")]


def test_every_panel_finder_gets_the_range_and_only_the_tests_lens_the_proof(
    tmp_path, repo
) -> None:
    run = Run(tmp_path, repo, review_workflow=True)
    run.until(Stage.IMPLEMENT)
    _commit(run.wt, "src/app.py", "print('feature')\n" * 60)  # past the trivial-diff panel
    work = run.until(Stage.REVIEW)
    assert work.plan is not None
    assert not any(_FIX_CYCLE_HEADING in f.prompt for f in work.plan.finders)
    run.record(work, _REJECT)
    reviewed = run.task().review_fix_base_sha
    run.fix("tests/test_app.py")
    work = run.until(Stage.REVIEW)
    assert work.plan is not None and len(work.plan.finders) == 3
    for finder in work.plan.finders:
        assert f"git diff {reviewed}.." in finder.prompt, finder.lens
        assert ("The proof requirement" in finder.prompt) is (finder.lens == "find:tests")


def test_prompts_without_a_fix_cycle_are_unchanged_and_a_docs_task_is_not_asked_for_proof() -> None:
    common = {"task_id": "t", "title": "t", "body": "b"}
    cycle = FixCycle("docs-only", "a" * 40, "b" * 40, tuple(f"docs/{i}.md" for i in range(25)))
    plain = render_prompt(Stage.REVIEW, **common)
    assert render_prompt(Stage.REVIEW, fix_cycle=None, **common) == plain
    for stage in (Stage.IMPLEMENT, Stage.TEST, Stage.DELIVER):
        assert render_prompt(stage, fix_cycle=cycle, **common) == render_prompt(stage, **common)
    assert render_review_plan(fix_cycle=None, **common) == render_review_plan(**common)

    narrowed = render_prompt(Stage.REVIEW, fix_cycle=cycle, **common)
    assert "and 5 more" in narrowed and "the tests this task already has" in narrowed
    docs_task = render_prompt(
        Stage.REVIEW, fix_cycle=cycle, context={"change_class": "docs-only"}, **common)
    assert _FIX_CYCLE_HEADING in docs_task and "The proof requirement" not in docs_task


def test_a_notice_without_a_level_is_still_a_warning(tmp_path, repo) -> None:
    run = Run(tmp_path, repo)
    work = run.next()
    run._record(make_result(
        work, status=ResultStatus.SUCCESS,
        execution_notices=({"notice": "plain"}, {"notice": "quiet", "level": "info"}),
    ))
    assert [run.notices(n)[0]["level"] for n in ("plain", "quiet")] == ["warning", "info"]
