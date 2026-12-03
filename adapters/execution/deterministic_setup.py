"""Deterministic ENGINE-lane runner — no model call.

An LLM asked to run ``git worktree add`` + emit structured JSON does the
agentic work then answers in prose, failing schema validation. So the mechanical stages
are scripts, not model calls. This runner serves the whole
``(ExecutionMode.ENGINE, Provider.NONE)`` cell and dispatches by stage:

  - INTAKE  → this module: create/reuse an isolated worktree+branch, starting from the
    remote's base branch, fetched first (#592). The checkout's own ``HEAD`` is used only when
    there is no remote base to read. A leftover task branch that is already merged is moved
    up to that base, or renamed aside when it is checked out elsewhere. Report any uncommitted
    work a REUSED worktree inherited from a previous, dead run (#385 — report-only),
    best-effort install, tag the baseline, actually run the unit tests to capture the
    baseline — shared across the run's tasks that start from the same tree (#553,
    ``baseline_cache``) (``intake``). A branch REUSED with commits from an earlier attempt is
    measured from where it left trunk, not from its own tip (#643): ``base_sha`` and both
    baselines come from a scratch checkout of that point.
    Ports ``run_setup_stage`` from the reference bash system.
    A base merged in later is measured again, in a scratch checkout of it, while TEST or
    DELIVER runs (#671, ``baseline_refresh``).
  - TEST    → ``deterministic_test.DeterministicTestRunner`` (#33): run the project's test
    commands, classify failures, split inherited baseline red from caused (``test``).
  - DELIVER → ``deterministic_deliver.DeterministicDeliverRunner`` (#33): push the branch
    and open/reuse a PR (``deliver``).

The registry keys one runner per cell, so this class is the single ENGINE-lane entry and
delegates TEST/DELIVER to their focused modules (the engine still never imports any of
them — they are execution-adapter concerns).

For INTAKE a project may override the git logic with a ``setup_task(task_id) -> dict``
method (the intake structured_output) — duck-typed, so tests supply a no-git fake and
offline projects can pick their own worktree convention.  The harness still owns dependency
installation, origin verification, and baseline capture for the returned worktree; baseline
fields supplied by the override are replaced with verified results.

The built-in git path discovers the product repo from an explicit ``repo_root`` the
project supplies (``ProjectConfig.repo_root`` — optional, duck-typed), falling back to
process CWD (``.``) when absent (#42: don't bind git to the orchestrator's CWD).
"""

from __future__ import annotations

import os
import re
import subprocess
import tempfile
from collections.abc import Callable, Iterator
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from pathlib import Path

from orchestrator.base_sync import fetch_base, project_base_branch
from orchestrator.host_slots import (
    EventSink,
    SlotUser,
    SuiteSlotCancelled,
    resolve_suite_limit,
    suite_slot,
)
from orchestrator.policy_gate import fingerprints
from orchestrator.port_registry import (
    port_env_for,
    project_needs_ports,
    registry_for_project,
)
from orchestrator.ports.execution import SUPPORTED, CapabilityDescriptor
from orchestrator.ports.project import ProjectConfig
from orchestrator.schemas.enums import ExecutionMode, Provider, ResultStatus, Stage
from orchestrator.schemas.work import StageResult, WorkItem

from . import baseline_cache, install_cache
from .transport import RawResult, _git, _tag_head, to_stage_result
from .worktree_origin import (
    environment_reset_notice,
    fresh_install_paths,
    remove_fresh_install_paths,
    verify_worktree_origin,
)

# #591: bound for one lint/typecheck leg at intake, the same as the REVIEW gate's bound.
_LINT_BASELINE_TIMEOUT_S = 300
_LINT_BASELINE_LEGS = (("lint", "typecheck_cmd"), ("typecheck", "types_cmd"))
# #607: at most this many base failures are re-run once to tell flaky from broken — the same
# cap TEST uses (``deterministic_test._MAX_FLAKY_RERUN``). More is a real break; no re-run.
_MAX_BASELINE_RERUN = 5


def _ref_safe(s: str) -> str:
    """Git-ref-safe id component (local copy of engine._ref_safe to avoid an
    engine<-adapter import cycle)."""
    return re.sub(r"[^\w.\-]", "-", s) or "x"


# --- #385: inherited-worktree uncommitted state -----------------------------------------
# The worktree is REUSED when one is already on disk (retry idempotency), which silently
# adopts whatever a previous, DEAD run left uncommitted there. Report it; never act on it.
_MAX_INHERITED_FILES = 20  # porcelain entries listed in the output/notice (count stays true)


def _inherited_unreadable(worktree: Path, reason: str) -> tuple[dict[str, object],
                                                                tuple[dict[str, object], ...]]:
    """The read failed: report UNKNOWN, never clean. ``inherited_changes_count`` is OMITTED
    (absent = unknown), because a 0 there would read as a verified-empty tree."""
    return (
        {"inherited_changes": [], "inherited_changes_note": f"unreadable: {reason}"},
        ({
            "notice": "worktree_status_unreadable",
            "expected_worktree": str(worktree),
            "reason": reason,
            "detail": f"could not read the worktree's uncommitted state at intake: {reason}",
        },),
    )


def _inherited_changes(worktree: Path) -> tuple[dict[str, object],
                                                tuple[dict[str, object], ...]]:
    """Report the uncommitted changes the worktree ALREADY carried at intake (#385).

    Report-only, by design: uncommitted work from a dead run may be a finished
    implementation (the live near-miss: a rate-limited DELIVER left ~2,400 passing lines
    uncommitted, and the next run's IMPLEMENT would have rewritten them) or a half-edit
    from a stage that died mid-write. The engine cannot tell which, so it resets, stashes
    and adopts NOTHING — it makes the state visible and lets the stage decide.

    Must be called BEFORE dep composition and install so neither pollutes the read. Returns
    ``(output fields, notices)``: the fields fold into every downstream stage's context the
    way ``baseline_failures`` does, and the notices are the engine's warning-grade events.
    Four honest states, distinguished by ``inherited_changes_note``: clean, dirty, ``n/a``
    (a project ``setup_task`` may legitimately provision a non-git worktree), and
    ``unreadable`` — an unreadable tree must never render as a clean one.
    """
    try:
        proc = _git(str(worktree), "status", "--porcelain")
    except (OSError, subprocess.SubprocessError) as exc:  # a git timeout must not fail intake
        return _inherited_unreadable(worktree, type(exc).__name__)
    if proc.returncode != 0:
        # Ask git itself whether this is a worktree at all rather than matching on its
        # stderr prose: a non-git provisioning convention is a legitimate n/a, not a fault.
        try:
            inside = _git(str(worktree), "rev-parse", "--is-inside-work-tree")
        except (OSError, subprocess.SubprocessError) as exc:  # pragma: no cover - defensive
            return _inherited_unreadable(worktree, type(exc).__name__)
        if inside.returncode != 0:
            return {"inherited_changes": [],
                    "inherited_changes_note": "n/a (not a git worktree)"}, ()
        detail = proc.stderr.strip()[:120]
        return _inherited_unreadable(
            worktree, f"rc={proc.returncode}: {detail}" if detail else f"rc={proc.returncode}"
        )

    entries = [line for line in proc.stdout.splitlines() if line.strip()]
    count = len(entries)
    listed: list[str] = entries[:_MAX_INHERITED_FILES]
    if count > _MAX_INHERITED_FILES:
        listed = [*listed, f"… ({count - _MAX_INHERITED_FILES} more)"]
    if not count:
        return ({"inherited_changes": [], "inherited_changes_count": 0,
                 "inherited_changes_note": "clean (no uncommitted changes at intake)"}, ())
    note = (
        f"{count} uncommitted change(s) were ALREADY in the worktree at intake — this run "
        f"did not make them (likely a previous, dead run); nothing was reset or adopted"
    )
    fields = {
        "inherited_changes": listed,
        "inherited_changes_count": count,
        "inherited_changes_note": note,
    }
    notice = {
        "notice": "worktree_inherited_changes",
        "expected_worktree": str(worktree),
        "count": count,
        "files": listed,
        "detail": note,
    }
    return fields, (notice,)


