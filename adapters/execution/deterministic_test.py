"""Deterministic TEST runner — the ENGINE lane (no model call).

#33: running the project's test commands and reporting
pass/fail is mechanical. A model only adds cost, flakiness, and the risk of MISreporting
a red suite as green. This runner shells the project's declared test commands in the task
worktree, bounds their output, classifies failures via the project's ``FailureClassifier``,
and returns the ``test`` stage contract deterministically at $0.

Whether the tests genuinely exercise the change is not judged here or anywhere in TEST: that
is REVIEW's required ``tests_meaningful`` / ``mutation_checks`` output (#541), so a pipeline
that runs this runner keeps a model REVIEW stage. A red run here cannot fix anything itself,
so the engine sends a regression back to IMPLEMENT (``Engine._handle_failure``); the output
carries ``failure_kinds`` and a bounded output tail for that, and a run that only timed out
or could not start reports ``infra`` so it is retried rather than blamed on the code.

Baseline handling mirrors the TEST stage template (orchestrator/stages.py): a failing test
already present in intake's ``baseline_failures`` was RED at base — inherited, not caused —
so it is excluded from the caused-failure verdict and only noted. A nonzero exit with
caused failures fails the stage with a classified error so the engine's retry / infra-reset
loops engage; a green (or only-inherited) run succeeds.

Impacted-only runs (#558): when the project adapter declares the optional
``impacted_tests`` hook, the UNIT command runs only the tests it maps from the task's diff
(``test_unit_cmd(files)``); e2e/shell always run whole. Every fallback — hook missing,
raising, returning None, a global test input touched, an empty set — runs the full suite
(``orchestrator.test_selection``), and the result records ``test_scope`` (impacted|full),
``tests_selected`` and ``test_scope_reason`` so a green subset never reads as a full green.

Review fix cycles (#655): when nothing but tests or docs changed since the commit a review
rejected (``orchestrator.fix_cycle``), the branch's product code already passed TEST as it is.
A tests-only cycle then selects from its own files instead of the whole task's, with the same
fallbacks to the full suite. A docs-only or empty one runs no test command. Either way the
result says so and carries a ``fix_cycle_narrowed`` notice. ``change_class`` still describes the
whole task, because ``docs-only`` there exempts REVIEW from proving the tests.

Timeout (#642): each command may run ``resolve_test_timeout(project)`` seconds, the
project's optional ``test_timeout_s`` or 900. A command that exceeds it, or cannot start,
is reported as ``failure_kinds: ["infra"]``, which the engine re-runs without spending an
attempt (``Engine._handle_failure``); a worktree-origin probe that only timed out is
reported the same way.

Test slot (#593): a command that runs a whole suite holds one of this machine's slots
(``orchestrator.host_slots``), so overlapping TEST stages run one after the other. The wait
comes before the command's timeout starts and costs no attempt. An impacted-only unit run and
a re-run narrowed to the failed tests are small and take no slot.

Flaky failures: when the UNIT command fails on a few named tests, those tests are re-run
once — narrowed via ``test_unit_cmd(failed)`` when the adapter honors it, else the whole
unit command again. The re-run clears them when it exits 0, or when it exits non-zero and every
failure it reports is already in the baseline (#618): an unnarrowed re-run still runs the known
red tests, so its exit code says nothing about the flaky ones. A non-zero exit with no parsed
failures (a crash) does not clear, and neither does any parsed failure outside the baseline. An
unnarrowed suite that stops early (``-x``, ``--maxfail``) can stop at a baseline failure before
reaching the flaky test and clear it unproven; a narrowed re-run has no such gap. Cleared
failures are recorded under ``flaky_failures`` and a warning notice, not counted as caused.
Prediction run ``batch-418-419-377-386-388`` failed a task three times on three different
timing-sensitive tests its change never touched; one failing run is not proof. A UNIT failure
already in intake's ``baseline_flaky`` (failed at base, passed on INTAKE's re-run, #607) is
recorded the same way without a re-run and does not use up the re-run cap; its notice carries
its own reason, ``known_flaky_at_base``, because TEST never re-ran it.

A base merged in after INTAKE (#671): when the task still owes a measurement of it, unit
failures that survive the re-run are compared with what is red on that base before any of them
counts as caused (``baseline_refresh``).
"""

