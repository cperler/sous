"""#593: full test suites are limited per machine, across every run and driver on it.

Run pred-1485-1101 had one driver running three suites at once; on Oct 28 three drivers did the
same to each other. Each suite used every core, so all of them ran into their 900 s timeout.
"""

from __future__ import annotations

import contextlib
import json
import os
import signal
import socket
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from adapters.execution.codex import CodexRunner
from adapters.execution.deterministic_setup import DeterministicSetupRunner
from adapters.execution.deterministic_test import DeterministicTestRunner
from adapters.execution.headless_claude import HeadlessClaudeRunner
from adapters.execution.runners import RegistryPool, build_registry
from adapters.execution.transport import RawResult
from orchestrator import host_slots, scaffold
from orchestrator.alerting import activity_lines, stale_notifications
from orchestrator.cost_ledger import CostLedger
from orchestrator.dashboard import dashboard_snapshot, event_sentence, render_dashboard
from orchestrator.engine import Engine
from orchestrator.host_slots import (
    SlotUser,
    SuiteSlotCancelled,
    resolve_suite_limit,
    suite_slot,
)
from orchestrator.schemas.enums import ExecutionLane, ExecutionMode, Provider, ResultStatus, Stage
from orchestrator.schemas.status import RunDriver
from orchestrator.status_store import StatusStore
from tests.conftest import FakeProject, make_result

REPO = Path(__file__).resolve().parents[1]
DEADLINE_S = 30.0  # every wait in this module is bounded, so a regression fails, not hangs
HOLDER = SlotUser("other-run", "#7", "test", "w-other")


@pytest.fixture(autouse=True)
def _fast_poll(monkeypatch):
    monkeypatch.setattr(host_slots, "POLL_S", 0.02)


def _until(check, what: str):
    deadline = time.monotonic() + DEADLINE_S
    while time.monotonic() < deadline:
        if value := check():
            return value
        time.sleep(0.02)
    raise AssertionError(f"timed out waiting for {what}")


def _lines(path: Path) -> list[str]:
    return path.read_text().splitlines() if path.exists() else []


def _events(root: Path, *kinds: str) -> list[dict]:
    return [e for e in StatusStore(root).read_events() if e["type"] in kinds]


def _probe(log: Path, label: str, *, rc: int = 0, out: str = "") -> list[str]:
    """A test command that records whether slot 0 is held while it runs."""
    code = (
        "import fcntl, os, sys\n"
        "d = os.environ['ORCHESTRATOR_TEST_SLOT_DIR']\n"
        "os.makedirs(d, exist_ok=True)\n"
        "fd = os.open(d + '/slot-0.lock', os.O_RDWR | os.O_CREAT)\n"
        "try:\n"
        "    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB); state = 'free'\n"
        "except BlockingIOError:\n"
        "    state = 'held'\n"
        f"open({str(log)!r}, 'a').write({label!r} + ' ' + state + '\\n')\n"
        f"print({out!r}); sys.exit({rc})\n"
    )
    return [sys.executable, "-c", code]


class _Project(FakeProject):
    """Only the unit command runs, unless a test says otherwise."""

    def __init__(self, unit: list[str], worktree: Path | None = None) -> None:
        super().__init__()
        self._unit, self._worktree = unit, worktree

    def install_cmd(self):
        return ["true"]

    def test_unit_cmd(self, files=None):
        return self._unit

    def test_e2e_cmd(self, files=None):
        return ["true"]

    def test_shell_cmd(self, files=None):
        return ["true"]

    def typecheck_cmd(self):
        return ["true"]

    def setup_task(self, task_id: str) -> dict:
        assert self._worktree is not None
        return {"branch": "task/x", "worktree": str(self._worktree)}


def _at_test(root: Path, project: FakeProject, worktree: Path, run: str = "r1", **kw):
    """An engine whose task t1 has just been handed its TEST dispatch, run in ``worktree``."""
    worktree.mkdir(parents=True, exist_ok=True)
    eng = Engine(StatusStore(root), CostLedger(root / "costs.jsonl"), project, **kw)
    eng.create_run(run, ExecutionLane.FULL)
    eng.add_task(run, "t1")
    while True:
        work = eng.next_work(run, "t1")
        assert work is not None
        if work.stage is Stage.TEST:
            return eng, work.model_copy(update={"cwd": str(worktree)})
        eng.record(run, make_result(work))