# --- #643: commits a REUSED branch already carries ----------------------------------------
_MAX_CARRIED_COMMITS = 20  # commits listed in the notice (the count stays true)
_MAX_COMMIT_LINE = 160


@dataclass(frozen=True)
class _CarriedWork:
    """A task branch that does not start at trunk: it holds commits from an earlier attempt.

    ``commits`` are ``"<sha> <subject>"`` lines, newest first. ``fork_point`` is where the
    branch left trunk, or ``""`` when git could not say; ``problem`` then gives the reason.
    ``commits`` is None when the commits themselves could not be read, so whether the branch
    is fresh is unknown."""

    branch: str
    head: str
    fork_point: str
    commits: tuple[str, ...] | None
    problem: str = ""

    def notice(self, base_sha: str, problem: str = "") -> dict[str, object]:
        """The engine's event for this branch, measured from ``base_sha``."""
        problem = problem or self.problem
        common: dict[str, object] = {
            "branch": self.branch, "base_sha": base_sha, "head": self.head,
        }
        if self.commits is None:
            return {"notice": "setup_base_unreadable", **common,
                    "detail": f"could not tell whether {self.branch} carries earlier commits: "
                              f"{problem}; no base_sha or baseline was recorded"}
        count = len(self.commits)
        listed = list(self.commits[:_MAX_CARRIED_COMMITS])
        if count > _MAX_CARRIED_COMMITS:
            listed.append(f"… ({count - _MAX_CARRIED_COMMITS} more)")
        detail = (
            f"{self.branch} already carried {count} commit(s) from an earlier attempt; the "
            f"task is measured from {base_sha[:12] or 'an unknown base'}, below them"
        )
        return {"notice": "setup_reused_branch", **common, "count": count, "commits": listed,
                "detail": f"{detail} ({problem})" if problem else detail}


@dataclass(frozen=True)
class _StartPoint:
    """The commit a task starts from (#592), pinned once per dispatch so that trunk or the
    checkout moving during setup cannot change it. ``label`` is how events name it."""

    label: str
    sha: str


@dataclass
class _BaseMeasurement:
    """What setup recorded about the code a task starts from."""

    base_sha: str
    baseline: dict
    lint_fields: dict[str, object]
    notices: tuple[dict[str, object], ...] = ()
    problem: str = ""


def _git_read(cwd: Path, *args: str) -> tuple[str | None, str]:
    """``(stdout, "")`` of a read-only git command, or ``(None, reason)``. Never raises."""
    try:
        proc = _git(str(cwd), *args)
    except (OSError, subprocess.SubprocessError) as exc:
        return None, f"git {args[0]}: {type(exc).__name__}"
    if proc.returncode != 0:
        return None, f"git {args[0]} rc={proc.returncode}: {proc.stderr.strip()[:120]}"
    return proc.stdout.strip(), ""


def _baseline_provenance(baseline: dict) -> dict[str, object]:
    """#553: the structured reuse fields for the intake output — empty for a fresh run, so
    only a SHARED baseline carries ``baseline_reused_from``/``baseline_tree``."""
    if "reused_from" not in baseline:
        return {}
    return {"baseline_reused_from": baseline["reused_from"], "baseline_tree": baseline["tree"]}


def _lint_not_captured(leg: str, reason: str) -> dict[str, object]:
    """#591: the notice for a lint leg whose findings at base are unknown."""
    return {
        "notice": "lint_baseline_not_captured",
        "leg": leg,
        "detail": f"{leg} baseline not captured ({reason}); its findings "
                  "will block at REVIEW even if they were already at base",
    }


class _SetupError(Exception):
    """A deterministic-setup failure (e.g. git error) — surfaced as ResultStatus.FAILURE."""

    def __init__(self, message: str, *, notices: tuple[dict[str, object], ...] = ()) -> None:
        super().__init__(message)
        self.notices = notices


# The baseline note for a red suite whose output named no test. ``baseline_refresh`` reads it.
UNPARSED_BASELINE = "failures unparsed"


@contextmanager
def scratch_checkout(repo: Path, sha: str, *, prefix: str) -> Iterator[Path]:
    """A temporary detached worktree of ``repo`` at ``sha``, removed again on exit (#643).
    ``repo`` may itself be a worktree."""
    with tempfile.TemporaryDirectory(prefix=prefix, ignore_cleanup_errors=True) as temp_root:
        # Resolved: macOS temp paths are symlinks, and origin probes and lint output
        # report the real path.
        scratch = Path(temp_root).resolve() / "worktree"
        try:
            add = _git(str(repo), "worktree", "add", "--detach", str(scratch), sha)
            if add.returncode != 0:
                raise _SetupError(f"git worktree add failed: {add.stderr.strip()[:200]}")
            yield scratch
        finally:
            for args in (("remove", "--force", str(scratch)), ("prune",)):
                with suppress(OSError, subprocess.SubprocessError):
                    _git(str(repo), "worktree", *args)


