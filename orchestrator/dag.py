"""Dependency DAG (target.md §3).

Fix-forward D14: cascade-blocking is **transitive** here — when a task fails, every
transitive dependent is cascade-blocked at failure time, not just direct dependents
(the as-built bug let grandchildren slip through to a terminal sweep).
"""

from __future__ import annotations

from collections import deque

from .errors import OrchestratorError
from .schemas.enums import DEPENDENCY_SATISFIED_STATES, TERMINAL_TASK_STATES, TaskState


class DagError(OrchestratorError):
    """Malformed dependency graph (e.g. a cycle or an unknown dependency)."""


class Dag:
    """A dependency graph over task ids with state-aware queries.

    ``graph`` maps task_id -> list of task_ids it depends on. All referenced ids
    must be present as keys.
    """

    def __init__(self, graph: dict[str, list[str]]) -> None:
        self._deps: dict[str, list[str]] = {k: list(v) for k, v in graph.items()}
        self._check_known()
        # Reverse edges: task_id -> tasks that depend on it (its dependents).
        self._dependents: dict[str, list[str]] = {k: [] for k in self._deps}
        for task, deps in self._deps.items():
            for dep in deps:
                self._dependents[dep].append(task)
        self._assert_acyclic()

    def _check_known(self) -> None:
        for task, deps in self._deps.items():
            for dep in deps:
                if dep not in self._deps:
                    raise DagError(f"task {task!r} depends on unknown task {dep!r}")

    def _assert_acyclic(self) -> None:
        # Kahn's algorithm; if not all nodes drain, there is a cycle.
        indeg = {k: len(v) for k, v in self._deps.items()}
        q = deque(k for k, d in indeg.items() if d == 0)
        seen = 0
        while q:
            node = q.popleft()
            seen += 1
            for dep in self._dependents[node]:
                indeg[dep] -= 1
                if indeg[dep] == 0:
                    q.append(dep)
        if seen != len(self._deps):
            raise DagError("dependency graph contains a cycle")

    def deps_of(self, task_id: str) -> list[str]:
        return list(self._deps[task_id])

    def dependents_of(self, task_id: str) -> list[str]:
        """Direct dependents only."""
        return list(self._dependents[task_id])

    def unmet_deps(self, task_id: str, states: dict[str, TaskState]) -> list[str]:
        """Deps not yet satisfied: neither COMPLETED nor NO_CHANGE_NEEDED (#682)."""
        return [
            d for d in self._deps[task_id] if states.get(d) not in DEPENDENCY_SATISFIED_STATES
        ]

    def is_ready(self, task_id: str, states: dict[str, TaskState]) -> bool:
        """A non-started task whose every dependency is satisfied (see ``unmet_deps``)."""
        if states.get(task_id) not in (TaskState.PENDING, TaskState.BLOCKED, None):
            return False
        return not self.unmet_deps(task_id, states)

    def ready_tasks(self, states: dict[str, TaskState]) -> list[str]:
        return [t for t in self._deps if self.is_ready(t, states)]

    def unlock_on_complete(
        self, completed_id: str, states: dict[str, TaskState]
    ) -> list[str]:
        """Direct dependents of ``completed_id`` that are now ready."""
        after = dict(states)
        after[completed_id] = TaskState.COMPLETED
        return [d for d in self._dependents[completed_id] if self.is_ready(d, after)]

    def transitive_cascade(
        self, failed_id: str, states: dict[str, TaskState]
    ) -> set[str]:
        """All TRANSITIVE dependents of a failed task to cascade-block (fix D14).

        BFS over the reverse edges. Already-terminal tasks (completed/failed/
        cascade_blocked) are not re-blocked. Returns the set of task ids that
        should transition to ``cascade_blocked``.
        """

        blocked: set[str] = set()
        q = deque(self._dependents[failed_id])
        while q:
            node = q.popleft()
            if node in blocked:
                continue
            if states.get(node) in TERMINAL_TASK_STATES:
                continue
            blocked.add(node)
            q.extend(self._dependents[node])
        return blocked

    def dead_upstream(self, task_id: str, states: dict[str, TaskState]) -> list[str]:
        """The tasks above ``task_id`` that ended without delivering, so it can never start.

        Walks up through tasks that are waiting or cascade-blocked and stops at a satisfied
        one. A cascade-blocked task is not itself listed: the task that blocked it is."""
        dead: set[str] = set()
        seen: set[str] = set()
        q = deque(self._deps[task_id])
        while q:
            node = q.popleft()
            state = states.get(node)
            if node in seen or state in DEPENDENCY_SATISFIED_STATES:
                continue
            seen.add(node)
            if state in TERMINAL_TASK_STATES and state is not TaskState.CASCADE_BLOCKED:
                dead.add(node)
                continue
            q.extend(self._deps[node])
        return [t for t in self._deps if t in dead]

    def release_on_retry(
        self, retried_id: str, states: dict[str, TaskState]
    ) -> tuple[list[str], dict[str, list[str]]]:
        """Which cascade-blocked dependents a retry of ``retried_id`` frees (#698).

        Returns ``(released, still_blocked)``; the second maps a dependent to the other dead
        tasks above it. Decided from the current states, not from which failure blocked it
        first: a dependent of two failed tasks is freed only once both are retried."""
        after = {**states, retried_id: TaskState.PENDING}
        downstream: set[str] = set()
        q = deque(self._dependents[retried_id])
        while q:
            node = q.popleft()
            if node not in downstream:
                downstream.add(node)
                q.extend(self._dependents[node])
        released: list[str] = []
        still_blocked: dict[str, list[str]] = {}
        for node in self._deps:
            if node not in downstream or states.get(node) is not TaskState.CASCADE_BLOCKED:
                continue
            if blockers := self.dead_upstream(node, after):
                still_blocked[node] = blockers
            else:
                released.append(node)
        return released, still_blocked
