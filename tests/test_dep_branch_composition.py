"""#216: the engine resolves a batch task's COMPLETED DAG-dependency branches and injects
them as ``dep_branches`` into the deterministic INTAKE WorkItem context, so the setup
runner can compose the dependency's code into the dependent's worktree BEFORE its per-PR
gate runs. A DAG edge only ORDERS execution; without this a sibling's shared type/signature
change escapes the dependent's gate (the #161/#194 ModelId regression this closes)."""

from __future__ import annotations

from orchestrator.cost_ledger import CostLedger
from orchestrator.engine import Engine
from orchestrator.schemas.enums import ExecutionLane, Stage, TaskState
from orchestrator.status_store import StatusStore


def _engine(tmp_path, project) -> Engine:
    return Engine(StatusStore(tmp_path), CostLedger(tmp_path / "c.jsonl"), project)


def _complete_with_branch(eng: Engine, run: str, task: str, branch: str) -> None:
    def _mut(t) -> None:
        t.state = TaskState.COMPLETED
        t.context["branch"] = branch

    eng.store.update_task(run, task, _mut)


def test_intake_injects_completed_dep_branches(tmp_path, project) -> None:
    eng = _engine(tmp_path, project)
    eng.create_run("r1", ExecutionLane.FULL)
    eng.add_task("r1", "A")
    eng.add_task("r1", "B", depends_on=["A"])
    _complete_with_branch(eng, "r1", "A", "task/A")

    w = eng.next_work("r1", "B")

    assert w is not None and w.stage is Stage.INTAKE
    assert w.context["dep_branches"] == ["task/A"]


def test_intake_composes_deps_in_graph_order(tmp_path, project) -> None:
    eng = _engine(tmp_path, project)
    eng.create_run("r1", ExecutionLane.FULL)
    eng.add_task("r1", "A")
    eng.add_task("r1", "B")
    eng.add_task("r1", "C", depends_on=["A", "B"])
    _complete_with_branch(eng, "r1", "A", "task/A")
    _complete_with_branch(eng, "r1", "B", "task/B")

    w = eng.next_work("r1", "C")

    assert w is not None and w.context["dep_branches"] == ["task/A", "task/B"]


def test_nested_umbrella_expands_to_its_leaves_once(tmp_path, project) -> None:
    """#670: a decomposed dep expands recursively, in graph order, and a leaf reachable both
    directly and through an umbrella is composed once."""
    eng = _engine(tmp_path, project)
    eng.create_run("r1", ExecutionLane.FULL)
    for leaf in ("A1", "A2", "A3"):
        eng.add_task("r1", leaf)
        _complete_with_branch(eng, "r1", leaf, f"task/{leaf}")
    eng.add_task("r1", "inner", depends_on=["A1", "A2"])
    eng.add_task("r1", "outer", depends_on=["inner", "A3"])
    eng.add_task("r1", "B", depends_on=["outer", "A2"])

    def _umbrella(children: list[str]):
        def _mut(t) -> None:
            t.state = TaskState.COMPLETED
            t.decomposition_children = children

        return _mut

    eng.store.update_task("r1", "inner", _umbrella(["A1", "A2"]))
    eng.store.update_task("r1", "outer", _umbrella(["inner", "A3"]))

    w = eng.next_work("r1", "B")

    assert w is not None and w.context["dep_branches"] == ["task/A1", "task/A2", "task/A3"]


def test_no_deps_omits_dep_branches(tmp_path, project) -> None:
    eng = _engine(tmp_path, project)
    eng.create_run("r1", ExecutionLane.FULL)
    eng.add_task("r1", "A")

    w = eng.next_work("r1", "A")

    assert w is not None and w.stage is Stage.INTAKE
    assert (w.context or {}).get("dep_branches") is None


def test_incomplete_dep_holds_the_dependent(tmp_path, project) -> None:
    """A direct ``next_work`` waits for an unfinished dep just as ``dispatchable`` does (#678),
    and the context helper never offers a half-built dep's branch."""
    eng = _engine(tmp_path, project)
    eng.create_run("r1", ExecutionLane.FULL)
    eng.add_task("r1", "A")
    eng.add_task("r1", "B", depends_on=["A"])
    eng.store.update_task("r1", "A", lambda t: t.context.update(branch="task/A"))

    assert eng.next_work("r1", "B") is None
    assert eng.store.load_task("r1", "B").pending_work_item_id is None

    ctx = eng._deterministic_context(
        eng.store.load_task("r1", "B"), stage=Stage.INTAKE, run=eng.store.load_run("r1")
    )
    assert "dep_branches" not in ctx


def test_dep_branches_only_at_intake_not_later_stages(tmp_path, project) -> None:
    """dep_branches rides the INTAKE WorkItem only — later deterministic stages
    (test/deliver) never re-compose. Proven via the engine helper: it injects the key
    for INTAKE and omits it for a later stage on the same dependent."""
    eng = _engine(tmp_path, project)
    eng.create_run("r1", ExecutionLane.FULL)
    eng.add_task("r1", "A")
    eng.add_task("r1", "B", depends_on=["A"])
    _complete_with_branch(eng, "r1", "A", "task/A")
    run = eng.store.load_run("r1")
    task_b = eng.store.load_task("r1", "B")

    intake_ctx = eng._deterministic_context(task_b, stage=Stage.INTAKE, run=run)
    deliver_ctx = eng._deterministic_context(task_b, stage=Stage.DELIVER, run=run)

    assert intake_ctx["dep_branches"] == ["task/A"]
    assert "dep_branches" not in deliver_ctx
