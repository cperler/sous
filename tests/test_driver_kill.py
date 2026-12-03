"""#601: ending a driver with a signal ends everything it started.

``kill -TERM`` on a detached driver left its INTAKE test suite and a live ``claude -p`` stage
running: the model stage kept spending tokens with nothing left to record its result. These
tests signal a real driver process that has a model stage and an engine-lane suite in flight.
"""

from __future__ import annotations

import contextlib
import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from adapters.execution import baseline_cache
from adapters.execution import transport as T
from adapters.execution.runners import RegistryPool, build_registry
from adapters.execution.transport import RawResult
from orchestrator import driver_log, host_slots, process_tree
from orchestrator.cost_ledger import CostLedger
from orchestrator.driver_log import REC_EXIT, DriverLog, last_record, read_records
from orchestrator.engine import Engine
from orchestrator.process_tree import terminate_children
from orchestrator.routing import Router
from orchestrator.scheduler import Scheduler
from orchestrator.schemas.enums import ExecutionLane, ExecutionMode
from orchestrator.status_store import StatusStore
from tests.conftest import FakeProject, make_result

REPO = Path(__file__).resolve().parents[1]
DEADLINE_S = 30.0  # every wait is bounded, so a regression fails instead of hanging

# Starts a child in its OWN session (so a process-group kill would miss it) that ignores
# SIGTERM when told to, records both pids, and stays alive.
_STAGE = """
import os, subprocess, sys, time
ignore = 'import signal; signal.signal(signal.SIGTERM, signal.SIG_IGN); ' if {stubborn} else ''
child = subprocess.Popen(
    [sys.executable, '-c', ignore + "import time; print('up', flush=True); time.sleep(60)"],
    start_new_session=True, stdout=subprocess.PIPE)
child.stdout.readline()
with open({pids!r} + '.tmp', 'w') as fh:
    fh.write(f'{{os.getpid()}} {{child.pid}}')
os.replace({pids!r} + '.tmp', {pids!r})
time.sleep(60)
"""


def _stage(pids: Path, *, stubborn: bool = False) -> list[str]:
    return [sys.executable, "-c", _STAGE.format(pids=str(pids), stubborn=stubborn)]


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def _until(check, what: str):
    deadline = time.monotonic() + DEADLINE_S
    while time.monotonic() < deadline:
        if value := check():
            return value
        time.sleep(0.02)
    raise AssertionError(f"timed out waiting for {what}")


def _pids(path: Path) -> list[int]:
    return [int(p) for p in path.read_text().split()] if path.exists() else []


class _Project(FakeProject):
    def __init__(self, base: Path) -> None:
        super().__init__()
        self._base = base

    def setup_task(self, task_id: str) -> dict:
        return {"branch": "task/x", "worktree": str(self._base / "wt")}

    def install_cmd(self):
        return ["true"]

    def test_unit_cmd(self, files=None):
        return _stage(self._base / "suite.pids")


def _drive(root: str) -> None:
    """The driver process: t1 in a model IMPLEMENT stage, t2 in its INTAKE baseline suite."""
    driver_log.TERM_GRACE_S = 0.5
    base = Path(root)
    project = _Project(base)

    def model(_work) -> RawResult:
        T._run_teed(_stage(base / "model.pids", stubborn=True), timeout=60, cwd=None,
                    tee_path=base / "s.jsonl")
        return RawResult({})

    registry = build_registry(include_interactive=False, setup_project=project,
                              run_log_root=base, headless_transport=model)
    eng = Engine(StatusStore(base), CostLedger(base / "costs.jsonl"), project,
                 router=Router(execution_mode=ExecutionMode.HEADLESS), registry=registry)
    eng.create_run("r1", ExecutionLane.LITE)
    eng.add_task("r1", "t1")
    eng.record("r1", make_result(eng.next_work("r1", "t1"), structured_output={
        "branch": "task/x", "worktree": str(base / "wt"), "baseline_captured": True}))
    eng.add_task("r1", "t2")
    Scheduler(eng).run("r1", RegistryPool(registry))


