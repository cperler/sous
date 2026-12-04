"""IMPLEMENT mutates a few of its own new lines, and REVIEW aims past those (#631).

Review cycles were spent on mutations the tests missed on code that was correct. Asking IMPLEMENT
to run them first is prose, so the engine records what came back and reports a pass that added
product code and ran none. Nothing here may fail a stage or stand in for REVIEW's own proof.
"""

from __future__ import annotations

import subprocess

import pytest

from adapters.execution.runners import build_registry
from orchestrator.cost_ledger import CostLedger
from orchestrator.engine import Engine
from orchestrator.routing import Router
from orchestrator.schemas.enums import ExecutionMode, Stage, TaskState
from orchestrator.self_mutation import read_pass_additions
from orchestrator.stages import (
    _CLOSED_MUTANTS_HEADING,
    _MUTATION_CHECK_HEADING,
    _SELF_MUTATION_HEADING,
    render_prompt,
    render_review_plan,
)
from orchestrator.state_machine import self_mutation_report
from orchestrator.status_store import StatusStore
from tests.conftest import FakeProject, make_result
from tests.test_fix_cycle_narrowing import Project, Run, _commit, _git
from tests.test_fix_cycle_narrowing import repo as repo  # noqa: PLC0414 - a fixture

SKIPPED = "implement_self_mutation_skipped"
RECORDED = "implement_self_mutation_recorded"
FAILED = "implement_self_mutation_check_failed"
COMMON = {"task_id": "t1", "title": "t", "body": "b"}


def _killed(mutation: str, **extra) -> dict:
    return {"mutation": mutation, "failed_tests": ["tests/test_app.py::test_k"], "tests_run": 3,
            **extra}


def _survived(mutation: str) -> dict:
    return {"mutation": mutation, "failed_tests": [], "tests_run": 3}


def _not_run(mutation: str) -> dict:
    return {"mutation": mutation, "failed_tests": [], "tests_run": 0}


def _out(*checks, **extra) -> dict:
    out = {"files_changed": ["src/app.py"], "summary": "s", "committed": True, **extra}
    return {**out, "mutation_checks": list(checks)} if checks else out


def _implement(run: Run, *checks, files=("src/app.py",), **extra) -> dict:
    """Run IMPLEMENT with a commit per file, reporting ``checks``."""
    work = run.until(Stage.IMPLEMENT)
    for i, name in enumerate(files):
        _commit(run.wt, name, f"# attempt {work.attempt} {run.task().review_cycles} {i}\n")
    return run.record(work, _out(*checks, files_changed=list(files), **extra))


def _self_events(run: Run) -> list[str]:
    return [e["type"] for e in run.eng.store.read_events("r1")
            if e["type"].startswith("implement_self_mutation")]


# --- the engine's report-only check -------------------------------------------------------


def test_a_pass_that_adds_product_code_and_mutates_nothing_is_reported_not_failed(
    tmp_path, repo
) -> None:
    run = Run(tmp_path, repo)
    _implement(run, files=("src/app.py", "tests/test_app.py", "README.md"))
    (event,) = run.events(SKIPPED)
    assert event["level"] == "warning" and event["stage"] == "implement"
    assert (event["files"], event["files_count"]) == (["src/app.py"], 1)
    assert event["diff_from"] == run.base
    assert event["diff_to"] == _git(run.wt, "rev-parse", "HEAD")
    assert _self_events(run) == [SKIPPED]
    assert run.next().stage is Stage.SIMPLIFY and run.task().state is TaskState.RUNNING


def test_reported_mutations_are_recorded_and_the_killed_ones_kept(tmp_path, repo) -> None:
    run = Run(tmp_path, repo)
    _implement(run, _killed("src/app.py:1 a -> b"), _survived("src/app.py:2 c -> d"),
               _not_run("src/app.py:3 e -> f"))
    (event,) = run.events(RECORDED)
    assert (event["closed"], event["survived"], event["not_checked"]) == (1, 1, 1)
    assert event["mutations"] == {"closed": ["src/app.py:1 a -> b"],
                                  "survived": ["src/app.py:2 c -> d"],
                                  "not_checked": ["src/app.py:3 e -> f"]}
    assert _self_events(run) == [RECORDED]
    # Off the stored doc, as the next CLI command would read it.
    fresh = StatusStore(tmp_path / "runs").load_task("r1", "t1")
    assert fresh.closed_mutants == ["src/app.py:1 a -> b"]


