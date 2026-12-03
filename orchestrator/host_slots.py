"""Per-machine limit on how many full test suites run at once (#593).

Each ``run-headless`` driver schedules its own tasks, and every TEST stage and INTAKE baseline
runs the project's whole suite, usually with one worker per core. Nothing coordinated two of
those, inside one driver or across several, so overlapping suites overloaded the machine and
each ran into its timeout. :func:`suite_slot` is held around every full-suite command, so at
most ``limit`` of them run on this machine whichever run or driver started them.

The slots are files in one per-user directory (:func:`slot_dir`), each guarded by
``fcntl.flock``. The kernel drops the lock when the holding process exits, however it dies, so
a crashed driver can never block the machine. The files themselves are never deleted: removing
a locked file would let the next caller lock a new one beside it.

Waiting polls rather than blocking in ``flock``, so a driver that is shutting down can end its
waits (:func:`bind_stop`). There is no limit on the wait, and the caller starts its command's
timeout only once it holds the slot. Slots are not handed out in arrival order.

Each wait is evented as it happens (``test_slot_wait_started``, ``test_slot_acquired``), not
when the stage finishes, so ``status`` can say what a waiting task is doing. A run that finds a
free slot writes no event. When slots cannot be used at all (no ``fcntl``, an unwritable
directory) the suite runs without one and a ``test_slot_unavailable`` warning says so.
"""

from __future__ import annotations

import contextlib
import json
import os
import threading
import time
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING

from .status_store import StatusStore

if TYPE_CHECKING:  # pragma: no cover - typing only
    from .schemas.work import WorkItem

try:
    import fcntl
except ImportError:  # pragma: no cover - non-POSIX
    fcntl = None  # type: ignore[assignment]

ENV_SLOT_DIR = "ORCHESTRATOR_TEST_SLOT_DIR"
#: One suite at a time: ``pytest -n auto`` and its equivalents already use every core.
DEFAULT_SUITE_LIMIT = 1
#: Seconds between attempts while every slot is taken.
POLL_S = 1.0

EV_WAIT_STARTED = "test_slot_wait_started"
EV_ACQUIRED = "test_slot_acquired"
EV_UNAVAILABLE = "test_slot_unavailable"

EventSink = Callable[[dict[str, object]], None]


class SuiteSlotCancelled(RuntimeError):
    """The driver stopped while this thread wanted a slot, so the suite must not start."""


@dataclass(frozen=True)
class SlotUser:
    """Who is asking for a slot: recorded in the slot file and on each wait event. A merge
    gate has no task, so everything but ``run_id`` is None there."""

    run_id: str | None = None
    task_id: str | None = None
    stage: str | None = None
    work_item_id: str | None = None

    @classmethod
    def of(cls, work: WorkItem) -> SlotUser:
        return cls(work.run_id, work.task_id, work.stage.value, work.id)


def slot_dir() -> Path:
    """The machine's slot directory. Fixed per user, not under the temp dir or the runs root:
    either can differ between two drivers, which would then not see each other."""
    env = os.environ.get(ENV_SLOT_DIR)
    return Path(env) if env else Path.home() / ".cache" / "orchestrator" / "test-slots"


def resolve_suite_limit(project: object) -> tuple[int, dict[str, object] | None]:
    """How many full suites may run at once by this project's declaration, and a notice when
    the declaration is unusable.

    ``max_concurrent_test_suites`` is an optional, duck-typed adapter member: a positive int
    or a zero-arg callable returning one. Absent means ``DEFAULT_SUITE_LIMIT``. A value that
    raises, is not an int (``bool`` included) or is not positive means the same, with a
    ``test_suite_limit_invalid`` notice. A caller tries only the first ``limit`` slots, so
    when projects sharing a machine declare different limits the largest is the ceiling."""
    hook = getattr(project, "max_concurrent_test_suites", None)
    if hook is None:
        return DEFAULT_SUITE_LIMIT, None
    try:
        value = hook() if callable(hook) else hook
    except Exception as exc:  # noqa: BLE001 - an adapter hook must never fail the stage
        value, why = None, f"raised {type(exc).__name__}"
    else:
        why = f"not a positive int: {value!r}"[:200]
    if isinstance(value, int) and not isinstance(value, bool) and value > 0:
        return value, None
    return DEFAULT_SUITE_LIMIT, {
        "notice": "test_suite_limit_invalid",
        "reason": "invalid_declaration",
        "detail": f"project max_concurrent_test_suites {why}; using the default "
                  f"{DEFAULT_SUITE_LIMIT}",
    }


def run_event_sink(run_dir: str | Path | None) -> EventSink | None:
    """A sink appending to ``run_dir``'s events.jsonl, or None without a run dir. The store is
    opened per event because opening one creates the directory, and a registry is also built
    by read-only callers (the dashboard)."""
    if run_dir is None:
        return None

    def emit(event: dict[str, object]) -> None:
        StatusStore(Path(run_dir)).append_event(str(event.get("run_id")), event)

    return emit


# --- driver shutdown ----------------------------------------------------------------------

_thread = threading.local()


def bind_stop(stop: threading.Event) -> None:
    """Make ``stop`` end this thread's slot waits. Dispatch threads are joined when the
    interpreter exits, so without it a stopped driver would stay alive until its waiters got
    their slots and ran suites nobody will record."""
    _thread.stop = stop