@contextlib.contextmanager
def _held(limit: int = 1) -> Iterator[None]:
    with suite_slot(limit, HOLDER, command="unit"):
        yield


# --- two drivers on one machine ---------------------------------------------------------


def _drive(root: str, name: str, log: str, gate: str) -> None:
    """One driver process: a whole run through the Scheduler with a fake model. Its suite logs
    its start and end, and between them waits for ``gate`` to exist ('' = does not wait)."""
    from orchestrator.routing import Router
    from orchestrator.scheduler import Scheduler
    from tests.conftest import _default_output

    host_slots.POLL_S = 0.02
    base = Path(root)
    worktree = base / "wt"
    worktree.mkdir(parents=True)
    # ~30 s bound, so a suite orphaned by a killed driver ends by itself.
    hold = f"i=0; while [ ! -e '{gate}' ] && [ $i -lt 600 ]; do sleep 0.05; i=$((i+1)); done; "
    unit = ["sh", "-c", f"echo 'start {name}' >> '{log}'; {hold if gate else ''}"
                        f"echo 'end {name}' >> '{log}'"]
    # INTAKE's baseline runs the same command; only TEST is under test here.
    project = _Project(unit, worktree)
    registry = build_registry(
        include_interactive=False, setup_project=project, run_log_root=base,
        headless_transport=lambda w: RawResult(_default_output(w.stage)),
    )
    eng = Engine(StatusStore(base), CostLedger(base / "costs.jsonl"), project,
                 router=Router(execution_mode=ExecutionMode.HEADLESS), registry=registry)
    eng.create_run(name, ExecutionLane.LITE)
    eng.add_task(name, "t1")
    eng.record(name, make_result(eng.next_work(name, "t1"), structured_output={
        "branch": "task/x", "worktree": str(worktree), "baseline_captured": True}))
    Scheduler(eng).run(name, RegistryPool(registry))


@pytest.fixture
def drivers(tmp_path):
    """Start driver processes that share this test's slot directory."""
    procs: list[subprocess.Popen] = []
    log, gate = tmp_path / "suites.log", tmp_path / "gate"

    def start(name: str, *, gated: bool) -> subprocess.Popen:
        args = [str(tmp_path / name), name, str(log), str(gate) if gated else ""]
        proc = subprocess.Popen(
            [sys.executable, "-c", f"from tests.test_host_slots import _drive; _drive(*{args!r})"],
            cwd=tmp_path, env={**os.environ, "PYTHONPATH": str(REPO)},
        )
        procs.append(proc)
        return proc

    yield start, log, gate
    gate.touch()  # ends any suite whose driver was killed
    for proc in procs:
        if proc.poll() is None:
            proc.kill()
        proc.wait(timeout=DEADLINE_S)


def test_two_drivers_run_their_suites_one_after_the_other(tmp_path, drivers) -> None:
    start, log, gate = drivers
    first = start("A", gated=True)
    _until(lambda: _lines(log) == ["start A"], "A's suite to start")
    second = start("B", gated=False)
    # The event is on disk while B is still waiting, and names who holds the slot.
    (wait,) = _until(lambda: _events(tmp_path / "B", "test_slot_wait_started"), "B to wait")
    assert (wait["run_id"], wait["task_id"], wait["stage"]) == ("B", "t1", "test")
    assert (wait["command"], wait["limit"], wait["pid"]) == ("unit", 1, second.pid)
    assert (wait["holder"]["run_id"], wait["holder"]["pid"]) == ("A", first.pid)
    assert _lines(log) == ["start A"]
    assert _events(tmp_path / "B", "test_slot_acquired") == []
    gate.touch()
    assert first.wait(timeout=DEADLINE_S) == 0 and second.wait(timeout=DEADLINE_S) == 0
    assert _lines(log) == ["start A", "end A", "start B", "end B"]
    (acquired,) = _events(tmp_path / "B", "test_slot_acquired")
    assert acquired["work_item_id"] == wait["work_item_id"] and acquired["waited_s"] >= 0
    # A found the slot free, so it wrote no slot event at all.
    assert _events(tmp_path / "A", "test_slot_wait_started", "test_slot_acquired") == []
    done = StatusStore(tmp_path / "B").load_task("B", "t1").stages[Stage.TEST]
    assert done.status.value == "completed" and done.attempt == 0