def test_a_survivor_alone_is_a_check_that_ran(tmp_path, repo) -> None:
    run = Run(tmp_path, repo)
    _implement(run, _survived("src/app.py:2 c -> d"))
    assert _self_events(run) == [RECORDED]


def test_mutations_that_ran_no_test_still_count_as_skipped(tmp_path, repo) -> None:
    run = Run(tmp_path, repo)
    _implement(run, _not_run("src/app.py:1 a -> b"))
    assert _self_events(run) == [RECORDED, SKIPPED]
    assert run.events(SKIPPED)[0]["not_checked"] == 1
    assert run.task().closed_mutants == []


@pytest.mark.parametrize("files", [("tests/test_app.py",), ("README.md", "docs/a.html")])
def test_a_pass_with_no_product_code_has_nothing_to_report(tmp_path, repo, files) -> None:
    run = Run(tmp_path, repo)
    _implement(run, files=files)
    assert _self_events(run) == []


def test_a_fix_cycle_is_judged_on_its_own_commits(tmp_path, repo) -> None:
    run = Run(tmp_path, repo)
    run.first_cycle()
    assert _self_events(run) == [SKIPPED]  # the first pass, which did add src/app.py
    run.fix("tests/test_app.py")
    assert _self_events(run) == [SKIPPED]


def test_a_project_that_names_its_test_files_is_believed(tmp_path, repo) -> None:
    project = Project()
    project.test_file_globs = ("spec/**",)
    run = Run(tmp_path, repo, project)
    _implement(run, files=("spec/a.rb", "tests/test_app.py"))
    assert run.events(SKIPPED)[0]["files"] == ["tests/test_app.py"]


def test_a_broken_test_glob_declaration_is_reported(tmp_path, repo) -> None:
    project = Project()
    project.test_file_globs = "tests/**"
    run = Run(tmp_path, repo, project)
    _implement(run, files=("tests/test_app.py",))
    assert len(run.events("test_file_globs_invalid")) == 1 and _self_events(run) == []


def test_an_unreadable_range_says_so_and_changes_nothing(tmp_path, repo) -> None:
    run = Run(tmp_path, repo, context={"base_sha": "0" * 40})
    run.eng.store.update_task("r1", "t1", lambda t: setattr(t, "last_checkpoint", None))
    _implement(run)
    assert _self_events(run) == [FAILED]
    assert run.events(FAILED)[0]["level"] == "info" and run.events(FAILED)[0]["reason"]
    assert run.next().stage is Stage.SIMPLIFY


def test_a_blocked_implement_reports_and_folds_nothing(tmp_path, repo) -> None:
    run = Run(tmp_path, repo)
    _implement(run, _killed("src/app.py:1 a -> b"), blocked_reason="needs a key")
    assert run.task().state is TaskState.BLOCKED_ON_HUMAN
    assert _self_events(run) == [] and run.task().closed_mutants == []


def test_a_no_change_implement_reports_nothing(tmp_path, repo) -> None:
    run = Run(tmp_path, repo)
    run.record(run.until(Stage.IMPLEMENT), {
        "files_changed": [], "commits": [], "summary": "already so", "committed": False,
        "mutation_checks": [_killed("src/app.py:1 a -> b")]})  # of code that was already there
    assert run.task().state is TaskState.NO_CHANGE_NEEDED and _self_events(run) == []


@pytest.mark.parametrize(("pipeline", "asked"), [
    ((Stage.INTAKE, Stage.IMPLEMENT, Stage.TEST, Stage.DELIVER, Stage.REVIEW), True),
    ((Stage.INTAKE, Stage.IMPLEMENT, Stage.DELIVER, Stage.REVIEW), False),
    ((Stage.INTAKE, Stage.IMPLEMENT, Stage.TEST, Stage.DELIVER), False),
])
def test_only_a_task_whose_tests_are_reviewed_is_asked(tmp_path, repo, pipeline, asked) -> None:
    run = Run(tmp_path, repo)
    run.eng.store.update_task("r1", "t1", lambda t: setattr(t, "pipeline", list(pipeline)))
    work = run.until(Stage.IMPLEMENT)
    assert (_SELF_MUTATION_HEADING in work.prompt) is asked
    _implement(run)
    assert _self_events(run) == ([SKIPPED] if asked else [])


# --- the git read -------------------------------------------------------------------------