def driver_stopping() -> bool:
    """Whether this dispatch thread's driver is shutting down. Commands that end from then on
    may have been killed by the shutdown (#601), so their output is not a result to keep."""
    stop: threading.Event | None = getattr(_thread, "stop", None)
    return stop is not None and stop.is_set()


# --- the slot -----------------------------------------------------------------------------


@contextmanager
def suite_slot(
    limit: int, user: SlotUser, *, command: str, on_event: EventSink | None = None
) -> Iterator[None]:
    """Hold one of this machine's ``limit`` full-suite slots, waiting as long as it takes.

    Raises :class:`SuiteSlotCancelled` when the driver stops before the suite could start.
    Nothing else here fails the caller: see the module docstring for the no-slot fallback."""
    fd = _acquire(limit, user, command, on_event)
    try:
        yield
    finally:
        if fd is not None:
            _release(fd)


def _acquire(
    limit: int, user: SlotUser, command: str, on_event: EventSink | None
) -> int | None:
    stop: threading.Event | None = getattr(_thread, "stop", None)

    def emit(etype: str, **fields: object) -> None:
        if on_event is None:
            return
        with contextlib.suppress(Exception):  # telemetry must never fail the suite
            on_event({"ts": _now(), "type": etype, **asdict(user), "command": command,
                      "limit": limit, **fields})

    waiting_since: float | None = None
    while True:
        try:
            directory = slot_dir()
            fd = _try_slots(directory, limit)
        except (OSError, RuntimeError) as exc:  # RuntimeError: no home directory
            emit(EV_UNAVAILABLE, level="warning",
                 reason=f"{type(exc).__name__}: {exc}"[:300])
            return None
        if stop is not None and stop.is_set():
            if fd is not None:
                _release(fd)
            raise SuiteSlotCancelled("the driver stopped before this test suite started")
        if fd is not None:
            _write_holder(fd, user)
            if waiting_since is not None:
                emit(EV_ACQUIRED, waited_s=round(time.monotonic() - waiting_since, 1))
            return fd
        if waiting_since is None:
            waiting_since = time.monotonic()
            emit(EV_WAIT_STARTED, pid=os.getpid(), holder=_read_holder(directory, limit))
        if stop is not None:
            stop.wait(POLL_S)
        else:
            time.sleep(POLL_S)


def _try_slots(directory: Path, limit: int) -> int | None:
    """Lock the first free slot and return its descriptor, or None when all are taken. Each
    call opens its own descriptors, so threads of one process exclude each other too, and
    ``os.open`` makes them non-inheritable, so a suite that outlives its driver keeps none."""
    if fcntl is None:  # pragma: no cover - non-POSIX
        raise OSError("file locks are not available on this platform")
    directory.mkdir(parents=True, exist_ok=True)
    for path in _slot_paths(directory, limit):
        fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            os.close(fd)
        except BaseException:
            os.close(fd)
            raise
        else:
            return fd
    return None


def _release(fd: int) -> None:
    try:
        with contextlib.suppress(OSError):
            os.ftruncate(fd, 0)
        with contextlib.suppress(OSError):
            # Explicit, not left to close(): a sibling thread's child between fork and exec
            # briefly shares this descriptor and would otherwise keep the lock.
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


def _slot_paths(directory: Path, limit: int) -> list[Path]:
    return [directory / f"slot-{i}.lock" for i in range(limit)]


def _write_holder(fd: int, user: SlotUser) -> None:
    """Best-effort: the record only lets a waiter name who it waits for."""
    record = {"pid": os.getpid(), "run_id": user.run_id, "task_id": user.task_id,
              "stage": user.stage, "since": _now()}
    with contextlib.suppress(OSError):
        os.ftruncate(fd, 0)
        os.pwrite(fd, json.dumps(record).encode("utf-8"), 0)


def _read_holder(directory: Path, limit: int) -> dict | None:
    """The first readable holder record, or None (a holder may be about to write its own)."""
    for path in _slot_paths(directory, limit):
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(record, dict):
            return record
    return None


def _now() -> str:
    return datetime.now(UTC).isoformat()


# --- reading the events back --------------------------------------------------------------


def latest_slot_events(events: Iterable[dict]) -> dict[str, dict]:
    """``{task_id: its newest slot event}``. A task waits for one slot at a time, so it is
    waiting exactly when that event is a ``test_slot_wait_started`` from the dispatch it is
    still on; the caller compares ``work_item_id``, because a killed driver never closes its
    wait."""
    kinds = (EV_WAIT_STARTED, EV_ACQUIRED, EV_UNAVAILABLE)
    return {
        str(ev["task_id"]): ev
        for ev in events
        if ev.get("type") in kinds and ev.get("task_id") is not None
    }


def describe_wait(holder: object) -> str:
    """"waiting for this machine's test slot, held by <run>/<task>", for any reader."""
    line = "waiting for this machine's test slot"
    if not isinstance(holder, dict) or not holder.get("run_id"):
        return line
    task = holder.get("task_id")
    return f"{line}, held by {holder['run_id']}" + (f"/{task}" if task else " (merge gate)")