def test_killing_the_holder_frees_the_slot(tmp_path, drivers) -> None:
    start, log, _gate = drivers
    first = start("A", gated=True)
    _until(lambda: _lines(log) == ["start A"], "A's suite to start")
    second = start("B", gated=False)
    _until(lambda: _events(tmp_path / "B", "test_slot_wait_started"), "B to wait")
    first.send_signal(signal.SIGKILL)
    assert second.wait(timeout=DEADLINE_S) == 0
    assert _lines(log) == ["start A", "start B", "end B"]


# --- the slot itself --------------------------------------------------------------------


def test_a_wait_does_not_count_toward_the_timeout_or_spend_an_attempt(tmp_path) -> None:
    project = _Project(["sh", "-c", "exit 0"])
    project.test_timeout_s = 1
    eng, work = _at_test(tmp_path / "r", project, tmp_path / "wt")
    release = threading.Event()
    holding = threading.Event()

    def hold() -> None:
        with _held():
            holding.set()
            release.wait(DEADLINE_S)

    threading.Thread(target=hold, daemon=True).start()
    assert holding.wait(DEADLINE_S)
    threading.Timer(1.5, release.set).start()
    began = time.monotonic()
    result = DeterministicTestRunner(project).dispatch(work)
    assert time.monotonic() - began > 1.0  # longer than the suite's whole timeout
    assert result.status is ResultStatus.SUCCESS
    eng.record("r1", result)
    assert eng.store.load_task("r1", "t1").stages[Stage.TEST].attempt == 0


def test_a_limit_of_two_lets_two_run_and_holds_the_third() -> None:
    waiting, got = threading.Event(), threading.Event()

    def third() -> None:
        with suite_slot(2, SlotUser("r3"), command="unit", on_event=lambda _e: waiting.set()):
            got.set()

    with _held(2):
        with _held(2):  # does not block: the second slot is free
            threading.Thread(target=third, daemon=True).start()
            assert waiting.wait(DEADLINE_S) and not got.is_set()
        assert got.wait(DEADLINE_S)


def test_the_slot_is_released_when_the_suite_raises() -> None:
    with pytest.raises(subprocess.TimeoutExpired), _held():
        raise subprocess.TimeoutExpired("pytest", 1)
    with _held():
        pass


def test_an_unusable_slot_directory_runs_the_suite_and_says_so(tmp_path, monkeypatch) -> None:
    blocker = tmp_path / "a-file"
    blocker.write_text("")
    monkeypatch.setenv(host_slots.ENV_SLOT_DIR, str(blocker / "slots"))
    events: list[dict] = []
    with suite_slot(1, SlotUser("r1", "t1"), command="unit", on_event=events.append):
        pass
    (event,) = events
    assert (event["type"], event["level"]) == ("test_slot_unavailable", "warning")
    assert "NotADirectoryError" in event["reason"]


def test_a_failing_event_sink_does_not_fail_the_wait() -> None:
    def broken(_event: dict) -> None:
        tried.set()
        raise OSError("disk full")

    tried, got = threading.Event(), threading.Event()

    def waiter() -> None:
        with suite_slot(1, SlotUser("r1"), command="unit", on_event=broken):
            got.set()

    with _held():
        threading.Thread(target=waiter, daemon=True).start()
        assert tried.wait(DEADLINE_S)
    assert got.wait(DEADLINE_S)


@pytest.mark.parametrize("record", ["", '{"pid": 12', "[1]"])
def test_a_torn_holder_record_reads_as_unknown(tmp_path, record) -> None:
    (tmp_path / "slot-0.lock").write_text(record)
    assert host_slots._read_holder(tmp_path, 1) is None


def test_the_slot_directory_does_not_follow_the_temp_dir(monkeypatch, tmp_path) -> None:
    monkeypatch.delenv(host_slots.ENV_SLOT_DIR)
    monkeypatch.setenv("TMPDIR", str(tmp_path / "other-tmp"))
    assert host_slots.slot_dir() == Path.home() / ".cache" / "orchestrator" / "test-slots"


# --- the declared limit -----------------------------------------------------------------


def test_the_limit_defaults_to_one_and_is_declarable(project) -> None:
    assert resolve_suite_limit(project) == (1, None)
    project.max_concurrent_test_suites = 3
    assert resolve_suite_limit(project) == (3, None)
    project.max_concurrent_test_suites = lambda: 2
    assert resolve_suite_limit(project) == (2, None)


