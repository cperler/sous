"""Batch plan producer (#57): schema + DAG validation, topo order, and apply-to-run.

Covers the deterministic half of the auto-analysis producer over an ALREADY-FILED batch
of issues — ``orchestrator/batch_plan.py``, the ``list_tasks`` + Depends-on parsing on the
GitHub source, and the ``batch-plan`` CLI. The analysis itself is the skill's job (model
work); here we exercise only the code around it.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from adapters.project.github_issues import GitHubIssuesSource, _parse_depends_on
from adapters.project.task_discussion import _DISCUSSION_COMMENT_CHARS
from orchestrator.batch_plan import (
    BatchPlanError,
    apply_plan,
    load_plan,
    merged_commits,
    topological_order,
    validate_plan,
)
from orchestrator.cli import main
from orchestrator.cost_ledger import CostLedger
from orchestrator.engine import Engine
from orchestrator.model_table import resolve_model_alias
from orchestrator.schemas.enums import Effort, ExecutionLane, Stage, TaskState
from orchestrator.status_store import StatusStore


def _plan(**over) -> dict:
    base = {
        "tasks": [
            {"task_id": "#1", "pipeline": "full", "rationale": "root"},
            {"task_id": "#2", "depends_on": ["#1"], "pipeline": "lite",
             "provider_tag": "codex", "rationale": "needs #1's schema"},
            {"task_id": "#3", "depends_on": ["#1", "#2"], "pipeline": "micro",
             "deterministic_stages": ["test", "deliver"], "rationale": "docs only"},
        ]
    }
    base.update(over)
    return base


def _engine(tmp_path, project) -> Engine:
    store = StatusStore(tmp_path)
    ledger = CostLedger(tmp_path / "stage-costs.jsonl")
    return Engine(store, ledger, project)


# --- schema validation -------------------------------------------------------------

def test_validate_accepts_a_well_formed_plan() -> None:
    validate_plan(_plan(), known_ids=["#1", "#2", "#3"])  # no raise


@pytest.mark.parametrize("mutate, needle", [
    (lambda p: p.update(tasks=[]), "non-empty"),
    (lambda p: p["tasks"][0].pop("task_id"), "task_id"),
    (lambda p: p["tasks"][0].update(pipeline="mega"), "mega"),
    (lambda p: p["tasks"][0].update(extra="nope"), "Additional properties"),
    (lambda p: p["tasks"][2].update(deterministic_stages=["nonsense"]), "nonsense"),
])
def test_schema_failures_are_clear(mutate, needle) -> None:
    plan = _plan()
    mutate(plan)
    with pytest.raises(BatchPlanError) as exc:
        validate_plan(plan)
    assert "schema validation" in str(exc.value)
    assert needle in str(exc.value)


# --- DAG validation (reuses spec_intake semantics) ---------------------------------

def test_duplicate_task_id_is_reported() -> None:
    plan = _plan()
    plan["tasks"][2]["task_id"] = "#1"
    with pytest.raises(BatchPlanError, match="duplicate task id"):
        validate_plan(plan)


def test_self_dependency_is_reported() -> None:
    plan = _plan()
    plan["tasks"][0]["depends_on"] = ["#1"]
    with pytest.raises(BatchPlanError, match="depends on itself"):
        validate_plan(plan)


def test_cycle_is_reported() -> None:
    plan = {"tasks": [
        {"task_id": "#a", "depends_on": ["#b"]},
        {"task_id": "#b", "depends_on": ["#a"]},
    ]}
    with pytest.raises(BatchPlanError, match="cycle"):
        validate_plan(plan)


def test_edge_to_unknown_id_is_rejected_when_known_ids_given() -> None:
    plan = {"tasks": [{"task_id": "#1", "depends_on": ["#999"]}]}
    with pytest.raises(BatchPlanError, match="neither a task in the plan nor a known"):
        validate_plan(plan, known_ids=["#1"])


def test_edge_to_already_terminal_known_id_is_accepted() -> None:
    # #99 is not in the plan but is a real (already-terminal) issue — a valid external edge.
    plan = {"tasks": [{"task_id": "#1", "depends_on": ["#99"]}]}
    validate_plan(plan, known_ids=["#1", "#99"])  # no raise


def test_external_refs_unverified_when_known_ids_is_none() -> None:
    # Offline validate (no task source) can't verify external ids — it permits them but
    # still enforces internal structure.
    plan = {"tasks": [{"task_id": "#1", "depends_on": ["#99"]}]}
    validate_plan(plan, known_ids=None)  # no raise


# --- topological order -------------------------------------------------------------

def test_load_plan_reports_missing_file(tmp_path) -> None:
    with pytest.raises(BatchPlanError, match="not found"):
        load_plan(tmp_path / "nope.json")


def test_load_plan_reports_bad_json(tmp_path) -> None:
    p = tmp_path / "plan.json"
    p.write_text("{not json")
    with pytest.raises(BatchPlanError, match="not valid JSON"):
        load_plan(p)


def test_load_plan_reads_and_schema_validates(tmp_path) -> None:
    p = tmp_path / "plan.json"
    p.write_text(json.dumps(_plan()))
    assert [t["task_id"] for t in load_plan(p)["tasks"]] == ["#1", "#2", "#3"]


def test_topological_order_places_deps_first() -> None:
    order = topological_order(_plan())
    assert order.index("#1") < order.index("#2") < order.index("#3")


def test_topological_order_ignores_external_edges() -> None:
    # An edge to an external terminal id doesn't affect ordering among plan tasks.
    plan = {"tasks": [
        {"task_id": "#2", "depends_on": ["#99"]},
        {"task_id": "#1"},
    ]}
    assert topological_order(plan) == ["#2", "#1"]  # stable by input order


# --- apply -------------------------------------------------------------------------

def test_apply_adds_tasks_in_topo_order_with_all_fields(tmp_path, project) -> None:
    eng = _engine(tmp_path, project)
    eng.create_run("r1", ExecutionLane.FULL)
    result = apply_plan(eng, "r1", _plan())

    assert result["order"] == ["#1", "#2", "#3"]
    assert [e["task_id"] for e in result["added"]] == ["#1", "#2", "#3"]

    t1 = eng.store.load_task("r1", "#1")
    t2 = eng.store.load_task("r1", "#2")
    t3 = eng.store.load_task("r1", "#3")

    # pipeline hint -> lane preset.
    assert t1.execution_lane is ExecutionLane.FULL
    assert t2.execution_lane is ExecutionLane.LITE
    assert t3.execution_lane is ExecutionLane.MICRO

    # depends_on edges applied.
    assert t2.depends_on == ["#1"]
    assert t3.depends_on == ["#1", "#2"]

    # provider_tag + deterministic_stages threaded through.
    assert t2.provider_tag == "codex"
    assert t3.deterministic_stages == (Stage.TEST, Stage.DELIVER)


# --- per-task model / effort pins (#287) -------------------------------------------

def test_plan_can_pin_model_and_effort(tmp_path, project) -> None:
    eng = _engine(tmp_path, project)
    eng.create_run("r1")
    plan = {"tasks": [{"task_id": "#1", "model": "fable", "effort": "high",
                       "rationale": "protocol design — Mythos tier"}]}
    result = apply_plan(eng, "r1", plan)

    task = eng.store.load_task("r1", "#1")
    assert task.model_pin == resolve_model_alias("fable")
    assert task.effort_pin is Effort.HIGH
    assert result["added"][0]["model"] == "fable"
    assert result["added"][0]["effort"] == "high"


def test_plan_can_pin_a_codex_model_on_a_codex_task(tmp_path, project) -> None:
    eng = _engine(tmp_path, project)
    eng.create_run("r1")
    plan = {"tasks": [{"task_id": "#1", "provider_tag": "codex", "model": "gpt-5.5"}]}
    apply_plan(eng, "r1", plan)
    assert eng.store.load_task("r1", "#1").model_pin == resolve_model_alias("gpt-5.5")


def test_omitting_the_pins_keeps_role_defaults(tmp_path, project) -> None:
    eng = _engine(tmp_path, project)
    eng.create_run("r1")
    apply_plan(eng, "r1", _plan())
    for tid in ("#1", "#2", "#3"):
        task = eng.store.load_task("r1", tid)
        assert task.model_pin is None
        assert task.effort_pin is None


def test_unknown_model_alias_fails_validation() -> None:
    plan = {"tasks": [{"task_id": "#1", "model": "mythos"}]}
    with pytest.raises(BatchPlanError, match="unknown model"):
        validate_plan(plan, known_ids=["#1"])


def test_claude_pin_on_a_codex_task_fails_validation() -> None:
    plan = {"tasks": [{"task_id": "#1", "provider_tag": "codex", "model": "fable"}]}
    with pytest.raises(BatchPlanError, match="codex-provider"):
        validate_plan(plan, known_ids=["#1"])


def test_codex_pin_on_a_claude_task_fails_validation() -> None:
    plan = {"tasks": [{"task_id": "#1", "model": "gpt-5.5", "provider_tag": "claude"}]}
    with pytest.raises(BatchPlanError, match="claude-provider"):
        validate_plan(plan, known_ids=["#1"])


def test_bad_effort_fails_schema_validation() -> None:
    plan = {"tasks": [{"task_id": "#1", "effort": "extreme"}]}
    with pytest.raises(BatchPlanError, match="extreme"):
        validate_plan(plan, known_ids=["#1"])


def test_bad_pin_fails_before_anything_is_added(tmp_path, project) -> None:
    eng = _engine(tmp_path, project)
    eng.create_run("r1")
    plan = {"tasks": [{"task_id": "#1"}, {"task_id": "#2", "model": "nope"}]}
    with pytest.raises(BatchPlanError, match="unknown model"):
        apply_plan(eng, "r1", plan)
    assert eng.store.load_run("r1").task_refs == []


# --- edges that leave the plan (#678) ----------------------------------------------

def _finish(eng: Engine, task_id: str, state: TaskState = TaskState.COMPLETED) -> None:
    eng.store.update_task("r1", task_id, lambda t: setattr(t, "state", state))
    eng._set_ref_state("r1", task_id, state)


def test_apply_keeps_an_edge_to_a_task_already_in_the_run(tmp_path, project) -> None:
    eng = _engine(tmp_path, project)
    eng.create_run("r1")
    eng.add_task("r1", "#2037")
    plan = {"tasks": [{"task_id": "#2041", "depends_on": ["#2037"]}]}

    result = apply_plan(eng, "r1", plan)

    assert result["added"][0]["depends_on"] == ["#2037"]
    assert result["dropped_external_deps"] == {}
    assert eng.store.load_task("r1", "#2041").depends_on == ["#2037"]
    assert eng.store.load_run("r1").dependency_graph["#2041"] == ["#2037"]
    assert project.task_source.described == []  # nothing outside the run to ask about
    assert eng.dispatchable("r1") == ["#2037"]
    _finish(eng, "#2037")
    assert eng.dispatchable("r1") == ["#2041"]


@pytest.mark.parametrize("state, why", [
    ("open", "is still open"), ("unknown", "could not be confirmed closed"),
])
def test_apply_refuses_an_edge_it_cannot_honor(tmp_path, project, state, why) -> None:
    eng = _engine(tmp_path, project)
    eng.create_run("r1")
    project.task_source.issue_states = {"#99": state}
    plan = {"tasks": [{"task_id": "#4"}, {"task_id": "#5", "depends_on": ["#99"]}]}

    with pytest.raises(BatchPlanError, match=f"'#5' depends on '#99'.*{why}"):
        apply_plan(eng, "r1", plan)
    assert eng.store.load_run("r1").task_refs == []  # checked before the first add

    result = apply_plan(eng, "r1", plan, drop_external_deps=True)
    assert result["dropped_external_deps"] == {"#5": ["#99"]}
    assert result["terminal_external_deps"] == {}
    assert eng.store.load_run("r1").dependency_graph["#5"] == []


def test_apply_refuses_when_the_source_cannot_look_an_issue_up(tmp_path, project) -> None:
    eng = _engine(tmp_path, project)
    eng.create_run("r1")

    def boom(ref: str) -> dict:
        raise RuntimeError("gh is down")

    project.task_source.describe_issue = boom
    with pytest.raises(BatchPlanError, match="could not be confirmed closed"):
        apply_plan(eng, "r1", {"tasks": [{"task_id": "#5", "depends_on": ["#99"]}]})


def test_apply_reports_a_closed_issue_as_terminal_not_dropped(tmp_path, project) -> None:
    eng = _engine(tmp_path, project)
    eng.create_run("r1")
    project.task_source.issue_states = {"#99": "closed"}

    result = apply_plan(eng, "r1", {"tasks": [{"task_id": "#5", "depends_on": ["#99"]}]})

    assert result["terminal_external_deps"] == {"#5": ["#99"]}
    assert result["dropped_external_deps"] == {}
    # Not handed to add_task: the engine's Dag rejects an edge to a non-task.
    assert eng.store.load_run("r1").dependency_graph["#5"] == []
    [event] = [e for e in eng.store.read_events("r1") if e["type"] == "batch_planned"]
    assert event["terminal_external_deps"] == {"#5": ["#99"]}


def test_apply_refuses_an_edge_to_a_task_that_failed_in_the_run(tmp_path, project) -> None:
    eng = _engine(tmp_path, project)
    eng.create_run("r1")
    eng.add_task("r1", "#1")
    eng.add_task("r1", "#2")
    _finish(eng, "#1", TaskState.FAILED)
    plan = {"tasks": [{"task_id": "#5", "depends_on": ["#1"]}]}
    # Dropping is only for issues outside the run.
    with pytest.raises(BatchPlanError, match="'#1', which already ended failed"):
        apply_plan(eng, "r1", plan, drop_external_deps=True)


def test_apply_catches_a_cycle_that_runs_through_the_run(tmp_path, project) -> None:
    eng = _engine(tmp_path, project)
    eng.create_run("r1")
    eng.add_task("r1", "#1", depends_on=["#5"])  # registered before its dependency
    plan = {"tasks": [{"task_id": "#5", "depends_on": ["#1"]}]}
    with pytest.raises(BatchPlanError, match="cycle"):
        apply_plan(eng, "r1", plan)


def test_apply_refuses_a_task_already_in_the_run_before_adding_any(tmp_path, project) -> None:
    eng = _engine(tmp_path, project)
    eng.create_run("r1")
    eng.add_task("r1", "#2")
    with pytest.raises(BatchPlanError, match="already in run 'r1': #2"):
        apply_plan(eng, "r1", {"tasks": [{"task_id": "#1"}, {"task_id": "#2"}]})
    assert [r.task_id for r in eng.store.load_run("r1").task_refs] == ["#2"]


def test_dry_run_adds_nothing_and_emits_no_event(tmp_path, project) -> None:
    eng = _engine(tmp_path, project)
    eng.create_run("r1")
    result = apply_plan(eng, "r1", _plan(), dry_run=True)

    assert result["dry_run"] is True
    assert result["order"] == ["#1", "#2", "#3"]
    run = eng.store.load_run("r1")
    assert run.task_refs == []
    assert [e for e in eng.store.read_events("r1") if e["type"] == "batch_planned"] == []


def test_apply_emits_a_batch_planned_event(tmp_path, project) -> None:
    eng = _engine(tmp_path, project)
    eng.create_run("r1")
    apply_plan(eng, "r1", _plan())
    events = [e for e in eng.store.read_events("r1") if e["type"] == "batch_planned"]
    assert len(events) == 1
    assert events[0]["count"] == 3
    assert events[0]["order"] == ["#1", "#2", "#3"]


# --- Depends-on parsing + list_tasks -----------------------------------------------

@pytest.mark.parametrize("body, expected", [
    ("Scope: x\n\nDepends-on: #12, #34", ["#12", "#34"]),
    ("depends-on: #7", ["#7"]),  # case-insensitive
    ("Depends on: #1 and also #2", ["#1", "#2"]),
    ("no deps here", []),
    ("Depends-on: #5, #5, #6", ["#5", "#6"]),  # de-duplicated
])
def test_parse_depends_on(body, expected) -> None:
    assert _parse_depends_on(body) == expected


def test_list_tasks_builds_query_and_parses_deps() -> None:
    calls: list[list[str]] = []

    def fake_gh(argv: list[str]) -> str:
        calls.append(argv)
        return json.dumps([
            {"number": 1, "title": "Schema", "body": "define it", "labels": [{"name": "backend"}]},
            {"number": 2, "title": "Use schema", "body": "wire it\n\nDepends-on: #1",
             "labels": [{"name": "backend"}]},
        ])

    src = GitHubIssuesSource("owner/repo", runner=fake_gh)
    tasks = src.list_tasks(label="ready", limit=25)

    # Query shape: open issues, label + limit filters, JSON fields.
    argv = calls[0]
    assert argv[:3] == ["gh", "issue", "list"]
    assert "--state" in argv and argv[argv.index("--state") + 1] == "open"
    assert "--label" in argv and argv[argv.index("--label") + 1] == "ready"
    assert "--limit" in argv and argv[argv.index("--limit") + 1] == "25"

    assert [t.task_id for t in tasks] == ["#1", "#2"]
    assert tasks[0].depends_on == []
    assert tasks[1].depends_on == ["#1"]  # pre-populated from the Depends-on line
    assert tasks[1].labels == ["backend"]


def test_list_tasks_omits_label_filter_when_none() -> None:
    src = GitHubIssuesSource("owner/repo", runner=lambda argv: "[]")
    assert src.list_tasks() == []


def test_list_tasks_rereads_a_thread_longer_than_the_list_page() -> None:
    """`gh issue list` returns only the oldest 100 comments, so a longer thread would lose the
    newest ones: the ones a plan most needs."""
    viewed: list[str] = []

    def fake_gh(argv: list[str]) -> str:
        page = [{"body": f"note {n}"} for n in range(100)]
        if argv[:3] == ["gh", "issue", "view"]:
            viewed.append(argv[3])
            return json.dumps({"comments": [*page, {"body": "already merged"}]})
        return json.dumps([
            {"number": 7, "title": "Long", "body": "x", "labels": [], "comments": page},
            {"number": 8, "title": "Short", "body": "x", "labels": [], "comments": page[:99]},
        ])

    tasks = GitHubIssuesSource("o/r", runner=fake_gh).list_tasks()
    assert viewed == ["7"]
    assert "already merged" in tasks[0].body
    assert "note 98" in tasks[1].body


# --- merged commits (#677) ---------------------------------------------------------

def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.com",
         "-c", "commit.gpgsign=false", *args],
        cwd=cwd, check=True, capture_output=True, text=True,
    ).stdout.strip()


def _checkout(tmp_path: Path, *messages: str) -> Path:
    """A clone whose origin/main carries one empty commit per message, oldest first."""
    origin = tmp_path / "origin"
    origin.mkdir()
    _git(origin, "init", "-b", "main")
    for message in messages:
        _git(origin, "commit", "--allow-empty", "-m", message)
    _git(tmp_path, "clone", str(origin), "checkout")
    return tmp_path / "checkout"


class _Project:
    def __init__(self, repo_root: Path) -> None:
        self.repo_root = str(repo_root)


def test_merged_commits_match_whole_issue_refs_only(tmp_path) -> None:
    checkout = _checkout(
        tmp_path, "Start", "Detector pass (#1483)", "Rollback\n\nCloses #1483, o/r#14.",
        "Port the fix from other/repo#14",
    )
    found = merged_commits(_Project(checkout), ["#14", "#1483", "#9"], "o/r")

    assert (found.ref, found.note) == ("origin/main", None)
    assert [c["subject"] for c in found.by_task["#1483"]["commits"]] == [
        "Rollback", "Detector pass (#1483)"]
    assert [c["subject"] for c in found.by_task["#14"]["commits"]] == ["Rollback"]
    assert found.by_task["#9"] == {"total": 0, "commits": []}
    newest = found.by_task["#1483"]["commits"][0]
    assert _git(checkout, "rev-parse", "HEAD~1").startswith(newest["sha"])
    assert newest["date"] == _git(checkout, "log", "-1", "--format=%cs", "HEAD~1")


def test_merged_commits_read_the_fetched_default_branch_not_the_checked_out_one(tmp_path) -> None:
    checkout = _checkout(tmp_path, "Start")
    _git(checkout, "checkout", "-b", "wip")
    _git(checkout, "commit", "--allow-empty", "-m", "Unmerged work (#5)")
    _git(tmp_path / "origin", "commit", "--allow-empty", "-m", "Merged since the clone (#5)")

    found = merged_commits(_Project(checkout), ["#5"])
    assert [c["subject"] for c in found.by_task["#5"]["commits"]] == [
        "Merged since the clone (#5)"]


def test_merged_commits_list_the_newest_ten_and_count_them_all(tmp_path) -> None:
    checkout = _checkout(tmp_path, *[f"Step {n} (#5)" for n in range(12)])
    entry = merged_commits(_Project(checkout), ["#5"]).by_task["#5"]
    assert entry["total"] == 12
    assert [c["subject"] for c in entry["commits"]] == [
        f"Step {n} (#5)" for n in range(11, 1, -1)]


def test_merged_commits_without_a_checkout_are_a_note_not_a_failure(tmp_path) -> None:
    (tmp_path / "plain").mkdir()
    (tmp_path / "empty").mkdir()
    _git(tmp_path / "empty", "init")
    for name in ("missing", "plain", "empty"):  # no directory, no repository, no commits
        found = merged_commits(_Project(tmp_path / name), ["#5"])
        assert found.by_task == {"#5": {"total": None, "commits": []}}
        assert found.ref is None
        assert found.note and "not checked" in found.note


def test_merged_commits_say_when_the_answer_may_be_old_or_unmerged(tmp_path) -> None:
    checkout = _checkout(tmp_path, "Done (#5)")
    (tmp_path / "origin").rename(tmp_path / "gone")
    stale = merged_commits(_Project(checkout), ["#5"])
    assert stale.by_task["#5"]["total"] == 1
    assert stale.note and "git fetch failed" in stale.note and "may be old" in stale.note

    _git(checkout, "remote", "remove", "origin")
    local = merged_commits(_Project(checkout), ["#5"])
    assert (local.ref, local.by_task["#5"]["total"]) == ("HEAD", 1)
    assert local.note and "HEAD was read" in local.note


# --- CLI ---------------------------------------------------------------------------

def _write_plan(tmp_path, plan: dict) -> str:
    p = tmp_path / "plan.json"
    p.write_text(json.dumps(plan))
    return str(p)


def test_cli_validate_ok(tmp_path, capsys) -> None:
    path = _write_plan(tmp_path, _plan())
    rc = main(["batch-plan", "validate", path])
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["ok"] is True
    assert out["order"] == ["#1", "#2", "#3"]


def test_cli_validate_rejects_a_cycle(tmp_path, capsys) -> None:
    path = _write_plan(tmp_path, {"tasks": [
        {"task_id": "#a", "depends_on": ["#b"]},
        {"task_id": "#b", "depends_on": ["#a"]},
    ]})
    rc = main(["batch-plan", "validate", path])
    assert rc == 1
    out = json.loads(capsys.readouterr().out)
    assert out["ok"] is False
    assert "cycle" in out["error"]


def test_cli_apply_smoke(tmp_path, capsys) -> None:
    root = str(tmp_path)
    base = ["--root", root, "--run", "run1", "--project", "tests.fakeproject"]
    assert main([*base, "init-run"]) == 0
    capsys.readouterr()
    path = _write_plan(tmp_path, _plan())
    rc = main([*base, "batch-plan", "apply", path])
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["order"] == ["#1", "#2", "#3"]
    assert [e["task_id"] for e in out["added"]] == ["#1", "#2", "#3"]


def test_cli_apply_dry_run_adds_nothing(tmp_path, capsys) -> None:
    root = str(tmp_path)
    base = ["--root", root, "--run", "run1", "--project", "tests.fakeproject"]
    assert main([*base, "init-run"]) == 0
    capsys.readouterr()
    path = _write_plan(tmp_path, _plan())
    rc = main([*base, "batch-plan", "apply", path, "--dry-run"])
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["dry_run"] is True
    # Nothing was actually registered on the run.
    store = StatusStore(tmp_path)
    assert store.load_run("run1").task_refs == []


def test_cli_validate_with_run_matches_apply_and_writes_nothing(tmp_path, capsys) -> None:
    root = tmp_path / "store"
    base = ["--root", str(root), "--run", "run1", "--project", "tests.fakeproject"]
    assert main([*base, "init-run"]) == 0
    assert main([*base, "add-task", "--task", "#1"]) == 0
    path = _write_plan(tmp_path, {"tasks": [{"task_id": "#5", "depends_on": ["#1", "#99"]}]})
    capsys.readouterr()

    def docs() -> dict[str, str]:
        return {p.name: p.read_text() for p in root.glob("*.json*")}

    before = docs()
    errors = []
    for cmd in ("validate", "apply"):
        assert main([*base, "batch-plan", cmd, path]) == 1
        errors.append(json.loads(capsys.readouterr().out)["error"])
    assert errors[0] == errors[1]
    assert "'#99'" in errors[0] and "'#1'" not in errors[0]

    assert main([*base, "batch-plan", "validate", path, "--drop-external-deps"]) == 0
    assert json.loads(capsys.readouterr().out)["dropped_external_deps"] == {"#5": ["#99"]}
    assert docs() == before

    assert main([*base, "batch-plan", "apply", path, "--drop-external-deps"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["dropped_external_deps"] == {"#5": ["#99"]}
    assert StatusStore(root).load_run("run1").dependency_graph["#5"] == ["#1"]


def test_cli_validate_names_a_run_that_does_not_exist(tmp_path, capsys) -> None:
    path = _write_plan(tmp_path, _plan())
    rc = main(["--root", str(tmp_path), "--run", "nope", "--project", "tests.fakeproject",
               "batch-plan", "validate", path])
    assert rc == 1
    assert "run 'nope' does not exist" in json.loads(capsys.readouterr().out)["error"]


def test_cli_validate_without_a_run_accepts_a_closed_issue(tmp_path, capsys, monkeypatch) -> None:
    from tests.conftest import FakeProject

    project = FakeProject()
    monkeypatch.setattr("orchestrator.cli.load_project", lambda _arg: project)
    path = _write_plan(tmp_path, {"tasks": [{"task_id": "#5", "depends_on": ["#99"]}]})
    argv = ["--project", "ignored", "batch-plan", "validate", path]
    assert main(argv) == 1
    assert main([*argv, "--drop-external-deps"]) == 0
    project.task_source.issue_states = {"#99": "closed"}
    assert main(argv) == 0


def test_cli_candidates_smoke(tmp_path, capsys, monkeypatch) -> None:
    from adapters.project.base import TaskSpec
    from tests.conftest import FakeProject

    project = FakeProject()
    project.repo_root = str(tmp_path / "missing")
    project.task_source.candidates = [
        TaskSpec(task_id="#1", title="A", body="do a", labels=["ready"]),
        TaskSpec(task_id="#2", title="B", body="do b", depends_on=["#1"], labels=["ready"]),
    ]
    monkeypatch.setattr("orchestrator.cli.load_project", lambda _arg: project)

    rc = main(["--project", "ignored", "batch-plan", "candidates", "--label", "ready"])
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["count"] == 2
    assert out["candidates"][1]["depends_on"] == ["#1"]
    assert out["candidates"][0]["merged_commits"] == {"total": None, "commits": []}
    assert "not checked" in out["merged_commits_note"]


def test_cli_candidates_give_the_planner_the_text_the_task_gets(
    tmp_path, capsys, monkeypatch
) -> None:
    """#641: same body, same comments, same bound as ``resolve``, plus what already merged."""
    from tests.conftest import FakeProject

    issue = {
        "number": 5, "title": "Build the R2 pass", "state": "OPEN", "labels": [],
        "body": "b" * 600 + "\n\nDepends-on: #1",
        "comments": [
            {"author": {"login": "craig"}, "body": "PR #1323 merged this.\n\nDepends-on: #2"},
            {"author": {"login": "craig"}, "body": "z" * (_DISCUSSION_COMMENT_CHARS + 1)},
        ],
    }

    def fake_gh(argv: list[str]) -> str:
        fields = argv[argv.index("--json") + 1].split(",")
        picked = {k: v for k, v in issue.items() if k in fields}
        return json.dumps([picked] if argv[2] == "list" else picked)

    source = GitHubIssuesSource("o/r", runner=fake_gh)
    project = FakeProject()
    project._task_source = source
    project.repo_root = str(_checkout(tmp_path, "R2 pass (o/r#5)"))
    monkeypatch.setattr("orchestrator.cli.load_project", lambda _arg: project)

    assert main(["--project", "ignored", "batch-plan", "candidates"]) == 0
    out = json.loads(capsys.readouterr().out)
    [candidate] = out["candidates"]
    assert "PR #1323 merged this." in candidate["body"]
    assert "z" * _DISCUSSION_COMMENT_CHARS + " … [truncated]" in candidate["body"]
    assert "1 comment chars dropped" in candidate["body"]
    assert candidate["body"] == source.resolve("#5").body
    assert candidate["body_excerpt"] == "b" * 500 + "…"
    assert candidate["depends_on"] == ["#1"]  # a comment is discussion, not a recorded edge
    assert candidate["merged_commits"]["total"] == 1
    assert (out["merged_commits_ref"], out["merged_commits_note"]) == ("origin/main", None)