def test_only_added_product_lines_count(repo) -> None:
    wt, _ = repo
    since = _commit(wt, "src/old.py", "a = 1\nb = 2\n")
    _commit(wt, "src/old.py", "a = 1\n")  # deletes a line, adds none
    (wt / "src/logo.bin").write_bytes(b"\0\1\2")
    _commit(wt, "tests/test_x.py")
    additions, why = read_pass_additions(wt, since)
    assert why is None and additions is not None and additions.files == ()
    _commit(wt, "src/né w.py")
    _commit(wt, "src/b.py")
    additions, _ = read_pass_additions(wt, since)
    assert additions is not None and additions.files == ("src/b.py", "src/né w.py")


def test_trunk_merged_in_by_the_pass_is_not_the_implementers_code(repo) -> None:
    wt, base = repo
    since = _commit(wt, "src/mine.py")
    _git(wt, "checkout", "-q", "-b", "trunk", base)
    _commit(wt, "src/trunk.py")
    _git(wt, "checkout", "-q", "main")
    _git(wt, "merge", "-q", "--no-edit", "trunk")
    additions, _ = read_pass_additions(wt, since)
    assert additions is not None and additions.files == ()


def test_a_read_that_cannot_answer_gives_a_reason(repo, tmp_path, monkeypatch) -> None:
    wt, base = repo
    assert "checkpoint" in (read_pass_additions(wt, None)[1] or "")
    assert "missing" in (read_pass_additions(tmp_path / "gone", base)[1] or "")
    assert "failed" in (read_pass_additions(wt, "0" * 40)[1] or "")

    def slow(*_a, **_k):
        raise subprocess.TimeoutExpired("git", 60)

    monkeypatch.setattr("orchestrator.self_mutation.run_git", slow)
    additions, why = read_pass_additions(wt, base)
    assert additions is None and "TimeoutExpired" in (why or "")


# --- the fold -----------------------------------------------------------------------------


def test_a_later_pass_replaces_only_what_it_reports_again(tmp_path, repo) -> None:
    run = Run(tmp_path, repo)
    _implement(run, _killed("a.py:1 x"), _killed("a.py:2 y"), _killed("a.py:3 z"))
    reject = {"approved": False, "issues": [{"severity": "critical", "description": "d"}]}
    run.record(run.until(Stage.REVIEW), reject)
    _implement(run)  # says nothing about mutations
    assert run.task().closed_mutants == ["a.py:1 x", "a.py:2 y", "a.py:3 z"]
    reject["issues"][0]["description"] = "another"
    run.record(run.until(Stage.REVIEW), reject)
    _implement(run, _survived("A.py:1  x"), _not_run("a.py:2 y"), _killed("a.py:4 w"))
    assert run.task().closed_mutants == ["a.py:3 z", "a.py:4 w"]


def test_the_list_is_bounded_and_the_cut_is_reported(tmp_path, repo) -> None:
    run = Run(tmp_path, repo)
    _implement(run, *[_killed(f"a.py:{i} x") for i in range(1, 24)])
    closed = run.task().closed_mutants
    assert len(closed) == 20 and (closed[0], closed[-1]) == ("a.py:4 x", "a.py:23 x")
    (cut,) = [e for e in run.events("context_value_truncated") if e["field"] == "closed_mutants"]
    assert (cut["kept_items"], cut["dropped_items"]) == (20, 3)


def test_the_report_tolerates_any_shape_and_takes_the_last_run() -> None:
    for junk in (None, "ran some", 3, {"mutation": "a"}, [None, "x", {}, {"mutation": " "}]):
        assert not any(self_mutation_report({"mutation_checks": junk}))
    assert not any(self_mutation_report({}))
    report = self_mutation_report({"mutation_checks": [
        _survived("a.py:1 x"), _killed("a.py:1 x"),  # re-run after a test was added
        {"mutation": "a.py:2 y", "failed_tests": "t::x"},  # malformed ids prove nothing
        {"mutation": "a.py:3 z", "failed_tests": ["  "]},
    ]})
    assert report == (["a.py:1 x"], ["a.py:2 y", "a.py:3 z"], [])


# --- the prompts --------------------------------------------------------------------------