@pytest.mark.parametrize("bad", [0, -1, True, "2", 1.5, lambda: 1 / 0])
def test_an_unusable_limit_means_one_and_is_noticed(tmp_path, bad) -> None:
    project = _Project(["sh", "-c", "exit 0"])
    project.max_concurrent_test_suites = bad
    assert resolve_suite_limit(project)[0] == 1
    _eng, work = _at_test(tmp_path / "r", project, tmp_path / "wt")
    run = DeterministicTestRunner(project).evaluate(work)
    assert run.ok and "test_suite_limit_invalid" in [n["notice"] for n in run.notices]


def test_every_taker_uses_the_declared_limit(tmp_path) -> None:
    """With slot 0 taken, each caller still runs because the project allows two."""
    log = tmp_path / "ran"
    project = _Project(["sh", "-c", f"echo ran >> '{log}'"])
    project.max_concurrent_test_suites = 2
    eng, work = _at_test(tmp_path / "r", project, tmp_path / "wt")
    stop = threading.Event()
    host_slots.bind_stop(stop)  # a caller that ignored the limit fails instead of hanging
    timer = threading.Timer(DEADLINE_S, stop.set)
    timer.start()
    try:
        with _held():
            assert DeterministicTestRunner(project).evaluate(work).ok
            DeterministicSetupRunner(project)._run_baseline(tmp_path, project._unit, None)
            eng._run_verification_commands(tmp_path, timeout_s=30)
    finally:
        timer.cancel()
        del host_slots._thread.stop
    assert _lines(log) == ["ran"] * 3


def test_a_profile_limit_round_trips_and_reaches_the_config(tmp_path) -> None:
    profile = scaffold.Profile(name="demo", languages=["python"],
                               test={"timeout_s": 1800, "max_concurrent_suites": 2})
    path = tmp_path / "profile.toml"
    scaffold.write_profile(profile, path)
    assert scaffold.read_profile(path).test == profile.test
    config = scaffold.render_config("demo", profile)
    assert "    max_concurrent_test_suites = 2\n" in config
    assert "    test_timeout_s = 1800\n" in config
    compile(config, "config.py", "exec")


def test_an_undeclared_limit_generates_nothing() -> None:
    profile = scaffold.Profile(name="demo", languages=["python"])
    assert "max_concurrent_test_suites" not in scaffold.render_config("demo", profile)


# --- which runs take a slot -------------------------------------------------------------


def test_each_full_command_of_test_takes_a_slot(tmp_path) -> None:
    log = tmp_path / "log"
    project = _Project(_probe(log, "unit"))
    project.test_e2e_cmd = lambda files=None: _probe(log, "e2e")
    project.test_shell_cmd = lambda files=None: _probe(log, "shell")
    _eng, work = _at_test(tmp_path / "r", project, tmp_path / "wt")
    assert DeterministicTestRunner(project).evaluate(work).ok
    assert _lines(log) == ["unit held", "e2e held", "shell held"]


def test_an_impacted_only_unit_run_takes_none(tmp_path, monkeypatch) -> None:
    from adapters.execution import deterministic_test
    from orchestrator.test_selection import TestSelection

    log = tmp_path / "log"
    project = _Project([])
    project.test_unit_cmd = lambda files=None: _probe(log, "impacted" if files else "full")
    monkeypatch.setattr(
        deterministic_test, "select_tests",
        lambda *a, **k: TestSelection(scope="impacted", files=("tests/a.py",), reason="mapped"),
    )
    _eng, work = _at_test(tmp_path / "r", project, tmp_path / "wt")
    assert DeterministicTestRunner(project).evaluate(work).ok
    assert _lines(log) == ["impacted free"]


@pytest.mark.parametrize(("narrows", "rerun"), [(True, "narrowed free"), (False, "full held")])
def test_a_flaky_rerun_takes_a_slot_only_when_it_runs_the_whole_suite(
    tmp_path, narrows, rerun
) -> None:
    log = tmp_path / "log"
    project = _Project([])
    red = _probe(log, "full", rc=1, out="t::x")
    project.test_unit_cmd = lambda files=None: (
        _probe(log, "narrowed") if files and narrows else red
    )
    _eng, work = _at_test(tmp_path / "r", project, tmp_path / "wt")
    DeterministicTestRunner(project).evaluate(work)
    assert _lines(log) == ["full held", rerun]


