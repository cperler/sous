"""Finding and ending the processes this one started (#601).

A driver that dies without ending its children leaves a model stage spending tokens, and test
suites holding the CPU, with nothing left to record what they return. The tree is read from
``ps`` rather than tracked at each ``Popen``, so it covers every lane (a ``claude -p`` stage, an
in-process test or install command) and what those started in turn. It also does not depend on
process groups: a driver usually shares its group with whatever launched it, and a child may
have moved to its own session.

Limit: a process whose parent had already exited belongs to pid 1 and can no longer be found.
"""

from __future__ import annotations

import contextlib
import os
import signal
import subprocess
import time

#: Seconds a child gets to act on SIGTERM before SIGKILL. SIGTERM first so a provider CLI can
#: stop its own background tasks the way it does on an ordinary session end.
TERM_GRACE_S = 5.0
#: Seconds to wait for SIGKILL to take effect before giving up on a process.
_KILL_WAIT_S = 2.0
_POLL_S = 0.05


def _live_processes() -> dict[int, int]:
    """``pid -> parent pid`` for every process on the machine, from one ``ps`` snapshot.
    Leaves out ``ps`` itself and zombies, which have exited and only wait to be reaped.
    Raises ``OSError`` or ``subprocess.SubprocessError`` when ``ps`` cannot be read."""
    argv = ["ps", "-A", "-o", "pid=,ppid=,stat="]
    with subprocess.Popen(  # noqa: S603
        argv, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True
    ) as ps:
        try:
            out, _ = ps.communicate(timeout=5)
        except BaseException:
            ps.kill()
            raise
    if ps.returncode != 0:
        raise subprocess.CalledProcessError(ps.returncode, argv)
    parents: dict[int, int] = {}
    for row in out.splitlines():
        cols = row.split()
        if len(cols) < 3 or cols[2].startswith("Z"):
            continue
        with contextlib.suppress(ValueError):
            parents[int(cols[0])] = int(cols[1])
    parents.pop(ps.pid, None)
    return parents


def _descendants(parents: dict[int, int], root_pid: int) -> list[int]:
    children: dict[int, list[int]] = {}
    for pid, ppid in parents.items():
        children.setdefault(ppid, []).append(pid)
    found: list[int] = []
    seen = {root_pid, os.getpid()}
    stack = [root_pid]
    while stack:
        for child in children.get(stack.pop(), []):
            if child not in seen:
                seen.add(child)
                found.append(child)
                stack.append(child)
    return found


def descendant_pids(root_pid: int) -> list[int]:
    """Every live descendant of ``root_pid`` (children, grandchildren, ...). Take it BEFORE
    signalling the root: once that dies its children are re-parented and no longer reachable
    from it. Never includes this process. Best-effort: a failed snapshot returns ``[]``."""
    try:
        return _descendants(_live_processes(), root_pid)
    except (OSError, subprocess.SubprocessError):
        return []


def terminate_children(*, term_grace_s: float = TERM_GRACE_S) -> dict[str, object]:
    """End every descendant of this process: SIGTERM, then SIGKILL for whatever is still alive
    after ``term_grace_s``. Returns as soon as none is left, and always within a bounded time.

    The tree is read again on every pass, because another thread of this process may react to
    its child's death by starting the next command.

    Returns the facts for the driver's exit record: ``children_terminated`` (how many were
    signalled), ``children_killed`` (how many of those needed SIGKILL), and, only when there is
    something to say, ``children_surviving`` (pids) and ``children_error``."""
    me = os.getpid()
    kill_at = time.monotonic() + term_grace_s
    give_up_at = kill_at + _KILL_WAIT_S
    termed: set[int] = set()
    killed: set[int] = set()
    alive: list[int] = []
    error: str | None = None
    while True:
        try:
            parents = _live_processes()
        except (OSError, subprocess.SubprocessError) as exc:
            error = f"{type(exc).__name__}: {exc}"[:300]
        else:
            error = None
            alive = _descendants(parents, me)
            # One already signalled may have lost its parent since, and left our tree.
            alive += [p for p in termed | killed if p in parents and p not in alive]
            if not alive:
                break
        now = time.monotonic()
        if now >= give_up_at:
            break
        sig, done = (signal.SIGKILL, killed) if now >= kill_at else (signal.SIGTERM, termed)
        for pid in alive:
            if pid not in done:
                done.add(pid)
                with contextlib.suppress(OSError):  # gone already, or not ours to signal
                    os.kill(pid, sig)
        time.sleep(_POLL_S)
    report: dict[str, object] = {
        "children_terminated": len(termed | killed), "children_killed": len(killed),
    }
    if alive:
        report["children_surviving"] = sorted(alive)
    if error is not None:
        report["children_error"] = error
    return report
