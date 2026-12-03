"""#661 — text the task asks the PR to state reaches the PR description, on every DELIVER.

On ``pred-748-1656`` an issue said "Say in the PR how Craig applies it" and the engine-lane DELIVER
opened a PR with only the issue text, because nothing an agent wrote reached the PR body.
"""

from __future__ import annotations

import json
import subprocess

import pytest

from adapters.execution.deterministic_deliver import DeterministicDeliverRunner, _pr_body
from orchestrator.cost_ledger import CostLedger
from orchestrator.engine import Engine
from orchestrator.pr_notes import find_pr_ask, resolve_ask_pattern, upsert_notes_section
from orchestrator.schemas.enums import ExecutionLane, ResultStatus, Stage
from orchestrator.schemas.work import WorkItem
from orchestrator.stages import render_prompt
from orchestrator.status_store import StatusStore
from tests.conftest import make_result
from tests.test_keep_issue_open import _work as keep_open_work

PR = "https://github.com/o/r/pull/77"
BRANCH = "task/t1"
ASK = "Do it.\nSay in the PR how Craig applies it.\nThen stop."


class _Gh:
    """A fake git/gh that keeps the one PR's description, so a test reads what a human would."""

    def __init__(self, body: str | None = None, *, commits: int = 1) -> None:
        self.body = body  # None = no PR is open
        self.commits = commits
        self.edits = 0
        self.fail: str | None = None  # the `gh pr <verb>` that fails, or "body read"

    def __call__(self, argv, **_kw):
        def done(out: str = "", rc: int = 0):
            return subprocess.CompletedProcess(argv, rc, out, "boom" if rc else "")

        pr = {"number": 77, "url": PR, "state": "OPEN", "headRefName": BRANCH,
              "baseRefName": "main"}
        if argv[:2] == ["git", "rev-parse"]:
            return done(f"{BRANCH}\n")
        if "rev-list" in argv:
            return done(f"{self.commits}\n")
        if argv[:2] != ["gh", "pr"]:
            return done()
        verb = argv[2]
        if verb == "view" and argv[-1] in ("body", "closingIssuesReferences,body"):
            if self.fail == "body read":
                return done(rc=1)
            return done(json.dumps({"body": self.body, "closingIssuesReferences": []}))
        if verb == self.fail:
            return done(rc=1)
        if verb == "list":
            return done(json.dumps([] if self.body is None else [pr]))
        if verb == "view":
            return done(json.dumps(pr))
        if verb == "create":
            self.body = argv[argv.index("--body") + 1]
            return done(f"{PR}\n")
        if verb == "edit":
            self.body = argv[argv.index("--body") + 1]
            self.edits += 1
        return done()


def _engine(tmp_path, project, body: str = "do it") -> Engine:
    project.task_source.spec_overrides["t1"] = {"body": body}
    eng = Engine(
        StatusStore(tmp_path / "store"), CostLedger(tmp_path / "stage-costs.jsonl"), project
    )
    eng.create_run("r1")
    return eng


def _events(eng: Engine, etype: str) -> list[dict]:
    return [e for e in eng.store.read_events("r1") if e["type"] == etype]


def _implemented(**extra) -> dict:
    return {"files_changed": ["a.py"], "summary": "s", "committed": True, **extra}


def _run_to(eng: Engine, stage: Stage, *, implement: dict) -> WorkItem:
    """Advance to ``stage``, answering IMPLEMENT with ``implement``."""
    while (work := eng.next_work("r1", "t1")).stage is not stage:
        out = {Stage.INTAKE: {"branch": BRANCH, "baseline_captured": True, "worktree": "/wt/t1"},
               Stage.IMPLEMENT: implement}.get(work.stage)
        eng.record("r1", make_result(work, structured_output=out))
    return work


def _deliver(eng: Engine, gh: _Gh, work: WorkItem) -> None:
    result = DeterministicDeliverRunner(object(), runner=gh).dispatch(work)
    assert result.status is ResultStatus.SUCCESS, result.error
    eng.record("r1", result)


def _reject(eng: Engine) -> None:
    work = eng.next_work("r1", "t1")
    assert work.stage is Stage.REVIEW
    eng.record("r1", make_result(work, structured_output={
        "approved": False, "tests_meaningful": True,
        "issues": [{"severity": "major", "description": "say in the PR what happens on rollback"}],
    }))


# --- the whole path on the lite lane -----------------------------------------------------