def test_the_intake_baseline_takes_a_slot_but_its_narrowed_rerun_does_not(tmp_path) -> None:
    log = tmp_path / "log"
    project = _Project([], tmp_path)
    project.test_unit_cmd = lambda files=None: (
        _probe(log, "narrowed") if files else _probe(log, "full", rc=1, out="t::x")
    )
    out = DeterministicSetupRunner(project)._run_baseline(
        tmp_path, project.test_unit_cmd(), None)
    assert out["flaky"] == ["t::x"]
    assert _lines(log) == ["full held", "narrowed free"]


def test_the_merge_gates_take_a_slot_for_tests_and_not_for_type_checks(tmp_path) -> None:
    log = tmp_path / "log"
    project = _Project(_probe(log, "unit"))
    project.test_e2e_cmd = lambda files=None: _probe(log, "e2e")
    project.test_shell_cmd = lambda files=None: _probe(log, "shell")
    project.typecheck_cmd = lambda: _probe(log, "typecheck")
    project.types_cmd = lambda: _probe(log, "types")
    eng, _work = _at_test(tmp_path / "r", project, tmp_path / "wt")
    assert eng.trunk_gate("r1", cwd=tmp_path, file_fix=False)["green"]
    assert _lines(log) == ["unit held", "e2e held", "shell held", "typecheck free", "types free"]


def _repo(path: Path) -> Path:
    path.mkdir()
    for args in (["init", "-q", "-b", "main"],
                 ["-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q",
                  "--allow-empty", "-m", "base"]):
        subprocess.run(["git", *args], cwd=path, check=True, capture_output=True)
    return path


def _wait_once(call, root: Path) -> dict:
    """Run ``call`` while the slot is held; return the wait event it wrote to ``root``."""
    thread = threading.Thread(target=call, daemon=True)
    with _held():
        thread.start()
        (event,) = _until(lambda: _events(root, "test_slot_wait_started"), "a wait event")
    thread.join(DEADLINE_S)
    assert not thread.is_alive()
    assert len(_events(root, "test_slot_acquired")) == 1
    return event


def test_a_trunk_gate_wait_is_evented_on_its_run(tmp_path) -> None:
    root = tmp_path / "r"
    eng, _work = _at_test(root, _Project(["sh", "-c", "exit 0"]), tmp_path / "wt")
    event = _wait_once(lambda: eng.trunk_gate("r1", cwd=tmp_path, file_fix=False), root)
    assert (event["run_id"], event["task_id"], event["command"]) == ("r1", None, "test_unit")
    assert event_sentence(event) == (
        "merge gate: waiting for this machine's test slot, held by other-run/#7")


def test_a_batch_gate_wait_is_evented_on_its_run(tmp_path) -> None:
    repo = _repo(tmp_path / "repo")
    project = _Project(["sh", "-c", "exit 0"])
    project.repo_root = repo
    root = tmp_path / "r"
    eng, _work = _at_test(root, project, tmp_path / "wt")
    event = _wait_once(
        lambda: eng._compose_batch_branches([], timeout_s=30, run_id="r1"), root)
    assert (event["run_id"], event["command"]) == ("r1", "test_unit")


@pytest.mark.parametrize("lane", ["engine", "claude", "codex"])
def test_build_registry_events_every_lanes_wait(tmp_path, lane) -> None:
    """The run dir given to ``build_registry`` reaches the ENGINE lane and the engine's check
    of a model TEST's verdict on both model lanes."""
    root = tmp_path / "r"
    project = _Project(["sh", "-c", "exit 0"])
    _eng, work = _at_test(root, project, tmp_path / "wt")

    def model(_work) -> RawResult:
        return RawResult({"passed": True, "failures": [], "validation_notes": "ok"})

    registry = build_registry(setup_project=project, run_log_root=root,
                              headless_transport=model, codex_transport=model)
    mode, provider = {
        "engine": (ExecutionMode.ENGINE, Provider.NONE),
        "claude": (ExecutionMode.HEADLESS, Provider.CLAUDE),
        "codex": (ExecutionMode.HEADLESS, Provider.CODEX),
    }[lane]
    policy = work.lane_policy.model_copy(update={"execution_mode": mode, "provider": provider})
    runner = registry.resolve(policy)
    assert isinstance(runner, {"engine": DeterministicSetupRunner, "claude": HeadlessClaudeRunner,
                               "codex": CodexRunner}[lane])
    event = _wait_once(lambda: runner.dispatch(work), root)
    assert (event["work_item_id"], event["stage"]) == (work.id, "test")