from __future__ import annotations

import subprocess
from contextlib import nullcontext
from dataclasses import dataclass, replace
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING

from orchestrator.failure_classifier import Failure
from orchestrator.fix_cycle import FixCycle, read_fix_cycle, resolve_test_file_globs
from orchestrator.host_slots import EventSink, SlotUser, resolve_suite_limit, suite_slot
from orchestrator.schemas.enums import ExecutionMode, Provider, ResultStatus
from orchestrator.schemas.work import StageResult, WorkItem
from orchestrator.test_selection import TestSelection, changed_files, select_tests

from .transport import RawResult, _tag_head, subprocess_env, to_stage_result
from .worktree_origin import verify_worktree_origin

if TYPE_CHECKING:  # it imports the setup runner, which imports this module
    from .baseline_refresh import BaselineRefresher

_MAX_TAIL = 4000  # bounded output tail kept in validation_notes (per command)
# More caused unit failures than this is treated as a real break, not flakiness — no re-run.
_MAX_FLAKY_RERUN = 5
# #642: the per-command cap when the project declares no ``test_timeout_s``. Sized for a
# quiet host; a project whose suite runs long under concurrent load raises it on its adapter.
DEFAULT_TEST_TIMEOUT_S = 900


def resolve_test_timeout(project: object) -> tuple[int, dict[str, object] | None]:
    """The per-command test timeout the project declares, and a notice when it is unusable.

    ``test_timeout_s`` is an optional, duck-typed adapter member (#642): a positive int
    attribute or a zero-arg callable returning one. Absent means
    ``DEFAULT_TEST_TIMEOUT_S`` with no notice. A value that raises, is not an int (``bool``
    included), or is not positive also falls back to the default, but returns a
    ``test_timeout_invalid`` notice so a bad declaration is visible instead of silently
    replaced. Shared by the TEST runner and INTAKE's baseline capture, so both use one cap."""
    hook = getattr(project, "test_timeout_s", None)
    if hook is None:
        return DEFAULT_TEST_TIMEOUT_S, None
    try:
        value = hook() if callable(hook) else hook
    except Exception as exc:  # noqa: BLE001 - an adapter hook must never fail the stage
        value, why = None, f"raised {type(exc).__name__}"
    else:
        why = f"not a positive int: {value!r}"[:200]
    if isinstance(value, int) and not isinstance(value, bool) and value > 0:
        return value, None
    notice: dict[str, object] = {
        "notice": "test_timeout_invalid",
        "reason": "invalid_declaration",
        "detail": f"project test_timeout_s {why}; using the default "
                  f"{DEFAULT_TEST_TIMEOUT_S}s",
    }
    return DEFAULT_TEST_TIMEOUT_S, notice

# Documentation-file classification for the #41 docs-only change tag. Deliberately
# conservative: a change is "docs-only" only when EVERY changed file is unambiguously
# documentation, so a non-doc file can never be mislabeled away from a real test run.
_DOC_SUFFIXES = {".md", ".markdown", ".rst", ".txt", ".adoc"}
_DOC_STEMS = {"license", "notice", "authors", "changelog", "contributing", "readme"}


def _is_doc_file(path: str) -> bool:
    p = PurePosixPath(path.strip())
    if not p.name:
        return False
    if "docs" in p.parts:  # anything under a docs/ directory
        return True
    if p.suffix.lower() in _DOC_SUFFIXES:
        return True
    # Extensionless doc files (LICENSE, NOTICE, …). Only when there is no suffix, so a
    # source file that merely shares the stem (license.py) is NOT treated as docs.
    return not p.suffix and p.stem.lower() in _DOC_STEMS


