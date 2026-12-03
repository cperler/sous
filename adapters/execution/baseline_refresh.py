"""Measure what is already red on a base that was merged in after INTAKE (#671).

INTAKE records what the project's tests and lint tools report at the task's base, so that TEST
and REVIEW charge the task only for what it caused. The pre-DELIVER sync (#585) then merges a
newer trunk into the branch, and anything red there used to read as the task's doing: four
tasks of one batch each spent a whole fix cycle on the same lint error from trunk.

The sync only records that a measurement is due (``Task.baseline_refresh``), because it runs on
the scheduler's thread. The runner of the next TEST or ENGINE-lane DELIVER does the work through
a :class:`BaselineRefresher`, and returns a ``BaselineRefresh`` that the engine adds to the
task's baselines.

Nothing is measured unless something is red that the recorded baseline does not explain:

* **lint**: the declared legs run in the task worktree. Only if they report something new are
  they run on the base.
* **tests**: the TEST runner asks for the base only when unit failures are left over after its
  own re-run of them. It then sorts the failures it already has, without another run of the
  merged tree. The base run is a full suite, so it takes a machine test slot (#593); the caller
  must not be holding one.

Both use one scratch checkout of the base and the run's baseline cache (#553), so tasks synced
to the same trunk share one run. A base that cannot be measured is reported with the reason and
never fails the stage.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from pathlib import Path

from pydantic import ValidationError

from orchestrator.base_sync import is_ancestor
from orchestrator.host_slots import EventSink, SuiteSlotCancelled
from orchestrator.ports.project import ProjectConfig
from orchestrator.schemas.status import BaselineRefreshRequest
from orchestrator.schemas.work import BaselineRefresh, RefreshedHalf, WorkItem

from .deterministic_setup import (
    UNPARSED_BASELINE,
    DeterministicSetupRunner,
    _git_read,
    scratch_checkout,
)

_MAX_REASON = 500


@dataclass(frozen=True)
class BaseTests:
    """Unit tests that fail at the synced base, and ones that only failed there once."""

    failures: frozenset[str]
    flaky: frozenset[str]


def _not_measured(reason: object) -> RefreshedHalf:
    return RefreshedHalf(outcome="not_measured", reason=str(reason)[:_MAX_REASON])


class BaselineRefresher:
    """One stage's refresh. Create it with :func:`refresher_for`, which also cleans up."""

    def __init__(
        self,
        setup: DeterministicSetupRunner,
        work: WorkItem,
        worktree: Path,
        request: BaselineRefreshRequest,
        known_lint: list[str],
        base_sha: str,
        stack: ExitStack,
    ) -> None:
        self._setup = setup
        self._work = work
        self._worktree = worktree
        self._request = request
        self._known_lint = known_lint
        self._base_sha = base_sha
        self._stack = stack
        self._checkout: tuple[Path, dict[str, object]] | Exception | None = None
        self._lint: RefreshedHalf | None = None
        self._lint_entries: list[str] = []
        self._tests: RefreshedHalf | None = None
        self._base_tests = BaseTests(frozenset(), frozenset())

    def result(self) -> BaselineRefresh:
        return BaselineRefresh(
            base_tip=self._request.base_tip, base_sha=self._base_sha,
            lint=self._lint, tests=self._tests, lint_entries=tuple(self._lint_entries),
            failures=tuple(sorted(self._base_tests.failures)),
            flaky=tuple(sorted(self._base_tests.flaky)),
        )

    def refuse(self, reason: str) -> None:
        """The stage could not trust its own worktree, so nothing here may be judged by it."""
        if self._request.lint_due:
            self._lint = _not_measured(reason)
        if self._request.tests_due and self._tests is None:
            self._tests = _not_measured(reason)

    # --- tests ---------------------------------------------------------------------------

    @property
    def flaky_at_base(self) -> frozenset[str]:
        return self._base_tests.flaky

    def tests_green(self) -> None:
        """The whole unit suite passed on the merged tree, so nothing on the base is red."""
        if self._request.tests_due and self._tests is None:
            self._tests = RefreshedHalf(outcome="not_needed")

    def tests_unreadable(self) -> None:
        """The merged tree's unit command was red without naming a test."""
        if self._request.tests_due and self._tests is None:
            self._tests = _not_measured("the unit command failed without naming a test, so "
                                        "there was nothing to compare with the base")

    def measure_tests(self) -> BaseTests | None:
        """The unit tests already red at the synced base. None when that is not due, was asked
        before, or could not be measured."""
        if not self._request.tests_due or self._tests is not None:
            return None
        try:
            scratch, _ = self._scratch()
            baseline = self._setup._capture_baseline(scratch, self._work.env, work=self._work)
        except SuiteSlotCancelled:
            raise  # the driver stopped: end the stage
        except Exception as exc:  # noqa: BLE001 - a missing baseline must not fail the stage
            self._tests = _not_measured(exc)
            return None
        note = str(baseline["note"])
        if not baseline["captured"] or UNPARSED_BASELINE in note:
            self._tests = _not_measured(note)
            return None
        self._tests = RefreshedHalf(outcome="measured")
        self._base_tests = BaseTests(
            frozenset(baseline["failures"]), frozenset(baseline["flaky"])
        )
        return self._base_tests

    # --- lint ----------------------------------------------------------------------------

    def refresh_lint(self) -> None:
        """Settle the lint half, running the legs on the base only if the merged tree reports
        something the recorded baseline does not explain. Never raises."""
        if not self._request.lint_due or self._lint is not None:
            return
        try:
            self._lint = self._measure_lint()
        except Exception as exc:  # noqa: BLE001 - a missing baseline must not fail the stage
            self._lint = _not_measured(exc)

    def _measure_lint(self) -> RefreshedHalf:
        if all(self._explained(argv) for _, argv in self._setup._lint_legs()):
            return RefreshedHalf(outcome="not_needed")
        scratch, inherited = self._scratch()
        fields, notices = self._setup._capture_lint_baseline(
            scratch, inherited, task_id=self._work.task_id
        )
        entries = fields["baseline_lint"]
        self._lint_entries = list(entries) if isinstance(entries, list) else []
        if notices or inherited.get("inherited_changes_count") != 0:
            return _not_measured(fields["baseline_lint_note"])
        return RefreshedHalf(outcome="measured")

    def _explained(self, argv: list[str]) -> bool:
        """Whether the recorded baseline accounts for everything this leg reports now. The
        same count-for-count comparison REVIEW makes (``split_against_baseline``)."""
        now = self._setup._run_lint_leg(self._worktree, argv)
        return bool(now["captured"]) and not (
            Counter(now["failures"]) - Counter(self._known_lint)
        )

    # --- the base ------------------------------------------------------------------------

    def _scratch(self) -> tuple[Path, dict[str, object]]:
        """The installed checkout of the base and its state before the install. Made on first
        use and shared by both halves; a failure is remembered, not repeated."""
        if self._checkout is None:
            try:
                scratch = self._stack.enter_context(scratch_checkout(
                    self._worktree, self._base_sha, prefix="sous-synced-base-"
                ))
                inherited, _ = self._setup._install_scratch(scratch)
                self._checkout = (scratch, inherited)
            except Exception as exc:  # noqa: BLE001 - reported by whichever half asked
                self._checkout = RuntimeError(f"scratch checkout of the base unusable: {exc}")
        if isinstance(self._checkout, Exception):
            raise self._checkout
        return self._checkout


