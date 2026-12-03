"""#678: ``Engine.add_dependency`` / ``orchestrator add-dependency`` — the sanctioned way to
make a task that has not started wait for another task of the same run."""

from __future__ import annotations

import json

import pytest

from orchestrator.cli import main
from orchestrator.cost_ledger import CostLedger
from orchestrator.engine import Engine
from orchestrator.errors import ContractError
from orchestrator.schemas.enums import ExecutionLane, Stage, TaskState
from orchestrator.status_store import StatusStore
from tests.conftest import make_result


@pytest.fixture
def eng(tmp_path, project) -> Engine:
    engine = Engine(StatusStore(tmp_path), CostLedger(tmp_path / "c.jsonl"), project)
    engine.create_run("r1", ExecutionLane.FULL)
    engine.add_task("r1", "A")
    engine.add_task("r1", "B")
    return engine


def _finish(eng: Engine, task_id: str, state: TaskState = TaskState.COMPLETED) -> None:
    def _mut(t) -> None:
        t.state = state
        t.context["branch"] = f"task/{task_id}"

    eng.store.update_task("r1", task_id, _mut)
    eng._set_ref_state("r1", task_id, state)


def _edges(eng: Engine, task_id: str = "B") -> tuple[list[str], list[str]]:
    return (
        eng.store.load_run("r1").dependency_graph[task_id],
        eng.store.load_task("r1", task_id).depends_on,
    )


def _added_events(eng: Engine) -> list[dict]:
    return [e for e in eng.store.read_events("r1") if e["type"] == "dependency_added"]


def test_added_edge_gates_dispatch_then_composes_the_branch(eng) -> None:
    assert eng.dispatchable("r1") == ["A", "B"]

    task, changed = eng.add_dependency("r1", "B", "A")

    assert changed and task.depends_on == ["A"]
    assert _edges(eng) == (["A"], ["A"])
    [event] = _added_events(eng)
    assert (event["task_id"], event["depends_on"]) == ("B", "A")
    assert eng.dispatchable("r1") == ["A"]
    assert eng.next_work("r1", "B") is None

    _finish(eng, "A")
    assert eng.dispatchable("r1") == ["B"]
    work = eng.next_work("r1", "B")
    assert work is not None and work.stage is Stage.INTAKE
    assert work.context["dep_branches"] == ["task/A"]


def test_new_edge_goes_after_the_existing_ones(eng) -> None:
    eng.add_task("r1", "C", depends_on=["B"])
    eng.add_dependency("r1", "C", "A")
    assert _edges(eng, "C") == (["B", "A"], ["B", "A"])


def test_a_task_held_before_its_first_dispatch_can_take_an_edge(eng) -> None:
    eng.hold_for_approval("r1", "B", "wait")
    eng.add_dependency("r1", "B", "A")
    eng.approve("r1", "B", approved_by="me")
    assert eng.dispatchable("r1") == ["A"]


@pytest.mark.parametrize("recorded", [False, True], ids=["intake_leased", "past_intake"])
def test_a_started_task_is_refused(eng, recorded) -> None:
    work = eng.next_work("r1", "B")
    if recorded:
        eng.record("r1", make_result(work))
    with pytest.raises(ContractError, match="already started"):
        eng.add_dependency("r1", "B", "A")
    assert _edges(eng) == ([], [])
    assert _added_events(eng) == []


def test_bad_edges_are_refused_and_write_nothing(eng) -> None:
    eng.add_dependency("r1", "B", "A")
    for task_id, on, why in [
        ("A", "A", "itself"), ("A", "B", "cycle"), ("A", "Z", "Z is not registered"),
        ("Z", "A", "Z is not registered"),
    ]:
        with pytest.raises(ContractError, match=why):
            eng.add_dependency("r1", task_id, on)
    assert _edges(eng, "A") == ([], [])
    assert len(_added_events(eng)) == 1


def test_a_dead_dependency_is_refused_even_before_its_cascade_lands(eng) -> None:
    """C waits on A. A's failure is on the run doc but its cascade has not reached C yet, so a
    new edge B -> C would be missed by that cascade and leave B waiting forever."""
    eng.add_task("r1", "C", depends_on=["A"])
    _finish(eng, "A", TaskState.FAILED)
    for on in ("A", "C"):
        with pytest.raises(ContractError, match="A already ended failed"):
            eng.add_dependency("r1", "B", on)
    assert _edges(eng) == ([], [])


def test_a_terminal_dependent_is_refused(eng) -> None:
    _finish(eng, "B", TaskState.FAILED)
    with pytest.raises(ContractError, match="already ended failed"):
        eng.add_dependency("r1", "B", "A")