# The git read moved engine-side with impacted-test selection (#558) so the model TEST
# lane's prompt and this runner share one implementation; the private alias keeps the
# name this module (and its tests) always used.
_changed_files = changed_files


def classify_change(cwd: str | None, base_sha: str | None) -> str | None:
    """Deterministically classify the task's diff as ``"docs-only"`` or ``"code"`` — or
    None when it can't be determined (missing cwd/base, git error, or an empty diff). Only
    a real git read sets this, so a model can never claim docs-only (the #41 loophole guard
    lives at the fold, but detection itself is git-only by construction). ``"docs-only"``
    requires a NON-EMPTY changeset where every file is documentation; a single non-doc file
    yields ``"code"``."""
    if not cwd or not base_sha:
        return None
    return _class_of(_changed_files(cwd, base_sha))


def _class_of(files: list[str] | None) -> str | None:
    """``classify_change`` over an already-read changed-file list."""
    if not files:  # None (git error) or [] (nothing changed) → undetermined
        return None
    return "docs-only" if all(_is_doc_file(f) for f in files) else "code"


@dataclass(frozen=True)
class _Rerun:
    """The one re-run of a few failed unit tests. ``parsed`` is None when it did not run."""

    how: str
    returncode: int
    parsed: tuple[str, ...] | None

    def cleared(self, baseline: set[str]) -> bool:
        """Exit 0, or a non-zero exit where at least one failure parsed and all of them are in
        ``baseline`` (#618). Stricter than "no failed id came back": a collection error parses
        as a new id (``ERROR tests/x.py``) and has not shown the failed tests passing, so
        nothing outside the baseline may clear them."""
        if self.parsed is None:
            return False
        return self.returncode == 0 or (bool(self.parsed) and set(self.parsed) <= baseline)


@dataclass(frozen=True)
class TestRun:
    """One evaluation of the declared test commands (see ``DeterministicTestRunner.evaluate``)."""

    __test__ = False  # not a pytest class, despite the name

    out: dict | None
    error: str | None
    ok: bool
    notices: tuple[dict[str, object], ...] = ()
    refused: bool = False


def _is_probe_timeout(notice: dict[str, object]) -> bool:
    """A worktree-origin notice for a probe that timed out, rather than one that ran and
    named a path outside the worktree (#642)."""
    return (notice.get("notice") == "worktree_origin_probe_failed"
            and str(notice.get("reason", "")).startswith("TimeoutExpired"))