def test_an_intake_baseline_wait_names_its_task(tmp_path) -> None:
    project = _Project(["sh", "-c", "exit 0"], tmp_path)
    root = tmp_path / "r"
    eng = Engine(StatusStore(root), CostLedger(root / "costs.jsonl"), project)
    eng.create_run("r1")
    eng.add_task("r1", "t1")
    work = eng.next_work("r1", "t1")
    runner = build_registry(setup_project=project, run_log_root=root).resolve(work.lane_policy)
    event = _wait_once(lambda: runner.dispatch(work), root)
    assert (event["task_id"], event["stage"], event["command"]) == ("t1", "intake", "baseline")


# --- a stopped driver -------------------------------------------------------------------


@pytest.mark.parametrize("stage", ["test", "intake"])
def test_closing_the_pool_ends_a_waiter_without_running_its_suite(tmp_path, stage) -> None:
    log, root = tmp_path / "log", tmp_path / "r"
    project = _Project(["sh", "-c", f"echo ran >> '{log}'"], tmp_path)
    if stage == "test":
        _eng, work = _at_test(root, project, tmp_path / "wt")
    else:
        eng = Engine(StatusStore(root), CostLedger(root / "costs.jsonl"), project)
        eng.create_run("r1")
        eng.add_task("r1", "t1")
        work = eng.next_work("r1", "t1")
    pool = RegistryPool(build_registry(setup_project=project, run_log_root=root))
    with _held():
        pool.submit([work])
        _until(lambda: _events(root, "test_slot_wait_started"), "the dispatch to wait")
        (future,) = pool._futures
        pool.close()
        result = future.result(timeout=DEADLINE_S)  # while the slot is still held
    assert result.status is ResultStatus.FAILURE and "driver stopped" in result.error
    assert _lines(log) == []
    # The same pool is usable again, and its new threads are not already stopped.
    (again,) = pool([work])
    pool.close()
    assert again.status is ResultStatus.SUCCESS and _lines(log) == ["ran"]


def test_a_stopped_driver_does_not_start_a_suite_on_a_free_slot() -> None:
    errors: list[BaseException] = []

    def run() -> None:
        stop = threading.Event()
        stop.set()
        host_slots.bind_stop(stop)
        try:
            with _held():
                pass
        except SuiteSlotCancelled as exc:
            errors.append(exc)

    thread = threading.Thread(target=run)
    thread.start()
    thread.join(DEADLINE_S)
    assert len(errors) == 1
    with _held():  # and it gave the slot back
        pass


def test_a_stopped_driver_ends_a_reused_branchs_base_measurement(tmp_path) -> None:
    """That path turns any error into "baseline not captured"; a stop must not become one."""
    from adapters.execution.deterministic_setup import _CarriedWork

    repo = _repo(tmp_path / "repo")
    head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo, check=True,
                          capture_output=True, text=True).stdout.strip()
    project = _Project(["sh", "-c", "exit 0"])
    _eng, work = _at_test(tmp_path / "r", project, tmp_path / "wt")
    carried = _CarriedWork("task/x", head, head, ("abc work",), "")
    stop = threading.Event()
    stop.set()
    host_slots.bind_stop(stop)
    try:
        with pytest.raises(SuiteSlotCancelled):
            DeterministicSetupRunner(project)._measure_below_carried(repo, work, carried, None)
    finally:
        del host_slots._thread.stop


# --- status and the dashboards ----------------------------------------------------------


def _ago(seconds: float) -> str:
    return (datetime.now(UTC) - timedelta(seconds=seconds)).isoformat()


def _waiting(tmp_path, *, pid: int | None = None, since_s: float = 4000.0):
    """t1 dispatched TEST 4000 s ago and has waited for a slot since."""
    root = tmp_path / "r1"
    eng, work = _at_test(root, FakeProject(), tmp_path / "wt")
    path = eng.store._task_path("r1", "t1")
    doc = json.loads(path.read_text())
    doc["updated_at"] = _ago(4000)
    path.write_text(json.dumps(doc))

    def event(kind: str, ago: float, **kw) -> None:
        eng.store.append_event("r1", {
            "ts": _ago(ago), "type": kind, "run_id": "r1", "task_id": "t1", "stage": "test",
            "work_item_id": work.id, "command": "unit", "limit": 1, **kw})

    event("test_slot_wait_started", since_s, pid=pid or os.getpid(),
          holder={"pid": 1, "run_id": "other-run", "task_id": "#7"})
    return eng, work, event