def _merged_base(worktree: Path, request: BaselineRefreshRequest) -> str:
    """The trunk commit to measure: ``base_tip``, or a later one when the branch contains it
    (IMPLEMENT resolved a conflict by merging a trunk that had moved again)."""
    fork, _ = _git_read(worktree, "merge-base", "HEAD", request.base_ref)
    if fork and is_ancestor(str(worktree), request.base_tip, fork):
        return fork
    return request.base_tip


@contextmanager
def refresher_for(
    project: ProjectConfig | None,
    work: WorkItem,
    *,
    baseline_cache_dir: str | Path | None = None,
    on_event: EventSink | None = None,
) -> Iterator[BaselineRefresher | None]:
    """The refresher for ``work``, or None when its task owes no measurement. Removes the
    scratch checkout on exit. While the branch does not contain the new base (a conflict
    nobody has merged), the refresher does nothing and everything stays due."""
    raw = (work.context or {}).get("baseline_refresh")
    if project is None or not work.cwd or not isinstance(raw, dict):
        yield None
        return
    fields = dict(raw)
    known_lint = fields.pop("baseline_lint", None) or []
    try:
        request = BaselineRefreshRequest.model_validate(fields)
    except ValidationError:
        yield None  # the engine reports a stage that measured nothing
        return
    worktree = Path(work.cwd)
    merged = is_ancestor(str(worktree), request.base_tip, "HEAD")
    if merged is False:
        request = request.model_copy(update={"lint_due": False, "tests_due": False})
    base_sha = _merged_base(worktree, request) if merged else request.base_tip
    setup = DeterministicSetupRunner(
        project, baseline_cache_dir=baseline_cache_dir, on_event=on_event
    )
    with ExitStack() as stack:
        refresh = BaselineRefresher(
            setup, work, worktree, request, known_lint, base_sha, stack
        )
        if merged is None:
            refresh.refuse("git could not say whether the branch contains the new base")
        yield refresh