class DeterministicTestRunner:
    """In-process ENGINE-lane runner for the TEST stage (delegated from the ENGINE cell).

    ``timeout_s`` caps each declared command. ``None`` (the default) defers to the
    project's ``test_timeout_s`` and then to ``DEFAULT_TEST_TIMEOUT_S``; an explicit value
    wins over both. An unusable project declaration is reported as a
    ``test_timeout_invalid`` notice on every ``TestRun`` this runner returns, and an unusable
    ``max_concurrent_test_suites`` as ``test_suite_limit_invalid``. ``on_event`` receives the
    test-slot wait events as they happen (#593); without one the limit still applies."""

    def __init__(
        self, project: object, *, timeout_s: int | None = None,
        on_event: EventSink | None = None,
    ) -> None:
        self._project = project  # ProjectConfig: test_*_cmd surfaces + optional classifier
        # #642: an explicit value wins, else the project's ``test_timeout_s``, else 900 s.
        self._timeout_notice: dict[str, object] | None = None
        if timeout_s is None:
            timeout_s, self._timeout_notice = resolve_test_timeout(project)
        self._timeout_s = timeout_s
        self._suite_limit, self._limit_notice = resolve_suite_limit(project)
        self._on_event = on_event

    def dispatch(
        self, work: WorkItem, refresh: BaselineRefresher | None = None
    ) -> StageResult:
        run = self.evaluate(work, refresh)
        # A TEST stage is checkpointed (StageSpec.checkpoint) — anchor HEAD on success so a
        # later stage's reset has an anchor even when the deterministic run made no commit.
        checkpoint = (
            _tag_head(work.cwd, work.checkpoint_tag)
            if run.ok and work.checkpoint_tag and work.cwd else None
        )
        status = ResultStatus.SUCCESS if run.ok else ResultStatus.FAILURE
        raw = RawResult(
            run.out, exit_code=0 if run.ok else 1, error=run.error,
            invocation="engine:test", checkpoint=checkpoint,
            execution_notices=run.notices,
        )
        return to_stage_result(work, raw, status,
                               mode=ExecutionMode.ENGINE, provider=Provider.NONE)

    def evaluate(
        self, work: WorkItem, refresh: BaselineRefresher | None = None
    ) -> TestRun:
        """:meth:`_evaluate`, plus the lint half of a due baseline refresh (#671). Here, so it
        also covers a docs-only change and a model TEST whose verdict this run decides."""
        run = self._evaluate(work, refresh)
        if refresh is not None:
            if run.refused:
                refresh.refuse(f"TEST refused to run anything in this worktree: {run.error}")
            else:
                refresh.refresh_lint()
        return run

    def _evaluate(self, work: WorkItem, refresh: BaselineRefresher | None) -> TestRun:
        """Run the project's declared test commands over ``work.cwd`` and return the verdict
        without building a StageResult or touching git refs. Shared by :meth:`dispatch` and
        by the model lanes' verdict check (``test_verdict``), so a model TEST stage and the
        ENGINE lane judge pass/fail with the same commands and the same baseline rules.
        ``refused`` marks a verdict that never ran a command (no worktree, untrusted
        toolchain origin, a raising run) — distinct from a suite that ran and went red."""
        if not work.cwd:
            return TestRun(None, "test worktree is unspecified; refusing to run verification "
                                 "commands", False, refused=True)
        origin = verify_worktree_origin(self._project, Path(work.cwd))
        if not origin.trusted:
            if origin.notices and all(_is_probe_timeout(n) for n in origin.notices):
                # #642: every probe failed only by timing out, which on a loaded host says
                # nothing about the worktree. Still refuse the results, but report it as
                # infra so the engine re-runs TEST instead of spending an attempt on it.
                infra_out: dict = {
                    "passed": False,
                    "failures": ["<worktree origin probe timeout>"],
                    "failure_kinds": ["infra"],
                    "validation_notes": "worktree origin probe(s) timed out, so the toolchain "
                                        "origin is unverified and no test was run (infra)",
                }
                return TestRun(infra_out, "worktree origin probe timed out; refusing to trust test "
                                    "results", False, notices=origin.notices, refused=True)
            return TestRun(None, "worktree toolchain origin mismatch; refusing to trust test "
                                 "results", False, notices=origin.notices, refused=True)
        cycle, cycle_notices = self._fix_cycle(work)
        try:
            out, error, ok = self._run_tests(work, refresh, cycle)
        except Exception as exc:  # noqa: BLE001 - every dispatch MUST yield a StageResult,
            # never an escaped exception (which would leave the dispatch lease held with no
            # path to clear it). Mirror deterministic_setup's convert-to-FAILURE contract.
            return TestRun(None, str(exc), False, notices=origin.notices, refused=True)
        notices = origin.notices
        notices += tuple(
            n for n in (self._timeout_notice, self._limit_notice) if n is not None
        )
        notices += cycle_notices
        if cycle is not None and out.get("test_scope") == "impacted":
            notices += ({"notice": "fix_cycle_narrowed", "level": "info",
                         **cycle.event_fields(), "reason": out["test_scope_reason"],
                         "tests_selected": out["tests_selected"]},)
        known_flaky = set(_as_ids((work.context or {}).get("baseline_flaky")))
        if refresh is not None:
            known_flaky |= refresh.flaky_at_base
        notices = notices + _flaky_notices(_as_ids(out.get("flaky_failures")), known_flaky)
        return TestRun(out, error, ok, notices=notices)

    def _fix_cycle(
        self, work: WorkItem
    ) -> tuple[FixCycle | None, tuple[dict[str, object], ...]]:
        """The review fix cycle this run may be narrowed to (#655), and what to report about
        reading it. Read here rather than at dispatch, because a model TEST may have committed
        product code by the time this runner judges it."""
        ctx = work.context or {}
        reviewed = ctx.get("review_fix_base_sha")
        if not reviewed:
            return None, ()
        globs, glob_notice = resolve_test_file_globs(self._project)
        notices: tuple[dict[str, object], ...] = ()
        if glob_notice is not None:
            notices += ({"notice": "test_file_globs_invalid", "detail": glob_notice,
                         "globs": list(globs)},)
        cycle, why = read_fix_cycle(work.cwd, str(reviewed), ctx.get("base_sha"), globs)
        if why is not None:
            notices += ({"notice": "fix_cycle_check_failed", "level": "info",
                         "diff_from": str(reviewed), "reason": why,
                         "detail": "could not tell what the fix cycle changed; "
                                   "TEST was not narrowed to it"},)
        return cycle, notices

    def _run_tests(
        self, work: WorkItem, refresh: BaselineRefresher | None = None,
        cycle: FixCycle | None = None,
    ) -> tuple[dict, str | None, bool]:
        baseline = set(_as_ids((work.context or {}).get("baseline_failures")))
        # #607: tests INTAKE saw fail at base and then pass on a re-run. A failure here is
        # the same flakiness again, so it is recorded as flaky, never counted as caused.
        known_flaky = set(_as_ids((work.context or {}).get("baseline_flaky")))
        caused: list[str] = []
        caused_kinds: set[str] = set()
        inherited_count = 0
        flaky: list[str] = []
        notes: list[str] = []
        # #5: export the task's per-task port block into the test subprocess so a suite that
        # boots a dev/test server binds THIS task's ports, never a sibling worktree's.
        proc_env = subprocess_env(work)

        # #41: classify the change deterministically (git diff of base_sha..worktree). A
        # docs-only change has no behavioral surface, so a full test run is wasted effort —
        # short-circuit to an HONEST skip (marked skipped: docs-only, never a faked green).
        # The tag also flows into the context plane (ENGINE-lane-only fold) so REVIEW skips
        # test-coverage criteria and the engine won't reject it for lacking new tests.
        base_sha = (work.context or {}).get("base_sha")
        changed = _changed_files(work.cwd, base_sha) if work.cwd and base_sha else None
        change_class = _class_of(changed)
        if change_class == "docs-only":
            out = {
                "passed": True,
                "failures": [],
                "change_class": "docs-only",
                "skipped": "docs-only",
                "validation_notes": "docs-only change (every changed file is documentation): "
                                    "no behavioral surface to test — skipped the suite. "
                                    "Classified deterministically by diffing base_sha..worktree "
                                    "(no test run faked green).",
            }
            return out, None, True

        # For a non-docs-only change, surface the classification too (informative in the
        # log; "code" is the normal path — it changes no downstream behavior).
        extra = {"change_class": change_class} if change_class else {}

        # #655: the product code and its tests are what the rejecting review saw, and TEST
        # passed on them before that review. There is nothing new to run.
        if cycle is not None and cycle.kind != "tests-only":
            reason = f"{cycle.reason}; the suite passed before that review"
            out = {
                "passed": True,
                "failures": [],
                "skipped": f"{cycle.kind} review fix cycle",
                "validation_notes": f"no test was run in this pass ({reason}).",
                "test_scope": "impacted",
                "tests_selected": 0,
                "test_scope_reason": reason,
                **extra,
            }
            return out, None, True

        # #558: narrow the UNIT command to the tests the adapter maps from this diff, or run
        # the full suite on every fallback. Resolved after the docs-only skip, so an empty
        # impacted set here always means "no mapping" (→ full), never "nothing to test".
        # #655: a tests-only fix cycle maps only the files it touched.
        commands, selection = self._commands(select_tests(
            self._project, changed if cycle is None else list(cycle.changed_files), cwd=work.cwd
        ))
        if cycle is not None:
            selection = replace(selection, reason=f"{cycle.reason}; {selection.reason}")

        if refresh is not None and not any(label == "unit" for label, _ in commands):
            refresh.tests_green()  # INTAKE's baseline covers the unit command only
        if not commands:
            out = {
                "passed": True,
                "failures": [],
                "validation_notes": "deterministic test run: no test commands defined "
                                    "(nothing to run).",
                **extra,
            }
            return out, None, True

        scope = {
            "test_scope": selection.scope,
            "tests_selected": len(selection.files),
            "test_scope_reason": selection.reason,
        }
        if selection.scope == "impacted":
            notes.append(f"unit: ran {len(selection.files)} impacted test file(s), NOT the "
                         f"full suite ({selection.reason})")
        else:
            notes.append(f"unit: full suite ({selection.reason})")

        for label, argv in commands:
            whole_suite = label != "unit" or selection.scope == "full"
            try:
                proc = self._run_command(argv, work, proc_env, label=label,
                                         whole_suite=whole_suite)
            except subprocess.TimeoutExpired:
                caused.append(f"<{label} timeout>")
                caused_kinds.add("infra")
                notes.append(f"{label}: TIMED OUT after {self._timeout_s}s")
                continue
            except (OSError, subprocess.SubprocessError) as exc:
                caused.append(f"<{label} {type(exc).__name__}>")
                caused_kinds.add("infra")
                notes.append(f"{label}: run error ({type(exc).__name__})")
                continue
            if proc.returncode == 0:
                notes.append(f"{label}: green")
                if refresh is not None and label == "unit" and whole_suite:
                    refresh.tests_green()  # a green subset says nothing about the rest
                continue
            combined = f"{proc.stdout}\n{proc.stderr}"
            failures = self._classify(combined)
            new = [f for f in failures if f.test not in baseline]
            inherited = [f for f in failures if f.test in baseline]
            if label == "unit" and (base_flaky := [f.test for f in new
                                                   if f.test in known_flaky]):
                flaky.extend(base_flaky)
                new = [f for f in new if f.test not in known_flaky]
                notes.append(f"{label}: {len(base_flaky)} failure(s) already known flaky at "
                             "base (baseline_flaky), not counted: " + ", ".join(base_flaky))
            rerun: _Rerun | None = None
            rerun_ids: list[str] = []
            cleared = False
            while new and label == "unit":  # at most twice: the base is measured once
                ids = [f.test for f in new]
                if rerun is None and len(new) <= _MAX_FLAKY_RERUN:
                    rerun_ids = ids
                    rerun = self._rerun_once(argv, ids, work, proc_env, whole_suite=whole_suite)
                if rerun is not None and rerun.cleared(baseline):
                    cleared = True
                    flaky.extend(ids)
                    notes.append(f"{label}: rc={proc.returncode}, but {len(ids)} failure(s) "
                                 f"passed when {rerun.how} was re-run once — flaky, not "
                                 "counted: " + ", ".join(ids))
                    break
                # #671: is it the base merged in since INTAKE that is red?
                at_base = refresh.measure_tests() if refresh is not None else None
                if at_base is None:
                    break
                baseline |= at_base.failures
                known_flaky |= at_base.flaky
                from_base = [f for f in new if f.test in at_base.failures]
                flaky_there = [f.test for f in new
                               if f.test in at_base.flaky and f.test not in at_base.failures]
                inherited += from_base
                flaky.extend(flaky_there)
                new = [f for f in new if f.test not in baseline | known_flaky]
                notes.append(
                    f"{label}: measured the base merged in since intake: {len(from_base)} "
                    f"failure(s) already red there, {len(flaky_there)} flaky there"
                )
            inherited_count += len(inherited)
            if cleared or (failures and not new and not inherited):
                continue  # nothing is left but flaky tests (and inherited ones)
            if rerun is not None:
                notes.append(f"{label}: re-ran {rerun.how} once; still red")
                also_failed = [t for t in rerun.parsed or ()
                               if t not in baseline and t not in rerun_ids]
                if also_failed:
                    notes.append(f"{label}: the re-run also failed, outside the baseline: "
                                 + ", ".join(also_failed[:10]))
            if new:
                caused.extend(f.test for f in new)
                caused_kinds.update(f.kind for f in new)
                notes.append(f"{label}: FAILED rc={proc.returncode} — {len(new)} caused"
                             + (f", {len(inherited)} inherited (excluded)" if inherited else ""))
                notes.append(f"{label} output tail: {combined.strip()[-_MAX_TAIL:]}")
            elif inherited:
                # Every failure was already red at base — inherited, not caused by this change.
                notes.append(f"{label}: rc={proc.returncode} but all {len(inherited)} failures "
                             f"are inherited baseline red (excluded, not counted)")
            else:
                # Nonzero exit the classifier couldn't parse — honest: treat as a caused red
                # so the engine retries rather than silently shipping an unexplained failure.
                if refresh is not None and label == "unit":
                    refresh.tests_unreadable()
                caused.append(f"<{label} rc={proc.returncode}>")
                caused_kinds.add("unknown")
                notes.append(f"{label}: FAILED rc={proc.returncode}; failures unparsed")
                notes.append(f"{label} output tail: {combined.strip()[-_MAX_TAIL:]}")

        if inherited_count:
            notes.append(f"{inherited_count} inherited baseline failure(s) excluded "
                         "(RED at base — not this change's regression).")
        passed = not caused
        out = {
            "passed": passed,
            "failures": caused[:40],
            "validation_notes": "; ".join(notes),
            **extra,
            **scope,
            **({"flaky_failures": flaky} if flaky else {}),
            **({"failure_kinds": sorted(caused_kinds)} if caused else {}),
        }
        error = None if passed else (
            f"test stage red: {len(caused)} caused failure(s) "
            f"(kinds: {', '.join(sorted(caused_kinds)) or 'unknown'})"
        )
        return out, error, passed

    def _run_command(
        self, argv: list[str], work: WorkItem, env: dict[str, str] | None,
        *, label: str, whole_suite: bool,
    ) -> subprocess.CompletedProcess[str]:
        """Run one test command, holding a machine test slot when it runs a whole suite
        (#593). The timeout starts once the slot is held, so a wait never counts toward it."""
        slot = (
            suite_slot(self._suite_limit, SlotUser.of(work), command=label,
                       on_event=self._on_event)
            if whole_suite else nullcontext()
        )
        with slot:
            return subprocess.run(  # noqa: S603
                argv, cwd=work.cwd, capture_output=True, text=True,
                timeout=self._timeout_s, env=env,
            )

    def _rerun_once(
        self,
        argv: list[str],
        failed: list[str],
        work: WorkItem,
        env: dict[str, str] | None,
        *,
        whole_suite: bool,
    ) -> _Rerun:
        """Re-run once the unit tests that just failed. Uses ``test_unit_cmd(failed)`` when
        the adapter narrows on it, else ``argv`` again (``whole_suite`` says what that runs)."""
        unit = getattr(self._project, "test_unit_cmd", None)
        narrowed = _argv_of(unit, failed)
        if narrowed and narrowed != _argv_of(unit):
            rerun, how, whole_suite = narrowed, "the failed test(s)", False
        else:
            rerun, how = argv, "the unit command"
        try:
            proc = self._run_command(rerun, work, env, label="unit re-run",
                                     whole_suite=whole_suite)
        except (OSError, subprocess.SubprocessError):
            return _Rerun(how, -1, None)
        if proc.returncode == 0:
            return _Rerun(how, 0, ())
        parsed = tuple(f.test for f in self._classify(f"{proc.stdout}\n{proc.stderr}"))
        return _Rerun(how, proc.returncode, parsed)

    def _commands(
        self, selection: TestSelection
    ) -> tuple[list[tuple[str, list[str]]], TestSelection]:
        """The project's runnable test commands, skipping the ``['true']`` no-op sentinel
        and undefined/empty surfaces (a project without e2e/shell simply omits them —
        mirrors ``engine._project_commands`` and ``deterministic_setup``).

        An ``impacted`` selection narrows ONLY the unit command, via
        ``test_unit_cmd(files)``. If that call raises, yields no runnable argv, or ignores
        ``files`` (same argv as the no-arg call), the unit command falls back to the full suite and the returned selection says so — the
        recorded scope is always the scope that actually ran."""
        out: list[tuple[str, list[str]]] = []
        unit = getattr(self._project, "test_unit_cmd", None)
        if selection.scope == "impacted":
            argv = _argv_of(unit, list(selection.files))
            if argv and argv != _argv_of(unit):
                out.append(("unit", argv))
            else:
                # No runnable argv, or the adapter ignored ``files`` and returned its
                # full-suite argv — either way the full suite is what runs.
                selection = TestSelection(
                    scope="full", files=(),
                    reason="test_unit_cmd(files) gave no narrowed command for the "
                           "impacted set",
                )
        if selection.scope == "full" and (argv := _argv_of(unit)):
            out.append(("unit", argv))
        for label, getter in (
            ("e2e", getattr(self._project, "test_e2e_cmd", None)),
            ("shell", getattr(self._project, "test_shell_cmd", None)),
        ):
            argv = _argv_of(getter)
            if argv:
                out.append((label, argv))
        return out, selection

    def _classify(self, test_output: str) -> list[Failure]:
        """Structured failures from raw output via the project classifier (best-effort)."""
        classifier = getattr(self._project, "classifier", None)
        if classifier is None:
            return []
        try:
            return [f for f in classifier.classify(test_output) if f.test != "<infra>"]
        except Exception:  # noqa: BLE001 - classification must never crash the stage
            return []