@pytest.mark.parametrize("second_pass_commits", [1, 0])
def test_lite_task_notes_reach_the_pr_and_a_fix_cycle_updates_it(
    tmp_path, project, second_pass_commits
) -> None:
    """A fix cycle that changes only the notes pushes nothing, and still has to update the PR."""
    eng = _engine(tmp_path, project, ASK)
    eng.add_task("r1", "t1", lane=ExecutionLane.LITE)
    gh = _Gh()
    _deliver(eng, gh, _run_to(
        eng, Stage.DELIVER, implement=_implemented(pr_notes="Craig runs `apply.sh`.")))
    assert "## Notes\n\nCraig runs `apply.sh`." in gh.body
    assert "Closes #42" in gh.body

    gh.body += "\n\nA person added this."
    _reject(eng)
    gh.commits = second_pass_commits
    fix = eng.next_work("r1", "t1")
    assert fix.stage is Stage.IMPLEMENT
    assert "Craig runs `apply.sh`." in fix.prompt  # a fresh session can correct what it can see
    eng.record("r1", make_result(fix, structured_output=_implemented(
        committed=bool(second_pass_commits), pr_notes="Craig runs `apply.sh --undo` to go back.")))
    _deliver(eng, gh, _run_to(eng, Stage.DELIVER, implement={}))

    assert "Craig runs `apply.sh --undo` to go back." in gh.body
    assert "Craig runs `apply.sh`." not in gh.body
    assert gh.body.count("## Notes") == 1
    assert "A person added this." in gh.body and "Closes #42" in gh.body
    assert _events(eng, "pr_notes_missing") == []


@pytest.mark.parametrize("second", [{}, {"pr_notes": None}, {"pr_notes": "  "}])
def test_a_fix_cycle_with_nothing_new_keeps_the_notes(tmp_path, project, second) -> None:
    eng = _engine(tmp_path, project)
    eng.add_task("r1", "t1", lane=ExecutionLane.LITE)
    gh = _Gh()
    _deliver(eng, gh, _run_to(eng, Stage.DELIVER, implement=_implemented(pr_notes="Keep me.")))
    _reject(eng)
    _deliver(eng, gh, _run_to(eng, Stage.DELIVER, implement=_implemented(**second)))
    assert "Keep me." in gh.body
    assert gh.edits == 0  # already there


def test_the_notes_survive_a_rebuilt_engine(tmp_path, project) -> None:
    """Every CLI subcommand rebuilds the Engine, so the text has to be on the task doc."""
    eng = _engine(tmp_path, project)
    eng.add_task("r1", "t1", lane=ExecutionLane.LITE)
    _run_to(eng, Stage.TEST, implement=_implemented(pr_notes="Persisted."))
    fresh = StatusStore(tmp_path / "store")
    assert fresh.load_task("r1", "t1").pr_notes == "Persisted."


# --- the fold ----------------------------------------------------------------------------


def test_a_blocked_implement_records_no_notes(tmp_path, project) -> None:
    eng = _engine(tmp_path, project)
    eng.add_task("r1", "t1", lane=ExecutionLane.LITE)
    work = _run_to(eng, Stage.IMPLEMENT, implement={})
    eng.record("r1", make_result(work, structured_output=_implemented(
        pr_notes="About a change nobody made.", blocked_reason="needs a key")))
    assert eng.store.load_task("r1", "t1").pr_notes is None


def test_unusable_and_oversized_notes_are_evented(tmp_path, project) -> None:
    eng = _engine(tmp_path, project)
    for task_id, notes in (("t1", ["a"]), ("t2", "x" * 9000)):
        eng.add_task("r1", task_id, lane=ExecutionLane.LITE)
        while (work := eng.next_work("r1", task_id)).stage is not Stage.IMPLEMENT:
            eng.record("r1", make_result(work))
        eng.record("r1", make_result(work, structured_output=_implemented(pr_notes=notes)))
    assert eng.store.load_task("r1", "t1").pr_notes is None
    (dropped,) = _events(eng, "pr_field_dropped")
    assert (dropped["task_id"], dropped["field"]) == ("t1", "pr_notes")
    assert eng.store.load_task("r1", "t2").pr_notes.endswith("… [truncated]")
    (cut,) = _events(eng, "context_value_truncated")
    assert (cut["task_id"], cut["field"], cut["dropped_chars"]) == ("t2", "pr_notes", 1000)


# --- the check for an unmet ask ----------------------------------------------------------


def _finish(eng: Engine, *, implement: dict) -> str:
    """Run the task to completion; returns the published completion note."""
    work = _run_to(eng, Stage.DELIVER, implement=implement)
    eng.record("r1", make_result(work, structured_output={"pr_number": 77, "pr_url": PR}))
    eng.record("r1", make_result(eng.next_work("r1", "t1")))
    (note,) = eng.project.task_source.notes
    return note["body"]


@pytest.mark.parametrize("lane", [ExecutionLane.LITE, ExecutionLane.FULL])
def test_an_unmet_ask_is_evented_and_on_the_completion_note(tmp_path, project, lane) -> None:
    eng = _engine(tmp_path, project, ASK)
    eng.add_task("r1", "t1", lane=lane)
    note = _finish(eng, implement=_implemented())
    (event,) = _events(eng, "pr_notes_missing")
    assert event["level"] == "warning"
    assert (event["ask"], event["pr_url"]) == ("Say in the PR how Craig applies it.", PR)
    assert "Check the PR description before merging" in note
    assert "Say in the PR how Craig applies it." in note