@pytest.mark.parametrize("skills_dir", [".claude", ".agents"])
def test_batch_plan_skill_reads_comments_and_merged_commits(skills_dir) -> None:
    root = Path(__file__).resolve().parents[1]
    skill = " ".join((root / skills_dir / "skills/batch-plan/SKILL.md").read_text().split())
    assert "Read each `body` **and its comments**" in skill
    assert "Say in the plan `rationale` what the latest comment changed" in skill
    assert "work out what is left **before** picking a lane" in skill


@pytest.mark.parametrize("skills_dir", [".claude", ".agents"])
def test_batch_plan_skill_says_what_an_empty_deterministic_stages_means(skills_dir) -> None:
    """#541: both skill copies must warn that [] selects a model TEST, or a planner writing []
    for "nothing special" silently opts its task out of the ENGINE-lane default."""
    root = Path(__file__).resolve().parents[1]
    skill = " ".join((root / skills_dir / "skills/batch-plan/SKILL.md").read_text().split())
    assert "Omit `deterministic_stages` to take the lane's default" in skill
    assert "`[]` explicitly runs every stage on a model" in skill


def test_an_empty_deterministic_stages_is_an_explicit_model_choice(tmp_path, project) -> None:
    """#541: [] means every stage on a model; only an absent key takes the preset's default."""
    eng = _engine(tmp_path, project)
    eng.create_run("r1")
    plan = _plan()
    plan["tasks"][0]["pipeline"] = "full"
    plan["tasks"][0]["deterministic_stages"] = []
    plan["tasks"][1]["pipeline"] = "full"
    plan["tasks"][1].pop("deterministic_stages", None)
    # The preview the human confirms and the batch_planned event must not show a default task
    # as an explicit model choice, because here [] means the opposite of what would run.
    preview = apply_plan(eng, "r1", plan, dry_run=True)
    by_id = {e["task_id"]: e["deterministic_stages"] for e in preview["added"]}
    assert by_id[plan["tasks"][0]["task_id"]] == []
    assert by_id[plan["tasks"][1]["task_id"]] is None
    assert by_id[plan["tasks"][2]["task_id"]] == ["test", "deliver"]
    apply_plan(eng, "r1", plan)
    planned = [e for e in eng.store.read_events("r1") if e["type"] == "batch_planned"]
    assert {t["task_id"]: t["deterministic_stages"] for t in planned[0]["tasks"]} == by_id
    assert eng.store.load_task("r1", plan["tasks"][0]["task_id"]).deterministic_stages == ()
    assert eng.store.load_task("r1", plan["tasks"][1]["task_id"]).deterministic_stages == (
        Stage.TEST,
    )