def test_implement_is_asked_with_the_runs_own_command() -> None:
    plain = render_prompt(Stage.IMPLEMENT, project_ref="/a b/x", **COMMON)
    assert _SELF_MUTATION_HEADING not in plain and _MUTATION_CHECK_HEADING not in plain
    asked = render_prompt(Stage.IMPLEMENT, project_ref="/a b/x", self_mutation=True, **COMMON)
    assert asked.count(_MUTATION_CHECK_HEADING) == 1 and "--project '/a b/x' --test" in asked
    assert "at most FIVE" in asked and "`git status`" in asked and "`mutation_checks`" in asked
    for stage in (Stage.SIMPLIFY, Stage.TEST, Stage.DELIVER, Stage.REVIEW):
        assert render_prompt(stage, self_mutation=True, **COMMON) == render_prompt(stage, **COMMON)


def test_review_aims_past_the_closed_mutations_but_not_past_named_survivors() -> None:
    closed = ["a.py:1 x", "a.py:2 y"]
    single = render_prompt(
        Stage.REVIEW, closed_mutants=closed, open_mutants=["A.py:2  y"], **COMMON)
    plan = render_review_plan(closed_mutants=closed, open_mutants=["A.py:2  y"], **COMMON)
    assert [f.lens for f in plan.finders if _CLOSED_MUTANTS_HEADING in f.prompt] == ["find:tests"]
    finder = next(f for f in plan.finders if f.lens == "find:tests")
    for prompt in (single, finder.prompt):
        block = prompt.split(_CLOSED_MUTANTS_HEADING)[1]
        assert "- a.py:1 x" in block and "a.py:2 y" not in block
        assert "not proof" in block and "must still be re-applied" in block


def test_the_block_is_absent_when_there_is_nothing_to_aim_past_or_nothing_to_mutate() -> None:
    plain, plan = render_prompt(Stage.REVIEW, **COMMON), render_review_plan(**COMMON)
    assert render_prompt(Stage.REVIEW, closed_mutants=[], **COMMON) == plain
    assert render_review_plan(closed_mutants=[], **COMMON) == plan
    named = render_prompt(Stage.REVIEW, open_mutants=["a.py:1 x"], **COMMON)
    assert render_prompt(
        Stage.REVIEW, closed_mutants=["a.py:1 x"], open_mutants=["a.py:1 x"], **COMMON) == named
    for kw in ({"tool_posture_unenforced": True}, {"context": {"change_class": "docs-only"}}):
        assert _CLOSED_MUTANTS_HEADING not in render_prompt(
            Stage.REVIEW, closed_mutants=["a.py:1 x"], **kw, **COMMON)
    live = render_review_plan(closed_mutants=["a.py:1 x"], no_disposable_workspace=True, **COMMON)
    assert not [f for f in live.finders if _CLOSED_MUTANTS_HEADING in f.prompt]
    for stage in (Stage.IMPLEMENT, Stage.TEST, Stage.DELIVER):
        assert render_prompt(stage, closed_mutants=["a.py:1 x"], **COMMON) == render_prompt(
            stage, **COMMON)


@pytest.mark.parametrize("panel", [False, True])
def test_the_engine_hands_review_the_mutations_and_still_wants_its_own_proof(
    tmp_path, panel
) -> None:
    """On a lane where REVIEW has a disposable copy to mutate in. The panel is rendered on its own
    path, so it needs the list passed separately."""
    eng = Engine(StatusStore(tmp_path), CostLedger(tmp_path / "c.jsonl"), FakeProject(),
                 registry=build_registry(), router=Router(execution_mode=ExecutionMode.HEADLESS))
    eng.create_run("r1", review_workflow=panel)
    eng.add_task("r1", "t1")
    while (work := eng.next_work("r1", "t1")).stage is not Stage.REVIEW:
        eng.record("r1", make_result(
            work, structured_output=_out(_killed("a.py:1 x"))
            if work.stage is Stage.IMPLEMENT else None))
    assert (work.plan is not None) is panel
    prompt = work.prompt if work.plan is None else next(
        f.prompt for f in work.plan.finders if f.lens == "find:tests")
    assert "- a.py:1 x" in prompt.split(_CLOSED_MUTANTS_HEADING)[1]
    assert "tests/test_app.py::test_k" not in prompt  # nothing to copy as proof
    if not panel:
        eng.record("r1", make_result(work, structured_output={
            "approved": True, "issues": [], "tests_meaningful": True, "mutation_checks": []}))
        task = eng.store.load_task("r1", "t1")
        assert task.state is not TaskState.COMPLETED and "proof gate" in (task.last_error or "")