@pytest.mark.parametrize(
    ("body", "notes"), [(ASK, "Craig runs it."), ("Do it in the project.", None)]
)
def test_a_met_ask_or_no_ask_is_silent(tmp_path, project, body, notes) -> None:
    eng = _engine(tmp_path, project, body)
    eng.add_task("r1", "t1", lane=ExecutionLane.LITE)
    note = _finish(eng, implement=_implemented(pr_notes=notes))
    assert _events(eng, "pr_notes_missing") == []
    assert "Check the PR description" not in note


@pytest.mark.parametrize(
    ("declared", "body", "flagged", "rejected"),
    [
        (r"tell the reviewer", "Tell the reviewer why.", True, False),
        (r"tell the reviewer", ASK, False, False),
        ("", ASK, False, False),
        ("(", ASK, True, True),
        (7, ASK, True, True),
    ],
)
def test_the_project_can_tune_the_pattern(
    tmp_path, project, declared, body, flagged, rejected
) -> None:
    project.pr_notes_pattern = declared
    eng = _engine(tmp_path, project, body)
    eng.add_task("r1", "t1", lane=ExecutionLane.LITE)
    _finish(eng, implement=_implemented())
    assert len(_events(eng, "pr_notes_missing")) == flagged
    assert len(_events(eng, "pr_notes_pattern_rejected")) == rejected


def test_the_default_pattern_matches_whole_words_only() -> None:
    pattern, _ = resolve_ask_pattern(None)
    assert find_pr_ask("If X, say so in\nthe PR.", pattern) == "If X, say so in the PR."
    for text in ("in the project", "in the prompt", "within the PR"):
        assert find_pr_ask(text, pattern) is None


# --- the runner and the block ------------------------------------------------------------


def _work(**ctx) -> WorkItem:
    return keep_open_work(keep=False, context={"pr_notes": "New.", **ctx})


def test_pr_body_has_notes_only_when_there_are_some() -> None:
    work = _work()
    assert "## Notes\n\nNew." in _pr_body(work, work.context)
    work = _work(pr_notes=None)
    assert "## Notes" not in _pr_body(work, work.context)


def test_keep_open_rewrites_closing_keywords_in_the_notes() -> None:
    work = _work(keep_issue_open=True, pr_notes="This fixes #42 in part.")
    assert "This Part of #42 in part." in _pr_body(work, work.context)

    gh = _Gh("Part of #42")
    work = _work(keep_issue_open=True, pr_notes="This fixes #42 and closes o/r#42.")
    assert DeterministicDeliverRunner(object(), runner=gh).dispatch(work).status is (
        ResultStatus.SUCCESS)
    assert "This Part of #42 and Part of o/r#42." in gh.body


@pytest.mark.parametrize("failing", ["body read", "edit"])
def test_notes_that_cannot_reach_an_open_pr_fail_the_stage(failing) -> None:
    gh = _Gh("Old description")
    gh.fail = failing
    result = DeterministicDeliverRunner(object(), runner=gh).dispatch(_work())
    assert result.status is ResultStatus.FAILURE
    assert "notes" in result.error and PR in result.error
    assert gh.body == "Old description"


def test_upsert_replaces_our_block_and_nothing_else() -> None:
    quoted = upsert_notes_section("The issue quotes a block:", "quoted")
    body = upsert_notes_section("", "one")
    both = f"{quoted}\n\n{body}\n\ntail"
    updated = upsert_notes_section(both, r"two \1")
    assert updated == both.replace("\none\n", "\ntwo \\1\n")
    # Notes copied back out of the PR, markers and all, still make one well-formed block.
    nested = upsert_notes_section(body, body)
    assert nested.count("pr-notes:start") == nested.count("pr-notes:end") == 1


# --- the model lane ----------------------------------------------------------------------


def _prompt(stage: Stage, **kw) -> str:
    return render_prompt(stage, task_id="t1", title="T", body="B", **kw)


def test_the_model_deliver_gets_the_notes_from_the_engine(tmp_path, project) -> None:
    eng = _engine(tmp_path, project)
    eng.add_task("r1", "t1", deterministic_stages=())
    work = _run_to(eng, Stage.DELIVER, implement=_implemented(pr_notes="For the PR: run it."))
    assert "## Notes\n\nFor the PR: run it." in work.prompt
    assert "gh pr edit" in work.prompt


def test_no_notes_adds_nothing_to_any_prompt() -> None:
    for stage in (Stage.IMPLEMENT, Stage.DELIVER):
        assert _prompt(stage, pr_notes=None) == _prompt(stage)
        assert _prompt(stage, pr_notes="N!") != _prompt(stage)
    assert _prompt(Stage.REVIEW, pr_notes="N!") == _prompt(Stage.REVIEW)
    assert "`pr_notes`" in _prompt(Stage.IMPLEMENT)