def _argv_of(getter: object, files: list[str] | None = None) -> list[str] | None:
    if not callable(getter):
        return None
    try:
        argv = getter(files) if files else getter()
    except Exception:  # noqa: BLE001 - a project command surface must never crash the stage
        return None
    if not argv or argv == ["true"]:  # the no-op sentinel means "skip"
        return None
    return list(argv)


def _as_ids(value: object) -> list[str]:
    """Baseline_failures as a list of test-id strings (tolerant of None / non-list)."""
    if isinstance(value, list):
        return [str(x) for x in value]
    return []


def _flaky_notices(flaky: list[str], known_flaky: set[str]) -> tuple[dict[str, object], ...]:
    """One ``test_flaky_failures_cleared`` notice per reason a failure was not counted.

    A test TEST re-ran and saw pass and a ``baseline_flaky`` test it never re-ran (#607) rest on
    different evidence, so the event log keeps them apart even when one run has both."""
    groups: tuple[tuple[str, list[str], str], ...] = (
        ("passed_on_rerun", [t for t in flaky if t not in known_flaky],
         "unit test failure(s) did not reproduce when re-run once; "
         "not counted against the change"),
        ("known_flaky_at_base", [t for t in flaky if t in known_flaky],
         "unit test failure(s) already flaky at base (baseline_flaky), not re-run here; "
         "not counted against the change"),
    )
    return tuple(
        {"notice": "test_flaky_failures_cleared", "reason": reason,
         "failures": failures[:10], "detail": detail}
        for reason, failures, detail in groups
        if failures
    )