def _old_stream(root: Path) -> None:
    stream = root / "stages" / "t1" / "test-attempt0.stream.jsonl"
    stream.parent.mkdir(parents=True, exist_ok=True)
    stream.write_text(json.dumps({"type": "assistant", "message": {"content": []}}) + "\n")
    os.utime(stream, (time.time() - 1000,) * 2)


def _dead_pid() -> int:
    proc = subprocess.Popen(["true"])
    proc.wait()
    return proc.pid


WAIT_LINE = "waiting for this machine's test slot, held by other-run/#7"


def test_a_waiting_task_reads_as_waiting_not_stalled_or_stale(tmp_path) -> None:
    eng, _work, _event = _waiting(tmp_path)
    _old_stream(eng.store.root)  # a model TEST's finished stream, silent for 1000 s
    status = eng.status("r1", include_activity=True)
    t1 = status["tasks"]["t1"]
    assert t1["test_slot_wait"]["command"] == "unit" and not t1["stale"]
    assert "activity" in t1  # the old stream is there to be misread
    assert stale_notifications(status, set())[0] == []
    assert activity_lines(status, stall_after_s=300) == [f"[t1] test: {WAIT_LINE}"]

    snap = dashboard_snapshot(
        tmp_path, stall_after_s=300, clock=time.time,
        engine_factory=lambda root, ref=None: Engine(
            StatusStore(root), CostLedger(root / "costs.jsonl"), FakeProject()))
    (task,) = snap["runs"][0]["tasks"]
    assert task["activity"] == {"state": "waiting", "seconds_since_event": None,
                                "line": WAIT_LINE, "test_slot": True}
    assert not any(flag.startswith("stale") for flag in snap["runs"][0]["flags"])
    board = render_dashboard(snap, width=200)
    assert WAIT_LINE in board and "stalled" not in board and "no stream" not in board


def test_the_suites_own_time_starts_when_it_gets_the_slot(tmp_path) -> None:
    eng, _work, event = _waiting(tmp_path)
    event("test_slot_acquired", 10, waited_s=3990.0)
    t1 = eng.status("r1")["tasks"]["t1"]
    assert "test_slot_wait" not in t1 and not t1["stale"]
    assert t1["seconds_since_update"] > 3900  # the doc's own age is still reported as it is
    assert eng.status("r1", stale_after_s=5)["tasks"]["t1"]["stale"]  # a hung suite still is


def test_a_wait_from_an_earlier_dispatch_is_ignored(tmp_path) -> None:
    eng, work, _event = _waiting(tmp_path)
    eng.store.update_task(
        "r1", "t1", lambda t: setattr(t, "pending_work_item_id", "w-redispatched"))
    path = eng.store._task_path("r1", "t1")
    doc = json.loads(path.read_text())
    doc["updated_at"] = _ago(4000)
    path.write_text(json.dumps(doc))
    t1 = eng.status("r1")["tasks"]["t1"]
    assert "test_slot_wait" not in t1 and t1["stale"]


@pytest.mark.parametrize("claimed", [True, False])
def test_a_wait_whose_process_died_is_reported(tmp_path, claimed) -> None:
    """With a driver claim the claim answers; a per-task CLI run has none, so the waiting pid
    recorded on the event does."""
    pid = _dead_pid()
    eng, _work, _event = _waiting(tmp_path, pid=pid)
    if claimed:
        def claim(run) -> None:
            run.driver = RunDriver(host=socket.gethostname(), pid=pid, claimed_at=_ago(4000))

        eng.store.update_run("r1", claim)
    status = eng.status("r1", include_activity=True)
    t1 = status["tasks"]["t1"]
    assert t1["stale"] and t1["test_slot_wait"]["waiter_gone"]
    (line,) = activity_lines(status)
    assert "NO LIVE DRIVER" in line and "held by" not in line


def test_the_wait_events_read_as_sentences() -> None:
    base = {"task_id": "t1", "stage": "test"}
    assert event_sentence({**base, "type": "test_slot_wait_started", "holder": None}) == (
        "t1: waiting for this machine's test slot")
    assert event_sentence({**base, "type": "test_slot_acquired", "waited_s": 61.2}) == (
        "t1: got this machine's test slot after 61s")
    assert host_slots.describe_wait({"run_id": "r9", "task_id": None}).endswith(
        "held by r9 (merge gate)")