@pytest.mark.parametrize("signum", [signal.SIGTERM, signal.SIGINT, signal.SIGHUP])
def test_signalling_the_driver_ends_its_model_stage_and_its_test_suite(
    tmp_path, signum
) -> None:
    worktree = tmp_path / "wt"
    worktree.mkdir()
    for args in (["init", "-q"], ["commit", "-q", "--allow-empty", "-m", "init"]):
        subprocess.run(["git", "-c", "user.email=t@t", "-c", "user.name=t", *args],
                       cwd=worktree, check=True, capture_output=True)
    driver = subprocess.Popen(
        [sys.executable, "-c",
         f"from tests.test_driver_kill import _drive; _drive({str(tmp_path)!r})"],
        cwd=tmp_path, stderr=subprocess.DEVNULL,
        env={**os.environ, "PYTHONPATH": str(REPO),
             "ORCHESTRATOR_TEST_SLOT_DIR": str(tmp_path / "slots")},
    )
    started: list[int] = []
    try:
        for name in ("model.pids", "suite.pids"):
            started += _until(lambda n=name: _pids(tmp_path / n), f"{name} to be written")
        assert len(started) == 4 and all(_alive(p) for p in started)

        driver.send_signal(signum)

        # It still dies of the signal itself (for SIGINT, by way of KeyboardInterrupt).
        assert driver.wait(timeout=DEADLINE_S) == -signum
        _until(lambda: not any(_alive(p) for p in started), "every child to be gone")
    finally:
        for pid in (*started, driver.pid):
            with contextlib.suppress(ProcessLookupError):
                os.kill(pid, signal.SIGKILL)
        driver.wait(timeout=DEADLINE_S)

    (exit_rec,) = [r for r in read_records(tmp_path, run_id="r1") if r["type"] == REC_EXIT]
    assert exit_rec["reason"] == f"signal:{signal.Signals(signum).name}"
    assert exit_rec["children_terminated"] >= 4
    assert exit_rec["children_killed"] >= 1  # the model's child ignores SIGTERM
    assert "children_surviving" not in exit_rec and "children_error" not in exit_rec
    # The killed suite must not be handed to the resumed run as this tree's baseline.
    assert list((tmp_path / baseline_cache.CACHE_DIRNAME).glob("*.lock"))
    assert not list((tmp_path / baseline_cache.CACHE_DIRNAME).glob("*.json"))


def test_a_result_that_ends_during_shutdown_is_not_cached(tmp_path) -> None:
    stop = threading.Event()

    def killed_suite() -> dict:
        stop.set()
        return {"captured": True, "failures": [], "note": "RED at base (rc=-15)"}

    def dispatch() -> None:
        host_slots.bind_stop(stop)
        baseline_cache.cached_or_run(
            tmp_path, "k", tree="t" * 40, task_id="t1", run_fn=killed_suite)

    thread = threading.Thread(target=dispatch)
    thread.start()
    thread.join(timeout=DEADLINE_S)
    assert stop.is_set()
    assert not (tmp_path / baseline_cache.CACHE_DIRNAME / "k.json").exists()


def _boom(**_kw) -> dict[str, object]:
    raise RuntimeError("no such luck")


def _interrupted(log: DriverLog, **trap) -> dict:
    """Ctrl-C ``log``'s driver, check it still unwinds, and return its exit record."""
    with pytest.raises(KeyboardInterrupt), log.trap_signals(**trap):
        os.kill(os.getpid(), signal.SIGINT)
        time.sleep(1)  # the interrupt lands here at the latest
    rec = last_record(log.path.parent, run_id="r1")
    assert rec is not None and rec["reason"] == "signal:SIGINT"
    return rec


def test_a_failure_to_end_the_children_costs_neither_the_record_nor_the_signal(
    tmp_path, monkeypatch
) -> None:
    monkeypatch.setattr(driver_log, "terminate_children", _boom)
    rec = _interrupted(DriverLog(tmp_path, "r1"))
    assert rec["children_error"] == "RuntimeError: no such luck"


def test_the_children_are_ended_even_when_the_hook_before_it_fails(
    tmp_path, monkeypatch
) -> None:
    monkeypatch.setattr(driver_log, "terminate_children",
                        lambda **_kw: {"children_terminated": 3})
    rec = _interrupted(DriverLog(tmp_path, "r1"), before_kill=_boom)
    assert rec["before_kill_error"] == "RuntimeError: no such luck"
    assert rec["children_terminated"] == 3


def test_an_unreadable_process_list_is_reported_not_raised(monkeypatch) -> None:
    def no_ps() -> dict[int, int]:
        raise FileNotFoundError("ps")

    monkeypatch.setattr(process_tree, "_live_processes", no_ps)
    monkeypatch.setattr(process_tree, "_KILL_WAIT_S", 0.1)
    report = terminate_children(term_grace_s=0.0)
    assert report["children_error"] == "FileNotFoundError: ps"
    assert report["children_terminated"] == 0


def test_a_second_signal_kills_without_waiting_out_the_grace(tmp_path, monkeypatch) -> None:
    graces: list[float] = []
    log = DriverLog(tmp_path, "r1")

    def terminate(*, term_grace_s: float) -> dict[str, object]:
        graces.append(term_grace_s)
        if len(graces) == 1:
            log._on_signal(signal.SIGINT, None)  # an impatient second Ctrl-C
        return {}

    monkeypatch.setattr(driver_log, "terminate_children", terminate)
    _interrupted(log)
    assert graces == [driver_log.TERM_GRACE_S, 0.0]


def test_a_signal_the_driver_was_started_to_ignore_stays_ignored(tmp_path) -> None:
    """``nohup`` starts the driver with SIGHUP ignored. Trapping it anyway would end the
    stages of a driver that the hangup itself does not end."""
    previous = signal.signal(signal.SIGHUP, signal.SIG_IGN)
    try:
        with DriverLog(tmp_path, "r1").trap_signals():
            assert signal.getsignal(signal.SIGHUP) == signal.SIG_IGN
            os.kill(os.getpid(), signal.SIGHUP)
        assert last_record(tmp_path, run_id="r1") is None
    finally:
        signal.signal(signal.SIGHUP, previous)