class DeterministicSetupRunner:
    """In-process runner for the deterministic ENGINE lane (currently: intake setup)."""

    def __init__(
        self,
        project: ProjectConfig,
        *,
        base_ref: str | None = None,
        baseline_cache_dir: str | Path | None = None,
        on_event: EventSink | None = None,
    ) -> None:
        self._project = project  # ProjectConfig (install_cmd; optional setup_task override)
        # None => the remote's base branch, fetched at each intake (#592).
        self._base_ref = base_ref
        # #553: the run dir whose ``baseline-cache/`` lets same-tree tasks share one baseline
        # run. None => every intake captures its own (the pre-#553 behavior).
        self._baseline_cache_dir = baseline_cache_dir
        # #593: receives the test-slot wait events of INTAKE's baseline and of TEST.
        self._on_event = on_event

    def capabilities(self) -> list[CapabilityDescriptor]:
        return [
            CapabilityDescriptor(
                execution_mode=ExecutionMode.ENGINE,
                provider=Provider.NONE,
                in_process=True,
                schema_enforced=True,
                verifies_worktree_origin=True,
                status=SUPPORTED,
            )
        ]

    def dispatch(self, work: WorkItem) -> StageResult:
        # The ENGINE cell serves every deterministic stage; delegate the non-intake ones to
        # their focused runners (#33). Local imports keep the adapter modules decoupled and
        # avoid pulling test/deliver in when only intake runs.
        if work.stage in (Stage.TEST, Stage.DELIVER):
            return self._dispatch_after_setup(work)
        # #5: allocate this task's per-task port block AT INTAKE (where the worktree is
        # created), so every later stage's dev/test server binds a slice unique to the task.
        # Best-effort and opt-in: a project without port needs (no port_env/needs_ports)
        # gets None and nothing is recorded — a clean no-op.
        ports = self._allocate_ports(work)
        override = getattr(self._project, "setup_task", None)
        try:
            if callable(override):
                out = dict(override(work.task_id))
                wt = out.get("worktree")
                if not isinstance(wt, str) or not wt:
                    raise _SetupError("setup_task did not return a worktree path")
                worktree = Path(wt)
                # #385: same read as the git path, and for the same reason — the override is
                # a provisioning seam, not an exemption: it can hand back a directory a dead
                # run left dirty just as easily. Before install, so artifacts don't count.
                inherited, inherited_notices = _inherited_changes(worktree)
                # The override contract returns only a path, so the runner cannot tell a new
                # checkout from a legitimate retry cache. Treat it as fresh: a redundant
                # install is cheap, an inherited sibling environment is not.
                try:
                    install_note, install_meta, notices = self._install_and_verify(
                        worktree, fresh_provisioning=True
                    )
                except _SetupError as exc:  # a refused install must not swallow the #385 read
                    exc.notices = inherited_notices + exc.notices
                    raise
                notices = inherited_notices + notices
                port_env = port_env_for(self._project, *ports) if ports else None
                baseline = self._capture_baseline(worktree, port_env, work=work)
                lint_fields, lint_notices = self._capture_lint_baseline(
                    worktree, inherited, task_id=work.task_id
                )
                notices += lint_notices
                out.update({
                    **lint_fields,
                    "baseline_captured": baseline["captured"],
                    "baseline_failures": baseline["failures"],
                    "baseline_flaky": baseline["flaky"],
                    "baseline": (
                        f"custom worktree; install: {install_note}; "
                        f"tests: {baseline['note']}"
                    ),
                    **_baseline_provenance(baseline),
                    **install_meta,
                    # #385: engine-verified, so it overrides any claim the override made.
                    **inherited,
                })
                checkpoint = (
                    _tag_head(wt, work.checkpoint_tag)
                    if work.checkpoint_tag and wt and Path(wt).exists()
                    else None
                )
            else:
                out, checkpoint, notices = self._git_setup(work, ports)
            if ports is not None:
                out["port_base"], out["port_count"] = ports
        except Exception as exc:  # noqa: BLE001 - every dispatch MUST yield a StageResult,
            # never an escaped exception (a _git timeout / stale index.lock, or a raising
            # project setup_task, would otherwise leave the dispatch lease held with no CLI
            # path to clear it). Mirror claude_cli_transport's convert-to-FAILURE contract.
            raw = RawResult(
                None, exit_code=1, error=str(exc), invocation="engine:setup",
                execution_notices=getattr(exc, "notices", ()),
            )
            return to_stage_result(work, raw, ResultStatus.FAILURE,
                                   mode=ExecutionMode.ENGINE, provider=Provider.NONE)
        raw = RawResult(
            out, exit_code=0, invocation="engine:setup", checkpoint=checkpoint,
            execution_notices=notices,
        )
        return to_stage_result(work, raw, ResultStatus.SUCCESS,
                               mode=ExecutionMode.ENGINE, provider=Provider.NONE)

    def _dispatch_after_setup(self, work: WorkItem) -> StageResult:
        """TEST or DELIVER, measuring the baselines at a base merged in since INTAKE when the
        task still owes that (#671). DELIVER covers the lanes that have no TEST stage."""
        from .baseline_refresh import refresher_for

        with refresher_for(
            self._project, work,
            baseline_cache_dir=self._baseline_cache_dir, on_event=self._on_event,
        ) as refresh:
            if work.stage is Stage.TEST:
                from .deterministic_test import DeterministicTestRunner

                result = DeterministicTestRunner(
                    self._project, on_event=self._on_event
                ).dispatch(work, refresh)
            else:
                from .deterministic_deliver import DeterministicDeliverRunner

                if refresh is not None:
                    refresh.refresh_lint()
                result = DeterministicDeliverRunner(self._project).dispatch(work)
            if refresh is None:
                return result
            return result.model_copy(update={"baseline_refresh": refresh.result()})

    def _allocate_ports(self, work: WorkItem) -> tuple[int, int] | None:
        """Reserve this task's contiguous port block (#5), returning ``(base, count)`` or
        None. No-op + None when the project doesn't opt in (``project_needs_ports``), the
        range is exhausted, or anything raises — port allocation must never break intake."""
        if not project_needs_ports(self._project):
            return None
        try:
            reg = registry_for_project(self._project)
            base = reg.allocate(work.run_id, work.task_id, pid=os.getpid())
        except Exception:  # noqa: BLE001 - allocation is best-effort; never fail setup
            return None
        return (base, reg.block_size) if base is not None else None

    def _git_setup(
        self, work: WorkItem, ports: tuple[int, int] | None = None
    ) -> tuple[dict, dict | None, tuple[dict[str, object], ...]]:
        # #42: discover the project repo from an EXPLICIT path the project supplies
        # (``ProjectConfig.repo_root`` — optional, duck-typed), not process CWD. The
        # documented fallback is "." (process CWD) so existing callers that run the
        # orchestrator from the product repo root keep working unchanged.
        base = str(getattr(self._project, "repo_root", None) or ".")
        top = _git(base, "rev-parse", "--show-toplevel")
        if top.returncode != 0:
            raise _SetupError("not inside a git repository")
        # #592: what setup found goes into one list as it goes, so a FAILED intake reports it
        # too. That is when a stale base or a leftover branch matters most.
        found: list[dict[str, object]] = []
        try:
            return self._provision(Path(top.stdout.strip()), work, ports, found)
        except Exception as exc:
            raise _SetupError(
                str(exc), notices=(*found, *getattr(exc, "notices", ()))
            ) from exc

    def _provision(
        self,
        repo_root: Path,
        work: WorkItem,
        ports: tuple[int, int] | None,
        found: list[dict[str, object]],
    ) -> tuple[dict, dict | None, tuple[dict[str, object], ...]]:
        """The built-in git setup. Appends to ``found`` what it learns before the install."""
        start = self._resolve_start(repo_root, found)
        safe = _ref_safe(work.task_id.lstrip("#"))
        branch = f"task/{safe}"
        worktree = repo_root / ".worktrees" / safe
        created = self._ensure_worktree(repo_root, worktree, branch, start, found)

        # #385: read the worktree's uncommitted state FIRST — before the dep merges below
        # and before install — so neither this run's own writes nor install artifacts are
        # mistaken for work an inherited (dead-run) worktree was already carrying.
        inherited, inherited_notices = _inherited_changes(worktree)
        found.extend(inherited_notices)

        # #216: compose each COMPLETED DAG dependency's branch into this worktree BEFORE
        # install/baseline, so a dependent's per-PR gate runs against the sibling's shared
        # type/signature change instead of pre-dep trunk. Idempotent (an already-merged
        # branch is a no-op), so retry/worktree-reuse is safe. A conflict aborts and raises
        # (a setup FAILURE) rather than passing a half-composed tree.
        composed_deps = self._compose_dep_branches(worktree, work)

        # #643: does this branch already hold the task's own commits from an earlier attempt?
        carried = self._carried_work(worktree, branch, composed_deps, start)

        # Best-effort dependency install (never fatal — a later stage's `uv run`/`npm`
        # re-syncs; a broken install shouldn't block worktree readiness). #63: skip it
        # when this worktree already holds a successful install of the same lockfiles.
        # A newly created worktree is fresh-provisioned: declared artifacts are discarded and
        # the install forced, so a stale directory attached with BOTH a copied environment and
        # a copied install marker cannot skip its way past the lockfile-hash cache (#381).
        try:
            install_note, install_meta, origin_notices = self._install_and_verify(
                worktree, fresh_provisioning=created
            )
        except _SetupError as exc:  # these warnings are most wanted on a FAILED intake
            reused = (carried.notice(carried.fork_point),) if carried else ()
            exc.notices = reused + exc.notices
            raise

        checkpoint = _tag_head(str(worktree), work.checkpoint_tag) if work.checkpoint_tag else None

        # ACTUALLY capture the test baseline (ADR-035 parity): run the project's unit
        # tests at base and record the pre-existing failures, so the TEST stage can
        # separate regressions-you-introduced from inherited red — deterministically,
        # not by model judgment. baseline_captured is honest: True only when the test
        # command really ran to completion here.
        # #5: capture the baseline with the task's port block exported, so a suite that boots
        # a server binds this task's ports even at the intake baseline run.
        port_env = port_env_for(self._project, *ports) if ports else None
        if carried is None:
            # #216: base_sha is read AFTER the dep merges so the TEST stage's
            # base_sha..worktree diff isolates the dependent's OWN change, not the composed
            # dependency code. Nothing else is on the branch, so the worktree IS the base.
            head = _git(str(worktree), "rev-parse", "HEAD")
            baseline = self._capture_baseline(worktree, port_env, work=work)
            lint_fields, lint_notices = self._capture_lint_baseline(
                worktree, inherited, task_id=work.task_id
            )
            measured = _BaseMeasurement(
                head.stdout.strip() if head.returncode == 0 else "",
                baseline, lint_fields, lint_notices,
            )
            reused_notices: tuple[dict[str, object], ...] = ()
            origin_note = "isolated worktree"
        else:
            measured = self._measure_below_carried(repo_root, work, carried, port_env)
            reused_notices = (carried.notice(measured.base_sha, measured.problem),)
            origin_note = (
                "reused branch" if carried.commits is None
                else f"reused branch carrying {len(carried.commits)} earlier commit(s)"
            )
        baseline = measured.baseline
        notices = (*found, *reused_notices, *origin_notices, *measured.notices)
        start_note = (
            f" ({start.label})" if measured.base_sha == start.sha
            else f" (base: {start.label} at {start.sha[:12]})"
        )
        dep_note = (
            f"; composed deps: {', '.join(composed_deps)}" if composed_deps else ""
        )
        out = {
            "branch": branch,
            "worktree": str(worktree),
            # The fork point: trunk plus any #216 dep-branch merges, before any of the task's
            # own work. On a fresh branch that is the worktree HEAD; on a reused one it is
            # below the commits the branch already carried (#643). The deterministic TEST
            # runner diffs base_sha..worktree to classify the change (#41 docs-only
            # detection) and to isolate the dependent's OWN diff from composed dep code.
            # Empty when it could not be read.
            "base_sha": measured.base_sha,
            "baseline_captured": baseline["captured"],
            "baseline_failures": baseline["failures"],
            # #607: failed at base but passed on one re-run — unreliable, not known-broken.
            "baseline_flaky": baseline["flaky"],
            # #216: the dep branches actually merged into this worktree (audit trail).
            "composed_deps": composed_deps,
            "baseline": (
                f"{origin_note} off {measured.base_sha[:12] or '?'}{start_note}{dep_note}; "
                f"install: {install_note}; "
                f"tests: {baseline['note']}"
            ),
            **_baseline_provenance(baseline),  # #553: set only when the result was reused
            **measured.lint_fields,  # #591: what lint/typecheck already report at base
            **install_meta,  # #63: install_skipped / install_reason / install_lockfiles
            # #385: what the worktree already held before this run touched it.
            **inherited,
        }
        return out, checkpoint, notices

    def _resolve_start(
        self, repo_root: Path, found: list[dict[str, object]]
    ) -> _StartPoint:
        """Pick the commit a new task branch starts from (#592).

        The remote's base branch, fetched first: a checkout whose local trunk is behind would
        otherwise start every task on old code. Without a remote base it is the checkout's
        ``HEAD``. Appends a notice when the fetch failed, and when the checkout has commits
        the remote base lacks, because the task will not contain them."""
        ref = self._base_ref
        if ref is None:
            base = fetch_base(str(repo_root), project_base_branch(self._project))
            if base.problem:
                found.append({
                    "notice": "setup_base_not_fetched",
                    "base_ref": base.ref or "HEAD",
                    "base_sha": base.sha or "",
                    "reason": base.problem,
                    "detail": f"the task starts from {base.ref or 'the checkout HEAD'}, which "
                              f"may be out of date: {base.problem}",
                })
            if base.ref and base.sha:
                self._report_local_commits(repo_root, base.ref, base.sha, found)
                return _StartPoint(base.ref, base.sha)
            ref = "HEAD"
        sha, why = _git_read(repo_root, "rev-parse", "--verify", f"{ref}^{{commit}}")
        if sha is None:
            raise _SetupError(f"could not resolve the base {ref}: {why}")
        return _StartPoint("local HEAD" if ref == "HEAD" else ref, sha)

    @staticmethod
    def _report_local_commits(
        repo_root: Path, ref: str, sha: str, found: list[dict[str, object]]
    ) -> None:
        """Say how many of the checkout's commits are not in the remote base."""
        ahead, _ = _git_read(repo_root, "rev-list", "--count", "HEAD", "--not", sha)
        if ahead is not None and ahead != "0":
            found.append({
                "notice": "setup_local_commits_excluded",
                "base_ref": ref,
                "base_sha": sha,
                "count": int(ahead),
                "detail": f"the checkout's HEAD has {ahead} commit(s) that {ref} does not; the "
                          "task starts without them",
            })

    def _carried_work(
        self, worktree: Path, branch: str, composed_deps: list[str], start: _StartPoint
    ) -> _CarriedWork | None:
        """The commits ``branch`` already holds beyond trunk and its dependencies (#643), or
        None for a branch that holds none (fresh, or a retry that never committed).

        Decided by commits, not by whether the worktree was just created: attaching a new
        worktree to an existing branch is a reuse too. Merge commits are ignored, because a
        dependency merge is setup's own. Trunk is the pinned commit a fresh branch is created
        from, so a fresh branch never looks reused (#592)."""
        head, _ = _git_read(worktree, "rev-parse", "HEAD")
        trunk = start.sha
        log, why = _git_read(
            worktree, "log", "--no-merges", "--format=%H %s", "HEAD",
            "--not", trunk, *composed_deps, "--",
        )
        if log is None:
            return _CarriedWork(branch, head or "", "", None, why)
        commits = tuple(line[:_MAX_COMMIT_LINE] for line in log.splitlines() if line.strip())
        if not commits:
            return None
        fork_point, why = _git_read(worktree, "merge-base", trunk, "HEAD")
        return _CarriedWork(branch, head or "", fork_point or "", commits, why)

    def _measure_below_carried(
        self,
        repo_root: Path,
        work: WorkItem,
        carried: _CarriedWork,
        port_env: dict[str, str] | None,
    ) -> _BaseMeasurement:
        """``base_sha`` and both baselines for a reused branch, taken in a scratch checkout
        of its fork point so the task's own earlier commits are not part of the base (#643).

        The task's dependencies are merged into the scratch checkout as well, and its HEAD is
        the base: the fork point alone is below the dependency code, which would put that code
        back into ``base_sha..HEAD`` (#216). That merge commit stays readable after the
        checkout is gone, because worktrees share one object store and git keeps unreachable
        objects for two weeks.

        Never fails intake and never measures the carried code instead: when the scratch
        checkout cannot be used, the baselines are recorded as not captured, with the reason."""
        if not carried.fork_point:
            return self._unmeasured("", f"fork point unreadable: {carried.problem}")
        base_sha = carried.fork_point
        problem = ""
        notices: tuple[dict[str, object], ...] = ()
        try:
            with scratch_checkout(repo_root, base_sha, prefix="sous-intake-base-") as scratch:
                try:
                    self._compose_dep_branches(scratch, work)
                except _SetupError as exc:
                    # The task branch may hold a resolution made by hand. An earlier dep may
                    # already be merged here, so go back to the fork point itself.
                    problem = f"dependencies not included in the base: {exc}"
                    reset = _git(str(scratch), "reset", "--hard", base_sha)
                    if reset.returncode != 0:
                        raise _SetupError(
                            f"git reset failed: {reset.stderr.strip()[:200]}"
                        ) from exc
                else:
                    composed, why = _git_read(scratch, "rev-parse", "HEAD")
                    if composed is None:
                        raise _SetupError(why)
                    base_sha = composed
                inherited, notices = self._install_scratch(scratch)
                baseline = self._capture_baseline(scratch, port_env, work=work)
                lint_fields, lint_notices = self._capture_lint_baseline(
                    scratch, inherited, task_id=work.task_id
                )
        except SuiteSlotCancelled:
            raise  # the driver stopped: end the stage, do not record a missing baseline
        except Exception as exc:  # noqa: BLE001 - a missing baseline must not fail setup
            reason = f"scratch checkout of the base unusable: {exc}"
            missed = self._unmeasured(
                base_sha, f"{problem}; {reason}" if problem else reason
            )
            missed.notices = notices + getattr(exc, "notices", ()) + missed.notices
            return missed
        return _BaseMeasurement(base_sha, baseline, lint_fields, notices + lint_notices, problem)

    def _install_scratch(
        self, scratch: Path
    ) -> tuple[dict[str, object], tuple[dict[str, object], ...]]:
        """Install into a scratch checkout, refusing one that cannot give a true baseline.
        Returns ``(its uncommitted state before the install, notices)``."""
        inherited, _ = _inherited_changes(scratch)
        install_note, _, notices = self._install_and_verify(scratch, fresh_provisioning=True)
        if install_note.startswith(("rc=", "error")):
            raise _SetupError(f"install failed ({install_note})", notices=notices)
        return inherited, notices

    def _unmeasured(self, base_sha: str, reason: str) -> _BaseMeasurement:
        """A base whose baselines could not be captured: empty, and saying why."""
        return _BaseMeasurement(
            base_sha,
            {"captured": False, "failures": [], "flaky": [],
             "note": f"baseline not captured ({reason})"},
            {"baseline_lint": [], "baseline_lint_note": f"not captured: {reason}"},
            tuple(_lint_not_captured(leg, reason) for leg, _ in self._lint_legs()),
            reason,
        )

    def _install_and_verify(
        self, worktree: Path, *, fresh_provisioning: bool = False
    ) -> tuple[str, dict, tuple[dict[str, object], ...]]:
        """Install dependencies and fail closed unless their declared origins are local.

        A freshly provisioned workspace can never legitimately arrive carrying a declared
        environment, so its artifacts are discarded and the install forced WITHOUT consulting
        the probes. Probe declaration is optional by contract (an absent hook is a trusted
        skip), which would otherwise let a copied ``.venv`` survive into an installer like
        ``uv sync`` that preserves stale launchers — the original false green (#381).

        For a reused workspace the probes remain the discriminator: an existing environment is
        checked before the installer runs, so a copied one is removed early enough, while a
        trusted same-worktree environment keeps the ordinary lockfile cache path. The
        post-install probe is unconditional because installation itself can change the
        resolved toolchain.
        """
        declared_paths = fresh_install_paths(self._project)
        environment_present = any(
            (worktree.joinpath(*relative.parts).exists()
             or worktree.joinpath(*relative.parts).is_symlink())
            for relative in declared_paths
        )
        notices: tuple[dict[str, object], ...] = ()
        force = False
        if fresh_provisioning and declared_paths:
            # Unconditional: forcing costs one install, while trusting an unverifiable
            # inherited environment costs a false green in the check meant to prevent one.
            if environment_present:
                notices += (environment_reset_notice(worktree, "freshly provisioned worktree"),)
            remove_fresh_install_paths(worktree, self._project)
            force = True
        elif environment_present:
            inherited = verify_worktree_origin(self._project, worktree)
            if not inherited.trusted:
                notices = inherited.notices
                remove_fresh_install_paths(worktree, self._project)
                force = True

        install_note, install_meta = self._install(worktree, force=force)
        origin = verify_worktree_origin(self._project, worktree)
        notices += origin.notices
        if not origin.trusted:
            raise _SetupError(
                "worktree toolchain origin could not be verified; refusing baseline tests",
                notices=notices,
            )
        return install_note, install_meta, notices

    def _install(self, worktree: Path, *, force: bool = False) -> tuple[str, dict]:
        """Run (or skip) the project's dependency install, keyed per-worktree on the
        lockfile hash (#63). Returns a short human note plus the honest structured-output
        fields (``install_skipped`` / ``install_reason`` / ``install_lockfiles``) so the
        decision is visible in the intake log and events — never silent."""
        names = install_cache.project_lockfiles(self._project)
        present = install_cache.discover(worktree, names)
        digest = install_cache.compute_hash(present)
        lockfiles = [p.name for p in present]
        marker = self._install_marker(worktree)
        if not force and install_cache.should_skip(marker, digest):
            return "skipped (lockfile-hash-match)", {
                "install_skipped": True,
                "install_reason": "lockfile-hash-match",
                "install_lockfiles": lockfiles,
            }
        # Full install. Any doubt lands here; record WHY for the audit trail.
        note = self._run_project(self._project.install_cmd, worktree)
        success = note == "ok"
        if install_cache.cache_disabled():
            reason = "cache-disabled"
        elif digest is None:
            reason = "no-lockfiles"
        elif not success:
            reason = "install-failed"
        else:
            reason = "installed"
        # Only cache when there is a lockfile basis AND somewhere to record it. Persist the
        # outcome (success flag included) so a subsequent FAILED install correctly forces a
        # reinstall next time rather than skipping on a stale success.
        if digest is not None and marker is not None:
            install_cache.save_marker(marker, digest=digest, lockfiles=lockfiles, success=success)
        return note, {
            "install_skipped": False,
            "install_reason": reason,
            "install_lockfiles": lockfiles,
        }

    def _install_marker(self, worktree: Path) -> Path | None:
        """The per-worktree cache marker path (inside this worktree's private git dir), or
        None when it can't be resolved (a non-git worktree => never cache => always install)."""
        if not worktree.is_dir():
            return None
        gd = _git(str(worktree), "rev-parse", "--absolute-git-dir")
        if gd.returncode != 0 or not gd.stdout.strip():
            return None
        return Path(gd.stdout.strip()) / install_cache.MARKER_NAME

    def _capture_baseline(
        self,
        worktree: Path,
        port_env: dict[str, str] | None = None,
        *,
        work: WorkItem,
    ) -> dict:
        """Run ``test_unit_cmd`` at base and classify the failures (via the project's
        classifier when present). Never fatal: a missing/no-op command, a timeout, or an
        unrunnable suite yields ``captured: False`` with the reason in the note — an
        HONEST miss, never a fabricated baseline. ``port_env`` (#5) is merged over the
        process env so the baseline run uses the task's port block.

        #553: with a run cache dir and a clean git worktree, the result is shared per
        (tree, argv, lockfile) key across the run's tasks — see ``baseline_cache``. A reused
        result says so in its note and carries ``reused_from``/``tree``, so it never reads
        like a fresh run."""
        getter = getattr(self._project, "test_unit_cmd", None)
        try:
            argv = getter() if callable(getter) else None
        except Exception:  # noqa: BLE001 - a project command surface must never fail setup
            argv = None
        if not argv or argv == ["true"]:  # the no-op sentinel
            return {"captured": False, "failures": [], "flaky": [],
                    "note": "n/a (no unit-test command)"}
        keyed = (
            baseline_cache.compute_key(worktree, argv, self._project)
            if self._baseline_cache_dir is not None
            else None
        )
        if keyed is None or self._baseline_cache_dir is None:
            return self._run_baseline(worktree, argv, port_env, SlotUser.of(work))
        key, tree = keyed
        result, provenance = baseline_cache.cached_or_run(
            self._baseline_cache_dir, key, tree=tree, task_id=work.task_id,
            run_fn=lambda: self._run_baseline(worktree, argv, port_env, SlotUser.of(work)),
        )
        if provenance is None:
            return result
        source, src_tree = provenance["source_task"], provenance["tree"]
        return {
            **result,
            "failures": list(result["failures"]),
            # #607: an entry stored before the flaky split has no ``flaky`` key.
            "flaky": list(result.get("flaky") or []),
            "note": f"reused from {source} at tree {src_tree[:12]} ({result['note']})",
            "reused_from": source,
            "tree": src_tree,
        }

    def _run_baseline(
        self,
        worktree: Path,
        argv: list[str],
        port_env: dict[str, str] | None,
        user: SlotUser = SlotUser(),  # noqa: B008 - frozen, so a shared default is safe
    ) -> dict:
        """Actually run the suite and classify the outcome (the uncached capture).

        The run is capped at the project's ``test_timeout_s`` (default 900 s, #642), the
        same cap the TEST stage uses; a timeout yields ``captured: False`` naming the cap.
        It holds a machine test slot (#593), and the cap starts once it does. The cache's key
        lock is taken first, so a task that reuses a baseline never waits for a slot.

        #607: a red base with at most ``_MAX_BASELINE_RERUN`` parsed failures re-runs just
        those tests once (``_rerun_baseline``). Ones that pass move to ``flaky``, and
        ``failures`` keeps only the ones that failed twice. This runs inside the cache's
        ``run_fn``, so the stored result carries the split and every sharer inherits it."""
        env = {**os.environ, **port_env} if port_env else None
        # #642: the same cap the TEST stage uses, so a project that raised it for a slow
        # suite does not lose its baseline to the old hardcoded 900 s.
        from .deterministic_test import resolve_test_timeout

        timeout_s, _ = resolve_test_timeout(self._project)
        limit, _ = resolve_suite_limit(self._project)  # TEST reports an unusable declaration
        try:
            with suite_slot(limit, user, command="baseline", on_event=self._on_event):
                proc = subprocess.run(  # noqa: S603
                    argv, cwd=worktree, capture_output=True, text=True, timeout=timeout_s,
                    env=env,
                )
        except subprocess.TimeoutExpired:
            return {"captured": False, "failures": [], "flaky": [],
                    "note": f"baseline run timed out ({timeout_s}s)"}
        except (OSError, subprocess.SubprocessError) as exc:
            return {"captured": False, "failures": [], "flaky": [],
                    "note": f"baseline run error ({type(exc).__name__})"}
        if proc.returncode == 0:
            return {"captured": True, "failures": [], "flaky": [], "note": "green at base"}
        failures = self._classify_baseline(f"{proc.stdout}\n{proc.stderr}")
        note = (
            f"RED at base (rc={proc.returncode}): {len(failures)} known-failing test(s)"
            if failures
            else f"RED at base (rc={proc.returncode}); {UNPARSED_BASELINE} — "
                 f"regression diff unavailable"
        )
        flaky: list[str] = []
        if failures:
            flaky, rerun_note = self._rerun_baseline(argv, failures, worktree, env, timeout_s)
            failures = [f for f in failures if f not in flaky]
            note += f"; {rerun_note}"
        return {"captured": True, "failures": failures[:40], "flaky": flaky, "note": note}

    def _rerun_baseline(
        self,
        argv: list[str],
        failed: list[str],
        worktree: Path,
        env: dict[str, str] | None,
        timeout_s: int,
    ) -> tuple[list[str], str]:
        """Re-run the base failures once; return ``(flaky ids, note)`` (#607).

        Only the failed ids are re-run, via ``test_unit_cmd(failed)``. An adapter that does
        not narrow (same argv as the no-arg call), or more than ``_MAX_BASELINE_RERUN``
        failures, means no re-run: repeating the whole suite at INTAKE would double its cost.

        Conservative, so a broken test is never relabelled flaky on weak evidence. Exit 0
        clears every id. A non-zero exit clears the ids it did not report, but only when it
        parsed at least one failure and all of them are among ``failed``. Anything else (a
        timeout, a run error, nothing parsed, an id outside ``failed`` such as a collection
        error) is inconclusive and moves nothing."""
        if len(failed) > _MAX_BASELINE_RERUN:
            return [], f"not re-run (more than {_MAX_BASELINE_RERUN} failures)"
        unit = getattr(self._project, "test_unit_cmd", None)
        try:
            narrowed = list(unit(list(failed))) if callable(unit) else None
        except Exception:  # noqa: BLE001 - a project command surface must never fail setup
            narrowed = None
        if not narrowed or narrowed == ["true"] or narrowed == list(argv):
            return [], "not re-run (the unit command does not narrow to test ids)"
        try:
            proc = subprocess.run(  # noqa: S603
                narrowed, cwd=worktree, capture_output=True, text=True,
                timeout=timeout_s, env=env,
            )
        except subprocess.TimeoutExpired:
            return [], f"re-run inconclusive (timed out after {timeout_s}s)"
        except (OSError, subprocess.SubprocessError) as exc:
            return [], f"re-run inconclusive (run error {type(exc).__name__})"
        if proc.returncode == 0:
            flaky = list(failed)
        else:
            again = set(self._classify_baseline(f"{proc.stdout}\n{proc.stderr}"))
            if not again or not again <= set(failed):
                return [], f"re-run inconclusive (rc={proc.returncode})"
            flaky = [f for f in failed if f not in again]
        if not flaky:
            return [], "all failed again on re-run"
        return flaky, f"{len(flaky)} passed on re-run (flaky): {', '.join(flaky)}"

    def _capture_lint_baseline(
        self, worktree: Path, inherited: dict[str, object], *, task_id: str
    ) -> tuple[dict[str, object], tuple[dict[str, object], ...]]:
        """Record what the declared lint/typecheck legs already report at base (#591), so
        REVIEW can block only on what the task added. Returns ``(output fields, notices)``.

        Never fatal and never fabricated. A leg that times out, errors, or is red with output
        that cannot be read contributes nothing and raises a notice, so its findings at REVIEW
        read as new and block as they always did. A worktree not verifiably clean at intake is
        skipped outright: a dead run's lint error must not be recorded as pre-existing."""
        if inherited.get("inherited_changes_count") != 0:
            return {"baseline_lint": [],
                    "baseline_lint_note": "skipped: worktree not verifiably clean at intake"}, ()
        entries: list[str] = []
        notes: list[str] = []
        notices: list[dict[str, object]] = []
        for leg, argv in self._lint_legs():
            result = self._lint_leg_baseline(worktree, argv, task_id)
            notes.append(f"{leg}: {result['note']}")
            if result["captured"]:
                entries.extend(result["failures"])
            else:
                notices.append(_lint_not_captured(leg, result["note"]))
        fields: dict[str, object] = {
            "baseline_lint": entries,
            "baseline_lint_note": "; ".join(notes) or "n/a (no lint or typecheck command)",
        }
        return fields, tuple(notices)

    def _lint_legs(self) -> list[tuple[str, list[str]]]:
        """The ``(leg, argv)`` pairs the project declares, without the no-op sentinel."""
        legs: list[tuple[str, list[str]]] = []
        for leg, method in _LINT_BASELINE_LEGS:
            getter = getattr(self._project, method, None)
            try:
                argv = getter() if callable(getter) else None
            except Exception:  # noqa: BLE001 - a project command surface must never fail setup
                argv = None
            if argv and argv != ["true"]:
                legs.append((leg, argv))
        return legs

    def _lint_leg_baseline(self, worktree: Path, argv: list[str], task_id: str) -> dict:
        """One leg's result, shared across same-tree tasks the way the test baseline is (#553):
        a batch on one machine should not run mypy N times over identical code."""
        keyed = (
            baseline_cache.compute_key(worktree, argv, self._project)
            if self._baseline_cache_dir is not None
            else None
        )
        if keyed is None or self._baseline_cache_dir is None:
            return self._run_lint_leg(worktree, argv)
        key, tree = keyed
        result, provenance = baseline_cache.cached_or_run(
            self._baseline_cache_dir, key, tree=tree, task_id=task_id,
            run_fn=lambda: self._run_lint_leg(worktree, argv),
        )
        if provenance is None:
            return result
        return {**result, "note": f"reused from {provenance['source_task']} ({result['note']})"}

    @staticmethod
    def _run_lint_leg(worktree: Path, argv: list[str]) -> dict:
        """Actually run one leg and read its findings (the uncached capture)."""
        try:
            proc = subprocess.run(  # noqa: S603
                argv, cwd=worktree, capture_output=True, text=True,
                timeout=_LINT_BASELINE_TIMEOUT_S,
            )
        except Exception as exc:  # noqa: BLE001 - a lint baseline must never fail setup
            return {"captured": False, "failures": [], "note": f"error ({type(exc).__name__})"}
        if proc.returncode == 0:
            return {"captured": True, "failures": [], "note": "green at base"}
        found = fingerprints(f"{proc.stdout}\n{proc.stderr}", str(worktree))
        if found is None:
            return {"captured": False, "failures": [],
                    "note": f"rc={proc.returncode} with output that could not be read"}
        return {"captured": True, "failures": found,
                "note": f"{len(found)} finding(s) already at base"}

    def _classify_baseline(self, test_output: str) -> list[str]:
        """Failing-test ids from raw output via the project classifier (best-effort)."""
        classifier = getattr(self._project, "classifier", None)
        if classifier is None:
            return []
        try:
            return [f.test for f in classifier.classify(test_output) if f.test != "<infra>"]
        except Exception:  # noqa: BLE001 - classification must never fail setup
            return []

    def _ensure_worktree(
        self,
        repo_root: Path,
        worktree: Path,
        branch: str,
        start: _StartPoint,
        found: list[dict[str, object]],
    ) -> bool:
        """Create the worktree+branch, or reuse an existing one (retry idempotency). Returns
        whether the worktree was created.

        A branch left over from an earlier run is kept when it holds unmerged commits. One
        that is already part of the base (merged, or never committed to) has nothing to keep,
        so it is brought up to the base (#592). No branch is ever deleted here."""
        # A worktree directory deleted by hand stays registered, and git then refuses to check
        # its branch out anywhere else.
        _git(str(repo_root), "worktree", "prune")
        exists = worktree.exists()
        tip, _ = _git_read(
            repo_root, "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}^{{commit}}"
        )
        merged = tip is not None and self._contains(repo_root, start.sha, tip)
        if tip is not None:
            holder = self._checked_out_at(repo_root, worktree, branch)
            if holder and not merged:
                raise _SetupError(
                    f"{branch} has commits that are not in {start.label} and is checked out at "
                    f"{holder}; remove that worktree or switch it to another branch"
                )
            if holder:
                self._move_aside(repo_root, branch, tip, holder, start, found)
                tip, merged = None, False
        if exists:
            # A new branch starts at the worktree's own HEAD, so commits made there without a
            # branch are kept; _move_up then takes it to the base when there are none.
            co = _git(str(worktree), "checkout", *(() if tip is not None else ("-b",)), branch)
            if co.returncode != 0:
                raise _SetupError(f"could not check out {branch} in existing worktree: "
                                  f"{co.stderr.strip()[:200]}")
            self._move_up(worktree, branch, start, found)
            return False
        worktree.parent.mkdir(parents=True, exist_ok=True)
        if tip is not None and not merged:
            args = [str(worktree), branch]
        else:  # -B moves the merged branch to the base
            args = ["-B" if merged else "-b", branch, str(worktree), start.sha]
        add = _git(str(repo_root), "worktree", "add", *args)
        if add.returncode != 0:
            raise _SetupError(
                f"git worktree add failed for {branch}: {add.stderr.strip()[:200]}"
            )
        if merged and tip is not None and tip != start.sha:
            found.append(self._leftover_notice("moved_up", branch, tip, start))
        return True

    @staticmethod
    def _contains(cwd: Path, newer: str, older: str) -> bool:
        """Whether ``newer`` contains ``older``. Unknown counts as no, which keeps the branch
        as it is."""
        return _git_read(cwd, "merge-base", "--is-ancestor", older, newer)[0] is not None

    @staticmethod
    def _checked_out_at(repo_root: Path, worktree: Path, branch: str) -> str:
        """The path of another checkout that has ``branch`` checked out, or ``""``."""
        listing, _ = _git_read(repo_root, "worktree", "list", "--porcelain")
        path = ""
        for line in (listing or "").splitlines():
            if line.startswith("worktree "):
                path = line.removeprefix("worktree ")
            elif (line == f"branch refs/heads/{branch}"
                  and Path(path).resolve() != worktree.resolve()):
                return path
        return ""

    @staticmethod
    def _leftover_notice(
        action: str, branch: str, tip: str, start: _StartPoint, **extra: str
    ) -> dict[str, object]:
        """The engine's event for a leftover task branch that the base already contains."""
        what = {
            "moved_up": "was moved up to it",
            "moved_aside": f"was renamed to {extra.get('renamed_to')} because it is checked "
                           f"out at {extra.get('checked_out_at')}; a new {branch} starts at "
                           "the base",
            "left_behind": "was left where it is, so the task starts on older code: "
                           f"{extra.get('reason')}",
        }[action]
        return {
            "notice": "setup_leftover_branch", "action": action, "branch": branch,
            "old_tip": tip, "base_ref": start.label, "base_sha": start.sha, **extra,
            "detail": f"{branch} already existed at {tip[:12]}, which {start.label} "
                      f"({start.sha[:12]}) contains; it {what}",
        }

    def _move_aside(
        self,
        repo_root: Path,
        branch: str,
        tip: str,
        holder: str,
        start: _StartPoint,
        found: list[dict[str, object]],
    ) -> None:
        """Rename a merged branch another checkout is using, so its name is free. That
        checkout stays on the same commit, under the new name."""
        stem = f"{branch}-merged-{tip[:8]}"
        renamed, n = stem, 1
        while _git_read(
            repo_root, "rev-parse", "--verify", "--quiet", f"refs/heads/{renamed}"
        )[0] is not None:
            n += 1
            renamed = f"{stem}-{n}"
        move = _git(str(repo_root), "branch", "-m", branch, renamed)
        if move.returncode != 0:
            raise _SetupError(
                f"could not rename {branch}, checked out at {holder}: {move.stderr.strip()[:200]}"
            )
        found.append(self._leftover_notice(
            "moved_aside", branch, tip, start, renamed_to=renamed, checked_out_at=holder
        ))

    def _move_up(
        self, worktree: Path, branch: str, start: _StartPoint, found: list[dict[str, object]]
    ) -> None:
        """Fast-forward a reused worktree whose branch the base already contains. A worktree
        with uncommitted changes is not touched (#385), and the notice says it is behind."""
        tip, _ = _git_read(worktree, "rev-parse", "HEAD")
        if tip is None or tip == start.sha or not self._contains(worktree, start.sha, tip):
            return
        status, why = _git_read(worktree, "status", "--porcelain")
        if status:
            why = "the worktree has uncommitted changes"
        elif status is not None:
            _, why = _git_read(worktree, "merge", "--ff-only", start.sha)
        if why:
            found.append(self._leftover_notice("left_behind", branch, tip, start, reason=why))
        else:
            found.append(self._leftover_notice("moved_up", branch, tip, start))

    def _compose_dep_branches(self, worktree: Path, work: WorkItem) -> list[str]:
        """#216: merge every ``dep_branches`` entry (the engine-resolved branch names of
        this task's COMPLETED DAG dependencies) into the worktree so the dependent builds
        ON its dependencies' code, not the run base. Returns the branches actually merged,
        in order.

        Idempotent: an already-merged branch produces ``Already up to date`` (rc 0) and is
        a no-op, so a retry or a reused worktree re-runs safely. A merge CONFLICT is fatal —
        ``git merge --abort`` restores the tree and we raise ``_SetupError`` naming the
        conflicting dep so the failure surfaces as a setup FAILURE, never a silent
        half-composed pass. No dep_branches (single-task run / no deps) => ``[]`` no-op."""
        dep_branches = (work.context or {}).get("dep_branches") or []
        composed: list[str] = []
        for dep_branch in dep_branches:
            if not isinstance(dep_branch, str) or not dep_branch:
                continue
            merge = _git(str(worktree), "merge", "--no-edit", dep_branch)
            if merge.returncode != 0:
                # Roll the tree back to a clean state before failing so a subsequent retry
                # starts from an unmerged worktree, then surface the conflict loudly.
                _git(str(worktree), "merge", "--abort")
                detail = (merge.stdout + merge.stderr).strip()[:200]
                raise _SetupError(
                    f"merge conflict composing dependency branch {dep_branch!r} "
                    f"into worktree (#216): {detail}"
                )
            composed.append(dep_branch)
        return composed

    @staticmethod
    def _run_project(cmd_fn: Callable[[], list[str]], cwd: Path) -> str:
        """Run a project command (install) best-effort; return a short status note."""
        try:
            argv = cmd_fn()
        except Exception:  # noqa: BLE001 - a project command surface must never fail setup
            return "skipped (no command)"
        if not argv or argv == ["true"]:  # the no-op sentinel
            return "n/a"
        try:
            proc = subprocess.run(argv, cwd=cwd, capture_output=True, text=True, timeout=600)  # noqa: S603
        except (OSError, subprocess.SubprocessError) as exc:
            return f"error ({type(exc).__name__})"
        return "ok" if proc.returncode == 0 else f"rc={proc.returncode}"