def test_repeat_call_is_a_no_op(eng) -> None:
    eng.add_dependency("r1", "B", "A")
    _, changed = eng.add_dependency("r1", "B", "A")
    assert not changed
    assert _edges(eng) == (["A"], ["A"])
    assert len(_added_events(eng)) == 1


@pytest.mark.parametrize("half", ["graph", "task"])
def test_a_half_written_edge_is_completed(eng, half) -> None:
    if half == "graph":
        eng.store.update_run("r1", lambda r: r.dependency_graph["B"].append("A"))
    else:
        eng.store.update_task("r1", "B", lambda t: t.depends_on.append("A"))
    _, changed = eng.add_dependency("r1", "B", "A")
    assert changed
    assert _edges(eng) == (["A"], ["A"])
    assert len(_added_events(eng)) == 1


def test_a_crash_between_the_writes_is_recovered_with_one_event(eng, monkeypatch) -> None:
    def boom(_task) -> None:
        raise OSError("killed")

    with monkeypatch.context() as m:
        m.setattr(eng.store, "write_task_locked", boom)
        with pytest.raises(OSError):
            eng.add_dependency("r1", "B", "A")
    assert _edges(eng) == (["A"], [])
    assert eng.dispatchable("r1") == ["A"]  # the graph alone already gates it
    eng.add_dependency("r1", "B", "A")
    assert _edges(eng) == (["A"], ["A"])
    assert len(_added_events(eng)) == 1


@pytest.mark.parametrize("dep_finished", [False, True])
def test_an_edge_added_while_a_dispatch_is_being_built_stops_it(
    eng, monkeypatch, dep_finished
) -> None:
    """The work item is built before the dispatch lock is taken. Its INTAKE context would miss
    the new dependency's branch whether or not that dependency has finished."""
    if dep_finished:
        _finish(eng, "A")
    real = eng._deterministic_context

    def _context(task, **kw):
        ctx = real(task, **kw)
        monkeypatch.setattr(eng, "_deterministic_context", real)
        eng.add_dependency("r1", "B", "A")
        return ctx

    monkeypatch.setattr(eng, "_deterministic_context", _context)
    assert eng.next_work("r1", "B") is None
    assert eng.store.load_task("r1", "B").pending_work_item_id is None

    if not dep_finished:
        _finish(eng, "A")
    work = eng.next_work("r1", "B")
    assert work is not None and work.context["dep_branches"] == ["task/A"]


def test_the_new_edge_releases_a_file_claim_the_dependency_needs(eng) -> None:
    """A ready task can hold its file claim (#377) before it is dispatched. Keeping it while
    waiting would leave each task waiting on the other."""
    def _claim(t) -> None:
        t.scope_files = ["src/maker.py"]

    for tid in ("A", "B"):
        eng.store.update_task("r1", tid, _claim)
    eng.store.update_task("r1", "B", lambda t: setattr(t, "file_claim_acquired_at", "t0"))
    assert eng.next_work("r1", "A") is None  # B owns the file

    eng.add_dependency("r1", "B", "A")

    assert eng.store.load_task("r1", "B").file_claim_acquired_at is None
    # A claim stamped by a pass that read the graph before the edge does not count either.
    eng.store.update_task("r1", "B", lambda t: setattr(t, "file_claim_acquired_at", "t1"))
    assert eng.next_work("r1", "A") is not None


def test_a_waiting_task_neither_parks_nor_takes_a_file_claim(eng) -> None:
    """A direct ``next_work`` on a waiting task must leave it untouched: a claim taken here
    could hold back the very task it waits for."""
    eng.add_task("r1", "C", depends_on=["A"], hold_before=Stage.INTAKE)
    eng.add_dependency("r1", "B", "A")
    eng.store.update_task("r1", "B", lambda t: setattr(t, "scope_files", ["src/maker.py"]))

    assert eng.next_work("r1", "B") is None
    assert eng.next_work("r1", "C") is None

    assert eng.store.load_task("r1", "B").file_claim_acquired_at is None
    assert eng.store.load_task("r1", "C").state is TaskState.PENDING


def test_cli(tmp_path, capsys) -> None:
    base = ["--root", str(tmp_path), "--run", "run1", "--project", "tests.fakeproject"]
    assert main([*base, "init-run"]) == 0
    for tid in ("#1", "#2"):
        assert main([*base, "add-task", "--task", tid]) == 0
    capsys.readouterr()

    assert main([*base, "add-dependency", "--task", "#2", "--on", "#1"]) == 0
    assert json.loads(capsys.readouterr().out) == {
        "ok": True, "task_id": "#2", "on": "#1", "changed": True, "depends_on": ["#1"],
    }
    assert main([*base, "add-dependency", "--task", "#1", "--on", "#2"]) == 1
    out = json.loads(capsys.readouterr().out)
    assert out["ok"] is False and "cycle" in out["error"]
