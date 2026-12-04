"""The engine: ties the deterministic modules into the supervisor's operations.

CRITICAL INVARIANT: the engine NEVER calls a model. ``next_work`` emits a WorkItem;
the supervisor dispatches it on the execution lane; ``record`` ingests the returned
StageResult (cost ledger + status). Every model call therefore produces a ledger
row keyed by its actual lane — an unattributed call is structurally impossible
(closes as-built D6).
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import math
import os
import re
import socket
import subprocess
import tempfile
import time
import uuid
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path
from typing import Literal, NamedTuple, cast

from .alerting import (
    NOTIFY_RUN_FINALIZED,
    NOTIFY_TASK_BLOCKED,
    NOTIFY_TASK_COMPLETED,
    NOTIFY_TASK_FAILED,
    release_commands,
)
from .base_sync import CONFLICT as BASE_SYNC_CONFLICT
from .base_sync import SYNCED as BASE_SYNC_SYNCED
from .base_sync import (
    BaseSyncOutcome,
    base_branch_name,
    is_ancestor,
    project_base_branch,
    sync_base,
)
from .benchmark_gate import (
    DEFAULT_BENCHMARK_TOLERANCE,
    Metric,
    compare_benchmarks,
    confirmed_regressions,
    format_metric_rows,
    format_regression,
    parse_benchmark_output,
    unconfirmed_detail,
)
from .capacity import DEFAULT_CAPACITY, CapacityPolicy, DispatchBand
from .commit_attribution import scan_commits
from .cost_ledger import CostLedger, cost_mismatch, estimated_share
from .cost_policy import BUDGET_SOFT_FRACTION, DEFAULT_COST_ROUTER, CostRouter
from .cut_work import filing_order, issue_body
from .dag import Dag, DagError
from .decomposition import (
    ChildTaskPlan,
    DecompositionError,
    leaf_ids,
    parse_subtasks,
    topological_order,
)
from .driver_log import liveness_from_log
from .errors import (
    CapacityExhausted,
    ContractError,
    NoRunnerError,
    RunExistsError,
    StaleResultError,
    StatusNotFoundError,
    SupervisorParkDeferred,
)
from .file_contention import (
    MODE_APPEND,
    MODE_REWRITE,
    ClaimDeclaration,
    ClaimEntry,
    ContentionPlan,
    Deferral,
    ParallelSafeGlobs,
    describe,
    infer_claims_from_text,
    normalize_parallel_safe_globs,
    plan_deferrals,
    relax_claims,
    summarize_contention,
)
from .fix_cycle import FixCycle, read_fix_cycle, resolve_test_file_globs
from .gitcmd import run_git
from .host_identity import is_this_machine, machine_id
from .host_slots import (
    EV_WAIT_STARTED,
    SlotUser,
    latest_slot_events,
    resolve_suite_limit,
    suite_slot,
)
from .learnings_kb import (
    append_amendments,
    harvest_from_task,
    harvest_process_retrospective,
    is_capacity_notice,
    is_merge_conflict_log,
    outcome_amendments,
    recall_learnings,
    resolve_kb_path,
)
from .learnings_kb import (
    append_learnings as append_kb_learnings,
)
from .learnings_kb import (
    read_entries as read_kb_entries,
)
from .learnings_kb import (
    tokenize as _kb_tokenize,
)
from .meta_authoring import (
    append_filing,
    evidence_watermark,
    new_evidence,
    proposal_body,
    proposal_filing_guard,
    proposal_title,
    proposal_update_body,
    recurring_proposals,
    withheld_clusters,
)
from .model_table import (
    DEFAULT_MODEL_TABLE,
    ENGINE_MODEL,
    ModelTable,
    provider_for_model,
    resolve_model_alias,
)
from .non_code import classify_non_code, resolve_non_code_globs
from .notification_facts import (
    cost_rollup,
    issue_facts,
    pr_facts,
    review_facts,
    run_counts,
    run_duration_s,
    stage_facts,
)
from .policy_gate import apply_lint_baseline, bench_unreachable, hook_accepts_changed_files
from .port_registry import (
    port_env_for,
    project_needs_ports,
    registry_for_project,
)
from .ports.execution import Registry, default_registry
from .ports.project import ProjectConfig, TaskSource
from .pr_notes import find_pr_ask, resolve_ask_pattern
from .project_loader import normalize_project_ref
from .render import (
    filed_cut_work,
    format_review_issue,
    no_change_summary,
    render_completion_note,
    render_cost_report,
    render_cost_summary,
    render_no_change_note,
    render_progress,
    render_rejection_note,
    render_retrospective,
    render_stage,
    render_task_index,
    suggestion_title,
    unfiled_cut_work,
    unfiled_findings,
)
from .retrospective import build_retrospective
from .retry import CircuitBreaker, error_signature
from .review_workflow import issue_fingerprint, synthesize
from .routing import DEFAULT_ROUTER, Router, engine_lane_required
from .runs_layout import shared_root_for
from .schemas.enums import (
    DEPENDENCY_SATISFIED_STATES,
    LANE_DETERMINISTIC_STAGES,
    LANE_STAGES,
    SUPPORTED_WORK_VERSIONS,
    TERMINAL_RUN_STATES,
    TERMINAL_TASK_STATES,
    Effort,
    ExecutionLane,
    ExecutionMode,
    FailureKind,
    ImplementationBudget,
    ModelId,
    PermissionPosture,
    Provider,
    QualityTier,
    ResultStatus,
    ReviewBudget,
    RunState,
    Stage,
    StageStatus,
    TaskState,
    effort_below,
    resolve_effort,
    with_optimize,
)
from .schemas.status import (
    BaselineRefreshRequest,
    CarriedReviewFiling,
    Learning,
    PolicyGateReceipt,
    ReviewFixup,
    Run,
    RunDriver,
    Task,
    TaskRef,
)
from .schemas.work import (
    LanePolicy,
    LaneUsed,
    Metered,
    ReviewPlan,
    StageResult,
    TokenUsage,
    ToolPolicy,
    WorkItem,
)
from .self_mutation import read_pass_additions
from .spec_refresh import diff_summary as spec_diff_summary
from .spec_refresh import fingerprint as spec_fingerprint
from .stages import STAGE_SPECS, DiffStat, render_prompt, render_review_plan
from .state_machine import (
    CLAIM_CHECKED_STAGES,
    OPTIMIZE_REVERT_KEY,
    apply_result,
    asks_self_mutation,
    begin_stage,
    deliver_base_mismatch,
    deliver_push_mismatch,
    empty_range_reason,
    is_done,
    keep_open_violation,
    next_stage,
    no_test_surface,
    off_branch_reason,
    policy_gate_stage,
    pr_not_opened,
    prompt_context,
    proving_mutation_count,
    remote_branch_sha,
    render_learnings,
    reopen_failed_task,
    reset_for_fix_cycle,
    resolve_learnings,
    resume_point,
    review_proof_gate,
    self_mutation_report,
    stage_claims,
    surviving_mutant_disposition,
    unchecked_named_survivors,
    unjudged_tests_notice,
)
from .status_store import StatusStore
from .stream_probe import (
    attempt_stream_paths,
    probe_current_stream,
    prompt_filename,
    prompt_relpath,
    review_progress_digest,
)
from .supervisor_context import DEFAULT_MIN_REMAINING_PCT, SupervisorContext
from .test_selection import changed_files as test_changed_files
from .test_selection import committed_files, select_tests


def _now() -> str:
    return datetime.now(UTC).isoformat()


def _session_resumable_by(stage: Stage, session_stage: Stage | None) -> bool:
    """Whether a dispatch of ``stage`` may resume a session minted by ``session_stage`` (#542).

    Every stage chains the task's session except REVIEW, which resumes only a session REVIEW
    itself produced (a warm retry of its own failed attempt). Resuming the implementer's
    conversation would hand the reviewer the author's reasoning, which is exactly what an
    independent review exists to avoid. ``None`` (an untagged, pre-#542 ref) is not REVIEW's."""
    return stage is not Stage.REVIEW or session_stage is Stage.REVIEW


class _PolicyGateRun(NamedTuple):
    """What the project's policy gate reported before REVIEW, not yet compared with the lint
    baseline (#688). ``clean`` is whether ``sha`` was all there was in the worktree."""

    findings: list[dict]
    sha: str
    clean: bool


def _split_policy_findings(findings: list[dict]) -> tuple[list[dict], list[dict]]:
    """``(blocking review issues, advisory findings)``. A policy gate is a hard gate, so a
    blocking finding defaults to critical and can never convergence-auto-approve."""
    blocking = [
        {"severity": "critical",
         **{k: v for k, v in f.items() if k not in ("blocking", "disposition")}}
        for f in findings if f.get("blocking", True)
    ]
    return blocking, [f for f in findings if not f.get("blocking", True)]


def _attempt_learning(result: StageResult, text: str) -> Learning:
    """A learning about the attempt ``result`` reports, retired once that stage succeeds (#666)."""
    return Learning(
        kind="failed_attempt", stage=result.stage, attempt=result.attempt, text=text
    )


def _elapsed_s(started_at: str | None) -> float | None:
    """Wall-clock seconds since an ISO stage-start stamp, for a cost-ledger row an
    operator path synthesizes for a dispatch that never reported back (``abandon``,
    ``retire --force``). ``None`` when the stamp is absent or unparsable — an unknown
    duration must read as unknown, never as 0.0."""
    if not started_at:
        return None
    try:
        return max(
            0.0,
            (datetime.now(UTC) - datetime.fromisoformat(started_at)).total_seconds(),
        )
    except ValueError:
        return None


_CHILD_PIPELINES: dict[QualityTier, tuple[Stage, ...]] = {
    QualityTier.FULL: (
        Stage.INTAKE,
        Stage.IMPLEMENT,
        Stage.SIMPLIFY,
        Stage.TEST,
        Stage.DELIVER,
        Stage.REVIEW,
    ),
    QualityTier.LIGHT: (
        Stage.INTAKE,
        Stage.IMPLEMENT,
        Stage.TEST,
        Stage.DELIVER,
        Stage.REVIEW,
    ),
    QualityTier.NONE: (
        Stage.INTAKE,
        Stage.IMPLEMENT,
        Stage.TEST,
        Stage.DELIVER,
    ),
}
_IMPLEMENT_TIMEOUTS: dict[ImplementationBudget, int] = {
    ImplementationBudget.STANDARD: 1800,
    ImplementationBudget.SHORT: 900,
    ImplementationBudget.LONG: 3600,
}


def implement_timeout_s(
    budget: ImplementationBudget | None, *, spec_timeout_s: int, project_default_s: int | None
) -> int:
    """The IMPLEMENT wall-clock limit for a task's ``implementation_budget`` (#615).

    ``short`` is always 15 minutes. ``standard`` (and no budget at all) is the project's
    declared default, else the stage spec's. ``long`` is 60 minutes, or the project default
    when that is already longer, so asking for more time can never shorten the limit."""
    base = project_default_s if project_default_s is not None else spec_timeout_s
    if budget is ImplementationBudget.SHORT:
        return _IMPLEMENT_TIMEOUTS[ImplementationBudget.SHORT]
    if budget is ImplementationBudget.LONG:
        return max(_IMPLEMENT_TIMEOUTS[ImplementationBudget.LONG], base)
    return base


# #624: REVIEW's long limit, and the diff size (lines added + deleted, from the engine's own
# ``git diff --numstat``) at which an unpinned task is reviewed on it. prediction#1365's
# 4,579-line change timed out twice at 10 minutes while still doing real work.
_REVIEW_LONG_TIMEOUT_S = 1800
_REVIEW_LONG_DIFF_LINES = 1500
# The ceiling on ``Task.review_progress`` (#624): it rides every later REVIEW prompt, so a
# second timeout's digest pushes the oldest text out rather than growing the prompt.
_REVIEW_PROGRESS_MAX_CHARS = 16000


def review_timeout_s(
    budget: ReviewBudget | None,
    *,
    spec_timeout_s: int,
    project_default_s: int | None,
    diff_lines: int | None,
) -> tuple[int, str]:
    """The REVIEW wall-clock limit for a task (#624), and why it is that.

    ``standard`` (pinned) is the project's declared default, else the stage spec's, and
    turns diff-size scaling off. ``long`` is 30 minutes, or the project default when that is
    already longer, so asking for more time never shortens the limit. With no budget, a
    diff of at least ``_REVIEW_LONG_DIFF_LINES`` changed lines gets the long limit; an
    unmeasured diff (``None``) gets the default. The reason is one of ``spec_default``,
    ``project_default``, ``budget_long`` or ``diff_size``."""
    base = project_default_s if project_default_s is not None else spec_timeout_s
    base_reason = "project_default" if project_default_s is not None else "spec_default"
    long_s = max(_REVIEW_LONG_TIMEOUT_S, base)
    if budget is ReviewBudget.LONG:
        return long_s, "budget_long"
    if budget is None and diff_lines is not None and diff_lines >= _REVIEW_LONG_DIFF_LINES:
        return long_s, "diff_size"
    return base, base_reason


def _hash_preview(value: str | None) -> str | None:
    """Short, comparable rendering of a content_hash for an audit event / error text (#311).

    Keeps the leading bytes AND the length: the failure this exists for is a TRUNCATED
    digest (a 16-char preview pasted where the 64-char hash belongs), which a prefix alone
    would render identical to the real one. ``None`` (no lease) stays ``None``."""
    if value is None:
        return None
    return f"{value[:12]}...(len {len(value)})"


# The ``_lease_mismatch`` reasons that mean the result's dispatch is no longer the task's
# outstanding one, as opposed to a garbled answer to a dispatch that still is (#594).
_STALE_RESULT_REASONS = frozenset({"no_dispatch_outstanding", "work_item_id_mismatch"})


def _lease_error(mismatch: tuple[str, str]) -> ContractError:
    """The exception ``record`` raises for a ``_lease_mismatch`` rejection."""
    reason, message = mismatch
    return (StaleResultError if reason in _STALE_RESULT_REASONS else ContractError)(message)


# Cap on the completion-note prose folded into a ``task_completed`` alert payload (#359).
# The payload is appended verbatim to events.jsonl and handed to a sink that may put it in an
# email body, so an unbounded note would bloat both. Generous enough that a normal note (a
# few hundred lines of markdown at most) passes through whole.
NOTIFY_NOTE_MAX_CHARS = 8000


def _bounded(text: str | None, limit: int) -> str | None:
    """Truncate ``text`` to ``limit`` characters, SAYING SO in the text itself when it cuts
    (the "never silent" convention — a reader must never mistake a truncated note for the
    whole one). ``None`` stays ``None``."""
    if text is None or len(text) <= limit:
        return text
    return text[:limit] + f"\n\n… [truncated at {limit} chars — full note in the run log]"


def _in_future(iso: str | None, *, now: datetime | None = None) -> bool:
    """Is an ISO timestamp still ahead of now? Unparsable/absent => False (never
    let a corrupt cooldown stamp park a task forever)."""
    if not iso:
        return False
    try:
        current = now if now is not None else datetime.now(UTC)
        return datetime.fromisoformat(iso) > current
    except ValueError:
        return False


def _not_before(later: str | None, earlier: str | None) -> bool:
    """Is ``later`` at or after ``earlier``? Absent or unparsable stamps => False."""
    if not later or not earlier:
        return False
    try:
        return datetime.fromisoformat(later) >= datetime.fromisoformat(earlier)
    except (TypeError, ValueError):
        return False


def _claim_modes(task: Task, paths: Sequence[str]) -> dict[str, str]:
    """The declared edit mode for each of ``paths``, for a contention event payload (#426).

    Written out in FULL — every path gets an explicit ``append``/``rewrite`` — rather than
    mirroring the doc's sparse storage. An event is read later, by a human or by
    ``events_audit``, with no access to the defaulting rule; a missing key there would be
    ambiguous between "rewrite" and "this log predates modes", and telling those two apart
    is exactly what the audit needs to do.
    """
    return {path: task.scope_file_modes.get(path, MODE_REWRITE) for path in paths}


def _keep_issue_open_event(run_id: str, task_id: str, label: str | None, *, ts: str) -> dict:
    """The receipt that a task keeps its issue open (#613), naming what set it: the label that
    matched, or nothing because someone chose it explicitly."""
    return {"ts": ts, "type": "keep_issue_open_set", "run_id": run_id, "task_id": task_id,
            "source": "explicit" if label is None else "label", "label": label}


class _InferredClaims(NamedTuple):
    """Claims guessed from issue text (#428) after the adapter's parallel-safe globs ran
    (#628): the declaration to store, the paths moved to ``append``, and any rejected globs."""

    declaration: ClaimDeclaration
    relaxed: list[dict[str, object]]
    globs_rejected: list[dict[str, object]]


def _claims_relaxed_events(
    run_id: str, task_id: str, relaxed: Sequence[Mapping[str, object]],
    *, stage: str | None, source: str, ts: str,
) -> list[dict]:
    """One ``file_claim_mode_relaxed`` per path an adapter glob moved to ``append`` (#628),
    so a later merge conflict on that path can be traced to the move. Not warning-grade: on
    a project that declares the globs, this is the normal case."""
    return [
        {"ts": ts, "type": "file_claim_mode_relaxed", "run_id": run_id,
         "task_id": task_id, "stage": stage, "source": source, **notice}
        for notice in relaxed
    ]


def _parallel_safe_rejected_events(
    run_id: str, task_id: str, rejected: Sequence[Mapping[str, object]],
    *, stage: str | None, ts: str,
) -> list[dict]:
    """One warning-grade event per unusable ``parallel_safe_paths`` entry (#628): an adapter
    whose relaxation silently did nothing would read like a project that never asked for it."""
    return [
        {"ts": ts, "type": "parallel_safe_paths_rejected", "level": "warning", "run_id": run_id,
         "task_id": task_id, "stage": stage, **notice}
        for notice in rejected
    ]


def _claims_inferred_events(
    run_id: str, task_id: str, inferred: _InferredClaims, *, ts: str
) -> list[dict]:
    """The receipt for claims GUESSED from a SCOPE-less task's issue text (#428).

    Emitted even when the guess is empty: "looked and the text names no file" and "never
    looked" must not read alike, and only the first one means the task is ungated on
    purpose. A path the guess had to drop is evented the same way a SCOPE-declared one is,
    with ``stage`` None and ``source`` saying where the path came from; so is a path the
    adapter's parallel-safe globs moved to ``append`` (#628).
    """
    declaration = inferred.declaration
    events: list[dict] = [{
        "ts": ts, "type": "file_claims_inferred", "run_id": run_id, "task_id": task_id,
        "source": "issue_text", "files": list(declaration.claims),
        "modes": {path: declaration.modes.get(path, MODE_REWRITE) for path in declaration.claims},
    }]
    events.extend(
        {"ts": ts, "type": "scope_file_claim_dropped", "run_id": run_id, "task_id": task_id,
         "stage": None, "source": "issue_text", **notice}
        for notice in declaration.notices
    )
    events.extend(_claims_relaxed_events(
        run_id, task_id, inferred.relaxed, stage=None, source="issue_text", ts=ts,
    ))
    events.extend(_parallel_safe_rejected_events(
        run_id, task_id, inferred.globs_rejected, stage=None, ts=ts,
    ))
    return events


def _validated_budget(value: float | None, *, field: str, run_id: str) -> float | None:
    """Contract-check an explicit USD budget: ``None`` (no cap) or a finite amount > 0.

    A zero/negative/NaN/inf budget is a caller error, not a policy. It used to be stored
    verbatim and then divided by in the soft-warning branch of ``_budget_hard_stop``,
    so ``budget_usd=0`` crashed the first dispatch with ZeroDivisionError and a negative
    cap parked the run instantly (#274). Rejected at the write boundary instead, so no
    Run doc ever carries an unusable cap."""
    if value is None:
        return None
    if not math.isfinite(value) or value <= 0:
        raise ContractError(
            f"{field} must be a finite USD amount > 0, got {value!r} for run {run_id}"
        )
    return float(value)


# Bounded output tail for the trunk gate (#229): a failing verification command can spew
# thousands of lines, but the event/issue only needs the last few for the operator to see
# what broke. Truncation is never silent — the caller marks a trimmed tail as such.
_TRUNK_GATE_TAIL_LINES = 40
# The unit suite's key in ``Engine._project_commands``. IMPLEMENT's denial reads the same joined
# string the prompt shows the model, so the two cannot name different commands (#626).
_UNIT_SUITE_LABEL = "test (unit)"

# Bound the post-commit attribution scan (#322). A stage produces a handful of commits; a
# three-figure range means the anchor was wrong (a stale checkpoint, a rebased branch), and
# walking it would turn a cheap audit into an unbounded git read. Truncation is never silent
# — the scan event carries ``capped``.
_ATTRIBUTION_SCAN_COMMIT_CAP = 50

# How many changed paths an OPTIMIZE non-code skip names on its event and stage record; the
# full count always travels alongside, so a long docs sweep stays bounded but never lies.
_NON_CODE_FILES_CAP = 50

# #631: how many mutations ``implement_self_mutation_recorded`` names per result group.
_SELF_MUTATIONS_SHOWN = 20


class _SkipRaced(Exception):  # noqa: N818 - private control-flow signal, not an error
    """A stage skip's locked re-check saw the stage move; abort without writing."""


# Per-run wall-clock bound for ONE benchmark leg of the OPTIMIZE gate (#520); the gate runs
# two, or four when the first pair measured slower (#665). The benchmark is the PROJECT's, not the stage's, so this is sized to a slow project
# benchmark rather than to the (shorter) OPTIMIZE stage timeout, and it matches the scaffolded
# REVIEW benchmark gate's bound so one argv is not given two budgets. A leg that runs past it
# is a red leg: at the anchor that leaves the pass unverified (kept); at the stage's commit,
# after a green anchor run, it reads as the pass having broken the benchmark (reverted) —
# either way record() is never wedged.
_BENCHMARK_TIMEOUT_S = 1800

# #665: how many file paths an OPTIMIZE gate event lists. The count is always exact.
_OPTIMIZE_FILES_CAP = 100
# The revert note is folded into the context, which cuts a string at 2000 characters. These keep
# it under that, with whatever is left out counted rather than cut mid-sentence.
_REVERT_NOTE_ITEM_CHARS = 250
_REVERT_NOTE_METRIC_CHARS = 700
_REVERT_NOTE_FILE_CHARS = 600

# #500: the DELIVER push check's one network round trip. Bounded well under GIT_TIMEOUT_S so a
# hung or credential-prompting remote reads as "unverified" quickly instead of stalling
# record(); GIT_TERMINAL_PROMPT=0 makes a prompting remote fail fast rather than hang.
_DELIVER_LS_REMOTE_TIMEOUT_S = 30

# #590: reported commits checked per stage result. Each costs two local git calls, and a stage
# makes a handful; past the cap the rest are evented as unchecked.
_CLAIMED_SHA_CAP = 20

# The veto an OPTIMIZE result gets when the gate decided NOT to keep its commit but could not
# confirm the commit is off the worktree's HEAD (#520 review). Dropping the checkpoint alone
# does not undo a commit: nothing between here and DELIVER re-checks HEAD against
# ``last_checkpoint``, so an unreverted commit would ride into the PR as checked work. A
# FAILURE is the honest report — it also puts the stage on the retry path, whose dispatch
# resets the worktree to the last-good checkpoint before re-running it. Stable (it feeds
# ``error_signature`` and the breaker's identical-failure streak): enrich the detail, not this.
_OPTIMIZE_UNREVERTED_VETO = (
    "optimize benchmark gate: the pass measured slower or broke the benchmark and its commit "
    "could not be removed from the worktree, so the change must not ride forward"
)

# The keep-side twin: the gate tried to move the tree to measure the anchor, the move failed,
# and it could not confirm the stage's commit is still what is checked out. The verdict says
# "kept", so a tree sitting anywhere else would hand TEST/DELIVER something the verdict does
# not describe. Stable, for the same error_signature reason as above.
_OPTIMIZE_UNRESTORED_VETO = (
    "optimize benchmark gate: a failed measurement reset left the worktree off the stage's "
    "commit and it could not be restored"
)

# #564: why a confirmed revert happened, in the words later stages read. A pass whose commit broke
# a benchmark that was green at the anchor stays reverted (the pass itself broke the measurement);
# a benchmark already broken at the anchor never reaches this note, because it keeps the commit.
_OPTIMIZE_REVERT_CAUSE_RESTORE_FAILED = (
    "git could not restore the commit after the benchmark's baseline run, so the worktree stayed "
    "at the earlier commit and the benchmark never finished judging the pass"
)
_OPTIMIZE_REVERT_CAUSES = {
    "failed": "the benchmark ran at the earlier commit but could not run or be read at this "
              "commit, so the pass broke the measurement",
}


def _bounded_list(items: list[str], max_chars: int, *, total: int | None = None) -> str:
    """``items`` joined until ``max_chars``, then "and N more" for the rest. ``total`` is the
    real count when ``items`` is itself already capped."""
    shown: list[str] = []
    used = 0
    for item in items:
        if len(item) > _REVERT_NOTE_ITEM_CHARS:
            item = item[:_REVERT_NOTE_ITEM_CHARS - 1] + "…"
        if shown and used + len(item) > max_chars:
            break
        shown.append(item)
        used += len(item) + 2
    left = (len(items) if total is None else total) - len(shown)
    return ", ".join(shown) + (f" and {left} more" if left > 0 else "")


def _optimize_revert_note(block: dict) -> str | None:
    """The ``optimize_reverted`` context line for a gate verdict, or None if it kept the commit.

    Reads ``block['reverted']``, which is the gate's CONFIRMED answer, so the note never claims a
    revert that did not happen. It names each metric that got slower with both readings, and the
    files the commit changed (#665), so a later stage can judge the revert and see what else
    went with it."""
    if block.get("reverted") is not True:
        return None
    if block.get("reason") == "head_restore_failed":
        cause = _OPTIMIZE_REVERT_CAUSE_RESTORE_FAILED
    elif metrics := block.get("regressed_metrics"):
        cause = "metric slower: " + _bounded_list(
            [format_regression(row) for row in metrics], _REVERT_NOTE_METRIC_CHARS
        )
    else:
        cause = _OPTIMIZE_REVERT_CAUSES.get(
            str(block.get("status")), "the benchmark gate rejected it"
        )
    anchor, head = str(block.get("anchor"))[:12], str(block.get("head"))[:12]
    if (files := block.get("reverted_files")) is None:
        changed = "The files it changed could not be read"
    else:
        count = block.get("reverted_files_count", len(files))
        changed = f"It changed {count} file(s)"
        if files:
            changed += f": {_bounded_list(files, _REVERT_NOTE_FILE_CHARS, total=count)}"
    return (
        f"the engine reverted OPTIMIZE commit {head} back to {anchor}: {cause}. That commit is "
        "not on this branch, so do not describe its changes as part of this work. "
        f"{changed}. See what was removed with `git diff {anchor} {head}`."
    )


def _capped_files(files: list[str], key: str) -> dict[str, object]:
    """A file list as bounded event fields: the paths, the exact count, and whether it was cut."""
    return {key: files[:_OPTIMIZE_FILES_CAP], f"{key}_count": len(files),
            f"{key}_truncated": len(files) > _OPTIMIZE_FILES_CAP}


@dataclass(frozen=True)
class _BenchmarkPair:
    """One before/after measurement of an OPTIMIZE commit. ``before``/``after`` are both set only
    when ``reason`` is empty; otherwise ``reason`` and ``detail`` say why there is nothing to
    compare, and ``before_ok`` whether the anchor run was green and readable."""

    legs: list[dict]
    before: dict[str, Metric] = field(default_factory=dict)
    after: dict[str, Metric] = field(default_factory=dict)
    reason: str = ""
    detail: str = ""
    before_ok: bool = False


def _tail(text: str, n_lines: int = _TRUNK_GATE_TAIL_LINES) -> tuple[str, bool]:
    """The last ``n_lines`` of ``text`` plus whether anything was dropped, so a
    truncated tail can be flagged (never-silent) rather than passed off as the whole."""
    lines = (text or "").splitlines()
    if len(lines) <= n_lines:
        return "\n".join(lines), False
    return "\n".join(lines[-n_lines:]), True


def _benchmark_leg_summary(phase: str, leg: dict) -> dict:
    """One benchmark run, without its raw stdout — the audit needs what it exited with and
    the tail a human would read, not a megabyte of timing lines in events.jsonl."""
    return {
        "phase": phase, "argv": leg["argv"], "rc": leg["rc"],
        "output_tail": leg["output_tail"], "truncated": leg["truncated"],
    }


def _pid_alive(pid: int) -> bool:
    """Is ``pid`` a live process on THIS host? (#313 — the driver-liveness sensor.)

    Deliberately fails SAFE (True) on anything it cannot answer: an EPERM signal-0 means
    the pid exists under another uid, and an unexpected OSError says nothing about
    death. A wrong "dead" would let a second driver steal a live driver's dispatch lease
    and double-dispatch the same stage; a wrong "alive" only leaves an orphan for the
    operator to resolve loudly. Mirrors ``port_registry._pid_alive``'s convention.
    """
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except OSError:
        return True
    return True


# Default liveness window for `abandon` (#82): a mid-dispatch abandon is refused when the
# task's provider stream grew within this many seconds of now (the dispatch may still be
# alive). Five minutes is comfortably longer than a normal inter-event gap on a live
# headless stream; `force=True` overrides it when the operator knows the process is dead.
DEFAULT_ABANDON_MIN_IDLE_S = 300

# Filing threshold for review evidence-out (#188): a review can surface any number of
# non-blocking findings, but task completion must not become a hydra (one task spawning
# a dozen follow-ups, as batch-queue-1 did). Only findings explicitly dispositioned
# `file` are filed, and only up to this cap per task; absent, empty, or unrecognized
# dispositions, `fixup`/`fix_now`/`drop` findings, and any `file` finding over the cap
# are surfaced in the completion note's "Noted, not filed" section instead, so nothing
# is silently dropped without ballooning the backlog. This is the engine-wide DEFAULT
# (#191): it is overridable at engine-construction / run-create time via
# ``max_filed_followups`` and, more granularly, per task via
# ``add_task(max_filed_followups=...)`` — a micro-pipeline and a full-pipeline have very
# different expected review surfaces.
MAX_FILED_FOLLOWUPS_PER_TASK = 2


# Failure kinds whose committed work is NOT implicated by the failure itself, so any
# commits the attempt made before dying are worth KEEPING for the retry (#59): the model
# ran out of wall-clock (TIMEOUT) or hit a transient provider wall (RATE_LIMITED) — the
# code it committed is unrelated to why the stage failed. An infra-classified failure
# (FailureKind.INFRA — a broken environment, not broken code) is salvageable too and is
# folded in separately (it is a classifier verdict, not a ResultStatus). A plain FAILURE
# — notably a genuine TEST failure — is DELIBERATELY excluded: the committed code may BE
# the defect, so the safe default (reset to the checkpoint) stands.
SALVAGEABLE_FAILURE_STATUSES = frozenset({ResultStatus.TIMEOUT, ResultStatus.RATE_LIMITED})

# #288: the statuses that mean the provider never actually ran the dispatched WorkItem —
# the stage goes back on the wire with its attempt intact. A plan-bearing REVIEW that comes
# back like this is NOT evidence that the runner ignored its plan, so the
# ``review_plan_not_executed`` marker is withheld for them (no crying wolf on a run whose
# retry does execute the panel).
# INVOCATION_ERROR joins them (#375) for the same reason: the CLI rejected the argv before
# running anything, so a plan it never saw cannot be a plan it ignored — even though this
# status, unlike the other two, is terminal rather than re-dispatched.
_PLAN_UNRUN_STATUSES = frozenset({
    ResultStatus.RATE_LIMITED,
    ResultStatus.PROVIDER_UNAVAILABLE,
    ResultStatus.INVOCATION_ERROR,
})

# #546: the review outcomes after which a LATER review replaces this one's output, mapped
# to how many review cycles the outcome itself spent (subtracted to name the superseded
# pass). A fix cycle re-runs implement→…→review; a hold re-dispatches REVIEW once a human
# releases it. Finalize files only from the surviving review, so these carry `file` requests.
_REVIEW_SUPERSEDING_OUTCOMES: dict[str, int] = {
    "review_fixup_cycle": 1,
    "review_rejected_fix_cycle": 1,
    "review_fixup_held": 0,
    "review_rejected_held": 0,
    "review_timed_out_held": 0,
}

# The supervisor park/resume pair (#259). Their crash recovery reads the LAST event drawn
# from this set, so the two types must be listed together: a park that only looked for a
# prior park would treat a settled park→resume pair as an interrupted episode.
_SUPERVISOR_LIFECYCLE_EVENTS = frozenset({"supervisor_parked", "supervisor_resumed"})

# The #378 completion-PR evidence receipts; the latest one per task is its delivery verdict.
_PR_EVIDENCE_EVENTS = frozenset({
    "completion_pr_validated",
    "completion_pr_invalid",
    "completion_pr_unverified",
    "completion_pr_validation_skipped",
})

# Minimum ledger rows a (stage, effort) group needs before its empirical retry/failure
# rate is trusted to move the adaptive downgrade band (#155). Below this, the observation
# is too noisy to act on, so the band falls back to the flat downgrade_threshold (today's
# behavior) — an empty ledger and sparse early runs are unaffected.
ADAPTIVE_BAND_MIN_SAMPLE = 5


def _ref_safe(s: str) -> str:
    """Make an id safe inside a git ref component (tags: design pass §3). Conservative:
    anything outside [word . -] becomes '-', which also rules out the refname-forbidden
    sequences ('..', '@{', '~', '^', ':', '?', '*', '[', space)."""
    return re.sub(r"[^\w.\-]", "-", s) or "x"


def _has_started(task: Task) -> bool:
    """Whether any stage of ``task`` was ever dispatched. Its first dispatch (INTAKE) fixes
    the branch base, so a dependency edge can only take effect before this is true (#678).
    SKIPPED does not count: ``next_stage`` marks every stage outside the pipeline that way."""
    return any(
        rec.status not in (StageStatus.PENDING, StageStatus.SKIPPED) or rec.attempt > 0
        for rec in task.stages.values()
    )


def _since_last_retry(events: list[dict]) -> tuple[list[dict], int]:
    """The events after the latest ``task_retried``, and how many retries the run has had (#698).

    A retry makes the finalize steps that already ran out of date, so their receipts count only
    from here. Keyed on the retry rather than ``run_reopened``: the batch breaker can pause a
    run after it finalized, and a retry of that run re-opens nothing."""
    marks = [i for i, ev in enumerate(events) if ev.get("type") == "task_retried"]
    return (events[marks[-1] + 1:] if marks else events), len(marks)


def _state_before_cascade(task: Task) -> TaskState:
    """The state a cascade-blocked task returns to (#698). It never started, so it was held by
    a human, waiting as a decomposition umbrella, or simply pending."""
    if task.pending_approval_what:
        return TaskState.BLOCKED_ON_HUMAN
    return TaskState.BLOCKED if task.decomposition_children else TaskState.PENDING


def _tests_in_flight(tasks: Iterable[Task]) -> list[str]:
    """The tasks among ``tasks`` holding a dispatch lease on their TEST stage (#642)."""
    return [
        t.task_id for t in tasks
        if t.pending_work_item_id is not None and next_stage(t) is Stage.TEST
    ]


def _hold_tests_for_quiet(live: list[Task], eligible: list[str]) -> list[str]:
    """Drop from ``eligible`` the TEST retries that must wait for a quiet host (#642).

    A task whose last TEST failed only on infra (``Task.test_wait_for_quiet``) waits while
    any live task is running TEST. With none running, only the FIRST such waiter in run
    order is released, so several timed-out suites re-run one at a time instead of
    overloading the host together again. Pure over docs ``dispatchable`` already loaded:
    no store reads and no events (the wait was evented once when it began, and the
    re-dispatch carries ``waited_for_quiet``). A non-waiting task entering TEST is never
    held, so the wait cannot starve the run: once nothing is in flight, a waiter goes."""
    eligible_ids = set(eligible)
    waiting = [
        t.task_id for t in live
        if t.task_id in eligible_ids and t.test_wait_for_quiet and next_stage(t) is Stage.TEST
    ]
    if not waiting:
        return eligible
    held = set(waiting) if _tests_in_flight(live) else set(waiting[1:])
    return [task_id for task_id in eligible if task_id not in held]


def _healthy_file_waits(
    waiting: Mapping[str, Sequence[str]], tasks: Mapping[str, dict], *, stale_after_s: int
) -> set[str]:
    """The tasks in ``waiting`` (task id -> blocker ids) whose same-file wait is healthy (#696).

    A wait does not update the waiter's doc, so its age says nothing; its blockers' does.
    The wait is unhealthy when any blocker is hung: flagged ``stale`` and not itself in a
    healthy wait, or finished more than ``stale_after_s`` ago, because the next dispatch pass
    should have released the waiter. An unknown blocker, or a cycle of waits, is unhealthy
    too: no task in it will ever release the others. Pure over ``status()``'s task blocks.
    """
    def healthy(task_id: str, path: frozenset[str]) -> bool:
        return all(not hung(b, path | {task_id}) for b in waiting[task_id])

    def hung(task_id: str, path: frozenset[str]) -> bool:
        block = tasks.get(task_id)
        if block is None or task_id in path:
            return True
        if TaskState(block["state"]) in TERMINAL_TASK_STATES:
            age_s = block["seconds_since_update"]
            return age_s is None or age_s > stale_after_s
        return block["stale"] and not (task_id in waiting and healthy(task_id, path))

    return {task_id for task_id in waiting if healthy(task_id, frozenset())}


def _load_avg_1m() -> float | None:
    """The host's 1-minute load average, or None where the platform cannot report it."""
    try:
        return round(os.getloadavg()[0], 2)
    except (AttributeError, OSError):
        return None


class Engine:
    """Deterministic orchestration over one run. Single-task flow for Phase 3a
    (the DAG/capacity machinery is wired and tested for the 3b scheduler)."""

    def __init__(
        self,
        store: StatusStore,
        ledger: CostLedger,
        project: ProjectConfig,
        *,
        meta_task_source: TaskSource | None = None,
        model_table: ModelTable = DEFAULT_MODEL_TABLE,
        capacity: CapacityPolicy = DEFAULT_CAPACITY,
        router: Router = DEFAULT_ROUTER,
        cost_router: CostRouter = DEFAULT_COST_ROUTER,
        budget_soft_fraction: float = BUDGET_SOFT_FRACTION,
        registry: Registry | None = None,
        max_attempts: int = 3,
        breaker_threshold: int = 2,
        concurrency_ceiling: int = 1,
        max_review_cycles: int = 2,
        max_rate_limit_waits: int = 4,
        rate_limit_cooldown_s: int = 900,
        max_infra_resets: int = 2,
        max_salvage_keeps: int = 1,
        max_filed_followups: int = MAX_FILED_FOLLOWUPS_PER_TASK,
        progress_throttle_s: float = 60.0,
        use_learnings_kb: bool = True,
    ) -> None:
        # Process-boundary persistence (#206): the tuning knobs below are engine-DEFAULT
        # holders, not durable run config. Every CLI subcommand rebuilds the Engine from
        # these constructor defaults (``cli._engine`` passes only store/ledger/project/
        # router/registry), so a value chosen at run-create time is remembered only inside
        # the process that set it. Any setting consulted at a LATER stage boundary — dispatch,
        # retry, review-gate, filing, completion — MUST therefore be persisted on the Run
        # (or Task) doc and re-read there, NOT relied on from self.*. Today the two run-level
        # settings that cross that boundary do so correctly: ``max_attempts`` is stamped onto
        # Task at add_task (read as ``task.max_attempts``) and ``max_filed_followups`` onto
        # Run/Task (read via load_run at filing time — #196). The retry/gate budgets below
        # (max_review_cycles, max_rate_limit_waits, rate_limit_cooldown_s, max_infra_resets,
        # max_salvage_keeps, breaker_threshold, budget_soft_fraction) are ALSO consulted at
        # record()-time across the boundary — they are safe ONLY because no create_run/CLI
        # override exists yet, so they are always the default. The moment one gains a run-level
        # override it must land on Run first. See the audit:
        # docs/reviews/2026-07-18-run-level-settings-persistence-audit.md.
        self.store = store
        self.ledger = ledger
        self.project = project
        # Meta-authoring changes this engine, irrespective of the product repo being run.
        # Direct embedders must either inject the engine tracker or use a config that exposes
        # a dedicated one. Never fall back to project.task_source: that is precisely the
        # external-product routing bug this seam prevents.
        resolved_meta_source = (
            meta_task_source
            if meta_task_source is not None
            else getattr(project, "engine_task_source", None)
        )
        if resolved_meta_source is None:
            raise TypeError(
                "Engine requires meta_task_source; the run project's task_source is not "
                "a safe engine-tracker fallback"
            )
        self.meta_task_source = resolved_meta_source
        self.models = model_table
        # Single pricing source: the ledger prices with the engine's model table.
        self.ledger.model_table = model_table
        self.capacity = capacity
        self.router = router
        # Cost-aware lane routing (#34): deterministic budget-fraction -> lane-preset map,
        # consulted at add_task when the run enables route_by_cost. Default = the stock
        # band table; a project can inject its own.
        self.cost_router = cost_router
        # Soft budget-warning threshold: fraction of the per-run budget at which the
        # once-only budget_warning notification fires (the hard stop is at 1.0).
        self.budget_soft_fraction = budget_soft_fraction
        # The registry defines which (mode, provider) cells are sanctioned (for the
        # lane audit). Default = interactive×claude (3a/3b).
        self.registry = registry if registry is not None else default_registry()
        self.max_attempts = max_attempts
        self.breaker_threshold = breaker_threshold
        self.concurrency_ceiling = concurrency_ceiling
        # Review gate: how many rejection-triggered fix cycles (re-run implement→…→review
        # with the blocking issues as learnings) before the task parks BLOCKED_ON_HUMAN.
        self.max_review_cycles = max_review_cycles
        # Rate-limit cooldown at the fallback-chain floor: absent a provider-stated reset,
        # wait this long and retry the ORIGINAL model instead of failing the attempt. The
        # guess budget bounds a permanently-limited account; known reset waits are exempt.
        self.max_rate_limit_waits = max_rate_limit_waits
        self.rate_limit_cooldown_s = rate_limit_cooldown_s
        # Infra-failure reset loop (#14): how many times an infra-classified TEST
        # failure may reset the environment and re-run the SAME attempt before it
        # degrades to a normal failure (the old MAX_CONSECUTIVE_INFRA_FAILURES halt).
        self.max_infra_resets = max_infra_resets
        # Salvage cap (#59): how many times the current stage may KEEP its committed work
        # across a salvageable failure before a repeat failure resets fully. 1 = keep once;
        # if the salvaged work didn't unstick the retry, the next salvageable failure
        # discards the pile and starts clean from the checkpoint.
        self.max_salvage_keeps = max_salvage_keeps
        # Review evidence-out filing cap (#188/#191): the engine-wide DEFAULT number of
        # non-blocking findings a task files as follow-up issues. A per-task
        # ``Task.max_filed_followups`` (set via add_task) overrides this; None there falls
        # back here. Validated non-negative at construction.
        if max_filed_followups < 0:
            raise ValueError(f"max_filed_followups must be >= 0, got {max_filed_followups}")
        self.max_filed_followups = max_filed_followups
        # Mid-run progress commentary (#64): don't hammer the GitHub API on rapid stage
        # boundaries — skip a publish if this task's last one was < this many seconds ago.
        # The last-publish stamp is per-PROCESS in-memory (record() is frequent and this is
        # best-effort audit UX, not durable state): a resumed run simply re-publishes, which
        # is harmless given the upsert (one living comment, never spam). Keyed by (run, task).
        self.progress_throttle_s = progress_throttle_s
        self._last_progress_at: dict[tuple[str, str], float] = {}
        # Cross-run learnings KB (#72): harvest a finished task's learnings into a durable,
        # per-project append-only KB, and fold relevant PRIOR learnings back into a fresh
        # task's intake context. Read-only context, low risk, so default ON; an
        # ``ORCHESTRATOR_NO_LEARNINGS_KB=1`` env escape hatch (checked live) disables it.
        self.use_learnings_kb = use_learnings_kb

    # --- run/task setup -------------------------------------------------------
    def create_run(
        self,
        run_id: str,
        lane: ExecutionLane = ExecutionLane.FULL,
        *,
        budget_usd: float | None = None,
        route_by_cost: bool = False,
        route_by_capacity: bool = False,
        cross_provider_fallback: bool = False,
        warm_retry: bool = False,
        progress_comments: bool = False,
        max_filed_followups: int | None = None,
        review_workflow: bool = False,
        project_ref: str | None = None,
        serialize_file_contention: bool = True,
    ) -> Run:
        """Create a run. ``budget_usd`` caps metered spend (soft warning at
        ``budget_soft_fraction``, hard PAUSE at/after the budget — #34; must be a finite
        amount > 0 when given, an unusable cap is rejected here — #274); ``route_by_cost``
        enables cost-aware lane routing for un-pinned tasks; ``route_by_capacity`` enables
        capacity-aware model downgrade of fresh dispatches under high utilization (#12);
        ``cross_provider_fallback`` enables codex→claude fallthrough when the codex provider is
        persistently out (#7 — the flag is the human's blanket consent, so even a :codex-pinned
        task falls through under it); ``warm_retry`` opts a failed attempt's session into being
        REUSED on the retry when the failure was mechanical (#8 — off by design per the
        2026-07-01 design pass §2, so this is the explicit, bounded opt-in); ``progress_comments``
        opts into mid-run progress commentary on the driving issue/PR (#64 — outward-facing, so
        default off). ``max_filed_followups`` (#196) sets a run-wide default cap on filed
        review follow-ups so every task in the run shares a non-default baseline without
        repeating it per add_task; None inherits the engine constructor default.
        ``project_ref`` (#386) records WHICH project adapter this run was created with (the
        ``--project`` spec, directory forms resolved to an absolute path) so a later process
        can re-resolve it from the doc alone — the cross-root dashboard renders each run
        through its own adapter rather than through whichever ``--project`` it was handed.
        ``review_workflow`` (#73) opts REVIEW into the multi-agent find→verify panel on lanes
        that can execute a plan — off by default, and cost/capacity policy can still veto it
        per dispatch. ``serialize_file_contention`` (#377) holds a task at the post-SCOPE
        gate while another live task claims a file it declared — the one setting here that
        defaults ON, because the collision it prevents (#370) costs a remediation cycle
        while its false positives cost only parallelism. The routers are DISTINCT levers
        (USD vs rate-limit headroom vs provider outage vs failed-session reuse).

        Re-initializing an EXISTING run id is refused with ``RunExistsError`` (#280):
        replacing the run doc would orphan the run's task documents (they stay on disk
        while dropping out of ``task_refs``) and erase its dependency graph, state and
        settings. There is deliberately no force/overwrite variant — a new run id is the
        answer, and run logs are the human's to prune. Callers that genuinely want
        create-or-reuse (queue ingestion) call ``create_or_reuse_run``."""
        if max_filed_followups is not None and max_filed_followups < 0:
            raise ContractError(
                f"max_filed_followups must be >= 0, got {max_filed_followups} for run {run_id}"
            )
        budget_usd = _validated_budget(budget_usd, field="budget_usd", run_id=run_id)
        run = Run(
            run_id=run_id, created_at=_now(), updated_at=_now(), lane=lane,
            state=RunState.RUNNING, budget_usd=budget_usd, route_by_cost=route_by_cost,
            route_by_capacity=route_by_capacity,
            cross_provider_fallback=cross_provider_fallback,
            warm_retry=warm_retry,
            progress_comments=progress_comments,
            max_filed_followups=max_filed_followups,
            review_workflow=review_workflow,
            project_ref=normalize_project_ref(project_ref),
            serialize_file_contention=serialize_file_contention,
            run_dir=self._run_dir_value(),
        )
        self.store.create_run_doc(run)
        return run

    def _run_dir_value(self) -> str:
        """The absolute store dir to stamp on a new run doc (#523). Resolved so the path
        survives a later process started from another working directory."""
        try:
            return str(self.store.root.resolve())
        except OSError:  # pragma: no cover - defensive (unresolvable path)
            return str(self.store.root)

    #: The run-level settings ``create_or_reuse_run`` treats as IMMUTABLE — a reuse that
    #: asks for different values is a different run, so it raises instead of silently
    #: handing back a run configured some other way. (``project_ref`` is immutable once
    #: SET; an absent one is adopted rather than refused — see ``create_or_reuse_run``.) Kept in sync with ``create_run``'s
    #: parameters by the #206 persistence guard test.
    _REUSE_IMMUTABLE_SETTINGS = (
        "lane", "budget_usd", "route_by_cost", "route_by_capacity",
        "cross_provider_fallback", "warm_retry", "progress_comments",
        "max_filed_followups", "review_workflow", "project_ref",
        "serialize_file_contention",
    )

    def create_or_reuse_run(
        self,
        run_id: str,
        lane: ExecutionLane = ExecutionLane.FULL,
        *,
        budget_usd: float | None = None,
        route_by_cost: bool = False,
        route_by_capacity: bool = False,
        cross_provider_fallback: bool = False,
        warm_retry: bool = False,
        progress_comments: bool = False,
        max_filed_followups: int | None = None,
        review_workflow: bool = False,
        project_ref: str | None = None,
        serialize_file_contention: bool = True,
    ) -> tuple[Run, bool]:
        """The EXPLICIT idempotent create (#280). Returns ``(run, created)``: the freshly
        created run with ``created=True``, or the already-persisted run with
        ``created=False`` — never a replacement, so an existing run's task refs,
        dependency graph, state and settings survive a repeated ingest.

        Reuse is only idempotent when it asks for the SAME run: the requested immutable
        settings are compared against the persisted ones and a mismatch raises
        ``ContractError`` listing the diffs, rather than handing back a run configured
        differently from what the caller asked for. The one exception is a MISSING
        ``project_ref`` (#386): a run created before that field existed is not disagreeing
        with a caller that now supplies one, so the ref is adopted onto the doc instead of
        refusing the reuse — otherwise upgrading a queue driver would strand every
        in-flight run it re-ingests. A corrupt/unreadable run doc
        propagates as ``StatusStoreError`` — it is never treated as "absent" (#112)."""
        requested: dict[str, object] = dict(
            lane=lane, budget_usd=budget_usd, route_by_cost=route_by_cost,
            route_by_capacity=route_by_capacity,
            cross_provider_fallback=cross_provider_fallback, warm_retry=warm_retry,
            progress_comments=progress_comments,
            max_filed_followups=max_filed_followups, review_workflow=review_workflow,
            # Compared in the PERSISTED spelling: create_run normalizes a directory spec, so
            # a raw request string would read as a mismatch against its own stored form.
            project_ref=normalize_project_ref(project_ref),
            serialize_file_contention=serialize_file_contention,
        )
        try:
            created = self.create_run(
                run_id, lane, budget_usd=budget_usd, route_by_cost=route_by_cost,
                route_by_capacity=route_by_capacity,
                cross_provider_fallback=cross_provider_fallback, warm_retry=warm_retry,
                progress_comments=progress_comments,
                max_filed_followups=max_filed_followups, review_workflow=review_workflow,
                project_ref=project_ref,
                serialize_file_contention=serialize_file_contention,
            )
        except RunExistsError:
            pass
        else:
            return created, True
        # Existing doc — load it (a corrupt doc raises here, as it must) and verify the
        # caller is asking for the run that is actually on disk.
        existing = self.store.load_run(run_id)
        # A run created BEFORE #386 carries no project_ref, so an upgraded caller that now
        # supplies one is not disagreeing with it — it is filling in a blank. Treating that
        # as a mismatch would refuse to resume every in-flight pre-#386 queue run (the drain
        # re-ingests on every restart), so adopt the ref instead of raising, and only compare
        # once the doc actually names an adapter.
        adopt_ref = (
            existing.project_ref is None and requested["project_ref"] is not None
        )
        diffs = [
            f"{name}: requested {requested[name]!r} != persisted {getattr(existing, name)!r}"
            for name in self._REUSE_IMMUTABLE_SETTINGS
            if requested[name] != getattr(existing, name)
            and not (name == "project_ref" and adopt_ref)
        ]
        if diffs:
            raise ContractError(
                f"run {run_id} already exists with different settings; "
                f"refusing to reuse it: {'; '.join(diffs)}"
            )
        if adopt_ref:
            ref = requested["project_ref"]

            def _stamp(run: Run) -> None:
                run.project_ref = ref  # type: ignore[assignment]  # str|None by construction

            return self.store.update_run(run_id, _stamp), False
        return existing, False

    def add_task(
        self,
        run_id: str,
        task_id: str,
        lane: ExecutionLane | None = None,
        *,
        pipeline: tuple[Stage, ...] | list[Stage] | None = None,
        depends_on: list[str] | None = None,
        provider_tag: str | None = None,
        deterministic_stages: tuple[Stage, ...] | list[Stage] | None = None,
        estimate: str | float | None = None,
        model: str | None = None,
        effort: str | None = None,
        agent_role: str | None = None,
        quality_tier: str | QualityTier | None = None,
        implementation_budget: str | ImplementationBudget | None = None,
        review_budget: str | ReviewBudget | None = None,
        max_filed_followups: int | None = None,
        hold_before: Stage | None = None,
        keep_issue_open: bool | None = None,
    ) -> Task:
        """Register a task. ``pipeline`` is the ordered stage list this task runs;
        omitted, it resolves from the lane preset (design pass §1 — a lane is a named
        pipeline, not the sequencing mechanism). ``deterministic_stages`` marks which of
        those stages run on the $0 ENGINE lane in ADDITION to the globally-deterministic
        intake (#33 — a pipeline opting TEST/DELIVER into the shell runners). Omitted, a
        task resolved from a lane preset inherits that preset's default (#68/#541): every
        preset runs TEST deterministically, micro/lite run DELIVER that way too. An empty
        value is an explicit choice of model stages. A project whose adapter sets
        ``model_test_stage`` drops TEST from a preset- or cost-derived default; an explicit
        value always wins over it. An explicit pipeline pin opts out of the preset default.
        ``depends_on``/``provider_tag``
        override the task source's values — the supervisor's way to supply DAG edges
        and per-task provider routing when the source has no analysis step (the old
        ``82:codex`` tag / ralph dependency analysis, human-supplied). ``model`` pins a
        per-task model tier (#84); ``effort`` pins a per-task reasoning effort
        (low/medium/high, #96) that overrides the stage-spec defaults the same way.
        ``agent_role``/``quality_tier``/``implementation_budget`` carry SCOPE-authored
        child controls (#60). The role is resolved through the project adapter; the quality
        tier selects the child's explicit quality pipeline and the budget selects the
        IMPLEMENT timeout (``implement_timeout_s``). The budget is also the per-task pin
        ``add-task --implementation-budget`` / a batch plan pass (#615), which a later
        SCOPE sizing cannot override. ``review_budget`` (#624) pins the REVIEW limit
        (``review_timeout_s``): ``long`` for a change too large to review in the default,
        ``standard`` to turn diff-size scaling off. ``max_filed_followups`` (#191) caps how many
        non-blocking review findings THIS task
        files as follow-up issues, overriding the engine-wide default for a task type whose
        expected review surface differs (a micro fix vs a full feature); None inherits the
        engine default, a negative value is rejected. ``hold_before`` parks the task at a
        human gate before that stage; source tasks carrying the ``meta-authoring`` label
        default to a pre-DELIVER hold. Validation (non-empty, duplicate-free)
        is the Task model's.

        OPTIMIZE (#519) joins the resolved pipeline — preset, cost-routed, or pinned — when
        the project's roster declares an ``optimize`` agent, which is the whole opt-in; a
        ``none`` quality tier declines it like any other quality pass. The decision is baked
        into the persisted ``Task.pipeline`` here, so no later subcommand has to re-derive it
        from an Engine rebuilt from constructor defaults.

        Cost-aware lane routing (#34): when the run enables ``route_by_cost`` AND no
        ``pipeline`` is explicitly pinned, the deterministic ``cost_router`` picks the
        lane preset from the run's remaining budget fraction (refined by ``estimate`` /
        the task's ``size:``/``estimate:`` labels) and prefers $0 deterministic
        TEST/DELIVER — every such decision is emitted as a ``lane_routed`` event (never
        silent). An explicit ``pipeline`` is always honored.

        Registration is atomic and idempotent-on-crash (#278): the run-doc ref write and
        the task-doc write happen under one held task lock (see
        :meth:`StatusStore.with_task_lock`), so a concurrent ``add_task`` for the same
        ``task_id`` blocks rather than racing, and a process crash between the two writes
        leaves a repairable half-registration rather than a duplicate-reject deadend — the
        next call for the same ``task_id`` completes it in place (emitting a
        ``task_registration_repaired`` event) instead of raising. A ref whose document
        exists and matches raises ``ContractError`` ("already added"), as before. See
        :meth:`registered_task_ids` for the corresponding "is this task fully registered"
        check used by re-ingest.

        The resolved ``title``/``body`` are snapshotted onto the Task doc HERE and never
        re-read automatically (#271) — every stage prompt for the rest of the run renders
        from this copy, which is what makes a run reproducible and prompts byte-stable.
        The snapshot's provenance is stamped alongside it (``spec_captured_at``,
        ``spec_source_updated_at`` from ``spec.updated_at`` when the source reports one,
        ``spec_fingerprint``), so a later ``refresh_spec``/``spec_staleness`` call has
        something to compare against and date. See :meth:`refresh_spec` for the sanctioned,
        audited way to move the snapshot mid-run.

        ``keep_issue_open`` says merging this task's PR does not finish its issue (#613):
        DELIVER writes ``Part of #N``, and a PR that would close the issue fails the stage.
        ``None`` follows the project's ``keep_open_labels``; an explicit value wins over them
        and is pinned, so a later label refresh cannot overrule it. A ``True`` result is
        evented as ``keep_issue_open_set``, naming where it came from.

        A task whose resolved pipeline has no SCOPE stage (micro, lite, a decomposition
        child) cannot declare files for the contention gate (#377), so it registers with
        the paths its issue title and body name (#428): ``scope_files`` is filled by
        ``file_contention.infer_claims_from_text``, ``scope_files_inferred`` is set, and a
        ``file_claims_inferred`` receipt is evented (with an empty list when the text names
        no file). A pipeline that has SCOPE gets no guess; its SCOPE result is the only
        source of its claims."""
        spec = self.project.task_source.resolve(task_id)
        if hold_before is None and any(
            str(label).strip().casefold() == "meta-authoring" for label in spec.labels
        ):
            hold_before = Stage.DELIVER
        keep_open_label = None if keep_issue_open is not None else self._keep_open_label(spec.labels)
        keep_open = keep_issue_open if keep_issue_open is not None else keep_open_label is not None
        deps = list(depends_on) if depends_on is not None else list(spec.depends_on)
        tag = provider_tag if provider_tag is not None else spec.provider_tag
        # Per-task model pin (#84): resolve the alias/id, then validate it against the task's
        # provider BEFORE any state is written — a codex-tagged task may only pin a codex id and
        # a claude task only a claude id (a mismatched pin would never dispatch). The task's
        # provider is codex only when tagged so; every other task is claude (the home provider).
        model_pin: str | None = None
        if model is not None:
            model_pin = resolve_model_alias(model)
            pin_provider = provider_for_model(model_pin)
            task_provider = Provider.CODEX if tag == "codex" else Provider.CLAUDE
            if pin_provider is not task_provider:
                raise ContractError(
                    f"model pin {model_pin!r} is a {pin_provider.value} model but task "
                    f"{task_id} is {task_provider.value}-provider "
                    f"(provider_tag={tag!r}) — pin a {task_provider.value} model instead"
                )
        # Per-task effort pin (#96): normalized/validated BEFORE any state is written,
        # exactly like the model pin. Provider-agnostic — every lane translates (or
        # ignores) the same low/medium/high vocabulary, so no provider check is needed.
        effort_pin: Effort | None = None
        if effort is not None:
            effort_pin = resolve_effort(effort)
        resolved_quality = QualityTier(quality_tier) if quality_tier is not None else None
        resolved_budget = (
            ImplementationBudget(implementation_budget)
            if implementation_budget is not None else None
        )
        resolved_review_budget = (
            ReviewBudget(review_budget) if review_budget is not None else None
        )
        # Per-task filing cap (#191): validated BEFORE any state is written, like the pins.
        # None inherits the engine default; a negative cap is nonsensical (a cap of 0 already
        # means "file nothing").
        if max_filed_followups is not None and max_filed_followups < 0:
            raise ContractError(
                f"max_filed_followups must be >= 0, got {max_filed_followups} for task {task_id}"
            )
        run = self.store.load_run(run_id)
        # Cost-aware lane routing (#34): only for an UN-pinned task on a route_by_cost run.
        # An explicit pipeline pin is always honored (never overridden). The decision is
        # deterministic (band table over the remaining budget fraction) and evented below.
        route_reason: dict | None = None
        effective_lane = lane or run.lane
        pipeline_pinned = pipeline is not None
        deterministic_explicit = deterministic_stages is not None
        if pipeline is None and run.route_by_cost:
            est = estimate if estimate is not None else self._estimate_from_labels(spec.labels)
            decision = self.cost_router.route(self._remaining_budget_fraction(run), est)
            effective_lane = decision.lane if lane is None else effective_lane
            pipeline = LANE_STAGES[decision.lane]
            if deterministic_stages is None:
                deterministic_stages = decision.deterministic_stages
            route_reason = decision.reason
        # #68/#541: a task resolved from a lane PRESET (no explicit pipeline pin) adopts that
        # preset's default deterministic stages — TEST on the $0 ENGINE lane everywhere, and
        # DELIVER too on micro/lite. An explicit ``deterministic_stages``
        # (--deterministic-stages) or a cost-routing decision above already set it and wins;
        # an explicit pipeline pin is a bespoke pipeline that states its own deterministic
        # stages, so the preset default does not reach it.
        if deterministic_stages is None and not pipeline_pinned:
            deterministic_stages = LANE_DETERMINISTIC_STAGES.get(effective_lane, ())
        # #541: the project-level opt-in to a model TEST. It only edits a default, so a task
        # that named its stages explicitly keeps them. Baked into the persisted task below, so
        # no later subcommand has to re-read the adapter.
        if (
            not deterministic_explicit
            and deterministic_stages
            and getattr(self.project, "model_test_stage", False) is True
        ):
            deterministic_stages = tuple(s for s in deterministic_stages if s is not Stage.TEST)
        # #519: the optional OPTIMIZE pass, for a project where speed is part of the product.
        # Applied to whatever pipeline is about to be PERSISTED — lane preset, cost-routed
        # preset, or a decomposition child's quality-tier pipeline — so every path picks the
        # stage up from one call site instead of three that can drift. A `none` quality tier
        # is the one exception: that tier means "run no quality pass", and OPTIMIZE is one.
        # The micro and lite presets are the other: they exist to be cheap, so an un-pinned
        # task on either lane never gains the extra paid stage. An explicit pipeline pin
        # still gets it, because a bespoke pipeline is the caller's own statement.
        resolved_pipeline = tuple(pipeline) if pipeline else LANE_STAGES[effective_lane]
        optimize_agent: str | None = None
        cheap_preset = not pipeline_pinned and effective_lane in (
            ExecutionLane.MICRO, ExecutionLane.LITE,
        )
        if resolved_quality is not QualityTier.NONE and not cheap_preset:
            optimize_agent = self._optimize_agent()
            if optimize_agent is not None:
                resolved_pipeline = with_optimize(resolved_pipeline)
        # #428: the contention gate reads claims from an approved SCOPE, so a pipeline with
        # no SCOPE stage would declare nothing and slip past it. Such a task gets a
        # model-free guess from its issue text instead; a pipeline WITH SCOPE is left alone,
        # because its SCOPE fold is the only source of its claims.
        inferred_claims = (
            self._infer_claims(spec.title, spec.body)
            if Stage.SCOPE not in resolved_pipeline else None
        )
        # Register the task ref + dependency edge as a locked read-modify-write so a
        # concurrent add can't lose a ref or graph entry, and reject a duplicate add.
        # Done BEFORE writing the task doc so a duplicate never clobbers an existing
        # task's persisted progress.
        #
        # Registration is recoverable AS A UNIT (#278): a crash between the ref write and
        # the doc write below leaves a ref pointing at a missing document, which no retry
        # could ever repair while an existing ref was a bare duplicate reject. So an
        # existing ref is probed against its document: present-and-matching is the real
        # duplicate (rejected, no clobber), while a missing/mismatched document on a
        # still-PENDING ref is a partial registration this add completes in place.
        #
        # That repair branch is safe ONLY because both writes happen under ONE held task
        # lock (``with_task_lock`` below): the run lock alone is released between them, so
        # two concurrent adds of the same task_id would otherwise BOTH see "ref present,
        # doc absent, ref PENDING" — the crash shape — each take the repair path, and the
        # later doc write would silently clobber the earlier caller's task (differing lane /
        # pins / deps) with no error to either side. Serializing on the task lock makes the
        # loser observe the completed registration and get the duplicate ContractError, so
        # "ref present + doc absent" is a crash signature and never a live race.
        repair_reason: str | None = None

        def _register(r: Run) -> None:
            nonlocal repair_reason
            existing = next((ref for ref in r.task_refs if ref.task_id == task_id), None)
            if existing is None:
                r.task_refs.append(
                    TaskRef(task_id=task_id, status_file=f"status-{run_id}-{task_id}.json")
                )
                r.dependency_graph[task_id] = list(deps)
                return
            # Probe the document. The caller already holds this task's lock (outer) so the
            # read can't land mid-write and no concurrent add can change the answer under
            # us; no lock is taken here (that would block on the one we hold). A
            # corrupt/unreadable doc propagates as StatusStoreError — never absent (#112).
            reason = self._partial_registration_reason(run_id, task_id)
            if reason is None:
                raise ContractError(f"task {task_id} already added to run {run_id}")
            if existing.state is not TaskState.PENDING:
                # The ref records progress the missing doc can no longer back; re-creating a
                # fresh PENDING doc would invent state. Surface it instead of guessing.
                raise ContractError(
                    f"task {task_id} of run {run_id} has a {existing.state.value} ref whose "
                    f"status document is unusable ({reason}) — refusing to re-register it "
                    "over recorded progress"
                )
            # Complete the partial registration in place: no second ref, refreshed edge and
            # canonical status_file, and the doc write below finishes the unit.
            existing.status_file = f"status-{run_id}-{task_id}.json"
            r.dependency_graph[task_id] = list(deps)
            repair_reason = reason

        # ONE transaction boundary for the registration: the task lock spans the ref write
        # and the doc write, so a concurrent add of the same task_id is serialized behind it
        # (see the note above). ``write_task_locked`` writes under the lock we already hold —
        # ``save_task`` would re-take it and deadlock.
        with self.store.with_task_lock(run_id, task_id):
            self.store.update_run(run_id, _register)
            task = Task(
                task_id=task_id,
                run_id=run_id,
                created_at=_now(),
                updated_at=_now(),
                state=TaskState.PENDING,
                title=spec.title,
                body=spec.body,
                labels=[str(label) for label in (getattr(spec, "labels", None) or [])],
                # #271: stamp the snapshot's provenance WITH the snapshot — when it was
                # captured, what the source called its own last-modified time, and the
                # content fingerprint a later staleness check compares against. Written
                # here (not lazily) so every task doc carries an origin for the copy its
                # prompts render from. ``spec.updated_at`` is duck-typed off the TaskSpec
                # so an external adapter pinned to an older contract still registers.
                spec_captured_at=_now(),
                spec_source_updated_at=getattr(spec, "updated_at", None),
                spec_fingerprint=spec_fingerprint(spec.title, spec.body),
                provider_tag=tag,
                agent_role=agent_role,
                quality_tier=resolved_quality,
                implementation_budget=resolved_budget,
                review_budget=resolved_review_budget,
                model_pin=model_pin,
                effort_pin=effort_pin,
                issue_number=spec.issue_number,
                depends_on=deps,
                execution_lane=effective_lane,
                pipeline=resolved_pipeline,
                deterministic_stages=tuple(deterministic_stages or ()),
                hold_before=hold_before,
                keep_issue_open=keep_open,
                keep_issue_open_pinned=keep_issue_open is not None,
                max_attempts=self.max_attempts,
                max_filed_followups=max_filed_followups,
                scope_files=(
                    list(inferred_claims.declaration.claims) if inferred_claims else []
                ),
                scope_file_modes=(
                    dict(inferred_claims.declaration.modes) if inferred_claims else {}
                ),
                scope_files_inferred=inferred_claims is not None,
            )
            self.store.write_task_locked(task)
        if repair_reason is not None:
            # Recovery is never silent (#278): the mutator only reports what it repaired,
            # the engine call site events it — once the doc write above has actually closed
            # the registration.
            self.store.append_event(
                run_id,
                {"ts": _now(), "type": "task_registration_repaired", "run_id": run_id,
                 "task_id": task_id, "reason": repair_reason},
            )
        if keep_open:
            self.store.append_event(
                run_id,
                _keep_issue_open_event(run_id, task_id, keep_open_label, ts=_now()),
            )
        if route_reason is not None:
            # Routing is never silent (#34): record WHY this un-pinned task got its preset
            # (remaining budget fraction, estimate) so a downgraded run explains itself.
            self.store.append_event(
                run_id,
                {"ts": _now(), "type": "lane_routed", "run_id": run_id,
                 "task_id": task_id, **route_reason},
            )
        if optimize_agent is not None and Stage.OPTIMIZE in resolved_pipeline:
            # #519: a stage the project's roster added to a pipeline the caller did not ask
            # for is a routing decision, so it is evented like one — naming the agent that
            # supplied the opt-in, because "why is this task running an extra paid stage?"
            # is answered by the roster entry and nothing else in the run log names it.
            self.store.append_event(
                run_id,
                {"ts": _now(), "type": "pipeline_stage_inserted", "run_id": run_id,
                 "task_id": task_id, "stage": Stage.OPTIMIZE.value, "agent": optimize_agent,
                 "reason": "project roster declares an 'optimize' agent",
                 "pipeline": [stage.value for stage in resolved_pipeline]},
            )
        if inferred_claims is not None:
            for event in _claims_inferred_events(run_id, task_id, inferred_claims, ts=_now()):
                self.store.append_event(run_id, event)
        return task

    def add_dependency(
        self, run_id: str, task_id: str, depends_on_id: str
    ) -> tuple[Task, bool]:
        """Make a registered, not-yet-started task wait for another task of the run (#678).

        Returns the task and whether anything changed. The edge is written to
        ``Run.dependency_graph``, which dispatch and INTAKE read, and then to
        ``Task.depends_on``, with one ``dependency_added`` event. It goes last in the list
        because INTAKE composes dependency branches in graph order. A repeat call changes
        nothing, and a half-written edge (a crash between the two writes, or a hand edit) is
        completed.

        Raises ``ContractError`` when either task is not in the run, the edge would be a
        self-edge or a cycle, the dependency already failed or is being cascaded over (the
        task could never start), or the task has started: its branch base is fixed by then.

        The dispatch lock is held throughout, so the task cannot start while its edge is
        being written; ``next_work`` re-checks dependencies under the same lock.
        """
        if task_id == depends_on_id:
            raise ContractError(f"task {task_id} cannot depend on itself")

        def _add_edge(run: Run) -> None:
            deps = run.dependency_graph.setdefault(task_id, [])
            if depends_on_id not in deps:
                deps.append(depends_on_id)
            try:
                dag = Dag(run.dependency_graph)
            except DagError as exc:
                raise ContractError(
                    f"cannot make {task_id} depend on {depends_on_id}: {exc}"
                ) from exc
            # Decided under the run lock, where a failing task's ref state is written before
            # its cascade reads the graph: either the failure is visible here, or the cascade
            # sees this edge. Walking the whole graph also covers a cascade still in progress.
            states = {ref.task_id: ref.state for ref in run.task_refs}
            for dead, state in states.items():
                if (
                    state in TERMINAL_TASK_STATES
                    and state not in DEPENDENCY_SATISFIED_STATES
                    and dead in run.dependency_graph
                    and task_id in dag.transitive_cascade(dead, states)
                ):
                    raise ContractError(
                        f"cannot make {task_id} depend on {depends_on_id}: {dead} already "
                        f"ended {state.value}, so {task_id} could never start"
                    )

        with self.store.with_dispatch_lock(run_id), self.store.with_task_lock(run_id, task_id):
            run = self.store.load_run(run_id)
            registered = {ref.task_id for ref in run.task_refs}
            for tid in (task_id, depends_on_id):
                if tid not in registered or self._partial_registration_reason(run_id, tid):
                    raise ContractError(f"task {tid} is not registered in run {run_id}")
            task = self.store.load_task(run_id, task_id)
            if task.is_terminal:
                raise ContractError(f"task {task_id} already ended {task.state.value}")
            if task.pending_work_item_id is not None or _has_started(task):
                raise ContractError(
                    f"task {task_id} has already started, so its branch base is fixed and a "
                    "new dependency would have no effect"
                )
            if (
                depends_on_id in run.dependency_graph.get(task_id, [])
                and depends_on_id in task.depends_on
            ):
                return task, False
            # The event is appended before the run doc, so an interrupted earlier call may
            # have left it already. Edges are never removed, so the pair identifies it.
            evented = any(
                e.get("type") == "dependency_added"
                and e.get("task_id") == task_id
                and e.get("depends_on") == depends_on_id
                for e in self.store.read_events(run_id)
            )
            self.store.commit_run_events(
                run_id, _add_edge,
                [] if evented else [
                    {"ts": _now(), "type": "dependency_added", "run_id": run_id,
                     "task_id": task_id, "depends_on": depends_on_id},
                ],
            )
            if depends_on_id not in task.depends_on:
                task.depends_on.append(depends_on_id)
            # A ready task may hold its file claim (#377) before it is dispatched. Waiting on
            # it here could deadlock: the dependency may need the same file.
            task.file_claim_acquired_at = None
            task.file_contention_deferred_on = []
            task.updated_at = _now()
            self.store.write_task_locked(task)
            return task, True

    def _awaits_dependency(self, run: Run, task: Task) -> bool:
        """Whether an unstarted ``task`` still has an unsatisfied dependency.

        The run's ref states answer this without a read; a ref is a cache written after the
        task doc, so only a dependency the ref does not show as satisfied costs a doc load."""
        if _has_started(task):
            return False
        states = {ref.task_id: ref.state for ref in run.task_refs}
        for dep_id in run.dependency_graph.get(task.task_id, []):
            if states.get(dep_id) in DEPENDENCY_SATISFIED_STATES:
                continue
            try:
                dep = self.store.load_task(run.run_id, dep_id)
            except StatusNotFoundError:
                return True
            if dep.state not in DEPENDENCY_SATISFIED_STATES:
                return True
        return False

    def _parallel_safe_globs(self) -> ParallelSafeGlobs:
        """The project's ``parallel_safe_paths`` globs (#628), or none when it declares none.

        Read through ``getattr`` because the hook is optional. A hook that raises relaxes
        nothing and comes back as a rejection for the caller to event, so a broken adapter
        keeps today's serialization and cannot fail ``record()`` or task registration.
        """
        hook = getattr(self.project, "parallel_safe_paths", None)
        if hook is None:
            return ParallelSafeGlobs((), [])
        try:
            value = hook() if callable(hook) else hook
        except Exception as exc:  # noqa: BLE001 - an adapter hook cannot break a stage
            return ParallelSafeGlobs((), [{"reason": "hook_raised", "value": repr(exc)[:200]}])
        return normalize_parallel_safe_globs(value)

    def _infer_claims(self, title: str, body: str) -> _InferredClaims:
        """Guess a SCOPE-less task's claims (#428) and apply the parallel-safe globs (#628).

        Without the globs, a micro task whose issue merely names a doc would hold ``rewrite``
        on it and block every task the same globs let run in parallel.
        """
        declaration = infer_claims_from_text(title, body)
        globs = self._parallel_safe_globs()
        relaxation = relax_claims(declaration.claims, declaration.modes, globs.globs)
        return _InferredClaims(
            declaration._replace(modes=relaxation.modes), relaxation.relaxed, globs.rejected,
        )

    def _project_implement_timeout(self) -> tuple[int | None, str | None]:
        """The adapter's optional ``implement_timeout_s`` (#615) and, if unusable, why.

        Returns ``(seconds, None)`` for a positive int, ``(None, None)`` when the adapter
        declares nothing, and ``(None, <repr>)`` for a value the engine ignores, so the
        caller can event the rejection rather than silently fall back to the default."""
        raw = getattr(self.project, "implement_timeout_s", None)
        if raw is None:
            return None, None
        if isinstance(raw, bool) or not isinstance(raw, int) or raw <= 0:
            return None, repr(raw)[:80]
        return raw, None

    def _project_review_timeout(self) -> tuple[int | None, str | None]:
        """The adapter's optional ``review_timeout_s`` (#624) and, if unusable, why.

        Same shape as ``_project_implement_timeout``: ``(seconds, None)`` for a positive
        int, ``(None, None)`` when undeclared, ``(None, <repr>)`` for a value to event."""
        raw = getattr(self.project, "review_timeout_s", None)
        if raw is None:
            return None, None
        if isinstance(raw, bool) or not isinstance(raw, int) or raw <= 0:
            return None, repr(raw)[:80]
        return raw, None

    def _keep_open_label(self, labels: Iterable[object]) -> str | None:
        """The first of ``labels`` the project declares keep-open (#613), else ``None``.

        Read through ``getattr`` because the attribute is optional, and a project with no
        opinion about it must resolve to "no match" rather than break task registration. A
        bare string counts as one label, not as a sequence of letters.
        """
        declared = getattr(self.project, "keep_open_labels", ())
        if isinstance(declared, str):
            declared = (declared,)
        if not isinstance(declared, list | tuple | set | frozenset):
            return None
        wanted = {str(label).strip().casefold() for label in declared}
        for label in labels:
            if str(label).strip().casefold() in wanted:
                return str(label)
        return None

    def _optimize_agent(self) -> str | None:
        """The project's OPTIMIZE agent, or ``None`` when the project has not opted in (#519).

        The roster entry IS the opt-in: a project where speed is part of the product names an
        ``optimize`` agent, and every other project's pipelines are byte-identical to what
        they were before the stage existed. Read through ``getattr`` and fully guarded,
        because "this adapter has no opinion about optimizing" must resolve to not-opted-in
        rather than break task registration — the same tolerance ``_project_commands`` gives
        an adapter that omits an optional command.
        """
        agent_for = getattr(self.project, "agent_for", None)
        if not callable(agent_for):
            return None
        try:
            agent = agent_for(Stage.OPTIMIZE, "optimize")
        except Exception:  # noqa: BLE001 - an adapter roster must never block registration
            return None
        return str(agent) if agent else None

    def _partial_registration_reason(self, run_id: str, task_id: str) -> str | None:
        """``None`` when ``task_id``'s status document exists AND agrees with the ref's
        identity (a genuinely registered task); otherwise a short reason describing why the
        registration is only half-written and is therefore repairable (#278).

        A corrupt or unreadable document raises ``StatusStoreError`` — an I/O or parse
        failure is never reported as "absent" (#112), because re-registering over it would
        destroy a document that may well hold real progress."""
        try:
            task = self.store.load_task(run_id, task_id)
        except StatusNotFoundError:
            return "status_document_missing"
        if task.run_id != run_id or task.task_id != task_id:
            return (
                f"status_document_identity_mismatch (doc claims run {task.run_id!r} "
                f"task {task.task_id!r})"
            )
        return None

    def registered_task_ids(self, run_id: str) -> set[str]:
        """The task ids of ``run_id`` that are FULLY registered: a task ref in the run doc
        AND a matching status document (#278).

        The set an idempotent re-ingest must skip. The raw ``task_refs`` ids are not that
        set: a crash between ``add_task``'s ref write and its doc write leaves a ref whose
        document never got written, and skipping on the ref alone would make that partial
        registration permanent. A corrupt/unreadable document is not "absent" — it
        propagates as ``StatusStoreError`` (#112) rather than inviting a re-add over it."""
        run = self.store.load_run(run_id)
        return {
            ref.task_id
            for ref in run.task_refs
            if self._partial_registration_reason(run_id, ref.task_id) is None
        }

    # --- dispatchable (DAG + lease) ------------------------------------------
    def dispatchable(self, run_id: str, *, now: datetime | None = None) -> list[str]:
        """The canonical dispatch-eligibility set: every non-terminal task whose deps
        are all COMPLETED and which holds no outstanding dispatch lease.

        ``now`` lets the scheduler use the same clock reading for eligibility and its
        cooldown wait decision. Direct callers may omit it to read the current time here.

        This is the ONE eligibility predicate (the scheduler delegates here). It is
        deliberately NOT capacity-limited — the capacity cap (``dispatch_limit``) is a
        separate, orthogonal decision applied by the caller (Scheduler.tick), so the
        eligibility set and the throttle don't get tangled.

        Semantics chosen over the old ``ready()`` (PENDING/BLOCKED-only, lease-ignoring),
        which was wrong for the scheduler: it excluded RETRYING tasks (a retry must be
        re-dispatched) and ignored the dispatch lease (would re-pick an in-flight task).

        A TEST retry that waits for a quiet host (``Task.test_wait_for_quiet``, #642) is
        also held out of the set while any live task is running TEST, and only the first
        such waiter is released when none is (``_hold_tests_for_quiet``).
        """
        self._resume_pending_decompositions(run_id)
        self._complete_ready_umbrellas(run_id)
        run = self.store.load_run(run_id)
        # #370 makes run finalization a potentially long integration operation. A process
        # killed after the last task document became terminal but before that operation
        # completed leaves no task to dispatch on restart. Reconcile that durable boundary
        # here (this method already reconciles pending decompositions/umbrellas) so a fresh
        # scheduler re-runs or reuses the gate receipt instead of exiting with a RUNNING run
        # whose every task is terminal.
        if (
            run.state not in TERMINAL_RUN_STATES
            and run.task_refs
            and all(ref.state in TERMINAL_TASK_STATES for ref in run.task_refs)
        ):
            self._maybe_finalize_run(run_id)
            run = self.store.load_run(run_id)
        if run.state in (RunState.PAUSED, RunState.PARKED):
            return []
        states = {ref.task_id: ref.state for ref in run.task_refs}
        dag = Dag(run.dependency_graph)
        out: list[str] = []
        # Every LIVE, claim-capable task in run order — the contention gate below needs the
        # ones this loop rejects too, because a task parked at a human gate or in flight on
        # its own stage still OWNS the files it claimed (#377).
        live: list[Task] = []
        for ref in run.task_refs:
            if states[ref.task_id] in TERMINAL_TASK_STATES:
                continue
            if dag.unmet_deps(ref.task_id, states):
                # Nothing has run for this task, so it can hold no file claim either.
                continue
            doc = self.store.load_task(run_id, ref.task_id)
            # A decomposition umbrella never implements anything — its children do — so it
            # neither dispatches nor holds a file claim on their behalf.
            if doc.decomposition_children:
                continue
            live.append(doc)
            # Held at a human gate: non-terminal (keeps the run open) but never
            # dispatched until Engine.approve() releases it (design pass §4). It is
            # already in ``live`` above: parked or not, it still owns what it claimed.
            if states[ref.task_id] is TaskState.BLOCKED_ON_HUMAN:
                continue
            # A task holding a dispatch lease (in-flight, or crashed mid-stage) is not
            # re-dispatchable on the normal path — it needs explicit resume, never a
            # silent re-pick that would overwrite the outstanding WorkItem.
            if doc.pending_work_item_id is not None:
                continue
            # Parked in a rate-limit cooldown: not dispatchable until the stamp elapses
            # (the scheduler sleeps on the soonest cooldown instead of spinning).
            if _in_future(doc.not_before, now=now):
                continue
            out.append(ref.task_id)
        if run.serialize_file_contention:
            live_ids = [doc.task_id for doc in live]
            out = self._apply_file_contention_gate(
                run_id, lambda: self._reload_claim_tasks(run_id, live_ids), out
            )
        return _hold_tests_for_quiet(live, out)

    def _sibling_tasks(self, run_id: str, task_id: str) -> list[Task]:
        """Every other non-terminal task doc in the run, in run order (#642's TEST load
        reads: the retry hold on the direct path and the dispatch event's in-flight count)."""
        run = self.store.load_run(run_id)
        return [
            self.store.load_task(run_id, ref.task_id)
            for ref in run.task_refs
            if ref.task_id != task_id and ref.state not in TERMINAL_TASK_STATES
        ]

    def _reload_claim_tasks(self, run_id: str, task_ids: list[str]) -> list[Task]:
        """Re-read the contention-relevant task docs, in run order, for a gate pass.

        ``dispatchable`` selected ``task_ids`` from a snapshot it read BEFORE taking the
        dispatch lock, so the claim state in that snapshot may already be stale; the gate
        decides on these fresh reads instead. Membership is deliberately not re-derived:
        a task that went terminal in the meantime is still read here and, if it holds,
        still defers its waiters for this pass — the conservative direction, released on
        the next tick rather than risking a claim handed to two tasks at once.
        """
        return [self.store.load_task(run_id, task_id) for task_id in task_ids]

    def _apply_file_contention_gate(
        self, run_id: str, load_live: Callable[[], list[Task]], eligible: list[str]
    ) -> list[str]:
        """Hold back a task whose approved SCOPE names a file another live task claimed
        (#377) — the enforced version of the advisory "fold convergent fixes" guidance.

        WHY here: this is the ONE eligibility predicate, so a deferred task has to drop
        out of the READY SET and not merely be refused at dispatch. A blocker parked at a
        human gate would otherwise leave the driver loop with a permanently non-empty
        ready list it can never dispatch — spinning instead of exiting on the gate.
        ``next_work`` calls this too, over a single candidate, because direct per-task
        callers never consult ``dispatchable`` and the gate must not be absent for them;
        that is a self-safety backstop for the same decision, not a second one.

        The WHOLE read-decide-stamp sequence runs under the run's dispatch lock, and the
        live docs are re-read by ``load_live`` INSIDE it — not merely the final stamp.
        Locking only the stamp would leave the decision itself racy, and the two callers
        race differently: ``dispatchable`` decides over the full symmetric set of live
        tasks, so two concurrent passes on consistent state pick the same winner, but
        ``next_work`` reduces the set to one candidate plus existing holders and so cannot
        see a rival waiter that has not stamped yet. Under one lock the loser's read
        happens after the winner's write, so it sees a holder and defers. Events are
        emitted after the lock is released — the critical section covers the decision, not
        the audit trail.

        The claim is stamped on the admitted task (``file_claim_acquired_at``) so two
        processes cannot both acquire the same path, and it is never cleared once the task
        has started, unless it fails and is retried (``add_dependency`` releases an unstarted
        one's, ``retry_task`` a failed one's): a review fix cycle wipes the post-SCOPE stage records, so any
        DERIVED "already implementing" signal would hand the claim back mid-task. Release
        is by reaching a terminal state — including FAILED, so a waiter is never starved
        behind a task that will never finish.

        Claims come from the approved SCOPE, or — for a pipeline with no SCOPE stage —
        from the guess made at registration (``Task.scope_files_inferred``, #428); the
        gate treats both the same.

        Only tasks in ``eligible`` are considered as waiters. An admitted task that this
        pass would not dispatch anyway (leased, parked, cooling down) must not take a
        claim it is not about to use, or it would block a waiter for free.

        Note the side effect: asking what is dispatchable ACQUIRES claims for the answer,
        including from the read-only-looking ``orchestrator dispatchable`` subcommand. That
        is the intended reading — both callers of this predicate mean "these are the tasks
        to run next" — and the cost of a claim taken by a caller that then dispatches
        nothing is bounded: it is released when that task goes terminal, exactly as if it
        had been dispatched.
        """
        ready = set(eligible)
        plan: ContentionPlan | None = None
        by_id: dict[str, Task] = {}
        acquired: list[Task] = []
        with self.store.with_dispatch_lock(run_id):
            live = load_live()
            entries = [
                ClaimEntry(
                    task_id=doc.task_id,
                    claims=tuple(doc.scope_files),
                    holding=doc.file_claim_acquired_at is not None,
                    # #426: a path absent from the stored map is a REWRITE, so a doc
                    # written before #426 yields the pre-#426 all-paths-contend entry.
                    append_paths=frozenset(
                        p for p, m in doc.scope_file_modes.items() if m == MODE_APPEND
                    ),
                )
                for doc in live
                if doc.scope_files
                and (doc.file_claim_acquired_at is not None or doc.task_id in ready)
            ]
            if entries:
                plan = plan_deferrals(entries)
                by_id = {doc.task_id: doc for doc in live}
                for task_id in plan.admitted:
                    if task_id in ready and self._stamp_file_claim(run_id, by_id[task_id]):
                        acquired.append(by_id[task_id])
        if plan is None:
            return eligible
        for doc in acquired:
            self.store.append_event(run_id, {
                "ts": _now(), "type": "file_claim_acquired", "run_id": run_id,
                "task_id": doc.task_id, "files": list(doc.scope_files),
                # #426: the modes are what decided who this claim excludes, so they are
                # part of the receipt — a log that records only the paths cannot explain
                # why a later task was, or was not, serialized behind it.
                "modes": _claim_modes(doc, doc.scope_files),
            })
        for task_id in ready:
            self._record_contention_wait(run_id, by_id[task_id], plan.deferrals.get(task_id))
        return [task_id for task_id in eligible if task_id not in plan.deferrals]

    def _live_claim_tasks(self, run_id: str, task: Task) -> list[Task]:
        """The ``live`` argument for a SINGLE-task contention pass (``next_work``'s
        self-safety check), in run order.

        Only claim HOLDERS constrain one candidate, so every other live task is loaded
        just to ask whether it holds and dropped otherwise — which is exactly the subset
        ``_apply_file_contention_gate`` would keep anyway, since it admits and defers only
        tasks in ``eligible``. A rival waiter that has not stamped yet is therefore
        invisible here, and that is only safe because the gate calls this INSIDE the
        dispatch lock: a rival can only become a holder under that same lock, so it is
        either already visible as one or cannot stamp until this pass has finished.

        The run doc is re-read for the same reason — the caller's copy predates the lock —
        and ``task`` is carried by IDENTITY, refreshed from its fresh read, so an admission
        stamps the claim onto the caller's own doc and the dispatch that follows sees it.

        A terminal task is left out — that omission IS the release (#377). So is an unstarted
        task waiting on a dependency, exactly as in ``dispatchable``: it may have claimed a
        file before ``add_dependency`` gave it the edge, and the dependency may need that file.
        """
        live: list[Task] = []
        run = self.store.load_run(run_id)
        for ref in run.task_refs:
            if ref.task_id != task.task_id and ref.state in TERMINAL_TASK_STATES:
                continue
            doc = self.store.load_task(run_id, ref.task_id)
            if ref.task_id == task.task_id:
                task.scope_files = list(doc.scope_files)
                task.scope_file_modes = dict(doc.scope_file_modes)
                task.file_claim_acquired_at = doc.file_claim_acquired_at
                task.file_contention_deferred_on = list(doc.file_contention_deferred_on)
                live.append(task)
            elif doc.file_claim_acquired_at is not None and not self._awaits_dependency(run, doc):
                live.append(doc)
        return live

    def _stamp_file_claim(self, run_id: str, task: Task) -> bool:
        """Stamp the gate-winner's claim; True when THIS call is the one that took it.

        The CALLER must already hold the run's dispatch lock (the locks are not
        re-entrant, so this must not take it again) — that is what makes the admission
        decision above and this write one transaction. The in-lock re-read still matters
        for the one doc the gate carries by identity rather than reloading: a claim
        already stamped is left alone rather than refreshed, because the stamp is
        monotonic and its receipt is emitted once per claim, not once per tick.
        """
        def _stamp(doc: Task) -> None:
            if doc.file_claim_acquired_at is None:
                doc.file_claim_acquired_at = _now()
                doc.file_contention_deferred_on = []

        already = self.store.load_task(run_id, task.task_id).file_claim_acquired_at
        doc = self.store.update_task(run_id, task.task_id, _stamp)
        task.file_claim_acquired_at = doc.file_claim_acquired_at
        task.file_contention_deferred_on = list(doc.file_contention_deferred_on)
        return already is None

    def _record_contention_wait(
        self, run_id: str, task: Task, deferral: Deferral | None
    ) -> None:
        """Event a wait, but only when it CHANGES.

        ``dispatchable`` runs every scheduler tick, so an unconditional emit would write a
        line per waiting task per tick and bury the timeline it exists to explain. The
        blocker set last evented is kept on the task doc; clearing it when the wait ends
        means a later re-defer is evented again rather than swallowed.
        """
        blockers = list(deferral.blocked_by) if deferral else []
        if blockers == list(task.file_contention_deferred_on):
            return

        def _note(doc: Task) -> None:
            doc.file_contention_deferred_on = blockers

        self.store.update_task(run_id, task.task_id, _note)
        task.file_contention_deferred_on = blockers
        if deferral is None:
            return  # the wait ENDED: cleared so a later re-defer is evented again
        self.store.append_event(run_id, {
            "ts": _now(), "type": "dispatch_deferred_file_contention", "run_id": run_id,
            "task_id": task.task_id, "blocked_by": list(deferral.blocked_by),
            "files": list(deferral.paths), "detail": describe(deferral),
            # #426: the WAITER's declared mode for each contended path. This is what makes
            # the deferral rate measurable after the fact (`events_audit`'s contention
            # block): an append-declaring waiter that is still deferred was held by a
            # rewriter, which is a deferral the mode rule deliberately keeps.
            "modes": _claim_modes(task, deferral.paths),
        })

    def in_flight(self, run_id: str) -> list[str]:
        """Tasks with an outstanding dispatch lease (RUNNING, ``pending_work_item_id``
        set) — one Workflow invocation is currently out for each.

        Read-only. The per-task supervisor subtracts this from the capacity ``limit``
        to size remaining headroom (``limit - len(in_flight)``) so concurrency binds
        across concurrently-live background invocations, not just within one round —
        and correctly after a resume, since a crash leaves the lease held and this
        re-counts it. Complements ``dispatchable`` (which EXCLUDES leased tasks): the
        two sets are disjoint, and their split is the whole point — you cannot see
        remaining capacity from ``dispatchable`` alone once dispatches overlap.
        """
        run = self.store.load_run(run_id)
        out: list[str] = []
        for ref in run.task_refs:
            if ref.state in TERMINAL_TASK_STATES:
                continue
            doc = self.store.load_task(run_id, ref.task_id)
            if doc.pending_work_item_id is not None:
                out.append(ref.task_id)
        return out

    # --- dispatch / record ----------------------------------------------------
    def next_work(
        self,
        run_id: str,
        task_id: str,
        *,
        util_pct: float = 0.0,
        resume: bool = False,
        supervisor_context: SupervisorContext | None = None,
        supervisor_min_remaining_pct: float = DEFAULT_MIN_REMAINING_PCT,
        supervisor_resume_command: str | None = None,
    ) -> WorkItem | None:
        """Emit the task's next dispatchable WorkItem, or None when there is nothing to
        dispatch (terminal/parked task, decomposition umbrella, budget pause, pipeline
        exhausted, an unstarted task with an unfinished dependency, a declared-file claim
        held by another live task, or a TEST retry waiting for a quiet host, #642). A fresh DELIVER first syncs the task's moved base
        into its worktree (#585): a clean merge re-opens TEST, a conflict re-opens IMPLEMENT,
        and repeated conflicts park the task, so this can return None or a different stage
        than DELIVER. Before selecting
        a stage, a normal dispatch resumes any approved, partially-filed SCOPE
        decomposition so its parent cannot advance into IMPLEMENT; completed umbrellas
        leave execution to their children on the run DAG.

        The single dispatch-resolution point: picks the stage, routes the lane
        (deterministic stages -> the in-process ENGINE lane), and resolves BOTH routing
        dimensions of a model-lane dispatch — the model (rate-limit fallback > model_pin >
        role default) and, since #96, the reasoning effort (effort_pin > stage-spec
        default > None = provider default). On a route_by_capacity run in the DOWNGRADE
        band it degrades a fresh dispatch by the cheaper lever first: effort down one step
        (emitting ``effort_downgraded``) and only then the model (``model_downgraded``);
        per-lever pins are exempt. The band edge is effort-aware (#155, closing the #96/#141
        loop): a (stage, effort) group whose ledger history retries/fails more gets a
        smaller, less-eager DOWNGRADE band (the ledger read is confined to the band-edge
        util region and gated on a minimum sample). Emitting stamps the dispatch lease
        (``pending_work_item_id``); ``resume=True`` re-emits an outstanding lease after a
        supervisor crash instead. When the resolved stage matches ``Task.hold_before``,
        dispatch parks until both the matching approval identity and durable artifact are
        present.

        For an interactive, fresh model dispatch, supplying ``supervisor_context`` adds a
        final pre-lease gate after the exact prompt has been rendered. It reserves
        ``supervisor_min_remaining_pct`` of the window plus a conservative prompt cost.
        Insufficient or unavailable context parks the run with
        ``supervisor_resume_command`` before any prompt artifact, event, or lease is
        written. This decision and each fresh lease commit are serialized per run, so a
        parked run cannot gain a concurrent lease. If other task leases are still live, it
        instead raises
        ``SupervisorParkDeferred`` so the caller can drain them to a safe boundary.
        ``resume=True`` never applies this gate because it recovers an existing lease.

        Raises ``CapacityExhausted`` at the per-call gate or during a rate-limit cooldown,
        ``ContractError`` on a lease conflict, and ``SupervisorParkDeferred`` when a
        requested park must wait for in-flight work.
        """
        # Budget backpressure (#34): consult the run's metered spend against its budget at
        # this dispatch point. Once spend >= budget, do NOT dispatch new work — PAUSE the
        # run (reusing the PAUSED/unpause machinery) and return None; in-flight recorded
        # state is untouched. Gated on a budget being set (default off) and skipped on a
        # resume (that recovers an ALREADY-dispatched, already-charged lease). Placed HERE,
        # at the single dispatch point, so it catches BOTH the scheduler loop AND the
        # single-task engine-lane drain (mirrors the alerting seam's one-layer rationale).
        run = self.store.load_run(run_id)
        if not resume and run.state in (RunState.PAUSED, RunState.PARKED):
            return None
        if not resume and self._budget_hard_stop(run_id):
            return None
        # Capacity backpressure: at the per-call gate, no new dispatch (the caller waits).
        # This gates EVERY path — including a rate-limit re-queue — so graceful fallback
        # never over-subscribes an already-saturated API.
        if self.capacity.at_capacity(util_pct):
            raise CapacityExhausted(f"at capacity ({util_pct}% >= per-call gate)")
        task = self.store.load_task(run_id, task_id)
        # A terminal task has no more work — never re-emit its (failed/completed) stage.
        # Without this, a caller that loops on next_work (the CLI `next` drain) would
        # re-dispatch a FAILED task forever; the scheduler is safe because `dispatchable`
        # filters terminal states, but next_work must be self-safe for direct callers.
        if task.state in TERMINAL_TASK_STATES:
            return None
        # A task parked at the human gate (approval hold or scope-not-feasible, issue #45)
        # is non-terminal but quiescent: it must not be dispatched until approve() releases
        # it to PENDING. The scheduler is safe because `dispatchable` filters it, but — as
        # with the terminal guard above — next_work must be self-safe for direct callers.
        if task.state is TaskState.BLOCKED_ON_HUMAN:
            return None
        # Direct callers (notably the CLI ``next`` drain) bypass ``dispatchable()``, which
        # normally reconciles a SCOPE decomposition saga before selecting work. Resume an
        # approved/partially-filed saga here as well, before ``next_stage`` can incorrectly
        # advance the umbrella into IMPLEMENT. A completed decomposition is never itself
        # dispatchable; only its children run on the task-level DAG.
        if not resume:
            scope = task.stages.get(Stage.SCOPE)
            output = scope.output if scope and scope.status is StageStatus.COMPLETED else None
            if (
                not task.decomposition_children
                and isinstance(output, dict)
                and output.get("subtasks") is not None
            ):
                task = self._apply_scope_decomposition(run_id, task, output)
            if task.decomposition_children or task.state is TaskState.BLOCKED_ON_HUMAN:
                return None
        # Rate-limit cooldown: the task is parked until the window resets — refuse
        # dispatch loudly (the caller waits/sleeps), never silently. Explicit resume
        # bypasses (a human who knows better can force it).
        if not resume and _in_future(task.not_before):
            raise CapacityExhausted(f"rate-limit cooldown until {task.not_before}")
        # Explicit resume is ONLY for recovering an outstanding dispatch lease (a crashed
        # supervisor re-emitting its held WorkItem, #50). With nothing leased there is
        # nothing to recover — refuse loudly rather than silently minting a fresh dispatch
        # that could double-run a stage whose original supervisor is still alive.
        if resume and task.pending_work_item_id is None:
            raise ContractError(
                f"task {task_id} has no outstanding dispatch to resume (nothing leased); "
                f"drop resume to dispatch the next stage normally"
            )
        # pending_work_item_id is a dispatch lease: while a WorkItem is outstanding the
        # task is NOT re-dispatchable on the normal path. A crash leaves the lease held,
        # so recovery is the explicit resume=True path — never a silent re-dispatch that
        # would overwrite the lease and make the in-flight result fail contract checks.
        if task.pending_work_item_id is not None and not resume:
            raise ContractError(
                f"task {task_id} has an outstanding dispatch {task.pending_work_item_id}; "
                f"record its result or re-dispatch with resume=True"
            )
        stage = next_stage(task)
        if stage is None:
            return None
        # #678: `dispatchable` already filters a task with an unfinished dependency; like the
        # guards above, a direct per-task caller needs the same answer. Before the hold and
        # contention gates, so a waiting task neither parks nor takes a file claim its own
        # dependency may need. Re-checked under the dispatch lock below.
        if not resume and self._awaits_dependency(run, task):
            return None
        if task.hold_before is stage:
            gate = f"before:{stage.value}"
            approval = self.store.load_approval(run_id, task_id)
            gate_is_approved = (
                gate in task.approved_holds
                and isinstance(approval, dict)
                and approval.get("what") == gate
            )
            if not gate_is_approved:
                held = self.hold_for_approval(run_id, task_id, what=gate)
                # #409: the park is what stalls the run, so the alert carries everything
                # needed to release it (gate, issue link, the approve/reject/abandon
                # commands) and fires once per episode.
                self._notify_blocked(
                    run_id, held, stage=stage, gate=gate,
                    reason=f"held at the {gate} checkpoint",
                )
                return None
        # Deterministic OPTIMIZE skip: a task that changed only non-code files has nothing
        # to speed up, so the stage records SKIPPED with no model call instead of paying a
        # high-effort dispatch to hear "impact: none". Only a FRESH first attempt is
        # considered — a RUNNING/FAILED record was already dispatched, and a resume
        # recovers that lease — and the decision is persisted as the SKIPPED record itself,
        # so a crash or replay reads it back rather than recomputing it. Placed after the
        # hold gate (a hold before OPTIMIZE still parks) and before the contention gate (a
        # skipped stage needs no file claim); the re-entry then resolves the next stage
        # through every gate above as usual.
        # #655: SIMPLIFY is skipped the same way on a fix cycle that changed no product code.
        if (
            stage in (Stage.SIMPLIFY, Stage.OPTIMIZE)
            and not resume
            and task.stages[stage].status is StageStatus.PENDING
            and (
                self._skip_optimize_if_non_code(run_id, task) if stage is Stage.OPTIMIZE
                else self._skip_simplify_on_fix_cycle(run_id, task)
            )
        ):
            return self.next_work(
                run_id, task_id,
                util_pct=util_pct,
                supervisor_context=supervisor_context,
                supervisor_min_remaining_pct=supervisor_min_remaining_pct,
                supervisor_resume_command=supervisor_resume_command,
            )
        # #585: before a fresh DELIVER, bring the branch up to date with its base. Trunk
        # moving mid-run used to fail the task at DELIVER with the work intact. A clean merge
        # re-runs TEST over the merged tree, a conflict re-opens IMPLEMENT, and either way the
        # re-entry below dispatches whatever stage is now next. Placed after the hold gate
        # (a hold before DELIVER parks first) and only for a task with a worktree.
        if (
            stage is Stage.DELIVER
            and not resume
            and task.stages[stage].status is StageStatus.PENDING
            and task.context.get("worktree")
        ):
            action, task = self._sync_base_before_deliver(run_id, task)
            if action == "reenter":
                return self.next_work(
                    run_id, task_id,
                    util_pct=util_pct,
                    supervisor_context=supervisor_context,
                    supervisor_min_remaining_pct=supervisor_min_remaining_pct,
                    supervisor_resume_command=supervisor_resume_command,
                )
            if action != "dispatch":
                return None
        # Declared-file contention (#377). `dispatchable` already filters a deferred
        # waiter out of the ready set, but — as with the terminal and BLOCKED_ON_HUMAN
        # guards above — next_work must be self-safe for direct callers: `orchestrator
        # next --task <id>` (and the per-task interactive supervisor over it) never
        # consults `dispatchable`, so without this the gate would be silently absent from
        # a real, supported lane and both colliding tasks would walk into IMPLEMENT.
        # Placed LAST among the preflight refusals so a task that would not dispatch
        # anyway (terminal, parked, leased, cooling down, pipeline-exhausted, held at an
        # unapproved gate) never takes a claim it is not about to use.
        if (
            not resume  # a resume recovers an ALREADY-dispatched lease; it never waits
            and run.serialize_file_contention
            and task.scope_files
            and task.file_claim_acquired_at is None  # a holder never re-enters the gate
            and not self._apply_file_contention_gate(
                run_id, lambda: self._live_claim_tasks(run_id, task), [task_id]
            )
        ):
            # Quiet like the BLOCKED_ON_HUMAN refusal (both callers read None as "nothing
            # to dispatch"), but not silent: the gate evented the wait and named its
            # blocker. Admission stamped the claim onto `task` in place, so the dispatch
            # below carries the same doc the gate just wrote.
            return None
        # #642: the same TEST-retry hold `dispatchable` applies, so a direct per-task
        # caller does not re-run an infra-timed-out TEST into the load that timed it out.
        # Only a flagged task pays the extra reads of its siblings' docs.
        if (
            not resume
            and stage is Stage.TEST
            and task.test_wait_for_quiet
            and _tests_in_flight(self._sibling_tasks(run_id, task_id))
        ):
            return None

        spec = STAGE_SPECS[stage]
        rec = task.stages[stage]
        run = self.store.load_run(run_id)  # refresh after the budget gate may mutate it
        # Deterministic routing: a stage is run by the in-process ENGINE-lane shell runner
        # (no model call, $0) when it is globally deterministic (intake) OR the task/pipeline
        # opted it in via `deterministic_stages` (#33: TEST/DELIVER). ONE decision, two
        # sources — never a second selection mechanism.
        deterministic = spec.deterministic or stage in task.deterministic_stages
        # ...plus a VETO, which is a different kind of thing and so is not a third source of
        # the choice above: the model lane this stage would otherwise take cannot perform it
        # (#364 — codex's sandbox turns DELIVER's `git push` into an unanswerable GUI keychain
        # prompt). The caller cannot opt out of a capability it does not have, so the veto
        # overrides an explicitly model-pinned stage; it is evented rather than applied
        # silently, because a run that quietly stopped using the lane it was told to use is
        # exactly the kind of drift `lane_audit` exists to catch.
        requested_lane = self.router.lane_for(stage, task)
        reroute_reason: str | None = None
        if not deterministic:
            reroute_reason = engine_lane_required(stage, requested_lane)
            deterministic = reroute_reason is not None
        review_origin_rerouted_from: LanePolicy | None = None
        review_origin_skip_reason: str | None = None
        # #390: whether the REVIEW workspace's toolchain origin will go unproven. True only
        # when the ADAPTER declares neither #391 hook — a lane's `verifies_worktree_origin`
        # capability runs the probes, so with nothing declared it verifies nothing and the
        # workspace is unverified on every lane. False for every other stage.
        review_origin_unverified = False
        # Resolved to an Effort (from the task pin or stage spec) or downshifted via
        # effort_below below — always an Effort member or None (#161/#202 narrowed the
        # transitional ``str | Effort | None``). StrEnum, so it flows identically into the
        # WorkItem/hash/events (#172).
        effort: Effort | None = None
        if deterministic:
            # No model: route to the in-process ENGINE lane (a shell runner does the work).
            # Don't ask an LLM to run `git worktree add` / `gh pr create`.
            # No model also means no effort — the ENGINE lane has nothing to throttle.
            lane = LanePolicy(
                execution_mode=ExecutionMode.ENGINE, provider=Provider.NONE, allow_fallback=False
            )
            model = ENGINE_MODEL
            if reroute_reason is not None:
                self.store.append_event(
                    run_id,
                    {"ts": _now(), "type": "stage_rerouted_to_engine_lane", "run_id": run_id,
                     "task_id": task_id, "stage": stage.value, "level": "warning",
                     "reason": reroute_reason,
                     "from": requested_lane.provider.value},
                )
        else:
            lane = requested_lane  # execution_mode × provider (§4)
            if stage is Stage.REVIEW:
                review_origin_unverified = not self._project_declares_worktree_origin()
            if stage is Stage.REVIEW and not self._lane_verifies_worktree_origin(lane):
                if not review_origin_unverified:
                    contained = LanePolicy(
                        execution_mode=ExecutionMode.HEADLESS,
                        provider=lane.provider,
                        allow_fallback=lane.allow_fallback,
                    )
                    if not self._lane_verifies_worktree_origin(contained):
                        raise ContractError(
                            "REVIEW requires adapter-declared worktree-origin verification, "
                            f"but neither {lane.execution_mode.value}:{lane.provider.value} "
                            f"nor {contained.execution_mode.value}:{contained.provider.value} "
                            "declares that capability"
                        )
                    review_origin_rerouted_from = lane
                    lane = contained
                else:
                    review_origin_skip_reason = "adapter-declared review origin hooks absent"
            # Model resolution precedence for a model-lane stage (highest first):
            #   1. pending_fallback_model — a rate-limit re-queue already picked the cheaper
            #      model; it MUST win so the degrade is never undone (fable→opus stays opus).
            #   2. task.model_pin (#84) — an explicit per-task pin overrides the role default so
            #      a heavy-architecture task runs on its pinned tier (e.g. claude-fable-5). The
            #      pin is a STARTING tier, not an anti-fallback lock — the rate-limit chain still
            #      degrades down from it (fable→opus→…) when lane.allow_fallback permits.
            #   3. the role default for this provider (opus/sonnet/haiku).
            model = (
                task.pending_fallback_model
                or task.model_pin
                or self.models.model_for_role(spec.model_role, lane.provider)
            )
            # Effort resolution (#96), mirroring the model precedence: an explicit
            # per-task effort pin overrides the stage-spec default (scope/implement
            # high, test/review medium, deliver low). None (a spec without a default)
            # means "provider default" and emits exactly today's dispatch. No ``.value``
            # extraction (#172): Effort is a StrEnum, so it hashes/serializes/compares
            # as its "high" value everywhere downstream (WorkItem, events, argv).
            effort = task.effort_pin or spec.effort
            # Capacity-aware downgrade (#12/#96): on a route_by_capacity run, when CURRENT
            # util is in the high band (>= downgrade_threshold, and < the per-call gate that
            # already blocked dispatch above), degrade a FRESH dispatch to keep progressing
            # under load. DISTINCT from cost routing (headroom, not USD). Lever ORDERING
            # (#96): effort is the cheaper dial, so downshift effort ONE step first
            # (high -> medium -> low) and only downgrade the MODEL when the effort lever is
            # unavailable (already at the low floor, unset, or pinned). Pins are honored
            # per-lever: an effort_pin exempts effort, a model_pin exempts the model (#84 —
            # an explicit choice is honored, same rule as a pipeline/lane pin; the rate-limit
            # chain may still degrade a pinned model, capacity may not). Skipped for a
            # rate-limit re-queue (``pending_fallback_model`` already picked the cheaper
            # model — never double-drop; the rate-limit floor/cooldown logic stays intact)
            # and when the lane disallows fallback. Never silent: every applied drop emits
            # ``effort_downgraded`` / ``model_downgraded``.
            if (
                run.route_by_capacity
                and task.pending_fallback_model is None
                and lane.allow_fallback
            ):
                # Effort-aware adaptive band (#155, closes the #96/#141 loop): the flat
                # downgrade_threshold becomes a per-(stage, effort) edge driven by empirical
                # retry/failure history — a group that historically retries when downshifted
                # gets a SMALLER band (higher edge) so it keeps full effort longer. The
                # ledger read is confined to the band-edge region [base_edge, per_call): below
                # base_edge it's NORMAL and above per_call it's WAIT (blocked above) no matter
                # how the edge moves, so raising it can only flip DOWNGRADE->NORMAL there —
                # everywhere else the flat threshold suffices and we skip the read.
                threshold = self.capacity.downgrade_threshold
                observed_rate = sample_size = None
                if (
                    self.capacity.adaptive_band
                    and self.capacity.downgrade_threshold
                    <= util_pct
                    < self.capacity.per_call_threshold
                ):
                    observed_rate, sample_size = self._observed_downshift_rate(stage, effort)
                    if (
                        observed_rate is not None
                        and sample_size is not None
                        and sample_size >= ADAPTIVE_BAND_MIN_SAMPLE
                    ):
                        threshold = self.capacity.effort_downgrade_threshold(observed_rate)
                    else:  # sparse/no history -> fall back to today's flat-threshold behavior
                        observed_rate = sample_size = None
                if self.capacity.dispatch_band(util_pct, threshold) is DispatchBand.DOWNGRADE:
                    # Audit fields shared by both levers so an adaptive downshift is never
                    # silent and the loop is inspectable: the observed rate + sample that
                    # moved the edge (None when sparse/disabled) and the EFFECTIVE threshold.
                    _adaptive = {"observed_rate": observed_rate, "sample_size": sample_size,
                                 "downgrade_threshold": threshold}
                    lowered = effort_below(effort) if task.effort_pin is None else None
                    if lowered is not None:
                        self.store.append_event(
                            run_id,
                            {"ts": _now(), "type": "effort_downgraded", "run_id": run_id,
                             "task_id": task_id, "stage": stage.value, "util_pct": util_pct,
                             "from": effort, "to": lowered, **_adaptive},
                        )
                        effort = lowered
                    elif task.model_pin is None:
                        downgraded = self._capacity_downgrade(model)
                        if downgraded != model:
                            self.store.append_event(
                                run_id,
                                {"ts": _now(), "type": "model_downgraded", "run_id": run_id,
                                 "task_id": task_id, "stage": stage.value, "util_pct": util_pct,
                                 "from": model, "to": downgraded, **_adaptive},
                            )
                            model = downgraded
        # Attempt is derived from the persisted stage status, not rec.error:
        #  - RUNNING  -> a crash OR a rate-limit re-queue; re-dispatch the SAME attempt
        #  - FAILED   -> a real retry; bump
        #  - else     -> first attempt
        if rec.status is StageStatus.RUNNING:
            attempt = rec.attempt
        elif rec.status is StageStatus.FAILED:
            attempt = rec.attempt + 1
        else:
            attempt = 0
        # Checkpoint protocol (design pass §3): the engine only NAMES the tag and picks
        # the reset anchor — the runner-side wrapper does the git I/O. Tags include the
        # run id (open Q3: yes — bench replays will recur task ids across runs).
        checkpoint_tag = reset_to = salvage_anchor = None
        if spec.checkpoint:
            checkpoint_tag = (
                f"task/{_ref_safe(run_id)}/{_ref_safe(task_id)}/{stage.value}/{attempt}"
            )
            # Anchor = last SUCCESSFUL checkpoint. Always handed to the runner (salvage_anchor)
            # so a failed attempt can report the commits it made past it (#59), independent
            # of whether this dispatch resets.
            # After a retry of a failed task (#698) it is the commit that retry started from,
            # until a stage checkpoints again, so the work already on the branch is kept.
            anchor = task.retry_anchor or (
                task.last_checkpoint.get("tag") if task.last_checkpoint else None
            )
            salvage_anchor = anchor
            # Reset only a retry (FAILED) or crash-resume (RUNNING) — a first attempt
            # starts from a clean tree by construction — AND only when the prior attempt's
            # work isn't being salvaged. When salvage_in_place is set, the committed work is
            # KEPT (no reset) so the retry builds on it; the flag is consumed at commit.
            if (
                rec.status in (StageStatus.FAILED, StageStatus.RUNNING)
                and anchor
                and not task.salvage_in_place
            ):
                reset_to = anchor
        # Cross-run KB fold (#72): at the FIRST pipeline stage (intake — the honest point,
        # before any code exists), recall relevant PRIOR learnings and fold them into the
        # context plane under ``prior_learnings``. Once only per task (guarded on absence),
        # so a crash-resume/retry of the first stage doesn't re-query. Read-only advisory
        # context; each hit renders (hedged) into the prompt of the stage it is about, or of
        # every stage when it names none (#676, ``prompt_context``).
        prior_learnings: list[dict] | None = None
        if (
            self._learnings_kb_enabled()
            and task.pipeline
            and stage is task.pipeline[0]
            and "prior_learnings" not in task.context
        ):
            prior_learnings = self._recall_prior_learnings(task)
            if prior_learnings:
                task.context["prior_learnings"] = prior_learnings
        # #698: a retried task lost its port block when it failed. Reserved here, not by the
        # retry command, because the registry frees a block whose owning process is gone.
        ports_event = (
            self._reserve_ports_after_retry(run_id, task, stage) if task.retries else None
        )
        # #666: resolved entries, and review findings outside IMPLEMENT/REVIEW, are left out of
        # the prompt. The count rides ``stage_dispatched`` so the omission is never silent.
        learnings, learnings_withheld = render_learnings(task, stage)
        context, prior_learnings_withheld = prompt_context(task, stage)
        # Tool posture (#272): declared by the stage spec, attached on model lanes only (the
        # deterministic ENGINE lane runs no model, so there is no toolset to narrow). Purely
        # derived — nothing run-level to persist (#206), so re-reading the spec at every
        # dispatch boundary is the whole mechanism.
        tool_policy = None if deterministic else spec.tool_policy
        project_commands = self._project_commands()
        # #626: TEST runs the whole suite next, and IMPLEMENT kept timing out waiting on its
        # own run of it, so IMPLEMENT may not run the project's declared unit command as is.
        denied_unit_suite = (
            project_commands.get(_UNIT_SUITE_LABEL)
            if stage is Stage.IMPLEMENT and not deterministic
            else None
        )
        if denied_unit_suite:
            tool_policy = (tool_policy or ToolPolicy()).model_copy(
                update={"denied_commands": (denied_unit_suite,)}
            )
        # Honesty gate (#272): a lane that cannot translate the posture into a real provider
        # restriction (the interactive shim — its `agent()` call takes no tool argument) still
        # gets the policy on the WorkItem, but declared-but-unenforced must never be silent.
        # Resolved BEFORE the prompt render because #302 made it prompt-affecting: on such a
        # lane the posture is stated in-band, which is the only enforcement available there.
        unenforced_policy = tool_policy is not None and (
            not self._lane_enforces_tool_policy(lane)
            or (bool(tool_policy.denied_commands) and not self._lane_enforces_command_denials(lane))
        )
        # Permission posture (#304): the lane's declared default, tightened to RESTRICTED by a
        # write-denying stage posture — so `--dangerously-skip-permissions` is a decision made
        # here from (lane, stage), not a constant in the transport. None on the deterministic
        # lane, which runs no model and therefore has no permission gate to set.
        permission_posture = None if deterministic else self._permission_posture(lane, tool_policy)
        # A model-lane TEST on a cell that re-runs the declared test commands after the model.
        verifies_test_verdict = (
            stage is Stage.TEST and not deterministic and self._lane_verifies_test_verdict(lane)
        )
        # #655: a fix cycle with no product code in it. REVIEW reads only that range, and a
        # model TEST is pointed at the touched tests. The ENGINE-lane runner reads it itself.
        fix_cycle = (
            self._fix_cycle(run_id, task, stage)
            if stage in (Stage.TEST, Stage.REVIEW) and not deterministic else None
        )
        # #558: a model-lane TEST is told which tests the adapter maps from the diff.
        # The deterministic lane selects for itself inside the runner.
        impacted_tests = (
            self._impacted_tests_for_prompt(task, fix_cycle)
            if stage is Stage.TEST and not deterministic else None
        )
        # What ``fix_cycle_narrowed`` says this dispatch narrowed, if anything. Where the lane
        # re-runs the declared tests after a model TEST, that run reports its own scope.
        narrowed: str | None = None
        if fix_cycle is not None and stage is Stage.REVIEW:
            narrowed = "range_review"
        elif (
            fix_cycle is not None and fix_cycle.kind == "tests-only" and impacted_tests
            and not verifies_test_verdict
        ):
            narrowed = "touched_tests_prompt"
        prompt = render_prompt(
            stage,
            task_id=task_id,
            title=task.title,
            body=task.body,
            learnings=learnings,
            context=context,
            project_commands=project_commands,
            tool_posture_unenforced=unenforced_policy,
            denied_unit_suite=denied_unit_suite,
            # #390: the reviewer runs commands in this workspace, so tell it in-band when
            # nothing can prove the workspace's toolchain is its own. Stated on EVERY lane
            # with no declared hooks, not only the lane that also fails the #391 capability
            # check — the `worktree_origin_verification_skipped` notice is emitted from both
            # places. False everywhere else, so no other prompt changes a byte.
            worktree_origin_unverified=review_origin_unverified,
            impacted_tests=impacted_tests,
            # A model-lane TEST on a cell that re-runs the declared test commands is told
            # that run decides pass/fail (the cell's ``verifies_test_verdict`` capability).
            test_verdict_verified=verifies_test_verdict,
            # #613: DELIVER's keyword comes from the persisted setting, not a rule to remember.
            keep_open_issue=(
                task.issue_number if stage is Stage.DELIVER and task.keep_issue_open else None
            ),
            # #667: a dependent task's worktree is cut from its dependency's branch, so a model
            # left to pick the base picks that one.
            pr_base=self._expected_pr_base(task) if stage is Stage.DELIVER else None,
            # #614: a re-review after a survivor-driven fix cycle re-applies the named ones.
            open_mutants=task.open_mutants if stage is Stage.REVIEW else None,
            # #631: IMPLEMENT mutates a few of its own new lines, and REVIEW aims past those.
            self_mutation=stage is Stage.IMPLEMENT and asks_self_mutation(task),
            closed_mutants=task.closed_mutants if stage is Stage.REVIEW else None,
            # #672: which adapter the mutation-check command names, off the Run doc (#206).
            project_ref=(
                run.project_ref if stage in (Stage.IMPLEMENT, Stage.REVIEW) else None
            ),
            # #624: a REVIEW after a timed-out one continues from what that attempt ran.
            review_progress=task.review_progress if stage is Stage.REVIEW else None,
            pr_notes=task.pr_notes,  # #661: rendered for IMPLEMENT and DELIVER only
            cut_work=task.cut_work,  # #604: rendered for IMPLEMENT and REVIEW only
            fix_cycle=fix_cycle,  # #655: rendered for REVIEW only
        )
        role = task.agent_role if stage is Stage.IMPLEMENT and task.agent_role else spec.agent_role
        agent = self.project.agent_for(stage, role)
        # Multi-agent REVIEW (#73): one gate, consulted only for a model-lane REVIEW. It
        # re-reads the opt-in off the loaded Run doc and applies the lane/preset/capacity/
        # budget vetoes; None (the default, and every other stage) dispatches the byte-
        # identical plan-less path.
        plan = (
            None
            if deterministic
            else self._review_plan_for(
                task, stage=stage, run=run, lane=lane, util_pct=util_pct,
                learnings=learnings, context=context, fix_cycle=fix_cycle,
            )
        )
        timeout_s = spec.timeout_s
        if stage is Stage.IMPLEMENT:
            project_default, rejected = self._project_implement_timeout()
            if rejected is not None:
                self.store.append_event(
                    run_id,
                    {"ts": _now(), "type": "implement_timeout_rejected", "level": "warning",
                     "run_id": run_id, "task_id": task_id, "stage": stage.value,
                     "value": rejected,
                     "reason": "implement_timeout_s must be a positive int; using the default"},
                )
            timeout_s = implement_timeout_s(
                task.implementation_budget,
                spec_timeout_s=spec.timeout_s,
                project_default_s=project_default,
            )
        elif stage is Stage.REVIEW and not deterministic:
            timeout_s = self._review_dispatch_timeout(task, run_id, spec_timeout_s=spec.timeout_s)
        work = WorkItem.create(
            id=f"wi-{uuid.uuid4().hex[:12]}",
            run_id=run_id,
            task_id=task_id,
            stage=stage,
            prompt=prompt,
            schema_ref=spec.schema_ref,
            # #161 shipped ModelId (open NewType) but #194's mypy gate merged from a
            # sibling worktree that never saw it, so the trunk needs this cast (identity
            # at runtime). `model` is resolved from str sources (role default / pins).
            model=ModelId(model),
            effort=effort,
            agent=agent,
            lane_policy=lane,
            created_at=_now(),
            attempt=attempt,
            timeout_s=timeout_s,
            # Run in the task's worktree (folded from intake) so the headless lane stops
            # depending on process CWD. None on intake itself (it creates the worktree).
            cwd=task.context.get("worktree"),
            # Chain the task's provider session (design pass §2). None on the first
            # stage and after a failure (warm retry is deliberately off); a crash-
            # resume passes whatever ref survives — a dead session is the transport's
            # fallback-to-fresh, never a correctness problem. Provider-gated (#9): a
            # session id is provider-specific, so it only rides a stage whose lane
            # provider matches the ref's owner (NONE = untagged wildcard) — a claude ref
            # is never handed to codex or the reverse. Stage-gated (#542): REVIEW never
            # resumes the implementer's conversation — the reviewer is meant to be independent
            # of the author, so it starts fresh from the rendered prompt and the diff. Only a
            # warm retry of REVIEW's OWN failed attempt resumes (see _session_resumable_by).
            session_ref=(
                task.session_ref
                if task.session_provider in (None, Provider.NONE, lane.provider)
                and _session_resumable_by(stage, task.session_stage)
                else None
            ),
            checkpoint_tag=checkpoint_tag,
            reset_to=reset_to,
            salvage_anchor=salvage_anchor,
            # Deterministic ENGINE-lane runners (intake/test/deliver) read task context
            # structurally rather than re-parsing their own rendered prompt; model lanes
            # get None (they read the prompt). Same durable state, so it is hash-excluded.
            # A model TEST whose verdict the lane re-runs gets it too: that re-run is the
            # deterministic runner, and without baseline_failures/base_sha it counted
            # inherited red as caused and could never narrow to impacted tests.
            context=(
                self._deterministic_context(task, stage=stage, run=run)
                if deterministic or verifies_test_verdict
                else None
            ),
            # #5: the task's per-task port block, exported into the stage subprocess (BOTH
            # the model CLI and the deterministic test runner) so parallel worktrees don't
            # collide on dev/test-server ports. None until intake has allocated a block (and
            # for projects that don't opt in) — a clean no-op there. Hash-excluded: derived
            # from the same durable context (port_base) the prompt is.
            env=self._port_env_for_task(task),
            # #73: CONTENT, so it folds into content_hash (unlike cwd/context/env above).
            # None on every non-workflow dispatch — which is what keeps the plan-less
            # WorkItem/prompt/hash byte-identical to the pre-#73 shape.
            plan=plan,
            # #272: dispatch metadata like cwd/env — hash-excluded (see the field docstring).
            tool_policy=tool_policy,
            permission_posture=permission_posture,  # #304, hash-excluded for the same reason
            review_cycle=task.log_cycle,  # #546: names this pass's log files
        )
        # #314: persist the prompt that produced this dispatch, and fingerprint it, BEFORE
        # the commit below — evidence-first, matching commit_task_events' events-before-doc
        # ordering, so a `stage_dispatched` never names a prompt file that isn't on disk.
        # (The reverse order could; a crash here instead leaves an orphan prompt file for a
        # dispatch that never committed, which is inert.) The hash is over the FULL prompt,
        # not the possibly-capped file, so cross-stage prefix-drift comparison — the whole
        # point of recording it — is unaffected by any truncation.
        prompt_sha256 = hashlib.sha256(prompt.encode("utf-8")).hexdigest()
        prompt_dropped: int | None = None
        prompt_file = prompt_relpath(task_id, stage.value, attempt, cycle=work.review_cycle)
        # Commit the dispatch as a locked read-modify-write: re-check the lease and
        # that the stage hasn't advanced under us, so two concurrent next_work calls
        # can't both claim the task — the loser sees the moved lease/stage and raises.
        # On a resume, the outstanding lease is superseded by this fresh WorkItem
        # (a new work.id); capture the old id under the lock (#142) so the timeline can
        # be made self-describing — its `stage_dispatched` will never get a matching
        # `stage_recorded`, so a naive counter would over-count dispatches without it.
        superseded_lease: str | None = None
        # #642: what else was running TEST when this one started, and how loaded the host
        # was, so a TEST timeout can be attributed from events.jsonl alone. Read before the
        # lock (a slightly stale count is fine for attribution) and only for TEST.
        test_load: dict | None = None
        if stage is Stage.TEST:
            test_load = {
                "tests_in_flight": len(_tests_in_flight(self._sibling_tasks(run_id, task_id))),
                "load_avg_1m": _load_avg_1m(),
            }
            if task.test_wait_for_quiet:
                test_load["waited_for_quiet"] = True

        def _commit(t: Task) -> None:
            nonlocal superseded_lease
            if t.pending_work_item_id is not None and not resume:
                raise ContractError(
                    f"task {task_id} dispatch raced: lease {t.pending_work_item_id} taken"
                )
            if next_stage(t) is not stage:
                raise ContractError(f"task {task_id} stage advanced under dispatch of {stage.value}")
            if resume and t.pending_work_item_id is not None and t.pending_work_item_id != work.id:
                superseded_lease = t.pending_work_item_id
            begin_stage(t, stage, now=_now(), model=model, attempt=attempt, effort=effort)
            t.state = TaskState.RUNNING
            t.pending_work_item_id = work.id
            t.pending_content_hash = work.content_hash
            # #288: remember that THIS dispatch carried a panel plan, so record() can tell a
            # runner that ignored it (no sub_results) from a review nobody asked a panel of.
            t.pending_plan = work.plan is not None
            t.pending_fallback_model = None  # consumed into this dispatch's model
            t.not_before = None  # cooldown (if any) has elapsed — clear the stamp
            t.salvage_in_place = False  # consumed: this dispatch honored (or ignored) it
            if stage is Stage.TEST:
                t.test_wait_for_quiet = False  # #642: consumed by this TEST dispatch
            # Persist the intake KB fold (#72) into the durable context so it survives on
            # disk and renders in the later stages' prompts too (not just this dispatch's).
            if prior_learnings and "prior_learnings" not in t.context:
                t.context["prior_learnings"] = prior_learnings
            if ports_event is not None and ports_event["type"] == "ports_allocated":
                t.context["port_base"] = ports_event["port_base"]
                t.context["port_count"] = ports_event["port_count"]

        # #174: commit the task mutation and its bookkeeping events transactionally —
        # events appended FIRST, the task doc written LAST as the single durable commit
        # point — so a crash can never leave the task claiming a dispatch (pending lease
        # set / lease superseded) without the matching `stage_dispatched` (and, on a
        # resume, `lease_superseded`) already on disk. Events are built after `_commit`
        # runs so they can read `superseded_lease`, which the mutator captures under the
        # lock.
        def _dispatch_events(_t: Task) -> list[dict]:
            evs: list[dict] = [ports_event] if ports_event is not None else []
            # #142: when a resume supersedes an outstanding lease, retire the old
            # work_item_id with its own event FIRST — so a consumer scanning the timeline
            # sees the superseded dispatch closed out before the re-dispatch, and never
            # pairs a live `stage_recorded` against the stale lease.
            if superseded_lease is not None:
                evs.append(
                    {
                        "ts": _now(),
                        "type": "lease_superseded",
                        "run_id": run_id,
                        "task_id": task_id,
                        "stage": stage.value,
                        "attempt": attempt,
                        "work_item_id": superseded_lease,
                        "superseded_by": work.id,
                    }
                )
            event: dict = {
                "ts": _now(),
                "type": "stage_dispatched",
                "run_id": run_id,
                "task_id": task_id,
                "stage": stage.value,
                "attempt": attempt,
                "model": model,
                "effort": effort,
                "agent": agent,
                "work_item_id": work.id,
                # #314: the cost-shaping inputs of THIS call. `session_ref` is read off the
                # WorkItem, i.e. exactly what the transport is handed — so a #9
                # provider-mismatch suppression shows as null here rather than the ref the
                # task still holds, and the event describes what was SENT, not what was
                # computed. Unconditional (null when absent), unlike the #142/#288 markers:
                # a field that is only present sometimes cannot be aggregated, and its
                # absence is precisely what made continuity read as 0% across a whole run.
                "session_ref": work.session_ref,
                "prompt_sha256": prompt_sha256,
                "prompt_chars": len(prompt),
                "prompt_file": prompt_file,
                # #666: how many of the task's learnings this prompt left out (0 included).
                "learnings_withheld": learnings_withheld,
                # #676: how many recalled cross-run lessons are about another stage.
                "prior_learnings_withheld": prior_learnings_withheld,
            }
            # #642: TEST only, so every other stage's dispatch event stays byte-identical.
            if test_load is not None:
                event.update(test_load)
            # Self-describing re-dispatch (#142): stamp the resume marker and the lease it
            # supersedes so a reader can tell a genuine crash-recovery re-lease from a
            # fresh dispatch without joining on `work_item_id` against `stage_recorded`.
            if superseded_lease is not None:
                event["resume"] = True
                event["supersedes"] = superseded_lease
            # #288: a plan-bearing REVIEW dispatch says so in the timeline, with the lens set
            # it asked for — so "was a panel requested here?" is answerable from events.jsonl
            # alone, and the matching `review_plan_not_executed` (if any) has an opening half.
            # Conditional so every plan-less dispatch event stays byte-identical.
            if work.plan is not None:
                event["plan"] = True
                event["plan_lenses"] = [f.lens for f in work.plan.finders]
            evs.append(event)
            # #655: this prompt covers only the fix cycle's own change.
            if fix_cycle is not None and narrowed is not None:
                evs.append(
                    {
                        "ts": _now(),
                        "type": "fix_cycle_narrowed",
                        "level": "info",
                        "run_id": run_id,
                        "task_id": task_id,
                        "stage": stage.value,
                        "attempt": attempt,
                        "work_item_id": work.id,
                        "action": narrowed,
                        **fix_cycle.event_fields(),
                    }
                )
            if review_origin_rerouted_from is not None:
                evs.append(
                    {
                        "ts": _now(),
                        "type": "stage_rerouted_for_worktree_origin",
                        "level": "warning",
                        "run_id": run_id,
                        "task_id": task_id,
                        "stage": stage.value,
                        "attempt": attempt,
                        "work_item_id": work.id,
                        "reason": "adapter-declared REVIEW origin verification",
                        "from": (
                            f"{review_origin_rerouted_from.execution_mode.value}:"
                            f"{review_origin_rerouted_from.provider.value}"
                        ),
                        "to": f"{lane.execution_mode.value}:{lane.provider.value}",
                    }
                )
            if review_origin_skip_reason is not None:
                evs.append(
                    {
                        "ts": _now(),
                        "type": "execution_notice",
                        "level": "warning",
                        "notice": "worktree_origin_verification_skipped",
                        "run_id": run_id,
                        "task_id": task_id,
                        "stage": stage.value,
                        "attempt": attempt,
                        "work_item_id": work.id,
                        "expected_worktree": work.cwd,
                        "reason": review_origin_skip_reason,
                        "detail": (
                            "toolchain origin was not verified before REVIEW: "
                            f"{review_origin_skip_reason}"
                        ),
                    }
                )
            # #314: the persisted prompt was capped, so the `.prompt.txt` is not the whole
            # input. Warning-grade and explicit about how much was cut — the "never silent"
            # convention: the writer returned what it dropped, this call site emits it.
            if prompt_dropped is not None:
                evs.append(
                    {
                        "ts": _now(),
                        "type": "stage_prompt_truncated",
                        "severity": "warning",
                        "run_id": run_id,
                        "task_id": task_id,
                        "stage": stage.value,
                        "attempt": attempt,
                        "work_item_id": work.id,
                        "prompt_file": prompt_file,
                        "prompt_chars": len(prompt),
                        "written_chars": len(prompt) - prompt_dropped,
                        "dropped_chars": prompt_dropped,
                    }
                )
            # #272: ONE warning-grade notice per dispatch when the resolved lane does not
            # declare enforcement, so a read-only posture that is only a prompt convention on
            # that lane is visible in the event stream instead of quietly assumed.
            if unenforced_policy:
                evs.append(
                    {
                        "ts": _now(),
                        "type": "tool_policy_unenforced",
                        "severity": "warning",
                        "run_id": run_id,
                        "task_id": task_id,
                        "stage": stage.value,
                        "attempt": attempt,
                        "work_item_id": work.id,
                        "lane": f"{lane.execution_mode.value}:{lane.provider.value}",
                        "policy": tool_policy.model_dump() if tool_policy else None,
                    }
                )
            return evs

        def _locked_dispatch() -> bool:
            """Guard and commit one dispatch while excluding run-level parking."""
            nonlocal prompt_dropped

            # A caller may have rendered this prompt before another caller parked the run.
            # Re-check under the same run-level lock used by park_supervisor so no fresh
            # lease can commit after PARKED becomes durable.
            locked_run = self.store.load_run(run_id)
            if not resume and locked_run.state in (RunState.PAUSED, RunState.PARKED):
                return False

            # #678: `add_dependency` may have added an edge since this work item was built.
            # Refuse a first dispatch that should now wait, or whose INTAKE context names a
            # different set of dependency branches than the graph does; the next pass rebuilds.
            if not resume and not _has_started(task) and (
                self._awaits_dependency(locked_run, task)
                or (
                    stage is Stage.INTAKE
                    and self._dep_branches(locked_run, task)
                    != ((work.context or {}).get("dep_branches") or [])
                )
            ):
                return False

            # Interactive supervisor context gate (#259). The exact engine-rendered prompt
            # is already in memory, but no prompt artifact/event/WorkItem has crossed the
            # process boundary and no dispatch lease exists yet. The guard and possible
            # PARKED transition share this critical section with every fresh lease commit,
            # making this stage-boundary decision atomic across concurrent next_work calls.
            # Deterministic/headless dispatches do not traverse supervisor context, and a
            # crash resume already owns a lease, so neither is context-gated.
            if (
                supervisor_context is not None
                and not resume
                and lane.execution_mode is ExecutionMode.INTERACTIVE
            ):
                projection = supervisor_context.projected(
                    prompt, min_remaining_pct=supervisor_min_remaining_pct
                )
                if projection["should_park"]:
                    in_flight = self.in_flight(run_id)
                    if in_flight:
                        raise SupervisorParkDeferred(in_flight, projection)
                    reason = (
                        "supervisor context sensor unavailable"
                        if not projection["available"]
                        else "remaining supervisor context cannot safely carry the next "
                        "engine-rendered prompt"
                    )
                    self._park_supervisor_locked(
                        run_id,
                        reason=reason,
                        resume_command=(
                            supervisor_resume_command
                            or f"orchestrator --run {run_id} resume-supervisor"
                        ),
                        context=projection,
                    )
                    return False

            _, prompt_dropped = self.store.write_stage_prompt(
                task_id, prompt_filename(stage.value, attempt, cycle=work.review_cycle), prompt
            )
            self.store.commit_task_events(run_id, task_id, _commit, _dispatch_events)
            return True

        with self.store.with_dispatch_lock(run_id):
            committed = _locked_dispatch()
        if not committed:
            return None
        self._set_ref_state(run_id, task_id, TaskState.RUNNING)
        return work

    def _lane_enforces_tool_policy(self, lane: LanePolicy) -> bool:
        """Does the resolved lane translate a ``ToolPolicy`` into a real restriction (#272)?

        Read off the lane's ``CapabilityDescriptor`` (``enforces_tool_policy``), never
        hardcoded here — the transport that does the translation is the only honest source.
        An unregistered lane counts as NOT enforcing: the conservative reading, because it
        makes the gap visible rather than assuming protection the lane may not have."""
        try:
            return self.registry.describe(lane).enforces_tool_policy
        except NoRunnerError:
            return False

    def _lane_enforces_command_denials(self, lane: LanePolicy) -> bool:
        """Does the resolved lane turn ``ToolPolicy.denied_commands`` into a refusal (#626)?
        An unregistered lane counts as NOT enforcing, as in ``_lane_enforces_tool_policy``."""
        try:
            return self.registry.describe(lane).enforces_command_denials
        except NoRunnerError:
            return False

    def _lane_verifies_test_verdict(self, lane: LanePolicy) -> bool:
        """Whether the resolved cell lets the declared test commands decide a TEST verdict."""
        try:
            return self.registry.describe(lane).verifies_test_verdict
        except NoRunnerError:
            return False

    def _lane_verifies_worktree_origin(self, lane: LanePolicy) -> bool:
        """Whether the resolved cell structurally preflights REVIEW's disposable worktree."""
        try:
            return self.registry.describe(lane).verifies_worktree_origin
        except NoRunnerError:
            return False

    def _project_declares_worktree_origin(self) -> bool:
        """Whether the adapter opted into fresh provisioning or origin probes.

        Presence, rather than invoking either hook here, is deliberate: hook evaluation and
        command execution belong to the execution adapter. A broken hook therefore still
        routes to the contained runner, which turns the error into a loud refusal.
        """
        return any(
            callable(getattr(self.project, name, None))
            for name in ("fresh_install_paths", "worktree_origin_probes")
        )

    def _unconfirmed_workspace_origin(
        self, task: Task, result: StageResult
    ) -> dict[str, object] | None:
        """Did this REVIEW confirm that its workspace's runner imports its OWN source (#411)?

        Returns a notice dict when the answer is "no" or "nobody looked", else None. The
        event is emitted by the caller in ``_stage_events``, per the project's "the fold
        returns what it dropped, the engine emits" convention.

        Scoped to exactly the dispatches that were ASKED: a model-lane REVIEW whose prompt
        carried ``_WORKTREE_ORIGIN_UNVERIFIED_DIRECTIVE`` because the adapter declares
        neither #391 hook. Re-derived here from the same predicate the dispatch used rather
        than persisted, so the two cannot fall out of step. A project WITH the hooks proves
        origin structurally and is never asked, so it never reports and never events.

        Report-only, and deliberately so: #390 showed that prose alone does not hold (the
        directive was in the prompt for twenty-odd retrospectives that went on to trust a
        sibling worktree's test run), but a reviewer who ran no dynamic check at all can
        still review a diff correctly. Making the omission LOUD is the fix; making it
        blocking would reject honest reviews.
        """
        if result.stage is not Stage.REVIEW or result.status is not ResultStatus.SUCCESS:
            return None
        if Stage.REVIEW in task.deterministic_stages:
            return None  # no model read the prompt, so nothing was asked of it
        if self._project_declares_worktree_origin():
            return None
        reported = (result.structured_output or {}).get("workspace_origin")
        if reported == "confirmed":
            return None
        if reported == "mismatched":
            return {"kind": "mismatched", "reported": "mismatched"}
        return {
            "kind": "not_checked",
            "reported": reported if isinstance(reported, str) else None,
        }

    def _permission_posture(
        self, lane: LanePolicy, tool_policy: ToolPolicy | None
    ) -> PermissionPosture:
        """The permission gate this dispatch runs under (#304): the LANE's declared default,
        tightened to RESTRICTED by a write-denying STAGE posture.

        Only ever tightened, never loosened — a lane that declares RESTRICTED keeps it for
        every stage, while a lane that declares BYPASS still loses blanket permission on a
        read-only stage. An unregistered lane falls back to BYPASS: it is today's behavior for
        a lane whose descriptor states nothing, and it cannot mask a gap, because such a lane
        has no runner and fails at dispatch anyway (unlike ``_lane_enforces_tool_policy``,
        where the conservative reading is what makes the gap visible)."""
        if tool_policy is not None and not tool_policy.allow_file_writes:
            return PermissionPosture.RESTRICTED
        try:
            return self.registry.describe(lane).permission_posture
        except NoRunnerError:
            return PermissionPosture.BYPASS

    def _skip_optimize_if_non_code(self, run_id: str, task: Task) -> bool:
        """Record OPTIMIZE as SKIPPED when every file the task changed is non-code.

        The changed files are the task's OWN change: ``base_sha`` is captured by INTAKE
        AFTER any dependency branches are composed in (#216), so ``base_sha``..worktree
        excludes dep code. On a review fix cycle the range is the CYCLE's own change (#564):
        ``Task.review_fix_base_sha`` (the commit the rejecting review saw)..worktree, because
        the first cycle's OPTIMIZE already had its pass over the earlier source change — a
        cycle that only added a test has nothing new to speed up. With no recorded review
        commit the range falls back to ``base_sha``; the range used is on the record and the
        ``optimize_skipped_non_code`` event (``diff_range``/``diff_from``). Read with the same
        helper the TEST stage's impacted-test selection uses (committed + uncommitted tracked
        changes + untracked files), then classified by the pure ``non_code.classify_non_code`` against the project's
        ``non_code_globs`` (or the defaults).

        Never skips on uncertainty: a missing ``base_sha``/worktree or a failed git read
        returns False — OPTIMIZE dispatches normally — and emits an
        ``optimize_skip_check_failed`` notice saying why. A broken ``non_code_globs``
        declaration falls back to the defaults and is evented (``non_code_globs_invalid``).
        Returns True only once the SKIPPED record and its ``optimize_skipped_non_code`` event
        are committed together; if the stage moved under us (a concurrent dispatch), nothing
        is written and the normal path takes over."""
        globs, glob_notice = resolve_non_code_globs(self.project)
        if glob_notice is not None:
            self.store.append_event(
                run_id,
                {"ts": _now(), "type": "non_code_globs_invalid", "level": "warning",
                 "run_id": run_id, "task_id": task.task_id, "detail": glob_notice,
                 "globs": list(globs)},
            )
        if not globs:
            # The project declared that nothing is non-code: it opted out of the skip, so
            # OPTIMIZE always dispatches (even over an empty change) and there is no read.
            return False
        base_sha = task.context.get("base_sha")
        worktree = task.context.get("worktree")
        # #564: a review fix cycle classifies its own diff, from the commit the rejecting
        # review saw; otherwise (first cycle, or no recorded commit) the whole task's.
        diff_from, diff_range = (
            (task.review_fix_base_sha, "review_fix_cycle") if task.review_fix_base_sha
            else (base_sha, "base_sha")
        )
        why: str | None = None
        changed: list[str] | None = None
        if not diff_from:
            why = "no base_sha in the task context"
        elif not worktree or not Path(str(worktree)).is_dir():
            why = "task worktree missing"
        else:
            try:
                changed = test_changed_files(str(worktree), str(diff_from))
            except Exception as exc:  # noqa: BLE001 - uncertainty dispatches, never skips
                why = f"git read raised {type(exc).__name__}: {exc}"
            else:
                if changed is None:
                    why = f"git diff against {diff_range} {str(diff_from)[:12]} failed"
        if changed is None:
            self.store.append_event(
                run_id,
                {"ts": _now(), "type": "optimize_skip_check_failed", "level": "info",
                 "run_id": run_id, "task_id": task.task_id, "stage": Stage.OPTIMIZE.value,
                 "reason": why or "changed files unknown",
                 "diff_range": diff_range, "diff_from": str(diff_from) if diff_from else None,
                 "detail": "could not tell whether the change is code; dispatching OPTIMIZE"},
            )
            return False
        verdict = classify_non_code(changed, globs)
        if not verdict.all_non_code:
            return False
        shown = list(verdict.non_code[:_NON_CODE_FILES_CAP])
        output = {
            "skipped_reason": "non_code",
            "changed_files": shown,
            "changed_files_count": len(verdict.non_code),
            "non_code_globs": list(globs),
            "diff_range": diff_range,
            "diff_from": str(diff_from),
        }
        now = _now()

        event = {
            "ts": now, "type": "optimize_skipped_non_code", "level": "info",
            "run_id": run_id, "task_id": task.task_id, "stage": Stage.OPTIMIZE.value,
            "changed_files": shown, "changed_files_count": len(verdict.non_code),
            "changed_files_truncated": len(verdict.non_code) > len(shown),
            "non_code_globs": list(globs),
            "diff_range": diff_range, "diff_from": str(diff_from),
        }
        # This cycle ran no pass, so an earlier cycle's revert note is no longer current.
        return self._commit_stage_skip(
            run_id, task.task_id, Stage.OPTIMIZE, now=now, output=output, event=event,
            stale_context=(OPTIMIZE_REVERT_KEY,),
        )

    def _commit_stage_skip(
        self, run_id: str, task_id: str, stage: Stage, *,
        now: str, output: dict, event: dict, stale_context: tuple[str, ...] = (),
    ) -> bool:
        """Record ``stage`` as SKIPPED on the engine lane at $0, together with ``event``, and
        drop the ``stale_context`` keys. False, with nothing written, when the stage is no
        longer a fresh next stage (a concurrent dispatch)."""

        def _skip(t: Task) -> None:
            rec = t.stages[stage]
            if (
                rec.status is not StageStatus.PENDING
                or t.pending_work_item_id is not None
                or next_stage(t) is not stage
            ):
                raise _SkipRaced
            rec.status = StageStatus.SKIPPED
            rec.started_at = now
            rec.completed_at = now
            rec.model = ENGINE_MODEL
            rec.provider = Provider.NONE
            rec.lane = ExecutionMode.ENGINE
            rec.cost_usd = 0.0
            rec.output = dict(output)
            for key in stale_context:
                t.context.pop(key, None)

        try:
            self.store.commit_task_events(run_id, task_id, _skip, [event])
        except _SkipRaced:
            return False
        return True

    def _fix_cycle(self, run_id: str, task: Task, stage: Stage) -> FixCycle | None:
        """The review fix cycle ``stage`` may be narrowed to (#655), or None for the full path.

        Read again at every dispatch and never stored, because a later stage may still touch
        product code (a model DELIVER edits docstrings), which must bring the full REVIEW back.
        A range that cannot be trusted is evented as ``fix_cycle_check_failed``, and an unusable
        ``test_file_globs`` as ``test_file_globs_invalid``. A task with no review fix cycle does
        no git read."""
        if not task.review_fix_base_sha:
            return None
        globs, glob_notice = resolve_test_file_globs(self.project)
        common = {"run_id": run_id, "task_id": task.task_id, "stage": stage.value}
        if glob_notice is not None:
            self.store.append_event(
                run_id, {"ts": _now(), "type": "test_file_globs_invalid", "level": "warning",
                         **common, "detail": glob_notice, "globs": list(globs)},
            )
        cycle, why = read_fix_cycle(
            task.context.get("worktree"), task.review_fix_base_sha,
            task.context.get("base_sha"), globs,
        )
        if why is not None:
            self.store.append_event(
                run_id, {"ts": _now(), "type": "fix_cycle_check_failed", "level": "info",
                         **common, "diff_from": task.review_fix_base_sha, "reason": why,
                         "detail": "could not tell what the fix cycle changed; "
                                   "running the stage in full"},
            )
        return cycle

    def _skip_simplify_on_fix_cycle(self, run_id: str, task: Task) -> bool:
        """Record SIMPLIFY as SKIPPED on a fix cycle that changed no product code (#655). The
        first cycle's SIMPLIFY already had its pass over the code. True once it is recorded."""
        cycle = self._fix_cycle(run_id, task, Stage.SIMPLIFY)
        if cycle is None:
            return False
        now = _now()
        fields = cycle.event_fields()
        return self._commit_stage_skip(
            run_id, task.task_id, Stage.SIMPLIFY, now=now,
            output={"skipped_reason": "review_fix_cycle", **fields},
            event={"ts": now, "type": "fix_cycle_narrowed", "level": "info", "run_id": run_id,
                   "task_id": task.task_id, "stage": Stage.SIMPLIFY.value,
                   "action": "skipped", **fields},
        )

    def _sync_base_before_deliver(self, run_id: str, task: Task) -> tuple[str, Task]:
        """Merge the task's moved base into its worktree before DELIVER (#585), and return
        ``(action, task)``.

        ``dispatch``: DELIVER dispatches as before. The branch already contains the base, the
        sync was skipped (no remote, failed fetch, dirty tree, ...), or a clean merge
        happened in a pipeline with no TEST stage to re-run. ``reenter``: a clean merge
        re-opened TEST, or a conflict re-opened IMPLEMENT with the conflicting paths as a
        learning, so the caller resolves the next stage again. ``parked``: conflicts reached
        ``max_attempts - 1`` cycles, or there is no IMPLEMENT to resolve them, so the task
        waits for a human (BLOCKED_ON_HUMAN, not FAILED, since the work is intact).
        ``raced``: the task moved under us; the caller returns None and the next tick starts
        from the task's current state.

        Every call emits one ``base_sync`` event naming the outcome. When the recorded
        ``base_sha`` is an ancestor of the base tip it is moved to the tip
        (``base_sha_from``/``base_sha_to`` on the event), so later ``base_sha..HEAD`` reads
        (test selection, diff stat, the non-code check) still see only the task's change.

        A merged or conflicting base also leaves a ``Task.baseline_refresh`` request (#671):
        INTAKE's baselines say nothing about what is already red on it. It is only recorded
        here, because this runs on the scheduler's thread; the next TEST or ENGINE-lane
        DELIVER measures. A conflict leaves one too, since the base then arrives through
        IMPLEMENT's (or a human's) merge."""
        worktree = str(task.context.get("worktree") or "")
        old_base = str(task.context.get("base_sha") or "") or None
        sync: BaseSyncOutcome = sync_base(
            worktree, base_sha=old_base, project_base=project_base_branch(self.project)
        )
        conflict = sync.outcome == BASE_SYNC_CONFLICT
        if conflict and (
            task.base_sync_conflicts >= task.max_attempts - 1
            or Stage.IMPLEMENT not in task.pipeline
        ):
            action = "parked"
        elif conflict:
            action = "reopen_implement"
        elif sync.outcome == BASE_SYNC_SYNCED and Stage.TEST in task.pipeline:
            action = "rerun_test"
        else:
            action = "deliver"
        event: dict = {
            "ts": _now(), "type": "base_sync",
            "level": "warning" if sync.outcome in (BASE_SYNC_CONFLICT, "skipped") else "info",
            "run_id": run_id, "task_id": task.task_id, "stage": Stage.DELIVER.value,
            "outcome": sync.outcome, "action": action, "base_ref": sync.base_ref,
            "base_tip": sync.base_tip, "head_before": sync.head_before,
            "head_after": sync.head_after,
        }
        if sync.reason:
            event["reason"] = sync.reason
        if conflict:
            event["conflicts"] = list(sync.conflicts)
            event["conflicts_count"] = sync.conflicts_count
        if sync.advance_base_sha:
            event["base_sha_from"] = old_base
            event["base_sha_to"] = sync.advance_base_sha
        reason = (
            f"merging {sync.base_ref} into the task branch conflicts in "
            f"{sync.conflicts_count} file(s): {', '.join(sync.conflicts)}"
        )
        events: list[dict] = [event]
        if action == "parked":
            why = (
                "no IMPLEMENT stage to resolve them" if Stage.IMPLEMENT not in task.pipeline
                else f"{task.base_sync_conflicts} conflict cycle(s) already spent"
            )
            events += [
                {"ts": _now(), "type": "base_sync_exhausted", "level": "warning",
                 "run_id": run_id, "task_id": task.task_id, "stage": Stage.DELIVER.value,
                 "base_ref": sync.base_ref, "conflicts": list(sync.conflicts),
                 "conflicts_used": task.base_sync_conflicts,
                 "conflicts_budget": task.max_attempts - 1, "detail": why},
                {"ts": _now(), "type": "held_for_approval", "run_id": run_id,
                 "task_id": task.task_id, "what": "base_sync:deliver"},
            ]

        def _apply(t: Task) -> None:
            if (
                t.pending_work_item_id is not None
                or next_stage(t) is not Stage.DELIVER
                or t.stages[Stage.DELIVER].status is not StageStatus.PENDING
            ):
                raise _SkipRaced
            if sync.advance_base_sha:
                t.context["base_sha"] = sync.advance_base_sha
            if (conflict or sync.outcome == BASE_SYNC_SYNCED) and sync.base_ref and sync.base_tip:
                t.baseline_refresh = BaselineRefreshRequest(
                    base_ref=sync.base_ref, base_tip=sync.base_tip,
                    tests_due=Stage.TEST in t.pipeline,
                )
            if action == "rerun_test":
                reset_for_fix_cycle(t, Stage.TEST, cause="base sync")
                t.base_sync_cycles += 1
            elif action == "reopen_implement":
                reset_for_fix_cycle(t, Stage.IMPLEMENT, cause="base sync")
                t.base_sync_cycles += 1
                t.base_sync_conflicts += 1
                t.learnings.append(Learning(
                    kind="base_conflict", stage=Stage.DELIVER,
                    text=f"base sync before DELIVER: {reason}. The engine aborted its merge. In "
                    f"the task worktree run `git fetch origin` and `git merge {sync.base_ref}`, "
                    "resolve those conflicts keeping both the base's changes and this task's, "
                    "and commit the merge.",
                ))
                # Same boundary as a test fix cycle: act from the learning, not a session.
                t.session_ref = None
                t.session_provider = None
                t.session_stage = None
                t.state = TaskState.RETRYING
            elif action == "parked":
                t.state = TaskState.BLOCKED_ON_HUMAN
                t.pending_approval_what = "base_sync:deliver"
                t.last_error = (
                    f"base sync before DELIVER: {reason}. Merge {sync.base_ref} into the "
                    "task branch by hand, then approve to deliver."
                )

        try:
            task = self.store.commit_task_events(run_id, task.task_id, _apply, events)
        except _SkipRaced:
            self.store.append_event(run_id, {**event, "action": "raced"})
            return "raced", task
        if action == "reopen_implement":
            self._set_ref_state(run_id, task.task_id, TaskState.RETRYING)
        if action == "parked":
            self._set_ref_state(run_id, task.task_id, TaskState.BLOCKED_ON_HUMAN)
            self._notify_blocked(
                run_id, task, stage=Stage.DELIVER, gate="base_sync",
                reason=f"base sync before DELIVER: {reason}",
            )
            return "parked", task
        if action in ("rerun_test", "reopen_implement"):
            return "reenter", task
        return "dispatch", task

    def _impacted_tests_for_prompt(
        self, task: Task, cycle: FixCycle | None = None
    ) -> list[str] | None:
        """The impacted test files for a model-lane TEST prompt (#558), or None.

        Same engine-side selection the deterministic runner uses (the engine's own git read
        of ``base_sha``..worktree, then the adapter's optional ``impacted_tests`` hook), so
        the two lanes cannot disagree about what "the tests for the changed files" are.
        A tests-only fix ``cycle`` maps its own files instead, as the runner does (#655).
        Advisory only: any error, or any full-suite fallback, yields None and the prompt is
        unchanged."""
        base_sha = task.context.get("base_sha")
        worktree = task.context.get("worktree")
        if not (base_sha and worktree and Path(str(worktree)).is_dir()):
            return None
        try:
            changed = (
                list(cycle.changed_files) if cycle is not None and cycle.kind == "tests-only"
                else test_changed_files(str(worktree), str(base_sha))
            )
            selection = select_tests(self.project, changed, cwd=str(worktree))
        except Exception:  # noqa: BLE001 - a prompt hint must never fail the dispatch
            return None
        return list(selection.files) if selection.scope == "impacted" else None

    # --- multi-agent REVIEW plan (#73) -----------------------------------------
    def _review_dispatch_timeout(self, task: Task, run_id: str, *, spec_timeout_s: int) -> int:
        """Pick a model REVIEW dispatch's limit (#624) and event any departure from the spec.

        The diff is measured only when it can matter (no budget on the task), with the same
        bounded engine-side read the review plan uses; a failed read keeps the default and
        the event says the diff was unmeasured. An unusable adapter value is evented as
        ``review_timeout_rejected``; a limit other than the spec's as ``review_timeout_set``."""
        project_default, rejected = self._project_review_timeout()
        if rejected is not None:
            self.store.append_event(
                run_id,
                {"ts": _now(), "type": "review_timeout_rejected", "level": "warning",
                 "run_id": run_id, "task_id": task.task_id, "stage": Stage.REVIEW.value,
                 "value": rejected,
                 "reason": "review_timeout_s must be a positive int; using the default"},
            )
        diff_lines: int | None = None
        if task.review_budget is None:
            stat = self._deterministic_diff_stat(task)
            diff_lines = stat.lines if stat is not None else None
        seconds, reason = review_timeout_s(
            task.review_budget,
            spec_timeout_s=spec_timeout_s,
            project_default_s=project_default,
            diff_lines=diff_lines,
        )
        if seconds != spec_timeout_s:
            self.store.append_event(
                run_id,
                {"ts": _now(), "type": "review_timeout_set", "run_id": run_id,
                 "task_id": task.task_id, "stage": Stage.REVIEW.value,
                 "timeout_s": seconds, "reason": reason,
                 "budget": task.review_budget.value if task.review_budget else None,
                 "diff_lines": diff_lines, "long_diff_lines": _REVIEW_LONG_DIFF_LINES},
            )
        return seconds

    def _deterministic_diff_stat(self, task: Task) -> DiffStat | None:
        """Measure the change under review with a bounded, best-effort ENGINE-lane git read
        (``git diff --numstat <base_sha>..HEAD`` in the task's worktree).

        This is the ONLY size signal the finder-set relaxation ladder may consult, precisely
        because it is the engine's own measurement rather than anything a model reported about
        its own work (an implementer that under-reports ``files_changed`` must not be able to
        talk itself into a thinner review — design §1's ``DETERMINISTIC_ONLY_KEYS`` rule).

        Returns None on ANY error, missing input, or unreadable output, and the caller then
        applies NO relaxation — failing toward the full panel, i.e. more scrutiny. Called only
        while building a plan, so the plan-less path performs zero extra I/O."""
        base_sha = task.context.get("base_sha")
        worktree = task.context.get("worktree")
        if not (base_sha and worktree and Path(str(worktree)).is_dir()):
            return None
        try:
            proc = subprocess.run(  # noqa: S603
                ["git", "diff", "--numstat", f"{base_sha}..HEAD"],  # noqa: S607
                cwd=str(worktree), capture_output=True, text=True, timeout=30,
            )
        except (OSError, subprocess.SubprocessError):
            return None
        if proc.returncode != 0:
            return None
        files = lines = 0
        changed_files: list[str] = []
        for row in proc.stdout.splitlines():
            cols = row.split("\t")
            if len(cols) < 3:
                continue
            files += 1
            changed_files.append("\t".join(cols[2:]))
            # A binary file reports "-\t-\t<path>": it counts as a touched FILE but adds no
            # line count — never inflate, never crash on the sentinel.
            for col in cols[:2]:
                if col.isdigit():
                    lines += int(col)
        return DiffStat(files=files, lines=lines, changed_files=tuple(changed_files))

    def _review_plan_for(
        self,
        task: Task,
        *,
        stage: Stage,
        run: Run,
        lane: LanePolicy,
        util_pct: float,
        learnings: str,
        context: dict,
        fix_cycle: FixCycle | None = None,
    ) -> ReviewPlan | None:
        """The single gate deciding whether THIS dispatch carries a multi-agent REVIEW plan.

        Consulted only for a model-lane REVIEW stage. The opt-in is re-read from the LOADED
        Run doc (``run.review_workflow``), never from engine memory — every CLI subcommand
        rebuilds the Engine from constructor defaults, so a create-time-only setting would be
        gone by the next subcommand (#206).

        Vetoes, in order (each emits ``review_workflow_skipped`` with its reason, so a run
        that opted in never silently gets the single-reviewer path):

        - the resolved lane's descriptor does not declare ``supports_plan`` (codex has no
          sub-agent primitive) — the plan is in ``content_hash``, so lane and hash must agree;
        - the task's lane preset is MICRO/LITE (they exist to be cheap);
        - capacity says this dispatch is not in the NORMAL band (under load, one reviewer);
        - the run's remaining budget has thinned past the cost router's top band.

        ``learnings`` and ``context`` are what this dispatch's own prompt renders, so the
        finders and the single reviewer read the same history (#666).

        Returns the rendered plan, or None to dispatch the byte-identical plan-less path."""
        if stage is not Stage.REVIEW or not run.review_workflow:
            return None

        def _veto(reason: str, **extra: object) -> None:
            self.store.append_event(
                run.run_id,
                {"ts": _now(), "type": "review_workflow_skipped", "run_id": run.run_id,
                 "task_id": task.task_id, "stage": stage.value, "reason": reason, **extra},
            )

        try:
            supports_plan = self.registry.describe(lane).supports_plan
        except NoRunnerError:
            supports_plan = False
        if not supports_plan:
            _veto("lane_cannot_execute_plan",
                  lane=f"{lane.execution_mode.value}:{lane.provider.value}")
            return None
        if task.execution_lane in (ExecutionLane.MICRO, ExecutionLane.LITE):
            _veto("cheap_lane_preset", execution_lane=task.execution_lane.value)
            return None
        if self.capacity.dispatch_band(util_pct, self.capacity.downgrade_threshold) is not (
            DispatchBand.NORMAL
        ):
            _veto("capacity_band", util_pct=util_pct)
            return None
        remaining = self._remaining_budget_fraction(run)
        if self.cost_router.route(remaining).lane is not ExecutionLane.FULL:
            _veto("budget_thinning", remaining_fraction=round(remaining, 4))
            return None
        return render_review_plan(
            task_id=task.task_id,
            title=task.title,
            body=task.body,
            learnings=learnings,
            context=context,
            project_commands=self._project_commands(),
            agent_for=self.project.agent_for,
            # ENGINE-lane deterministic relaxation signals ONLY, passed explicitly so
            # render_review_plan never has to reach into the model-writable context for them.
            change_class=(
                "docs-only" if task.context.get("change_class") == "docs-only" else None
            ),
            diff_stat=self._deterministic_diff_stat(task),
            no_disposable_workspace=not self._lane_enforces_tool_policy(lane),
            open_mutants=task.open_mutants,
            closed_mutants=task.closed_mutants,
            review_progress=task.review_progress,
            project_ref=run.project_ref,
            cut_work=task.cut_work,
            fix_cycle=fix_cycle,
        )

    @staticmethod
    def _lease_mismatch(
        task: Task, run_id: str, result: StageResult
    ) -> tuple[str, str] | None:
        """PURE lease check: ``(reason_code, message)`` when ``result`` does not answer the
        task's outstanding dispatch, else ``None``. No I/O, no events (#311).

        The check RETURNS its rejection instead of raising it so the refusal can be BOTH
        raised and audited: the pure function reports what it rejected and the engine call
        site emits the ``result_rejected`` event (the CLAUDE.md "pure fold returns, only
        the engine caller emits" convention). ``reason_code`` is the stable machine-readable
        field on that event; the message is the human/CLI text of the ``ContractError``.

        Called TWICE per ``record`` (#277): once lock-free as the cheap early reject
        (BEFORE the first side effect, the ledger row), and again on the freshly-loaded
        doc inside the locked commit — the authoritative check that makes two concurrent
        duplicate records mutually exclusive (the loser sees the cleared lease under the
        lock and raises). Both call sites emit ``result_rejected``, so a refused result is
        loud in the run's durable log and not just an exception on the caller's stderr.

        The schema_version check comes FIRST (#275): if the runner and the engine do not
        agree on what a StageResult *is*, every field-level comparison below is reading a
        contract it cannot trust, and the actionable error is the version mismatch rather
        than whichever field happened to move. There is no migration ladder for the work
        plane — a WorkItem/StageResult is in-flight wire traffic, not an archive, so exactly
        one version is supported and an off-version result is refused rather than guessed
        at. Refusing here (not in a Pydantic validator) is deliberate: this is the boundary
        that already emits ``result_rejected``, so an off-version runner shows up in the
        run's durable log with a reason code instead of as a parse error on someone's
        stderr, and the raw result JSON still deserializes for a human to inspect.

        A result is only valid against the WorkItem currently outstanding for this
        task. No outstanding dispatch (pending is None) => a replay/duplicate; reject
        so a stale result can never be re-folded into an already-advanced stage.
        content_hash is an echoed string — on the interactive lane the supervisor
        hand-assembles the WorkItem JSON, so a truncated/wrong-item paste is entirely
        possible (#311, live in ``batch-next5b``) and must never be folded silently. The
        result also carries its OWN stage/model/attempt/run_id, and those drive pricing
        (result.model) and which stage record we fold into (result.stage). Bind them all to
        what was actually dispatched so a buggy runner or hand-edited result can't complete
        the wrong stage or price the wrong model. task.current_stage is the dispatched stage
        (begin_stage set it; a dispatch is outstanding).
        """
        if result.schema_version not in SUPPORTED_WORK_VERSIONS:
            return ("schema_version_unsupported", (
                f"result schema_version {result.schema_version!r} is not one this engine "
                f"speaks ({', '.join(sorted(SUPPORTED_WORK_VERSIONS))}) — the runner that "
                "produced it is built against a different StageResult contract. Update the "
                "runner (or the engine) so both sides agree; the result was NOT recorded."
            ))
        if task.pending_work_item_id is None:
            return ("no_dispatch_outstanding", (
                f"no dispatch outstanding for task {result.task_id} — refusing replayed result "
                f"{result.work_item_id}"
            ))
        if result.work_item_id != task.pending_work_item_id:
            return ("work_item_id_mismatch", (
                f"result work_item_id {result.work_item_id} != pending {task.pending_work_item_id}"
            ))
        if result.content_hash != task.pending_content_hash:
            return ("content_hash_mismatch", (
                "result content_hash does not match the dispatched WorkItem "
                f"(dispatched {_hash_preview(task.pending_content_hash)}, "
                f"received {_hash_preview(result.content_hash)}) — echo the WorkItem's "
                "content_hash verbatim; never retype or abbreviate it"
            ))
        if result.run_id != run_id:
            return ("run_id_mismatch", f"result run_id {result.run_id} != dispatched {run_id}")
        dispatched_stage = task.current_stage
        if result.stage is not dispatched_stage:
            return ("stage_mismatch", f"result stage {result.stage} != dispatched "
                                      f"{dispatched_stage}")
        dispatched = task.stages[dispatched_stage]
        if result.model != dispatched.model:
            return ("model_mismatch",
                    f"result model {result.model!r} != dispatched {dispatched.model!r}")
        if result.attempt != dispatched.attempt:
            return ("attempt_mismatch",
                    f"result attempt {result.attempt} != dispatched {dispatched.attempt}")
        return None

    def _emit_result_rejected(
        self, run_id: str, task: Task, result: StageResult, mismatch: tuple[str, str]
    ) -> None:
        """Audit a refused StageResult (#311) — warning-grade, engine-emitted.

        The refusal itself is a ``ContractError`` the caller sees; this makes it survive in
        ``events.jsonl`` too, so a supervisor that garbles a hash (or pastes one from
        another in-flight WorkItem) leaves a trace in the run's durable log instead of a
        run that "looks clean". Hashes are previewed, not dumped, so the truncation that
        motivated this is visible without two 64-char digests per line."""
        reason, message = mismatch
        self.store.append_event(
            run_id,
            {"ts": _now(), "type": "result_rejected", "level": "warning", "run_id": run_id,
             "task_id": result.task_id, "stage": result.stage.value,
             "attempt": result.attempt, "reason": reason,
             "work_item_id": result.work_item_id,
             "dispatched_work_item_id": task.pending_work_item_id,
             "content_hash": _hash_preview(result.content_hash),
             "dispatched_content_hash": _hash_preview(task.pending_content_hash),
             "detail": message},
        )

    def _audit_commit_attribution(
        self, run_id: str, task: Task, result: StageResult, *, since_sha: str | None
    ) -> None:
        """Post-hoc check that the commits a checkpoint stage produced carry NO model/agent
        attribution trailer (#322) — the verification half of #317's prompt directive.

        WHY it exists: the directive is the only thing standing between a harness's standing
        "sign your commits" instruction and a trailer in permanent history, and a directive
        is not a guarantee. It has already failed twice here — ``batch-headless-1`` and
        ``batch-headless-2`` each merged a commit signed ``Claude Opus 4.5``, a model NEITHER
        run dispatched — and both times the only detector was a human reading ``git log``.

        WHICH commits: ``<previous checkpoint or base_sha>..<this stage's checkpoint sha>``
        in the task's own worktree — exactly the commits this stage added, so each new commit
        is scanned once rather than the whole branch being re-scanned every stage. Only the
        first-parent line is read, so trunk commits that the pre-DELIVER base sync (#585)
        merged in are not reported as this run's.

        REPORT-ONLY, never amend — that is how the "rewrite already-pushed history" hazard is
        avoided rather than merely survived. DELIVER pushes its branch BEFORE its checkpoint
        lands, so by the time any engine-side check can see the commit it is already remote;
        amending would fork the PR's history under the reviewer. The honest scope is a
        warning-grade ``commit_attribution_trailer_found`` event (one per offending commit,
        with the offending line as evidence) that a human or CI can act on.

        Never-silent about ITSELF: every call emits one ``commit_attribution_scanned``
        carrying the range, how many commits it read, how many it flagged, whether the cap
        truncated it, and — when it could not run at all — a ``skipped`` reason. "Clean" and
        "never looked" must not read alike in the log, which is the same defect class the
        check exists to close.

        Best-effort (ENGINE lane, no model): any git or filesystem failure degrades to a
        recorded skip. This is an audit; it must never fail a stage that otherwise succeeded.
        """
        stage_ctx = {
            "run_id": run_id, "task_id": result.task_id, "stage": result.stage.value,
            "attempt": result.attempt,
        }

        def _scanned(**fields: object) -> None:
            self.store.append_event(
                run_id,
                {"ts": _now(), "type": "commit_attribution_scanned", **stage_ctx,
                 "commits": 0, "flagged": 0, "capped": False, "range": None,
                 "skipped": None, **fields},
            )

        worktree = task.context.get("worktree")
        if not worktree or not Path(str(worktree)).is_dir():
            _scanned(skipped="no_worktree")
            return
        head = (result.checkpoint or {}).get("sha") or "HEAD"
        # The lower bound: this stage's own starting point. base_sha is the fallback for the
        # FIRST checkpoint stage, which has no previous checkpoint to diff against.
        since = since_sha or task.context.get("base_sha")
        if not since:
            # No anchor means no bounded range, and an unbounded ``git log <head>`` would
            # scan the project's entire history and flag every pre-existing human commit.
            # Refusing is the correct answer; recording the refusal is what keeps it honest.
            _scanned(skipped="no_base")
            return
        rev = f"{since}..{head}"
        try:
            # --first-parent: the pre-DELIVER base sync (#585) merges trunk into the task
            # branch, and the commits it brings in are other people's, trailers and all.
            # Only the branch's own line (its commits and that merge) is this run's.
            proc = subprocess.run(  # noqa: S603
                ["git", "log", "--first-parent",  # noqa: S607
                 f"-n{_ATTRIBUTION_SCAN_COMMIT_CAP + 1}", "--format=%H%x1f%B%x1e", rev],
                cwd=str(worktree), capture_output=True, text=True, timeout=30,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            _scanned(range=rev, skipped=f"git_error: {type(exc).__name__}")
            return
        if proc.returncode != 0:
            # An unresolvable anchor (a checkpoint tag pruned, a rebased branch) is the
            # common cause: report it, don't guess a wider range.
            _scanned(range=rev, skipped="git_error: rev_unreadable")
            return

        commits: list[tuple[str, str]] = []
        for record_text in proc.stdout.split("\x1e"):
            entry = record_text.strip("\n")
            if not entry.strip():
                continue
            sha, _, message = entry.partition("\x1f")
            commits.append((sha.strip(), message))
        capped = len(commits) > _ATTRIBUTION_SCAN_COMMIT_CAP
        commits = commits[:_ATTRIBUTION_SCAN_COMMIT_CAP]

        flagged = scan_commits(commits)
        for offender in flagged:
            self.store.append_event(
                run_id,
                {"ts": _now(), "type": "commit_attribution_trailer_found", "level": "warning",
                 **stage_ctx, **offender},
            )
        _scanned(range=rev, commits=len(commits), flagged=len(flagged), capped=capped)

    def record(self, run_id: str, result: StageResult) -> dict:
        """Fold a runner's ``StageResult`` into the task and charge the cost ledger.

        Crash-idempotent (#277) — replaying the same result after a crash at any
        point converges instead of double-counting. Persistence ORDER: (1) lock-free
        lease pre-validation (cheap replay reject before any side effect); (2) the
        idempotent ledger charge (keyed on ``(work_item_id, phase)`` — a replay
        answers from the on-disk rows, and the append boundary self-heals a torn
        trailing line from its own interrupted write, see ``CostLedger.record_rows``);
        (3) ONE locked transaction via
        ``commit_task_events``: authoritative lease re-validation on the fresh doc,
        the task transition, per-stage log/markdown (atomic overwrites on the
        just-claimed stage counter), audit events appended events-first (the
        ``stage_recorded`` batch is deduped on replay), and the task doc written
        LAST — the single durable commit point, because clearing the dispatch lease
        is what makes a replay rejectable, so everything observable must already be
        on disk when it clears. Everything after (index/ref-state/progress/alerts)
        is re-derivable best-effort.

        Returns a summary dict (outcome, task_state, stage, cost_usd,
        lane_attributed, next_stage). Raises ``ContractError`` when ``result`` does
        not match the outstanding dispatch lease (stale/duplicate/wrong content-hash-
        stage-model-attempt-run) — of two concurrent duplicate records exactly one
        commits. Every such refusal also emits a warning-grade ``result_rejected``
        event (#311) so it is never silent in the run's durable log. A result for a
        dispatch the task no longer holds raises the ``StaleResultError`` subclass (#594).
        """
        task = self.store.load_task(run_id, result.task_id)
        # Optimistic pre-validation OUTSIDE the lock (#277): reject an ordinary stale/
        # replayed result cheaply BEFORE the first side effect (the ledger row). The
        # authoritative re-validation runs on the freshly-loaded doc inside the locked
        # commit below. #311: the pure check RETURNS the mismatch so the engine can audit
        # it here before raising — the refusal has to be visible to a human reading the
        # run, not only to whoever caught the exception.
        if (mismatch := self._lease_mismatch(task, run_id, result)) is not None:
            self._emit_result_rejected(run_id, task, result, mismatch)
            raise _lease_error(mismatch)
        # No mismatch => result.stage IS task.current_stage (the check above binds them),
        # so this is the dispatched stage record.
        dispatched = task.stages[result.stage]
        # #288: read the dispatched-plan marker BEFORE the locked commit clears it with the
        # lease. Safe off the pre-lock doc precisely because the lease matched: the fresh-doc
        # re-validation under the lock rejects anything that is not this same dispatch.
        plan_dispatched = task.pending_plan
        # #322: likewise read the PREVIOUS checkpoint before the commit absorbs this stage's
        # own — it is the lower bound of "the commits THIS stage produced", so the
        # attribution scan below flags each new commit once instead of re-flagging the whole
        # branch at every later stage. None on the first checkpoint (falls back to base_sha).
        prior_checkpoint_sha = (task.last_checkpoint or {}).get("sha")

        # Cost ledger: EVERY call recorded, single authoritative pricing (the ledger
        # and the engine share one model table; compute once, in the ledger). Wall time
        # is engine-measured (dispatch begin_stage -> now) so reports can show duration.
        duration_s: float | None = None
        if dispatched.started_at:
            try:
                duration_s = max(
                    0.0,
                    (datetime.now(UTC) - datetime.fromisoformat(dispatched.started_at))
                    .total_seconds(),
                )
            except ValueError:
                duration_s = None
        # #277 crash-idempotency: a non-empty ``existing_rows_for`` answer means a PRIOR
        # record attempt already charged this dispatch and then crashed before the
        # task-doc commit (the lease is still held, so pre-validation passed) — this
        # call is a replay that must CONVERGE, not duplicate. The ledger itself is
        # idempotent on (work_item_id, phase), so ``record`` answers from the on-disk
        # rows without appending; the flag additionally gates the stage_recorded
        # event dedupe at the commit below.
        replayed_after_charge = bool(self.ledger.existing_rows_for(result.work_item_id))
        # #319: keep the row's ``metered`` flag with its ``cost_usd`` — a 0.0 from an
        # unrecoverable usage report is an UNKNOWN, not a measured zero, and dropping the
        # flag here is exactly what let a $4.25 failed attempt render as a confident $0.0000
        # on the task doc, the progress comment and the completion note.
        cost_row = self.ledger.record(result, duration_s=duration_s)
        cost = cost_row["cost_usd"]
        cost_metered: Metered = cost_row.get("metered", True)  # or "estimated" (#616)

        # Attributed/clean iff the lane actually used is a sanctioned (registered) cell.
        lane_clean = (
            result.lane_used.execution_mode,
            result.lane_used.provider,
        ) in self.registry.sanctioned()

        # Deterministic stage gate: a runner-reported SUCCESS can still be vetoed by the
        # engine, which downgrades it to a failure so it retries with learnings. Cost is
        # still recorded above (the model did run).
        gate_error = self._stage_gate(result) if result.status is ResultStatus.SUCCESS else None
        effective = (
            result if gate_error is None
            else result.model_copy(update={"status": ResultStatus.FAILURE, "error": gate_error})
        )
        # #277: every audit event this record produces is COLLECTED here and appended
        # events-first inside the single locked commit below (``commit_task_events``),
        # with the task doc written last as the one durable commit point — so a crash
        # can never persist a task transition whose events are not already on disk.
        events: list[dict] = []
        # #557: cross-check the engine's price against what the provider itself reported
        # for this dispatch. The ledger only returns both numbers; the event is emitted
        # here, so a drifted price table or a usage report the ledger misreads is loud in
        # events.jsonl instead of silently skewing every budget and cost report.
        if (price_gap := cost_mismatch(cost_row)) is not None:
            events.append({"ts": _now(), "type": "stage_cost_mismatch", "level": "warning",
                           "run_id": run_id, "task_id": result.task_id,
                           "stage": result.stage.value, "attempt": result.attempt,
                           "work_item_id": result.work_item_id, "model": result.model,
                           **price_gap})
        # Multi-agent REVIEW synthesis (#73 design §3): a plan-bearing dispatch returns the
        # raw panel output in ``sub_results`` and leaves ``structured_output`` to the engine.
        # Fold it into canonical review.json HERE — deterministically, with no model call —
        # so everything downstream (policy merge, verdict, convergence, evidence-out) reads
        # the same shape it always has and needs no knowledge of the workflow.
        synthesized: dict | None = None
        # #285: the fold's per-dispatch panel telemetry, persisted beside the raw
        # sub_results below. None (and therefore ABSENT from the payload) whenever the fold
        # did not run — a single-reviewer or failed-panel review has no panel to summarize,
        # and the key's presence is exactly that honest marker.
        panel_summary: dict | None = None
        if (
            effective.stage is Stage.REVIEW
            and effective.status is ResultStatus.SUCCESS
            and effective.sub_results is not None
        ):
            folded = synthesize(effective.sub_results)
            synthesized, notices, panel_summary = folded
            if effective.structured_output is not None:
                # The fold owns ``output`` for a plan-bearing review (design §2). A runner
                # that ALSO self-reported a verdict does not get to keep it — that is the
                # synthesizer-model hole the fold exists to close — but the override is
                # never silent.
                notices = (*notices, {
                    "notice": "runner_output_superseded",
                    "detail": "the runner returned both sub_results and a structured_output; "
                              "the deterministic fold owns review.json",
                })
            effective = effective.model_copy(update={"structured_output": synthesized})
            # Pure fold, engine-owned I/O (#235/#201): the fold returns what it dropped or
            # coerced; the call site is what emits (into the atomic commit batch, #277).
            events.extend(
                {"ts": _now(), "type": "review_synthesis_notice", "run_id": run_id,
                 "task_id": effective.task_id, "stage": effective.stage.value, **notice}
                for notice in notices
            )
            # #268: the RUNNER's own notices (verifier cap hit, an inconclusive verifier, an
            # unknown dedupe rule) were persisted in the stage log and nowhere else, so
            # "this review only verified 8 of 12 blocking findings" was invisible to status,
            # the dashboard and alerting. They ride the SAME events list — hence the same
            # #277 commit boundary and the same stage_recorded replay dedupe; no second
            # dedupe, no write outside the transaction. An unknown notice kind still emits.
            events.extend(
                {"ts": _now(), "type": "review_panel_notice", "level": "warning",
                 "run_id": run_id, "task_id": effective.task_id,
                 "stage": effective.stage.value, **notice}
                for notice in panel_summary["notices"]
            )
        # #288: the fold gate above is silent about its OWN complement. A lane whose
        # descriptor claims ``supports_plan`` but whose runner ignores ``work.plan`` returns
        # no ``sub_results``, so the fold is skipped, the runner's self-reported review is
        # accepted verbatim, and nothing anywhere records that a panel was requested and not
        # delivered — a run configured ``review_workflow: true`` produced reviews
        # byte-indistinguishable from single-reviewer ones (the #261 defect class: a skipped
        # check that leaves no trace is a false record). ``task.pending_plan`` is the durable
        # half of the dispatch that answers it; the lease pre-validation above already proved
        # this result belongs to that dispatch. Warning-grade and status-neutral: a degraded
        # review is still a review, so we fail toward honesty, not toward failing the stage.
        #
        # RATE_LIMITED / PROVIDER_UNAVAILABLE are excluded because the provider never ran
        # this WorkItem at all (the stage goes back on the wire, attempt intact) — the plan's
        # non-execution there is not a fact about the runner, and flagging it would make the
        # audit cry wolf on a run whose retry does execute the panel.
        review_plan_not_executed = (
            plan_dispatched
            and effective.stage is Stage.REVIEW
            and effective.sub_results is None
            and effective.status not in _PLAN_UNRUN_STATUSES
        )
        if review_plan_not_executed:
            events.append(
                {"ts": _now(), "type": "review_plan_not_executed", "level": "warning",
                 "run_id": run_id, "task_id": result.task_id, "stage": result.stage.value,
                 "attempt": result.attempt, "work_item_id": result.work_item_id,
                 "lane": f"{result.lane_used.execution_mode.value}:"
                         f"{result.lane_used.provider.value}",
                 "status": effective.status.value}
            )
        # Deterministic project policy gates (#65): merge the adapter's review_findings
        # into a completed REVIEW result BEFORE the verdict is read — the old
        # merge_e2e_policy_review_finding semantics (a blocking deterministic finding
        # overrides the model's approval; the model can't skip a policy gate).
        if effective.stage is Stage.REVIEW and effective.status is ResultStatus.SUCCESS:
            effective, policy_events = self._merge_policy_findings(task, effective)
            events.extend(policy_events)
            # #614: the stopping rule for surviving mutants — the same deterministic seam, so
            # the verdict below reads a blocking survivor as an issue and every other one as
            # a noted gap, whatever the reviewer wrote in ``issues``.
            effective, survivor_events = self._dispose_surviving_mutants(run_id, task, effective)
            events.extend(survivor_events)
            # #541: an approval must carry its proof that the tests mean anything. Here, not
            # in ``_stage_gate``, because only now does a panel review have its folded output.
            if (proof_error := review_proof_gate(task, effective)) is not None:
                effective = effective.model_copy(
                    update={"status": ResultStatus.FAILURE, "error": proof_error}
                )
        # #590: what a committing stage says it landed must be on the branch. Before the
        # benchmark gate, which may itself take OPTIMIZE's commit off HEAD: after it, the
        # stage would be blamed for the engine's own revert.
        effective, claim_event = self._stage_claim_gate(
            run_id, task, effective, prior_checkpoint_sha=prior_checkpoint_sha
        )
        if claim_event is not None:
            events.append(claim_event)
        false_claim = claim_event is not None and claim_event["type"] == "stage_claim_false"
        # #520: the OPTIMIZE pass, checked by the harness for REGRESSIONS. The engine runs
        # the project adapter's declared benchmark before and after the stage's commit and
        # strips the checkpoint (plus hard-resets the worktree) when the numbers got slower or
        # the change broke the benchmark — so "it did not slow anything down" is a
        # measurement, not prose. A revert it cannot CONFIRM fails the stage, because a
        # stripped checkpoint alone still leaves the commit on HEAD for TEST/DELIVER to ship.
        # Placed here,
        # BEFORE the locked transition absorbs ``effective.checkpoint`` into
        # ``task.last_checkpoint``, which is the whole mechanism for not keeping the commit.
        if effective.stage is Stage.OPTIMIZE and effective.status is ResultStatus.SUCCESS:
            effective = self._optimize_benchmark_gate(
                run_id, task, effective, prior_checkpoint_sha=prior_checkpoint_sha
            )
        # #500: a DELIVER that reports success must have PUSHED what it checkpointed. The
        # engine reads the remote branch itself and fails the stage on a mismatch, so the
        # retry re-opens DELIVER instead of the PR silently trailing the delivered commit
        # until the completion-time backstop notices. Skipped when ``_stage_gate`` already
        # vetoed (no PR opened): that failure is the one to retry on.
        if effective.stage is Stage.DELIVER and effective.status is ResultStatus.SUCCESS:
            effective, push_event = self._deliver_push_gate(run_id, task, effective)
            events.append(push_event)
        # #667: the PR must target the project's base branch. Before the keep-open check,
        # because GitHub reports no closing references for a PR against any other branch, so
        # that check would pass on a wrongly based PR without having checked anything.
        if effective.stage is Stage.DELIVER and effective.status is ResultStatus.SUCCESS:
            effective, base_event = self._deliver_base_gate(run_id, task, effective)
            events.append(base_event)
        # #613: a task that keeps its issue open must not hand a human a PR whose merge closes
        # it. Prose did not hold (three PRs said `Closes` with the keep-open instruction in
        # their own context), so the engine reads GitHub's answer back. Same veto shape as the
        # push gate above, and only when that left the result standing.
        if (
            effective.stage is Stage.DELIVER
            and effective.status is ResultStatus.SUCCESS
            and task.keep_issue_open
            and task.issue_number is not None
        ):
            effective, keep_open_event = self._deliver_keep_open_gate(
                run_id, task, effective, task.issue_number
            )
            events.append(keep_open_event)
        # #661: the task text asks the PR to state something and IMPLEMENT wrote nothing for it.
        # Reported, not failed: the pattern is a guess about prose, and re-running DELIVER could
        # not supply the text.
        if effective.stage is Stage.DELIVER and effective.status is ResultStatus.SUCCESS:
            events.extend(self._pr_notes_events(run_id, task, effective))
        # #682: an IMPLEMENT that says it committed nothing ends the task here when git
        # agrees, instead of failing at DELIVER's empty-PR refusal. Read before the task lock,
        # since it shells git. #707: one that says it is BLOCKED is never a no-change claim,
        # however empty its branch: that ending would release dependents without the work.
        no_change = False
        implement_blocked_reason = self._implement_blocked(effective)
        if (
            effective.stage is Stage.IMPLEMENT
            and effective.status is ResultStatus.SUCCESS
            and implement_blocked_reason is None
        ):
            no_change, no_change_event = self._confirm_no_change(run_id, task, effective)
            if no_change_event is not None:
                events.append(no_change_event)
            # #631: did it mutate its own new code? Reported, never failed.
            if not no_change and asks_self_mutation(task):
                events.extend(self._self_mutation_events(
                    run_id, task, effective, since=prior_checkpoint_sha
                ))
        # #688: the same policy gate, run as soon as the code is ready, so a red one is fixed
        # before a model review is paid for. The commands run here, outside the task lock; what
        # they mean is decided inside it, where this result's baseline refresh is folded.
        # A blocked IMPLEMENT (#707) parks for a human whatever its lint says.
        early_gate: _PolicyGateRun | None = None
        if (
            effective.status is ResultStatus.SUCCESS
            and not no_change
            and implement_blocked_reason is None
        ):
            early_gate, gate_events = self._run_pre_review_gate(task, effective)
            events.extend(gate_events)
        # #227/#414: capture the fixup requests from the canonical review output (including
        # a synthesized panel output) before entering the locked transition — the
        # improvement idea AND any non-blocking finding that asked to be fixed in place.
        # The helper is pure; whether these are fresh requests, repeated failed fixups, or
        # requests that can piggyback on a blocking-review cycle depends on the fresh task
        # under the lock.
        review_fixups = self._review_fixups(effective)
        # A rate-limit with a cheaper model still available is transient — re-queue the
        # SAME stage+attempt on that model rather than burning a retry or tripping the
        # breaker. Gated on the lane's allow_fallback (so the flag is honored, not dead).
        # At the floor / with fallback disabled, it degrades to a normal failure (bounded:
        # the worst case walks the chain once then fails out via the attempt counter).
        lane_allows_fallback = self.router.lane_for(result.stage, task).allow_fallback
        fallback_model = (
            self.models.fallback_after(result.model)
            if effective.status is ResultStatus.RATE_LIMITED and lane_allows_fallback else None
        )
        # At the floor (or with fallback disabled) the rate limit can't be dodged with a
        # cheaper model — wait it out and retry the ORIGINAL model. Provider-stated reset
        # waits do not consume max_rate_limit_waits; that budget bounds only blind fixed
        # cooldown guesses. Only past the blind-wait budget is the provider's same-provider
        # budget exhausted. ``provider_out_reason`` captures the
        # two "the (codex) provider is out" signals #7 falls through on: a runner-reported
        # PROVIDER_UNAVAILABLE (CLI missing / auth), OR a floor rate-limit whose wait budget is
        # spent. It stays None while a cooldown wait remains (that is not exhaustion yet).
        # Decided inside the locked commit below, where the wait budget reads the FRESH doc.
        # The run doc is loaded lock-free HERE, before the task lock — the run LOCK is
        # never taken inside the task lock (established ordering).
        run = self.store.load_run(run_id)

        # Decision/mutation state the locked commit captures (nonlocal) for the
        # post-commit effects and the return value (#277).
        outcome = ""
        scope_blocked_reason: str | None = None
        review_verdict: dict | None = None
        test_validation: dict[str, object] | None = None
        workspace_origin: dict[str, object] | None = None
        # #614: the fix cycle's named survivors this REVIEW did not re-apply (evented).
        named_survivors_unchecked: list[str] = []
        review_fixup_actions: list[dict[str, object]] = []
        fixups_applied: list[ReviewFixup] = []
        review_filings_carried: list[CarriedReviewFiling] = []
        cooldown_until: str | None = None
        cooldown_wait_source: Literal["fixed_cooldown", "provider_reset"] | None = None
        cooldown_budget_charged = False
        provider_reset_at: str | None = None
        provider_out_reason: str | None = None
        # #311: what the under-lock re-validation rejected (fresh doc + mismatch), captured
        # for the caller to audit AFTER the transaction aborts — the event is emitted
        # outside the task lock, keeping "only the engine caller emits" true of the locked
        # mutator too. Nothing is mutated before the check, so the doc is pristine.
        lease_rejection: tuple[Task, tuple[str, str]] | None = None
        # #628: read the adapter hook before taking the task lock, since it is project code.
        parallel_safe = (
            self._parallel_safe_globs() if result.stage is Stage.SCOPE
            else ParallelSafeGlobs((), [])
        )

        def _commit(t: Task) -> None:
            nonlocal effective, outcome, scope_blocked_reason, review_verdict
            nonlocal test_validation, review_fixup_actions, fixups_applied
            nonlocal review_filings_carried
            nonlocal workspace_origin, named_survivors_unchecked
            nonlocal cooldown_until, cooldown_wait_source, cooldown_budget_charged
            nonlocal provider_reset_at, provider_out_reason, lease_rejection
            # Authoritative lease validation under the task lock (#277): the whole
            # validate→transition sequence is one read-modify-write on the fresh doc,
            # so of two concurrent duplicate records exactly one clears the lease —
            # the loser sees it already cleared here and gets the ContractError replay
            # rejection (after the idempotent ledger call, before any task mutation).
            if (m := self._lease_mismatch(t, run_id, result)) is not None:
                lease_rejection = (t, m)
                raise _lease_error(m)
            if effective.status is ResultStatus.PROVIDER_UNAVAILABLE:
                provider_out_reason = effective.error or "provider reported unavailable"
            elif effective.status is ResultStatus.RATE_LIMITED and fallback_model is None:
                cooldown_now = datetime.now(UTC)
                fixed_until = cooldown_now + timedelta(seconds=self.rate_limit_cooldown_s)
                parsed_reset: datetime | None = None
                if effective.rate_limit_reset_at:
                    try:
                        candidate = datetime.fromisoformat(effective.rate_limit_reset_at)
                    except ValueError:
                        pass
                    else:
                        if candidate.tzinfo is not None:
                            parsed_reset = candidate.astimezone(UTC)
                if parsed_reset is not None:
                    provider_reset_at = parsed_reset.isoformat()
                    cooldown_until = max(fixed_until, parsed_reset).isoformat()
                    cooldown_wait_source = "provider_reset"
                elif t.rate_limit_waits < self.max_rate_limit_waits:
                    cooldown_until = fixed_until.isoformat()
                    cooldown_wait_source = "fixed_cooldown"
                    cooldown_budget_charged = True
                else:
                    provider_out_reason = (
                        "rate-limited with no cheaper fallback available and the "
                        f"cooldown budget exhausted ({t.rate_limit_waits} waits)"
                    )

            # Cross-provider fallthrough (#7): opt-in, one-way (codex→claude), once per
            # stage. When a CODEX dispatch's same-provider options are exhausted
            # (provider_out_reason set) and the run consented (cross_provider_fallback),
            # re-route this stage's NEXT dispatch to the equivalent claude lane instead
            # of failing/parking. Keyed off the lane ACTUALLY used (ground truth), so a
            # claude result never falls through — no ping-pong.
            do_fallthrough = (
                provider_out_reason is not None
                and run.cross_provider_fallback
                and result.lane_used.provider is Provider.CODEX
                and result.stage not in t.fallthrough_stages
            )
            if provider_out_reason is not None and not do_fallthrough:
                # No fallthrough (flag off / not codex / already fell through once): a
                # provider-out signal degrades to a normal FAILURE — retry within the
                # provider, then fail out, exactly as before #7 existed. Idempotent for a
                # rate-limit already FAILURE-shaped; the meaningful conversion is
                # PROVIDER_UNAVAILABLE → FAILURE.
                effective = effective.model_copy(update={
                    "status": ResultStatus.FAILURE, "error": provider_out_reason,
                })

            t.pending_work_item_id = None
            t.pending_content_hash = None
            t.pending_plan = False  # #288: the plan marker never outlives its lease

            if do_fallthrough:
                # do_fallthrough implies provider_out_reason is not None (see above);
                # assert it so the reason: str parameter type-checks without laundering
                # the None through.
                assert provider_out_reason is not None
                outcome = self._apply_fallthrough(t, result, provider_out_reason)
            elif effective.status is ResultStatus.RATE_LIMITED:
                # Transient: re-queue the stage (RUNNING marker keeps the attempt) — either
                # immediately on a cheaper model, or after a cooldown on the original one.
                # No apply_result/learnings/breaker, but cost is recorded.
                rec = t.stages[result.stage]
                rec.status = StageStatus.RUNNING
                rec.completed_at = None
                rec.error = None
                t.state = TaskState.RETRYING
                t.updated_at = _now()
                # Rate-limit is a salvageable KIND (SALVAGEABLE_FAILURE_STATUSES): if the
                # attempt committed real work before the 429, keep it in place so the seamless
                # re-queue (cheaper model / post-cooldown) builds on it instead of resetting to
                # the checkpoint. Same cap as the failure path (#59).
                self._apply_salvage(t, effective)
                if cooldown_until is None:
                    t.pending_fallback_model = fallback_model
                    outcome = "stage_rate_limited_fallback"
                else:
                    if cooldown_budget_charged:
                        t.rate_limit_waits += 1
                    t.not_before = cooldown_until
                    outcome = "stage_rate_limited_cooldown"
            else:
                fold_notices = apply_result(
                    t, effective, now=_now(), cost_usd=cost, metered=cost_metered,
                    parallel_safe_paths=parallel_safe.globs,
                )
                # #201: a malformed model pr_number/pr_url that validate_assignment dropped at
                # the fold is no longer invisible — surface each drop as a warning-grade audit
                # event, mirroring effort_downgraded/model_downgraded ('never silent').
                events.extend(
                    {"ts": _now(), "type": "pr_field_dropped", "run_id": run_id,
                     "task_id": effective.task_id, "stage": effective.stage.value, **notice}
                    for notice in fold_notices.pr_fields
                )
                # #289: the context plane's own bounding is no longer silent either. A value
                # the per-field cap truncated, or a key the whole-context ceiling evicted,
                # degrades every LATER stage's prompt (the SCOPE plan a truncated fold handed
                # the implementer read as implementer error, since nothing in events.jsonl
                # said the plan had been cut). Each notice names the field and how much went.
                events.extend(
                    {"ts": _now(), "type": "context_value_truncated", "run_id": run_id,
                     "task_id": effective.task_id, "stage": effective.stage.value, **notice}
                    for notice in fold_notices.truncations
                )
                events.extend(
                    {"ts": _now(), "type": "context_key_evicted", "run_id": run_id,
                     "task_id": effective.task_id, "stage": effective.stage.value, **notice}
                    for notice in fold_notices.evictions
                )
                # #377: a declared file the engine could not use is a file the contention
                # gate will not serialize on. Silence there reads as "this task touches
                # nothing", which is exactly the reading that lets it fan out into the
                # collision the gate exists to prevent.
                events.extend(
                    {"ts": _now(), "type": "scope_file_claim_dropped", "run_id": run_id,
                     "task_id": effective.task_id, "stage": effective.stage.value, **notice}
                    for notice in fold_notices.file_claims
                )
                events.extend(_claims_relaxed_events(
                    run_id, effective.task_id, fold_notices.relaxed_claims,
                    stage=effective.stage.value, source="scope", ts=_now(),
                ))
                # #615: SCOPE sized this task's IMPLEMENT limit. A pinned or unknown value it
                # could not apply is warning-grade: the task runs on a limit SCOPE disagreed with.
                events.extend(
                    {"ts": _now(), "type": "implementation_budget_set", "run_id": run_id,
                     "task_id": effective.task_id, "stage": effective.stage.value,
                     **({} if notice["applied"] else {"level": "warning"}), **notice}
                    for notice in fold_notices.budgets
                )
                # #671: what the base merged in before DELIVER added to the task's baselines, or
                # why that could not be measured (warning-grade, as nothing else would say it).
                events.extend(
                    {"ts": _now(), "run_id": run_id, "task_id": effective.task_id,
                     "stage": effective.stage.value, **notice}
                    for notice in fold_notices.baseline_refreshes
                )
                # #604: what the stage reported leaving undone, which finalize files.
                events.extend(
                    {"ts": _now(), "run_id": run_id, "task_id": effective.task_id,
                     "stage": effective.stage.value, **notice}
                    for notice in fold_notices.cut_work
                )
                events.extend(_parallel_safe_rejected_events(
                    run_id, effective.task_id, parallel_safe.rejected,
                    stage=effective.stage.value, ts=_now(),
                ))
                if effective.status is ResultStatus.SUCCESS:
                    t.error_signatures = []  # streak resets on a clean stage
                    t.rate_limit_waits = 0  # a clean stage refreshes the cooldown budget
                    t.infra_resets = 0  # ... and the infra-reset budget (#14)
                    t.salvage_count = 0  # ... and the salvage-keep budget (#59)
                    t.salvage_in_place = False  # a clean stage leaves nothing to keep
                    if effective.stage is Stage.REVIEW:
                        # #624: a REVIEW that returned a result consumed the carried progress.
                        t.review_progress = None
                    # Session chaining (design pass §2): reuse across SUCCESSFUL stage
                    # transitions only. A runner that reports no ref leaves the prior one
                    # in place (resuming a slightly-stale session is safe: prompts are
                    # self-contained and a dead session cold-starts in the transport).
                    if effective.session_ref:
                        t.session_ref = effective.session_ref
                        # Tag the ref with the provider that produced it (#9) so a later stage
                        # on the other provider won't try to resume a foreign session.
                        t.session_provider = effective.lane_used.provider
                        t.session_stage = effective.stage
                    # Checkpoint anchor (design pass §3): SUCCESS only — a failed or
                    # gate-vetoed attempt's commits must never become a reset target. Nor
                    # may those of an IMPLEMENT that reported itself blocked (#707).
                    if effective.checkpoint and implement_blocked_reason is None:
                        t.last_checkpoint = effective.checkpoint
                        t.retry_anchor = None  # #698: superseded by the newer checkpoint
                    # #666: retire what this success settled. Before the review verdict below
                    # appends its own entries, which the NEXT review is the one to settle. A
                    # checkpoint that did not move means the stage committed nothing. A blocked
                    # IMPLEMENT (#707) settled nothing: its re-run still needs every entry.
                    if implement_blocked_reason is None:
                        sha = (effective.checkpoint or {}).get("sha")
                        moved = sha != (prior_checkpoint_sha or t.context.get("base_sha"))
                        resolve_learnings(
                            t, effective.stage, new_sha=str(sha) if sha and moved else None
                        )
                    # Feasibility gate (issue #45): a completed SCOPE stage that explicitly
                    # reports feasible=false parks the task at the human approval gate rather
                    # than advancing to implement a no-op. apply_result already folded
                    # blocked_reason into task.context (CONTEXT_KEYS[SCOPE]); we reuse the
                    # non-terminal BLOCKED_ON_HUMAN state (park-for-human) — an autonomous
                    # hard-close is deferred to its own issue. Fail-open (see helper).
                    scope_blocked_reason = self._scope_not_feasible(effective)
                    # Review gate: a completed REVIEW that explicitly reports approved=false
                    # must never fall through to task_completed (the old system's strongest
                    # quality loop — restored as a bounded fix cycle; issue #15 keeps the
                    # convergence-auto-approval refinement).
                    review_verdict = self._review_verdict(effective, t)
                    # #261: did ANYTHING judge test-meaningfulness? The pure helper decides
                    # (nothing judged it, or an explicit verdict the #41/#168 exemption
                    # discarded); the event is emitted at the call site in _stage_events,
                    # per the "pure fold returns what it dropped" convention. Observability
                    # only — it never gates completion (fail-OPEN stays fail-OPEN).
                    test_validation = unjudged_tests_notice(t, effective)
                    # #411: and did the reviewer confirm the workspace it ran those
                    # commands in was its own? Same observability-only posture.
                    workspace_origin = self._unconfirmed_workspace_origin(t, effective)
                    # #614: did this re-review re-apply the survivors the last rejection
                    # named? Read BEFORE the verdict overwrites or clears the list; a review
                    # that did not re-check them is evented, never vetoed.
                    if effective.stage is Stage.REVIEW:
                        named_survivors_unchecked = unchecked_named_survivors(
                            t.open_mutants, effective.structured_output or {}
                        )
                    gate_outcome: str | None = None
                    if early_gate is not None:
                        gate_outcome, gate_events = self._apply_pre_review_gate(
                            t, effective, early_gate
                        )
                        events.extend(gate_events)
                    if gate_outcome is not None:
                        outcome = gate_outcome
                    elif scope_blocked_reason is not None:
                        t.state = TaskState.BLOCKED_ON_HUMAN
                        outcome = "scope_not_feasible_held"
                    elif implement_blocked_reason is not None:
                        outcome = self._hold_blocked_implement(t, implement_blocked_reason)
                    elif review_verdict is not None and review_verdict["kind"] == "rejected":
                        outcome = self._apply_review_rejection(
                            t, review_verdict, attempt=effective.attempt
                        )
                        if review_fixups:
                            if outcome == "review_rejected_fix_cycle":
                                reason = self._review_fixup_tail_ineligibility(t)
                                if reason is not None:
                                    review_fixup_actions = [
                                        {"fixup": f, "disposition": "held", "reason": reason}
                                        for f in review_fixups
                                    ]
                                else:
                                    # The blocking rejection already bought the cycle; every
                                    # request rides along on it (no extra budget spent).
                                    for f in review_fixups:
                                        already = not self._remember_review_fixup(
                                            t, f, attempt=effective.attempt,
                                            cycle=t.review_cycles,
                                        )
                                        review_fixup_actions.append({
                                            "fixup": f,
                                            "disposition": "scheduled",
                                            "reason": "combined with blocking-review fix cycle",
                                            "already_scheduled": already,
                                        })
                            else:
                                review_fixup_actions = [
                                    {"fixup": f, "disposition": "held",
                                     "reason": "blocking review exhausted the rework budget"}
                                    for f in review_fixups
                                ]
                    else:
                        # #614: an approving (or auto-approved) review closes the survivors
                        # the last rejection named; a fixup cycle's re-review starts clean.
                        if effective.stage is Stage.REVIEW:
                            t.open_mutants = []
                        if review_fixups:
                            outcome, review_fixup_actions = self._apply_review_fixups(
                                t, review_fixups, attempt=effective.attempt
                            )
                        # An empty outcome means every request was a finding the engine
                        # could not schedule: it changed no state, so the review still
                        # finishes normally below (#414).
                        if not outcome:
                            # A later REVIEW that reaches completion without asking for the
                            # fixup again is the engine-observable proof that the
                            # re-implement, re-test and re-deliver pass satisfied it.  Mark
                            # the durable records in the approving review's transaction
                            # (even when a bespoke pipeline has later stages) so disposition
                            # text can never get ahead of evidence.  A request HELD in this
                            # same transaction is excluded by fingerprint — it was never
                            # applied, and sweeping it would recreate the false "fixed in
                            # place" claim (#414).
                            if effective.stage is Stage.REVIEW:
                                held_now = {
                                    str(cast(ReviewFixup, a["fixup"]).fingerprint)
                                    for a in review_fixup_actions
                                    if a["disposition"] == "held"
                                }
                                fixups_applied = [
                                    f for f in t.review_fixups
                                    if not f.applied and f.fingerprint not in held_now
                                ]
                                for fixup in fixups_applied:
                                    fixup.applied = True
                            if no_change:
                                # #682: nothing to simplify, test, deliver or review.
                                for rec in t.stages.values():
                                    if rec.status is StageStatus.PENDING:
                                        rec.status = StageStatus.SKIPPED
                                t.state = TaskState.NO_CHANGE_NEEDED
                                outcome = "task_no_change_needed"
                            elif is_done(t):
                                t.state = TaskState.COMPLETED
                                outcome = "task_completed"
                            else:
                                t.state = TaskState.RUNNING
                                outcome = "stage_completed"
                else:
                    # Session fate on a failure is decided inside _handle_failure (it has the
                    # infra classification + the salvage decision the warm-retry policy needs).
                    # Default: clear (design pass §2 fresh-after-failure). Warm retry (#8) keeps
                    # it only when the run opted in AND the failure was mechanical AND the
                    # worktree still matches the session — see _settle_failed_session.
                    outcome = self._handle_failure(
                        t, effective, run=run, false_claim=false_claim
                    )
            # #546: an outcome that re-runs REVIEW supersedes this review's output, so its
            # `file` requests are carried onto the task doc in this same transaction.
            if outcome in _REVIEW_SUPERSEDING_OUTCOMES and effective.stage is Stage.REVIEW:
                review_filings_carried = self._carry_review_filings(
                    t, effective.structured_output or {},
                    review_cycle=t.review_cycles - _REVIEW_SUPERSEDING_OUTCOMES[outcome],
                )
            # The per-stage log sequence is claimed under the same lock as the mutation,
            # so a replay recomputes the SAME seq (the counter only persists with the doc).
            t.stage_counter += 1

        def _stage_events(t: Task) -> list[dict]:
            # Runs under the SAME task lock, after the mutation and before the task-doc
            # write. The durable per-stage log (JSON contract) + human-readable Markdown
            # are (re)written first — atomic overwrites keyed on the just-claimed stage
            # counter, so a crash-replay converges on the same paths — then the audit
            # batch is returned for commit_task_events' events-first append (task doc
            # LAST, the single durable commit point).
            payload = {
                "work_item_id": result.work_item_id,
                "stage": result.stage.value,
                "task_id": result.task_id,
                "attempt": result.attempt,
                "status": effective.status.value,
                "outcome": outcome,
                "model": result.model,
                "effort": result.effort,  # #96: the reasoning effort the dispatch ran at
                "lane_used": result.lane_used.model_dump(),
                "cost_usd": cost,
                "session_ref": result.session_ref,
                "checkpoint": result.checkpoint,
                "salvage": result.salvage,
                "salvage_kept": t.salvage_in_place,
                "stream_files": result.stream_files,  # #56: raw provider stdout/stderr on disk
                "persona_injected": result.persona_injected,  # #74: codex worktree AGENTS.md persona
                "structured_output": result.structured_output,
                "raw_output": result.raw_output,
                "error": effective.error,
                "completed_at": result.completed_at,
            }
            # #73: the panel's RAW, unfolded output is the evidence (which lens found what,
            # what each verifier argued); the folded review is the verdict everything else
            # consumed, so the durable record carries both. Both writes are conditional — a
            # plan-less review's payload stays byte-identical, and a plan-bearing result the
            # fold did NOT run on (a FAILED review) keeps its own structured_output.
            if result.sub_results is not None:
                payload["sub_results"] = result.sub_results
            if result.execution_notices:
                payload["execution_notices"] = result.execution_notices
            if result.baseline_refresh is not None:  # #671
                payload["baseline_refresh"] = result.baseline_refresh.model_dump()
            if synthesized is not None:
                payload["structured_output"] = synthesized
            # #285: the panel's deterministic telemetry (per-lens totals, cross-lens
            # agreement, verdict tallies, runner notices) — computed by the fold, persisted
            # here, rendered by render_stage. Conditional for the same reason as the two
            # above: a plan-less review's payload stays byte-identical.
            if panel_summary is not None:
                payload["panel_summary"] = panel_summary
            # #288: pair ``panel_summary``'s ABSENCE with a positive marker. Absence alone is
            # ambiguous (no panel asked for vs. asked for and not delivered), which is exactly
            # how a plan-ignoring lane produced a review indistinguishable from a
            # single-reviewer one. Conditional like the three above: a review nobody planned a
            # panel for keeps a byte-identical payload.
            if review_plan_not_executed:
                payload["review_plan_not_executed"] = True
            seq = t.stage_counter
            self.store.write_stage_log(result.task_id, seq, result.stage.value, payload)
            self.store.write_stage_markdown(
                result.task_id, seq, result.stage.value, render_stage(payload)
            )
            # Audit the cross-provider fallthrough (#7): the run consented and codex was
            # out, so the stage's NEXT dispatch is re-routed to claude — from→to + why.
            if outcome == "provider_fallthrough":
                events.append(
                    {"ts": _now(), "type": "provider_fallthrough", "run_id": run_id,
                     "task_id": result.task_id, "stage": result.stage.value,
                     "from": Provider.CODEX.value, "to": Provider.CLAUDE.value,
                     "reason": provider_out_reason,
                     "attempt": result.attempt}
                )
            # #375: a stage that died before the model ran — the CLI rejected our argv — is a
            # distinct enough signature to deserve its own error-grade line. Previously it
            # showed up only as two ordinary `stage_recorded` retries in the same second, with
            # the actual clap/commander message visible only in the per-stage Markdown.
            if outcome == "task_failed_invocation_rejected":
                events.append(
                    {"ts": _now(), "type": "stage_invocation_rejected", "level": "error",
                     "run_id": run_id, "task_id": result.task_id,
                     "stage": result.stage.value, "attempt": result.attempt,
                     "lane": f"{result.lane_used.execution_mode.value}:"
                             f"{result.lane_used.provider.value}",
                     "invocation": result.lane_used.invocation,
                     "error": effective.error}
                )
            # Audit a cooldown park: when the task may dispatch again, and how much of the
            # wait budget is spent — so a stalled-looking run explains itself in the events.
            if outcome == "stage_rate_limited_cooldown":
                events.append(
                    {"ts": _now(), "type": "rate_limit_cooldown", "run_id": run_id,
                     "task_id": result.task_id, "stage": result.stage.value,
                     "not_before": t.not_before,
                     "wait_source": cooldown_wait_source,
                     "provider_reset_at": provider_reset_at,
                     "budget_charged": cooldown_budget_charged,
                     "waits_used": t.rate_limit_waits,
                     "waits_budget": self.max_rate_limit_waits}
                )
            # Audit the review verdict alongside the generic stage record: what the reviewer
            # rejected (or auto-approved as suggestions-only) and how it was disposed of.
            if review_verdict is not None:
                events.append(
                    {"ts": _now(), "type": "review_verdict", "run_id": run_id,
                     "task_id": result.task_id, "kind": review_verdict["kind"],
                     "disposition": review_verdict.get("disposition"),
                     "issues": review_verdict["issues_text"],
                     "review_cycles": t.review_cycles}
                )
            # #227: the in-place improvement loop has its own evidence rather than
            # masquerading as a filed/not-filed decision.  These events share the review
            # result's atomic commit boundary, so a record replay cannot schedule or apply
            # the same fixup twice.
            for action in review_fixup_actions:
                fixup = cast(ReviewFixup, action["fixup"])
                disposition = str(action["disposition"])
                events.append(
                    {"ts": _now(), "type": f"review_fixup_{disposition}",
                     # A held request is a fix the reviewer asked for and nothing applied —
                     # warning-grade so it reads as a miss, not as routine bookkeeping.
                     **({"level": "warning"} if disposition == "held" else {}),
                     "run_id": run_id, "task_id": result.task_id,
                     "stage": result.stage.value, "title": fixup.title,
                     "fingerprint": fixup.fingerprint, "source": fixup.source,
                     "reason": action["reason"],
                     **(
                         {"already_scheduled": action["already_scheduled"]}
                         if "already_scheduled" in action else {}
                     )}
                )
            for carried in review_filings_carried:
                events.append(
                    {"ts": _now(), "type": "review_filing_carried_forward", "run_id": run_id,
                     "task_id": result.task_id, "stage": result.stage.value,
                     "kind": carried.kind, "title": carried.title,
                     "fingerprint": carried.fingerprint,
                     "review_cycle": carried.review_cycle}
                )
            for fixup in fixups_applied:
                events.append(
                    {"ts": _now(), "type": "review_fixup_applied", "run_id": run_id,
                     "task_id": result.task_id, "stage": result.stage.value,
                     "title": fixup.title, "fingerprint": fixup.fingerprint,
                     "source": fixup.source}
                )
            # #261/#541: REVIEW passed without judging or proving the tests (or its verdict
            # was suppressed by the no-test-surface exemption). Warning-grade, so a run that
            # skipped the #13 guarantee SAYS so instead of reading like a proven one.
            if test_validation is not None:
                events.append(
                    {"ts": _now(), "type": "test_validation_skipped", "level": "warning",
                     "run_id": run_id, "task_id": result.task_id,
                     "stage": result.stage.value, **test_validation}
                )
            # #614: the re-review was told which survivors opened this fix cycle and did not
            # re-apply them, so whether the fix closed them is unmeasured. Report-only.
            if named_survivors_unchecked:
                events.append(
                    {"ts": _now(), "type": "named_survivor_unchecked", "level": "warning",
                     "run_id": run_id, "task_id": result.task_id,
                     "stage": result.stage.value,
                     "mutations": list(named_survivors_unchecked),
                     "reason": (
                         "the fix cycle named these surviving mutations and this review's "
                         "mutation_checks re-applied none of them, so whether the fix closed "
                         "them was not measured (report-only, not a veto)"
                     )}
                )
            # #411: the reviewer ran its checks in a workspace nothing could prove was its
            # own, and did not come back with a confirmation. Warning-grade and report-only
            # — "unconfirmed" and "confirmed" must not read alike in events.jsonl, which is
            # the whole reason the #390 prompt-only fix did not hold.
            if workspace_origin is not None:
                events.append(
                    {"ts": _now(), "type": "review_workspace_origin_unconfirmed",
                     "level": "warning", "run_id": run_id, "task_id": result.task_id,
                     "stage": result.stage.value, **workspace_origin}
                )
            # Execution adapters return notices; the engine owns durable event I/O. A notice
            # is a warning unless it names its own level (#655). A toolchain-origin mismatch is
            # status-affecting in the runner AND observable here with both the expected
            # worktree and offending resolved path (#381).
            events.extend(
                {"level": "warning", **notice, "ts": _now(), "type": "execution_notice",
                 "run_id": run_id, "task_id": result.task_id,
                 "stage": result.stage.value}
                for notice in effective.execution_notices
            )
            # Audit the WHY of a feasibility park alongside the generic stage record, so the
            # event stream shows the blocked_reason that routed the task to the human gate.
            if scope_blocked_reason is not None:
                events.append(
                    {"ts": _now(), "type": "scope_not_feasible", "run_id": run_id,
                     "task_id": result.task_id, "stage": result.stage.value,
                     "blocked_reason": scope_blocked_reason}
                )
            if implement_blocked_reason is not None:
                events.append(
                    {"ts": _now(), "type": "implement_blocked", "run_id": run_id,
                     "task_id": result.task_id, "stage": result.stage.value,
                     "blocked_reason": implement_blocked_reason}
                )
            # The generic stage record goes LAST in the batch (#277): its presence in
            # events.jsonl therefore proves the whole batch landed, making it the replay
            # dedupe key below — a crash mid-batch re-appends (duplicating at worst an
            # auxiliary audit line) rather than ever losing an event.
            events.append(
                {
                    "ts": _now(),
                    "type": "stage_recorded",
                    "run_id": run_id,
                    "task_id": result.task_id,
                    "stage": result.stage.value,
                    "attempt": result.attempt,
                    # #175: stamp the closed lease so the events-balance audit can join a
                    # `stage_recorded` back to its opening `stage_dispatched` by work_item_id
                    # (lease_superseded/dispatch_abandoned already carry it) — the join key
                    # that turns the #142 hand-count into an automated orphan check.
                    "work_item_id": result.work_item_id,
                    "effort": result.effort,  # #96: audit alongside model/lane
                    "status": effective.status.value,
                    "outcome": outcome,
                    "lane": result.lane_used.execution_mode.value,
                    "provider": result.lane_used.provider.value,
                    "cost_usd": cost,
                    "task_state": t.state.value,
                }
            )
            # #277 replay convergence: when a PRIOR record attempt both charged the
            # ledger AND appended this dispatch's `stage_recorded` (it crashed at the
            # task-doc write, the only boundary left), the batch is already durable —
            # append nothing and let the doc commit converge the task state. The scan
            # runs only on the replay-candidate path, so the common case pays nothing.
            if replayed_after_charge and any(
                ev.get("type") == "stage_recorded"
                and ev.get("work_item_id") == result.work_item_id
                for ev in self.store.read_events(run_id)
            ):
                return []
            return events

        # #277: ONE transaction boundary — the lease re-check + task transition run under
        # the task lock, the audit events append FIRST (each atomic), and the task doc is
        # written LAST as the single durable commit point (the commit_task_events pattern,
        # #174/#199). The idempotent ledger row and the idempotent per-stage artifacts
        # land before that point; everything after it (index/ref-state/progress and the
        # run-level effects below) is re-derivable best-effort.
        try:
            task = self.store.commit_task_events(run_id, result.task_id, _commit, _stage_events)
        except ContractError:
            # #311: the loser of a concurrent-record race (or a mismatch that only the fresh
            # doc could see) is audited too — outside the lock, where events belong. Nothing
            # was mutated, so the raise below is the whole effect the caller sees.
            if lease_rejection is not None:
                self._emit_result_rejected(run_id, lease_rejection[0], result, lease_rejection[1])
            raise
        self.store.write_task_index(result.task_id, render_task_index(task))
        # cost-summary.md is written at run finalization and on status() — NOT on
        # every record (that re-read the whole ledger each time: O(N^2) on long runs).
        self._set_ref_state(run_id, result.task_id, task.state)
        # A valid child graph turns this task into a DAG umbrella after its SCOPE result is
        # durably recorded. Filing is deliberately outside the task-result transaction: it
        # is an external side effect, while the mapping persisted after each child makes a
        # retry/reconciliation resume from the last acknowledged ref.
        # A parent the transaction just parked at the human gate files NOTHING. A SCOPE
        # result carrying both feasible=false and subtasks otherwise reached this branch and
        # turned the feasibility hold into a decomposition umbrella — filing external issues
        # before the human ever saw the "not feasible" verdict they were being held for. The
        # hold wins; ``_resume_pending_decompositions`` picks the saga up from the persisted
        # SCOPE output once ``approve`` releases the task.
        if (
            result.stage is Stage.SCOPE
            and effective.status is ResultStatus.SUCCESS
            and (effective.structured_output or {}).get("subtasks") is not None
            and task.state is not TaskState.BLOCKED_ON_HUMAN
        ):
            task = self._apply_scope_decomposition(run_id, task, effective.structured_output)
            outcome = (
                "task_decomposed"
                if task.decomposition_children else "scope_decomposition_held"
            )
        # #322: verify, after the fact, that the commits this stage actually produced carry
        # no model/agent attribution trailer. #317's directive is an instruction, not a
        # guarantee; this is the deterministic check that says so in ``events.jsonl`` when it
        # was ignored. Runs outside the lock (it shells git) and best-effort — it never
        # changes the transition the transaction just committed.
        if effective.status is ResultStatus.SUCCESS and STAGE_SPECS[result.stage].checkpoint:
            self._audit_commit_attribution(
                run_id, task, result, since_sha=prior_checkpoint_sha
            )
        # Mid-run progress commentary (#64): upsert the living progress comment/PR-body
        # section on the driving issue/PR at this stage boundary (opt-in, throttled,
        # best-effort). A rate-limit re-queue and a cross-provider fallthrough are NOT
        # boundaries (the same stage/attempt goes back on the wire) — skip them so the
        # running/next picture doesn't flicker.
        if not outcome.startswith("stage_rate_limited") and outcome != "provider_fallthrough":
            self._maybe_publish_progress(run_id, task)
        # Alerting (#55) + post-transition run-level effects. A terminal FAILURE routes
        # through the SHARED ``_finalize_task_terminal`` helper (#133) — the same one the
        # operator finalize paths (``reject``/``abandon``) use — so ALL post-terminal
        # effects (operator-invoked AND model-result-driven) have a single source of truth
        # and cannot drift: the helper emits the ``task_failed`` alert (#55/#107),
        # cascade-blocks dependents, releases the port block (#5), harvests learnings (#72),
        # and finalizes the run. ``outcome.startswith("task_failed")`` ⟺ ``task.state is
        # FAILED`` (the only apply path that sets FAILED here returns a ``task_failed_*``
        # outcome), so this covers exactly the branch that fired those effects inline before.
        # The helper's failed-path notification reason is the ``reason`` passed here (#184:
        # it no longer prefers ``task.last_error``, which can carry a stale value from an
        # earlier review-rejection cycle — see _apply_review_rejection). Passing
        # ``effective.error or outcome`` reproduces the prior inline payload's reason (e.g.
        # the gate/runner error, else the outcome slug).
        # A stage that SUCCEEDED and still failed the task did so on the policy gate (#688),
        # whose text was written to ``last_error`` in this same transition.
        if task.state is TaskState.FAILED:
            policy_error = task.last_error if effective.status is ResultStatus.SUCCESS else None
            self._finalize_task_terminal(
                run_id, task, disposition="failed",
                reason=effective.error or policy_error or outcome,
            )
        else:
            # Non-failure transitions keep their own emissions + terminal handling. An
            # AUTONOMOUS park at the human gate (scope-infeasible / implement-blocked /
            # review-rejected-held — NOT the human-initiated hold_for_approval, which the human
            # already knows about) is exactly the unattended-run event the old monitor alerted on.
            if task.state is TaskState.BLOCKED_ON_HUMAN:
                task = self._notify_blocked(
                    run_id, task, stage=result.stage, gate=outcome,
                    reason=(scope_blocked_reason or implement_blocked_reason
                            or task.last_error or outcome),
                )
            # #5: audit the port block intake just allocated (it folded port_base into the
            # context plane via CONTEXT_KEYS[INTAKE]); the engine is the event authority, the
            # adapter does the allocation. Only on a fresh INTAKE success that carries a block
            # (never on the FAILED path above — this is guarded on a SUCCESS result).
            if (
                result.stage is Stage.INTAKE
                and effective.status is ResultStatus.SUCCESS
                and (pb := task.context.get("port_base")) is not None
            ):
                self.store.append_event(
                    run_id,
                    {"ts": _now(), "type": "ports_allocated", "run_id": run_id,
                     "task_id": result.task_id, "port_base": pb,
                     "port_count": task.context.get("port_count")},
                )
            # Post-transition run-level effects for the non-failure branch: mark_complete on
            # a COMPLETED task (or the issue comment for a no-change one, #682), then finalize
            # the run when everything is terminal.
            if task.state is TaskState.COMPLETED:
                self._on_task_completed(run_id, task)
            elif task.state is TaskState.NO_CHANGE_NEEDED:
                self._on_task_no_change(run_id, task)
            # #5: a terminal task's worktree is done with its ports — release the block so a
            # later task can reuse it. Best-effort (wrapped in the helper); never breaks
            # finalize.
            if task.state in TERMINAL_TASK_STATES:
                self._release_ports(run_id, task)
                # #72: distil this finished task's learnings into the durable cross-run KB so
                # a later run doesn't re-pay to learn the same lesson. Skips a clean task
                # (empty learnings); best-effort — never breaks the terminal transition.
                self._harvest_task_learnings(run_id, task)
                self._harvest_process_retrospective(run_id, task)
            self._complete_ready_umbrellas(run_id)
            self._maybe_finalize_run(run_id)
        return {
            "recorded": True,
            "outcome": outcome,
            "task_state": task.state.value,
            "stage": result.stage.value,
            "cost_usd": cost,
            "lane_attributed": lane_clean,
            "next_stage": (
                None
                if task.decomposition_children
                else (s.value if (s := next_stage(task)) else None)
            ),
        }

    def _apply_scope_decomposition(
        self, run_id: str, parent: Task, output: dict | None
    ) -> Task:
        """File/register a validated child DAG and park ``parent`` as its umbrella.

        Validation runs before the lock, so a malformed child graph stays an ordinary
        retryable SCOPE failure rather than something a lock waiter can observe half-done.
        The saga itself — every external ``create_task`` and every durable write — runs
        under the parent's decomposition lock; see :meth:`_file_decomposition_children`.
        """
        tasks = parse_subtasks(output)
        if not tasks:
            return parent
        # Cheap pre-check on the caller's snapshot; the authoritative one is the in-lock
        # re-read, which is the only version that can see a concurrent racer's work.
        if parent.decomposition_children:
            return parent
        with self.store.with_decomposition_lock(run_id, parent.task_id):
            return self._file_decomposition_children(run_id, parent.task_id, tasks)

    def _file_decomposition_children(
        self, run_id: str, parent_id: str, tasks: list[ChildTaskPlan]
    ) -> Task:
        """Run the decomposition saga; the CALLER holds the parent's decomposition lock.

        External issue creation cannot share the status store's filesystem transaction.
        The durable local-id mapping is therefore advanced after every acknowledged
        ``create_task`` call; a resumed call skips mapped children and continues with the
        first unacknowledged one. Registration itself is already crash-idempotent.

        That resume is the whole reason the lock exists (#354). The lookup→create window is
        not atomic, so two reconcilers — ``record`` and any scheduler process calling
        ``dispatchable`` — could each read a mapping without local id X and each file their
        own external issue for it. Writing the mapping afterwards only records which one
        won; the loser's issue is real, assigned to nobody and referenced by nothing. Hence
        the FRESH re-read below: entering the saga is decided on the parent as it stands
        inside the lock, never on the snapshot the caller brought in, so a late entrant sees
        the winner's children and mapping and does nothing.
        """
        parent = self.store.load_task(run_id, parent_id)
        if parent.decomposition_children:
            return parent
        # Waiting on the lock can outlast the human gate closing — a losing racer's filing
        # failure parks the parent via ``_hold_decomposition``. Filing against a parent an
        # operator has just been asked to look at is the same mistake as filing for an
        # infeasible SCOPE: the hold wins, and ``approve`` resumes the saga.
        if parent.state is TaskState.BLOCKED_ON_HUMAN:
            return parent
        source = self.project.task_source
        create = getattr(source, "create_task", None)
        if not callable(create):
            return self._hold_decomposition(
                run_id, parent.task_id,
                "task source cannot create child tasks (missing create_task hook)",
            )

        by_id = {task.id: task for task in tasks}
        mapping = dict(parent.decomposition_mapping)
        child_dependencies: dict[str, list[str]] = {}
        try:
            for local_id in topological_order(tasks):
                child = by_id[local_id]
                # INTAKE composes direct dependencies in this order. The parent's task
                # snapshot still carries its original edges after the run graph is parked.
                dep_refs = list(dict.fromkeys(
                    [*parent.depends_on, *(mapping[dep] for dep in child.depends_on)]
                ))
                child_dependencies[local_id] = dep_refs
                if local_id not in mapping:
                    marker = f"Decomposition-key: {parent.task_id}/{local_id}"
                    controls = (
                        f"Agent-role: {child.agent or 'default'}\n"
                        f"Quality-tier: {child.quality_tier.value}\n"
                        f"Implementation-budget: {child.implementation_budget.value}"
                    )
                    deps = f"\nDepends-on: {', '.join(dep_refs)}" if dep_refs else ""
                    body = (
                        f"Decomposed from {parent.task_id} ({local_id}).\n\n"
                        f"{marker}\n{controls}{deps}\n\n{child.description}"
                    )
                    ref = self._find_decomposition_child(source, marker)
                    if ref is None:
                        ref = create(
                            f"{parent.title or parent.task_id}: {local_id}", body, []
                        )
                    if not ref:
                        raise DecompositionError(
                            f"task source returned no ref for child {local_id!r}"
                        )
                    mapping[local_id] = str(ref)

                    # Snapshot per child: the mapping keeps growing, but what this
                    # acknowledgement persists is the refs confirmed so far.
                    saved = dict(mapping)

                    def _save_mapping(task: Task, saved: dict[str, str] = saved) -> None:
                        task.decomposition_mapping = saved

                    self.store.update_task(run_id, parent.task_id, _save_mapping)

            registered = self.registered_task_ids(run_id)
            for local_id in topological_order(tasks):
                child = by_id[local_id]
                ref = mapping[local_id]
                if ref in registered:
                    continue
                child_pipeline = _CHILD_PIPELINES[child.quality_tier]
                self.add_task(
                    run_id,
                    ref,
                    pipeline=child_pipeline,
                    # A child's pipeline is pinned, so the preset default cannot reach it:
                    # inherit the parent's choice, including an explicit model TEST (#541).
                    deterministic_stages=[
                        s for s in parent.deterministic_stages if s in child_pipeline
                    ],
                    depends_on=child_dependencies[local_id],
                    provider_tag=parent.provider_tag,
                    agent_role=child.agent,
                    quality_tier=child.quality_tier,
                    implementation_budget=child.implementation_budget,
                )
                registered.add(ref)

            leaves = [mapping[local_id] for local_id in leaf_ids(tasks)]
            # Graph first: once the parent is parked, its unmet leaf dependencies are the
            # durable reason it cannot be dispatched. All children are registered, so the
            # graph remains known-node and acyclic at every read after this write.
            self.store.update_run(
                run_id,
                lambda run: run.dependency_graph.__setitem__(parent.task_id, leaves),
            )

            def _park(task: Task) -> None:
                task.decomposition_mapping = dict(mapping)
                task.decomposition_children = [mapping[t.id] for t in tasks]
                task.state = TaskState.BLOCKED

            parent = self.store.update_task(run_id, parent.task_id, _park)
            self._set_ref_state(run_id, parent.task_id, parent.state)
            self.store.append_event(
                run_id,
                {"ts": _now(), "type": "task_decomposed", "run_id": run_id,
                 "task_id": parent.task_id, "children": parent.decomposition_children,
                 "leaf_children": leaves, "mapping": mapping},
            )
            return parent
        except Exception as exc:  # noqa: BLE001 - park partial external work for recovery
            return self._hold_decomposition(run_id, parent.task_id, str(exc))

    @staticmethod
    def _find_decomposition_child(source: object, marker: str) -> str | None:
        """Find a previously filed child by its deterministic body marker.

        Sources without a usable ``list_tasks`` hook return ``None``.  Lookup is
        deliberately best-effort because creation remains the source's responsibility; it
        covers only the CRASH window (the process died between an acknowledged create and
        the mapping write). Deduplication between LIVE reconcilers is the decomposition
        lock plus the in-lock mapping re-read, which hold with or without this hook.

        The marker must match a WHOLE body line. A substring test made local ids collide by
        prefix — searching ``…/a`` matched a child filed as ``…/ab``, so two valid subtasks
        collapsed onto one ref and the umbrella could finish having executed only one of
        them. ``ChildTaskPlan.id`` is also constrained to single-line, non-space characters,
        which keeps the marker itself one line and this comparison meaningful.
        """
        list_tasks = getattr(source, "list_tasks", None)
        if not callable(list_tasks):
            return None
        try:
            tasks = list_tasks(limit=100)
        except Exception:  # noqa: BLE001 - absence/failure falls back to create_task
            return None
        for task in tasks or []:
            if marker in str(getattr(task, "body", "")).splitlines():
                return str(task.task_id)
        return None

    def _resume_pending_decompositions(self, run_id: str) -> None:
        """Resume a scope-filing saga after a crash or an operator approval.

        A human-held failure remains quiescent. ``approve`` moves it to PENDING; the next
        scheduler eligibility pass then continues from its persisted mapping.

        The state read here is a pre-filter on a snapshot, not a guarantee: several
        schedulers may reach the same unfinished saga at once. Each per-parent saga is
        serialized and re-decided inside its own lock, so concurrent passes converge on one
        set of children rather than one set each.
        """
        run = self.store.load_run(run_id)
        for ref in list(run.task_refs):
            if ref.state in TERMINAL_TASK_STATES or ref.state is TaskState.BLOCKED_ON_HUMAN:
                continue
            task = self.store.load_task(run_id, ref.task_id)
            if task.decomposition_children:
                continue
            scope = task.stages.get(Stage.SCOPE)
            output = scope.output if scope and scope.status is StageStatus.COMPLETED else None
            if isinstance(output, dict) and output.get("subtasks") is not None:
                self._apply_scope_decomposition(run_id, task, output)

    def _hold_decomposition(self, run_id: str, task_id: str, reason: str) -> Task:
        """Park an incomplete decomposition for explicit operator recovery.

        Any already persisted local-id mapping is retained, the run-level task ref is
        synchronized, and a warning event records why automatic filing could not continue.

        #409: this park is as run-stalling as the other two, but until now it was the one
        that alerted NOBODY — a half-filed decomposition parked the umbrella with only a
        warning event in ``events.jsonl``. It now emits the same ``task_blocked``
        notification as the feasibility and review-gate parks.
        """

        def _hold(task: Task) -> None:
            task.state = TaskState.BLOCKED_ON_HUMAN
            task.last_error = f"scope decomposition: {reason}"

        task = self.store.update_task(run_id, task_id, _hold)
        self._set_ref_state(run_id, task_id, task.state)
        self.store.append_event(
            run_id,
            {"ts": _now(), "type": "scope_decomposition_held", "level": "warning",
             "run_id": run_id, "task_id": task_id, "reason": reason,
             "mapping": task.decomposition_mapping},
        )
        return self._notify_blocked(
            run_id, task, stage=Stage.SCOPE, gate="scope_decomposition_held",
            reason=task.last_error,
        )

    def _complete_ready_umbrellas(self, run_id: str) -> None:
        """Complete umbrella parents whose leaf children all completed successfully.

        Pending parent stages are marked skipped, completion is propagated to the task
        source, and resources are released without dispatching implementation work for
        the umbrella itself.  A failed leaf is handled by normal DAG failure cascading.
        """
        run = self.store.load_run(run_id)
        states = {ref.task_id: ref.state for ref in run.task_refs}
        for ref in list(run.task_refs):
            if ref.state in TERMINAL_TASK_STATES:
                continue
            parent = self.store.load_task(run_id, ref.task_id)
            if not parent.decomposition_children:
                continue
            leaves = run.dependency_graph.get(parent.task_id, [])
            if not leaves or any(
                states.get(child) not in DEPENDENCY_SATISFIED_STATES for child in leaves
            ):
                continue

            def _complete(task: Task) -> None:
                for rec in task.stages.values():
                    if rec.status is StageStatus.PENDING:
                        rec.status = StageStatus.SKIPPED
                task.state = TaskState.COMPLETED

            parent = self.store.update_task(run_id, parent.task_id, _complete)
            self._set_ref_state(run_id, parent.task_id, TaskState.COMPLETED)
            self.store.write_task_index(parent.task_id, render_task_index(parent))
            self._on_task_completed(run_id, parent)
            self._release_ports(run_id, parent)
            self.store.append_event(
                run_id,
                {"ts": _now(), "type": "decomposition_parent_completed",
                 "run_id": run_id, "task_id": parent.task_id,
                 "children": parent.decomposition_children},
            )

    def _stage_gate(self, result: StageResult) -> str | None:
        """Deterministic per-stage gate over a SUCCESS result; returns a veto reason or None.

        SCOPE's child plan must parse and DELIVER must have opened a PR. Whether the tests
        mean anything is not TEST's to say (#541): see ``state_machine.review_proof_gate``,
        which ``record`` applies once a panel review has its folded output."""
        if result.stage is Stage.SCOPE:
            try:
                parse_subtasks(result.structured_output)
            except DecompositionError as exc:
                return f"scope decomposition gate: {exc}"
            return None
        if result.stage is Stage.DELIVER:
            return pr_not_opened(result.structured_output)
        return None

    def _stage_claim_gate(
        self, run_id: str, task: Task, result: StageResult, *, prior_checkpoint_sha: str | None
    ) -> tuple[StageResult, dict | None]:
        """Fail a SUCCESS committing stage whose reported work is not on the branch (#590, #543);
        returns the (possibly failed) result and the audit event to commit with it, if any.

        Two checks over what ``stage_claims`` reads, both in the task worktree:

        * every reported commit, and the runner's checkpoint, is an ancestor of HEAD;
        * a stage that lists ``files_changed`` added at least one commit since the previous
          checkpoint (``base_sha`` for the first one).

        A confirmed false claim downgrades the result to FAILURE with the reason as ``error``,
        so the ordinary retry carries it as learnings, and emits warning-grade
        ``stage_claim_false``. Fail-OPEN when git cannot answer: the result stands and a
        warning-grade ``stage_claim_unverified`` says what nobody checked. A stage that claims
        nothing, or whose claims all hold, emits nothing.

        Not false claims: an IMPLEMENT that says it is blocked (#707), and ``committed: false``
        over a clean worktree, which is a pass with nothing to add. ``_confirm_no_change``
        decides whether that one ends the task (#682)."""
        if (
            result.status is not ResultStatus.SUCCESS
            or result.stage not in CLAIM_CHECKED_STAGES
            or self._implement_blocked(result) is not None
        ):
            return result, None
        files, shas, malformed = stage_claims(result)
        if not (files or shas or malformed):
            return result, None
        base = {"ts": _now(), "level": "warning", "run_id": run_id, "task_id": task.task_id,
                "stage": result.stage.value, "attempt": result.attempt, "files": files[:10],
                "files_count": len(files)}

        def unverified(*why: str) -> tuple[StageResult, dict]:
            return result, {**base, "type": "stage_claim_unverified", "detail": "; ".join(why)}

        def rejected(reason: str, detail: str, **facts: str) -> tuple[StageResult, dict]:
            failed = result.model_copy(update={"status": ResultStatus.FAILURE, "error": detail})
            return failed, {**base, "type": "stage_claim_false", "reason": reason,
                            "detail": detail, **facts}

        worktree = str(task.context.get("worktree") or "").strip()
        if not worktree or not Path(worktree).is_dir():
            return unverified(f"task worktree {worktree or '(unset)'} is not a directory")
        unchecked = [f"{text!r} is not a commit SHA" for text in malformed[:_CLAIMED_SHA_CAP]]
        if len(shas) > _CLAIMED_SHA_CAP:
            unchecked.append(f"only {_CLAIMED_SHA_CAP} of {len(shas)} reported commits checked")
        try:
            at = run_git(worktree, "rev-parse", "--verify", "HEAD")
            if at.returncode != 0:
                return unverified(f"could not read HEAD: {(at.stderr or '').strip()[:200]}")
            head = at.stdout.strip()
            for sha in shas[:_CLAIMED_SHA_CAP]:
                # merge-base exits 128 for a commit that does not exist, which is_ancestor
                # reports as "git could not say". HEAD just read, so a quiet exit 1 here means
                # there is no such commit, and that is an answer.
                found = run_git(worktree, "rev-parse", "--verify", "--quiet", f"{sha}^{{commit}}")
                on_branch = (
                    is_ancestor(worktree, found.stdout.strip(), head) if found.returncode == 0
                    else False if found.returncode == 1 else None
                )
                if on_branch is None:
                    unchecked.append(f"git could not compare {sha} with HEAD")
                elif not on_branch:
                    return rejected("sha_not_on_branch", off_branch_reason(result.stage, sha, head),
                                 sha=sha, head=head)
            since = str(prior_checkpoint_sha or task.context.get("base_sha") or "").strip()
            if files and not since:
                unchecked.append("no earlier checkpoint or base_sha to count commits from")
            elif files:
                commit_range = f"{since}..{head}"
                # The pre-DELIVER base sync (#585) merges trunk in and re-runs TEST, so the
                # engine's own merge is in TEST's range and must not stand in for its work.
                own = ("--first-parent", "--no-merges") if result.stage is Stage.TEST else ()
                counted = run_git(worktree, "rev-list", "--count", *own, commit_range)
                count = counted.stdout.strip()
                if counted.returncode != 0 or not count.isdigit():
                    unchecked.append(f"git could not count {commit_range}: "
                                     f"{(counted.stderr or '').strip()[:200]}")
                elif int(count) == 0:
                    nothing_to_add = False
                    if (result.structured_output or {}).get("committed") is False:
                        status = run_git(worktree, "status", "--porcelain")
                        if status.returncode != 0:
                            return unverified(*unchecked, "git status failed: "
                                              f"{(status.stderr or '').strip()[:200]}")
                        nothing_to_add = not status.stdout.strip()
                    if not nothing_to_add:
                        return rejected(
                            "empty_range", empty_range_reason(result.stage, files, commit_range),
                            range=commit_range, head=head,
                        )
        except (OSError, subprocess.SubprocessError) as exc:
            return unverified(*unchecked, f"git read raised {type(exc).__name__}: {exc}"[:300])
        return unverified(*unchecked) if unchecked else (result, None)

    def _confirm_no_change(
        self, run_id: str, task: Task, result: StageResult
    ) -> tuple[bool, dict | None]:
        """Does git agree with an IMPLEMENT that reported ``committed: false`` (#682)?

        Returns ``(True, None)`` only when the branch has no commits of its own and the
        worktree is clean. ``base_sha`` is the right lower bound: INTAKE takes it above any
        composed dependency code (#216) and below any commits a reused branch carries (#643).

        A branch with its own commits or a PR is a fix cycle that had nothing to add (#168),
        and continues as before with no event. When the claim cannot be confirmed
        (uncommitted changes, or an unreadable base or worktree) the task also continues, with
        a warning-grade ``no_change_unconfirmed`` event: publishing "already done" over real
        uncommitted work would be worse than DELIVER's refusal."""
        if (result.structured_output or {}).get("committed") is not False:
            return False, None
        if task.pr_url or task.pr_number is not None or Stage.DELIVER not in task.pipeline:
            return False, None
        base_sha = str(task.context.get("base_sha") or "").strip()
        worktree = str(task.context.get("worktree") or "").strip()
        why: str
        if not base_sha:
            why = "no base_sha in the task context"
        elif not worktree or not Path(worktree).is_dir():
            why = "task worktree missing"
        else:
            try:
                counted = run_git(worktree, "rev-list", "--count", f"{base_sha}..HEAD")
                status = run_git(worktree, "status", "--porcelain")
            except (OSError, subprocess.SubprocessError) as exc:
                why = f"git read raised {type(exc).__name__}: {exc}"
            else:
                count = counted.stdout.strip()
                if counted.returncode != 0 or not count.isdigit():
                    why = f"git rev-list failed: {(counted.stderr or '').strip()[:200]}"
                elif int(count) > 0:
                    return False, None
                elif status.returncode != 0:
                    why = f"git status failed: {(status.stderr or '').strip()[:200]}"
                elif status.stdout.strip():
                    why = "the worktree has uncommitted changes"
                else:
                    return True, None
        return False, {
            "ts": _now(), "type": "no_change_unconfirmed", "level": "warning",
            "run_id": run_id, "task_id": task.task_id, "stage": result.stage.value,
            "reason": why,
            "detail": "IMPLEMENT reported committed=false, but the branch could not be "
                      "confirmed empty; the task continues through its pipeline",
        }

    def _deliver_push_gate(
        self, run_id: str, task: Task, result: StageResult
    ) -> tuple[StageResult, dict]:
        """Verify a SUCCESS DELIVER actually pushed its checkpoint; returns the (possibly
        vetoed) result and the one audit event to commit with it (#500).

        The engine runs ``git ls-remote origin refs/heads/<branch>`` itself — it reads the
        remote directly, so a stale remote-tracking ref (the ``ff-v1-b32`` #254 misread) cannot
        fool it — and compares the answer with ``result.checkpoint['sha']``. A mismatch, or a
        branch the remote does not have, downgrades the result to FAILURE with the
        ``deliver_push_mismatch`` reason as ``error``, so the ordinary retry re-dispatches
        DELIVER with it as learnings. The engine never pushes: the push is DELIVER's outward
        action to verify, not one to perform on its behalf (the #322 posture on amends).

        Fail-OPEN when the check cannot run (no checkpoint, branch or worktree; ls-remote
        failed, timed out, or there is no ``origin``): the result stands, and a warning-grade
        ``deliver_push_unverified`` says nobody checked. A match emits the info-grade
        ``deliver_push_verified`` receipt, so "checked and clean" and "never checked" never
        read alike. ``_record_completion_pr_evidence`` stays as the completion-time backstop
        for what this cannot see (a PR closed or retargeted after DELIVER).
        """
        branch = str(task.context.get("branch") or "").strip()
        worktree = str(task.context.get("worktree") or "").strip()
        checkpoint_sha = str((result.checkpoint or {}).get("sha") or "").strip()
        base = {"ts": _now(), "run_id": run_id, "task_id": task.task_id,
                "stage": result.stage.value, "attempt": result.attempt,
                "branch": branch or None, "expected_sha": checkpoint_sha or None}

        def unverified(reason: str, detail: str) -> tuple[StageResult, dict]:
            return result, {**base, "type": "deliver_push_unverified", "level": "warning",
                            "reason": reason, "detail": detail}

        if not checkpoint_sha:
            return unverified("no_checkpoint", "the stage reported no checkpoint SHA to check")
        if not branch:
            return unverified("no_branch", "the task context names no branch")
        if not worktree or not Path(worktree).is_dir():
            return unverified(
                "worktree_missing", f"task worktree {worktree or '(unset)'} is not a directory")
        try:
            proc = subprocess.run(  # noqa: S603
                ["git", "ls-remote", "origin", f"refs/heads/{branch}"],  # noqa: S607
                cwd=worktree, capture_output=True, text=True,
                timeout=_DELIVER_LS_REMOTE_TIMEOUT_S,
                env={**os.environ, "GIT_TERMINAL_PROMPT": "0"},
            )
        except (OSError, subprocess.SubprocessError) as exc:
            return unverified("ls_remote_failed", f"{type(exc).__name__}: {exc}"[:300])
        if proc.returncode != 0:
            return unverified(
                "ls_remote_failed",
                f"git ls-remote exited {proc.returncode}: {(proc.stderr or '').strip()[:300]}",
            )
        remote_sha = remote_branch_sha(proc.stdout, branch)
        veto = deliver_push_mismatch(checkpoint_sha, remote_sha, branch)
        if veto is None:
            return result, {**base, "type": "deliver_push_verified", "remote_sha": remote_sha}
        failed = result.model_copy(update={"status": ResultStatus.FAILURE, "error": veto})
        return failed, {**base, "type": "deliver_push_mismatch", "level": "warning",
                        "remote_sha": remote_sha, "error": veto}

    def _expected_pr_base(self, task: Task) -> str | None:
        """The branch this task's PR must target, or None when it cannot be resolved (#667)."""
        worktree = str(task.context.get("worktree") or "").strip()
        return base_branch_name(worktree, project_base_branch(self.project))

    def _deliver_base_gate(
        self, run_id: str, task: Task, result: StageResult
    ) -> tuple[StageResult, dict]:
        """Fail a SUCCESS DELIVER whose PR targets any branch but the project's base; returns
        the (possibly vetoed) result and the one audit event to commit with it (#667).

        The base is the one the engine merged into the task branch before this stage. The
        PR's own base comes from the task source's ``describe_pr`` hook. A mismatch downgrades
        the result to FAILURE with the reason as ``error``, so the ordinary retry re-dispatches
        DELIVER with it as learnings (warning-grade ``deliver_base_mismatch``). A match emits
        ``deliver_base_verified``. Fail-OPEN when the check cannot run: the result stands and
        a warning-grade ``deliver_base_unverified`` says nobody checked.
        ``_record_completion_pr_evidence`` checks again for a PR retargeted after this stage.
        """
        pr_url = str((result.structured_output or {}).get("pr_url") or "").strip()
        expected = self._expected_pr_base(task)
        base = {"ts": _now(), "run_id": run_id, "task_id": task.task_id,
                "stage": result.stage.value, "attempt": result.attempt,
                "pr_url": pr_url or None, "expected_base_ref": expected}

        def unverified(problem: str) -> tuple[StageResult, dict]:
            return result, {**base, "type": "deliver_base_unverified", "level": "warning",
                            "error": problem}

        if expected is None:
            return unverified("no base branch could be resolved in the task worktree")
        if not pr_url:
            return unverified("the stage reported no pr_url to check")
        describe_pr = getattr(self.project.task_source, "describe_pr", None)
        if not callable(describe_pr):
            return unverified("task source has no describe_pr hook")
        try:
            actual = str((describe_pr(pr_url) or {}).get("base_ref") or "").strip()
        except Exception as exc:  # noqa: BLE001 - a failed read is reported, never fatal
            return unverified(f"{type(exc).__name__}: {exc}"[:300])
        if not actual:
            return unverified("the task source reported no base branch for the PR")
        veto = deliver_base_mismatch(expected, actual, pr_url)
        if veto is None:
            return result, {**base, "type": "deliver_base_verified", "base_ref": actual}
        failed = result.model_copy(update={"status": ResultStatus.FAILURE, "error": veto})
        return failed, {**base, "type": "deliver_base_mismatch", "level": "warning",
                        "base_ref": actual, "error": veto}

    def _deliver_keep_open_gate(
        self, run_id: str, task: Task, result: StageResult, issue: int
    ) -> tuple[StageResult, dict]:
        """Fail a SUCCESS DELIVER whose PR would close the issue this task keeps open;
        returns the (possibly vetoed) result and the one audit event to commit with it (#613).

        The PR comes from the stage's own output, because the fold has not absorbed it yet. A
        violation downgrades the result to FAILURE with the reason as ``error``, so the
        ordinary retry re-dispatches DELIVER with it as learnings (warning-grade
        ``deliver_keep_open_violated``). A clean read emits ``deliver_keep_open_verified``.
        Fail-OPEN when the check cannot run: the result stands and a warning-grade
        ``deliver_keep_open_unverified`` says nobody checked, so "checked and clean" and
        "never checked" never read alike. ``_record_completion_pr_evidence`` checks again for
        a body rewritten after this stage.
        """
        pr_url = str((result.structured_output or {}).get("pr_url") or "").strip()
        base = {"ts": _now(), "run_id": run_id, "task_id": task.task_id,
                "stage": result.stage.value, "attempt": result.attempt,
                "issue_number": issue, "pr_url": pr_url or None}
        closing, problem = (
            self._read_closing_issues(self.project.task_source, pr_url)
            if pr_url else (None, "the stage reported no pr_url to check")
        )
        if closing is None:
            return result, {**base, "type": "deliver_keep_open_unverified", "level": "warning",
                            "error": problem}
        veto = keep_open_violation(issue, closing)
        if veto is None:
            return result, {**base, "type": "deliver_keep_open_verified",
                            "closing_issues": closing}
        failed = result.model_copy(update={"status": ResultStatus.FAILURE, "error": veto})
        return failed, {**base, "type": "deliver_keep_open_violated", "level": "warning",
                        "closing_issues": closing, "error": veto}

    @staticmethod
    def _read_closing_issues(
        task_source: object, pr_url: str
    ) -> tuple[list[int] | None, str | None]:
        """(issues the PR closes on merge, None), or (None, why that could not be read).
        Never raises: a missing or failing hook must read as unverified, not break the
        stage or the completion it was asked about (#613)."""
        hook = getattr(task_source, "closing_issue_numbers", None)
        if not callable(hook):
            return None, "task source has no closing_issue_numbers hook"
        try:
            return [int(number) for number in hook(pr_url)], None
        except Exception as exc:  # noqa: BLE001 - a failed read is reported, never fatal
            return None, f"{type(exc).__name__}: {exc}"[:300]

    def _unmet_pr_ask(self, task: Task) -> tuple[str | None, str | None]:
        """(the line of the task text that asks the PR to state something IMPLEMENT wrote no
        notes for, or None; why the project's ``pr_notes_pattern`` was rejected, or None) (#661)."""
        pattern, rejected = resolve_ask_pattern(getattr(self.project, "pr_notes_pattern", None))
        if task.pr_notes:
            return None, rejected
        return find_pr_ask(f"{task.title}\n{task.body}", pattern), rejected

    def _pr_notes_events(self, run_id: str, task: Task, result: StageResult) -> list[dict]:
        """The audit events for a delivered PR's notes (#661): warning-grade
        ``pr_notes_missing`` for an unmet ask, and ``pr_notes_pattern_rejected`` for a project
        pattern the check had to replace with the default."""
        ask, rejected = self._unmet_pr_ask(task)
        base = {"ts": _now(), "level": "warning", "run_id": run_id, "task_id": task.task_id,
                "stage": result.stage.value, "attempt": result.attempt}
        events: list[dict] = []
        if rejected is not None:
            events.append({**base, "type": "pr_notes_pattern_rejected", "reason": rejected})
        if ask is not None:
            events.append({
                **base, "type": "pr_notes_missing", "ask": ask,
                "pr_url": (result.structured_output or {}).get("pr_url"),
                "reason": "the task text asks the PR to state something, but IMPLEMENT returned "
                          "no pr_notes",
            })
        return events

    def _self_mutation_events(
        self, run_id: str, task: Task, result: StageResult, *, since: str | None
    ) -> list[dict]:
        """What to record about the mutations an IMPLEMENT ran on its own change (#631).

        ``implement_self_mutation_recorded`` lists the ones it reported. When none of them ran a
        test, the engine reads the pass's commits: warning-grade
        ``implement_self_mutation_skipped`` says it added product code all the same, and
        ``implement_self_mutation_check_failed`` that git could not say."""
        base = {"ts": _now(), "run_id": run_id, "task_id": task.task_id,
                "stage": result.stage.value, "attempt": result.attempt}
        report = self_mutation_report(result.structured_output or {})
        events: list[dict] = []
        if any(report):
            events.append({
                **base, "type": "implement_self_mutation_recorded", "level": "info",
                "closed": len(report.closed), "survived": len(report.survived),
                "not_checked": len(report.not_checked),
                "mutations": {group: names[:_SELF_MUTATIONS_SHOWN]
                              for group, names in report._asdict().items()},
            })
        if report.closed or report.survived:
            return events
        globs, glob_notice = resolve_test_file_globs(self.project)
        if glob_notice is not None:
            events.append({**base, "type": "test_file_globs_invalid", "level": "warning",
                           "detail": glob_notice, "globs": list(globs)})
        additions, why = read_pass_additions(
            task.context.get("worktree"), since or task.context.get("base_sha"), globs
        )
        if additions is None:
            events.append({
                **base, "type": "implement_self_mutation_check_failed", "level": "info",
                "reason": why, "detail": "could not tell whether the pass added product code",
            })
        elif additions.files:
            events.append({
                **base, "type": "implement_self_mutation_skipped", "level": "warning",
                **additions.event_fields(), "not_checked": len(report.not_checked),
                "reason": "the pass added product code, but IMPLEMENT reported no mutation that "
                          "ran a test",
            })
        return events

    def _scope_not_feasible(self, result: StageResult) -> str | None:
        """Feasibility gate over a completed SCOPE stage (issue #45); returns the
        blocked_reason to park on, or None to proceed.

        The scope contract reports ``feasible`` / ``blocked_reason``. When a green scope
        result explicitly reports ``feasible=false`` the task is genuinely blocked, so
        advancing to implement would only produce a no-op — instead we park it for a
        human (BLOCKED_ON_HUMAN).

        Fail-OPEN on a MISSING/true field, mirroring ``_stage_gate``: only an explicit
        ``feasible=false`` parks; a result that omits the field (or reports true) advances
        as before, so a soft/unschema'd field never dead-ends otherwise-feasible work."""
        if result.stage is not Stage.SCOPE:
            return None
        out = result.structured_output or {}
        if out.get("feasible") is False:  # explicit self-report only
            reason = out.get("blocked_reason")
            if isinstance(reason, str) and reason.strip():
                return reason
            return "scope reported the task is not feasible (feasible=false)"
        return None

    @staticmethod
    def _implement_blocked(result: StageResult) -> str | None:
        """The ``blocked_reason`` a successful IMPLEMENT parks on, or None to proceed (#707).

        The lite and micro lanes have no SCOPE, so IMPLEMENT is the first stage that can find
        a task infeasible. The reason wins over ``committed`` and over whatever the branch
        holds, so a fix cycle that cannot be done parks too. Only a non-blank string counts:
        an absent, null or malformed value leaves the result as it would otherwise be read."""
        if result.stage is not Stage.IMPLEMENT or result.status is not ResultStatus.SUCCESS:
            return None
        reason = (result.structured_output or {}).get("blocked_reason")
        return (reason.strip() or None) if isinstance(reason, str) else None

    @staticmethod
    def _hold_blocked_implement(task: Task, reason: str) -> str:
        """Park a task whose IMPLEMENT reported itself blocked (#707); returns the outcome.

        Unlike an infeasible SCOPE, the stage must run again once a human releases the task:
        left COMPLETED, ``approve`` would send a branch without the work on to TEST. So the
        record is re-opened as FAILED (as a held review's is), which also moves the re-run to
        the next attempt and so to its own ledger key and checkpoint tag. The re-run starts a
        fresh session, and keeps the worktree as it stands, since the human may have fixed the
        blocker there."""
        rec = task.stages[Stage.IMPLEMENT]
        task.learnings.append(Learning(
            kind="failed_attempt", stage=Stage.IMPLEMENT, attempt=rec.attempt,
            text=(
                f"implement (attempt {rec.attempt}): reported the task BLOCKED: {reason}\n"
                "A human has since released it. Re-read the task spec and the worktree, which "
                "was left as it was, before deciding whether the blocker still holds."
            ),
        ))
        rec.status = StageStatus.FAILED
        rec.error = f"implement blocked: {reason}"[:500]
        task.last_error = rec.error
        task.session_ref = None
        task.session_provider = None
        task.session_stage = None
        task.salvage_in_place = True
        task.state = TaskState.BLOCKED_ON_HUMAN
        return "implement_blocked_held"

    def _collect_policy_findings(
        self, task: Task, stage: Stage
    ) -> tuple[list[dict] | None, list[dict]]:
        """Run the project's ``review_findings`` hook (#65) once, after ``stage``, and return
        ``(findings, events)``. Findings are None when there is no hook or it raised (evented),
        which is not the same as a gate that ran and found nothing.

        A ``{"gate_record": {...}}`` entry is not a finding: it becomes a
        ``policy_gate_result`` event (#591), which is how a green benchmark's load and timing
        reach the run log.

        #634: a hook that accepts ``changed_files`` gets the task's own changed files
        (``base_sha``..worktree, read once here), or None when they cannot be read, so an
        adapter can skip a benchmark the change cannot reach. A legacy
        ``review_findings(*, worktree)`` hook is called exactly as before."""
        hook = getattr(self.project, "review_findings", None)
        if not callable(hook):
            return None, []
        common = {"ts": _now(), "run_id": task.run_id, "task_id": task.task_id,
                  "stage": stage.value}
        kwargs: dict[str, object] = {"worktree": task.context.get("worktree")}
        if hook_accepts_changed_files(hook):
            kwargs["changed_files"] = self._review_changed_files(task)
        try:
            raw = [f for f in (hook(**kwargs) or []) if isinstance(f, dict)]
        except Exception as exc:  # noqa: BLE001 - a policy hook must never break record()
            return None, [{**common, "type": "policy_findings_failed", "error": str(exc)}]
        events = [
            {**entry["gate_record"], **common, "type": "policy_gate_result"}
            for entry in raw if isinstance(entry.get("gate_record"), dict)
        ]
        return [f for f in raw if str(f.get("description") or "").strip()], events

    @staticmethod
    def _apply_task_baseline(task: Task, findings: list[dict]) -> list[dict]:
        """#591: compare red lint and type findings that carry ``gate_output`` against
        ``task.baseline_lint``, so only what this change added blocks."""
        worktree = task.context.get("worktree")
        return apply_lint_baseline(
            findings, task.baseline_lint, worktree if isinstance(worktree, str) else None
        )

    @staticmethod
    def _worktree_commit(task: Task) -> tuple[str | None, bool, str]:
        """``(HEAD, clean, problem)`` of the task worktree. HEAD is None when it cannot be
        read, and ``problem`` then says why."""
        worktree = str(task.context.get("worktree") or "")
        if not worktree or not Path(worktree).is_dir():
            return None, False, "task worktree missing"
        try:
            head = run_git(worktree, "rev-parse", "HEAD")
            status = run_git(worktree, "status", "--porcelain")
        except (OSError, subprocess.SubprocessError) as exc:
            return None, False, f"git read raised {type(exc).__name__}: {exc}"
        if head.returncode != 0 or not head.stdout.strip():
            return None, False, f"git rev-parse HEAD failed: {(head.stderr or '').strip()[:200]}"
        clean = status.returncode == 0 and not status.stdout.strip()
        return head.stdout.strip(), clean, ""

    @staticmethod
    def _pre_review_gate_skipped(task: Task, stage: Stage, reason: str) -> dict:
        return {"ts": _now(), "type": "pre_review_gate_skipped", "run_id": task.run_id,
                "task_id": task.task_id, "stage": stage.value, "reason": reason}

    def _run_pre_review_gate(
        self, task: Task, result: StageResult
    ) -> tuple[_PolicyGateRun | None, list[dict]]:
        """Run the policy gate after the last stage that touches the code (#688), and return
        ``(what it reported, events)``. ``_apply_pre_review_gate`` acts on it.

        None leaves the gate to REVIEW, as before #688: no hook, a hook that raised, a worktree
        whose commit cannot be read, or a lint baseline that is known to be out of date and
        that this stage cannot have refreshed (#671, only TEST and DELIVER measure one)."""
        stage = result.stage
        if stage is not policy_gate_stage(task) or not callable(
            getattr(self.project, "review_findings", None)
        ):
            return None, []
        due = task.baseline_refresh
        if due is not None and due.lint_due and stage is not Stage.TEST:
            return None, [self._pre_review_gate_skipped(
                task, stage, f"the lint baseline does not cover {due.base_ref} yet")]
        sha, clean, problem = self._worktree_commit(task)
        if sha is None:
            return None, [self._pre_review_gate_skipped(task, stage, problem)]
        findings, events = self._collect_policy_findings(task, stage)
        if findings is None:
            return None, events
        return _PolicyGateRun(findings, sha, clean), events

    def _apply_pre_review_gate(
        self, task: Task, result: StageResult, gate: _PolicyGateRun
    ) -> tuple[str | None, list[dict]]:
        """Act on the pre-REVIEW gate inside the locked transition, once ``task`` holds any
        baseline this result measured. Returns ``(outcome, events)``, outcome None to carry on.

        Nothing blocking: record a receipt for REVIEW, unless uncommitted files mean the commit
        is not what was checked. Blocking: re-open IMPLEMENT with the findings as a learning
        (``policy_gate_fix_cycle``), or fail the task once ``test_fix_cycles`` is spent."""
        stage = result.stage
        blocking, advisory = _split_policy_findings(
            self._apply_task_baseline(task, gate.findings)
        )
        task.policy_gate_receipt = None
        if not blocking:
            if gate.clean:
                task.policy_gate_receipt = PolicyGateReceipt(
                    sha=gate.sha, stage=stage, findings=advisory, recorded_at=_now()
                )
            return None, []
        due = task.baseline_refresh
        if due is not None and due.lint_due:
            # TEST was due to measure the merged base and did not, so this red may be trunk's.
            # An ENGINE-lane DELIVER can still measure it before REVIEW decides.
            return None, [self._pre_review_gate_skipped(
                task, stage, f"red, but the lint baseline does not cover {due.base_ref} yet")]
        issues = [format_review_issue(f) for f in blocking]
        # Keeps the ``<stage> (attempt N):`` head that the learnings KB parses.
        learning = _attempt_learning(result, (
            f"{stage.value} (attempt {result.attempt}): the stage passed, but the project's "
            f"policy gate is RED on {gate.sha[:9]}, so it was not sent to review. Fix:\n"
            + "\n".join(f"- {issue}" for issue in issues)
        ))
        task.learnings.append(learning)
        if not self._reopen_implement(task, cause="policy gate"):
            rec = task.stages[stage]
            rec.status = StageStatus.FAILED
            rec.error = learning.text[:500]
            task.last_error = rec.error
            task.session_ref = None
            task.session_provider = None
            task.session_stage = None
            return "task_failed_max_attempts", []
        return "policy_gate_fix_cycle", [
            {"ts": _now(), "type": "policy_gate_fix_cycle", "run_id": task.run_id,
             "task_id": task.task_id, "stage": stage.value, "sha": gate.sha,
             "findings": [issue[:200] for issue in issues[:10]],
             "cycles_used": task.test_fix_cycles, "cycles_budget": task.max_attempts - 1},
        ]

    def _merge_policy_findings(
        self, task: Task, result: StageResult
    ) -> tuple[StageResult, list[dict]]:
        """Fold the project's deterministic policy findings into a REVIEW result (#65) and
        return it with the events to record. No hook, no findings, or a raising hook leaves the
        result untouched.

        The findings come from the pre-REVIEW gate's receipt when the worktree is still exactly
        the commit it covers (#688, ``policy_gate_receipt_used``). Otherwise the hook runs.

        Finding shape: ``{description, severity?, file?, line?, suggested_fix?,
        blocking?=True}``. Blocking findings join ``issues`` and force ``approved=false``;
        non-blocking ones join ``non_blocking`` and get filed as follow-up issues at finalize,
        unless they carry their own ``disposition`` (``drop`` is noted, not filed)."""
        receipt = task.policy_gate_receipt
        findings: list[dict]
        if receipt is not None and self._worktree_commit(task)[:2] == (receipt.sha, True):
            findings = receipt.findings
            events: list[dict] = [
                {"ts": _now(), "type": "policy_gate_receipt_used", "run_id": task.run_id,
                 "task_id": task.task_id, "stage": result.stage.value, "sha": receipt.sha,
                 "gate_stage": receipt.stage.value, "recorded_at": receipt.recorded_at}
            ]
        else:
            collected, events = self._collect_policy_findings(task, result.stage)
            findings = self._apply_task_baseline(task, collected or [])
        if not findings:
            return result, events
        out = dict(result.structured_output or {})
        blocking, advisory = _split_policy_findings(findings)
        if blocking:
            out["issues"] = [*(out.get("issues") or []), *blocking]
            out["approved"] = False  # deterministic override of the model's approval
        if advisory:
            nb = list(out.get("non_blocking") or [])
            nb.extend(
                {"title": str(f.get("description")).strip().splitlines()[0][:80],
                 "detail": format_review_issue({k: v for k, v in f.items() if k != "blocking"}),
                 "disposition": str(f.get("disposition") or "file")}
                for f in advisory
            )
            out["non_blocking"] = nb
        events.append(
            {"ts": _now(), "type": "policy_findings_merged", "run_id": task.run_id,
             "task_id": task.task_id, "blocking": len(blocking), "advisory": len(advisory),
             "findings": [format_review_issue(f)[:200] for f in findings[:10]]},
        )
        return result.model_copy(update={"structured_output": out}), events

    @staticmethod
    def _review_changed_files(task: Task) -> list[str] | None:
        """The task's own changed files for the REVIEW policy hook (#634), or None when they
        cannot be read. None never narrows anything: the adapter then runs every leg."""
        base_sha = task.context.get("base_sha")
        worktree = task.context.get("worktree")
        if not base_sha or not worktree or not Path(str(worktree)).is_dir():
            return None
        try:
            return test_changed_files(str(worktree), str(base_sha))
        except Exception:  # noqa: BLE001 - a policy hook's input must never break record()
            return None

    def _dispose_surviving_mutants(
        self, run_id: str, task: Task, result: StageResult
    ) -> tuple[StageResult, list[dict]]:
        """Apply the #614 stopping rule to a completed REVIEW's ``mutation_checks``.

        The pure ``state_machine.surviving_mutant_disposition`` decides; this fold writes.
        A survivor flagged ``blocking: true`` WITH a reason joins ``issues`` (deduped by the
        convergence fingerprint, so a reviewer that also wrote it there does not double it)
        and forces ``approved=false`` — the same deterministic override a policy finding
        makes. Every other survivor joins ``non_blocking`` as a ``drop`` entry, deduped the
        same way against entries already there (a panel may have listed one). A flag with no
        reason is demoted, and that is evented per entry because it is the reviewer asking for
        a cycle the engine refused. A mutation whose run collected no tests is neither proof nor
        a survivor (#675): evented as ``mutation_not_checked`` and otherwise left alone. Returns
        the result plus the events for the caller's atomic batch (#277); the result is
        byte-identical when nothing survived.
        """
        if result.stage is not Stage.REVIEW or result.status is not ResultStatus.SUCCESS:
            return result, []
        out = dict(result.structured_output or {})
        blocking, noted, demoted, not_checked = surviving_mutant_disposition(out)
        events: list[dict] = [
            {"ts": _now(), "type": kind, "level": "warning",
             "run_id": run_id, "task_id": task.task_id, "stage": result.stage.value,
             **entry}
            for kind, entries in (("mutation_not_checked", not_checked),
                                  ("surviving_mutant_demoted", demoted))
            for entry in entries
        ]
        if not (blocking or noted):  # every demoted entry is also noted
            return result, events
        added_blocking = 0
        if blocking:
            raw = out.get("issues")
            issues = list(raw) if isinstance(raw, list) else []
            have = {issue_fingerprint(i) for i in issues}
            for issue in blocking:
                fp = issue_fingerprint(issue)
                if fp in have:
                    continue
                have.add(fp)
                issues.append(issue)
                added_blocking += 1
            out["issues"] = issues
            out["approved"] = False  # deterministic override of the model's approval
        if noted:
            raw_nb = out.get("non_blocking")
            nb = list(raw_nb) if isinstance(raw_nb, list) else []
            have_nb = {
                issue_fingerprint(str(e.get("title") or "")) for e in nb if isinstance(e, dict)
            }
            for gap in noted:
                fp = issue_fingerprint(gap["title"])
                if fp in have_nb:
                    continue
                have_nb.add(fp)
                nb.append(gap)
            out["non_blocking"] = nb
        events.append(
            {"ts": _now(), "type": "surviving_mutants_disposed", "run_id": run_id,
             "task_id": task.task_id, "stage": result.stage.value,
             "blocking": len(blocking), "noted": len(noted), "demoted": len(demoted),
             "issues_added": added_blocking,
             "blocking_mutations": [str(i["mutation"]) for i in blocking]}
        )
        return result.model_copy(update={"structured_output": out}), events

    # --- OPTIMIZE benchmark gate (#520) -------------------------------------------------

    def _benchmark_tolerance(self) -> tuple[float, dict[str, str] | None]:
        """The adapter's declared noise band (how far a metric must move to count as
        regressed or improved), or the documented default.

        Duck-typed like every other optional adapter hook: a float attribute, a zero-arg
        callable, or nothing at all. A value that is not a finite number >= 0 is REPLACED by
        the default and reported as a notice — a nonsense tolerance must not silently become
        a gate that passes everything (or nothing)."""
        raw = getattr(self.project, "benchmark_tolerance", None)
        if raw is None:
            return DEFAULT_BENCHMARK_TOLERANCE, None
        try:
            value = raw() if callable(raw) else raw
            tolerance = float(value)
        except Exception as exc:  # noqa: BLE001 - an adapter getter cannot break record()
            return DEFAULT_BENCHMARK_TOLERANCE, {
                "notice": "tolerance_unreadable",
                "detail": f"benchmark_tolerance raised ({type(exc).__name__}: {exc}); "
                          f"using the default {DEFAULT_BENCHMARK_TOLERANCE}",
            }
        if not math.isfinite(tolerance) or tolerance < 0:
            return DEFAULT_BENCHMARK_TOLERANCE, {
                "notice": "tolerance_invalid",
                "detail": f"benchmark_tolerance={value!r} is not a finite fraction >= 0; "
                          f"using the default {DEFAULT_BENCHMARK_TOLERANCE}",
            }
        return tolerance, None

    def _run_benchmark(
        self, worktree: str, argv: list[str], *, timeout_s: int
    ) -> dict:
        """Run the adapter's benchmark argv once and report the leg.

        Same error posture as ``_run_verification_commands``: a missing binary or a timeout
        is a RED leg (``rc=-1``) with the error in its tail, never an exception out of
        ``record()``. Returns ``{argv, rc, stdout, output_tail, truncated}``."""
        try:
            proc = subprocess.run(  # noqa: S603
                argv, cwd=worktree, capture_output=True, text=True, timeout=timeout_s
            )
            rc, stdout = proc.returncode, proc.stdout or ""
            tail, truncated = _tail(stdout + (proc.stderr or ""))
        except (OSError, subprocess.SubprocessError) as exc:
            rc, stdout = -1, ""
            tail, truncated = f"error ({type(exc).__name__}): {exc}", False
        return {
            "argv": list(argv), "rc": rc, "stdout": stdout,
            "output_tail": tail, "truncated": truncated,
        }

    def _optimize_benchmark_gate(
        self, run_id: str, task: Task, result: StageResult, *,
        prior_checkpoint_sha: str | None,
    ) -> StageResult:
        """Keep a successful OPTIMIZE commit unless the engine MEASURES a regression (#520).

        #519 shipped the stage with model-reported ``measurements``, i.e. a speed claim no
        check could falsify. This is the check: the engine runs the project adapter's
        declared ``benchmark_cmd`` argv itself — never a hardcoded profiler — at the last-good
        checkpoint and again at the stage's commit, back to back on the same machine so the
        two numbers are comparable, and compares them with the pure
        ``orchestrator.benchmark_gate`` layer.

        The keep rule is "no regression", not "a measured win". OPTIMIZE is a reasoning pass
        whose fixes (an O(N) lookup made O(1), a needless poll removed) often sit off the one
        path the benchmark exercises, and a win-required gate reverted them on noise. So:

        * no judged metric regressed past the tolerance → KEPT, ``verified`` (``reason``
          says ``improved`` or ``no_regression``, so a measured speedup still reads as one);
        * a judged metric regressed, and the SAME metric regressed again when the pair was
          measured a second time → NOT kept, ``regressed``. If the re-run does not confirm it,
          the commit is KEPT but ``unverified`` (``regression_not_confirmed``), because one
          slower reading on a shared machine is usually load (#665);
        * the benchmark was readable and green at the anchor but red or unreadable at the
          stage's commit → NOT kept, ``failed``: the change broke the measurement itself;
        * nothing could be measured (no benchmark declared, a benchmark already broken at
          the anchor, no shared metric, leftovers git would not discard, unreadable git plumbing)
          → KEPT but ``unverified``, warning-grade. Unverified is no longer a reason to
          revert, because keeping no longer needs proof — the project's review-time gates
          still run over the change, and the warning keeps it from reading as green.

        Nothing is measured when the adapter's ``bench_paths`` say the benchmark cannot reach
        the files this commit changed (#665, the rule REVIEW's benchmark leg has used since
        #634): a slower metric would then be noise, so the commit is KEPT and the verdict is
        ``skipped`` (``bench_unreachable``).

        Not kept means the worktree is hard-reset to the anchor and the returned result
        carries no ``checkpoint``, so ``task.last_checkpoint`` keeps naming the last good
        commit and a later retry resets to it. The stage stays SUCCESS through a revert — a
        pass that slowed things down is an outcome of the pass, not a failure to retry. The
        ONE case that fails the stage is a revert (or, after a failed measurement reset, a
        restore) the gate cannot confirm: the tree may then hold a commit the verdict says
        it does not, and nothing downstream re-reads it. See ``_optimize_gate_result``.

        Every path writes a verdict block into ``structured_output['benchmark']`` and emits
        exactly one event, because "verified green" and "never measured" must not read alike:
        ``optimize_benchmark_verified`` (info, kept), ``optimize_benchmark_skipped`` (info,
        the pass committed nothing — the stage's ``impact: none`` exit lands here — or the
        benchmark cannot reach what it committed), or
        warning-grade ``optimize_benchmark_regressed`` / ``optimize_benchmark_failed``
        (reverted) / ``optimize_benchmark_unverified`` (kept, unmeasured or unconfirmed). A
        re-run adds a ``rerun`` block to that one event, so both measurements are on record.
        """
        worktree = str(task.context.get("worktree") or "").strip()
        anchor = (prior_checkpoint_sha or str(task.context.get("base_sha") or "")).strip()
        impact = (result.structured_output or {}).get("impact")

        if not worktree or not Path(worktree).is_dir():
            return self._optimize_gate_unverified(
                run_id, task, result, reason="worktree_missing",
                detail=f"task worktree {worktree or '(unset)'} is not a directory, so the "
                       "benchmark could not run",
            )
        # Before ANY verdict: the stage's commit is what it delivers, so uncommitted
        # leftovers are discarded (evented), never carried into TEST/DELIVER as code the
        # commit does not contain — and a clean tree is what makes the measurement possible.
        self._discard_optimize_leftovers(run_id, task, result, worktree)
        if not anchor:
            return self._optimize_gate_unverified(
                run_id, task, result, reason="no_anchor",
                detail="no prior checkpoint or base_sha to measure against",
            )

        head = str((result.checkpoint or {}).get("sha") or "").strip()
        if not head:
            probe = run_git(worktree, "rev-parse", "HEAD")
            head = probe.stdout.strip() if probe.returncode == 0 else ""
        if not head:
            return self._optimize_gate_unverified(
                run_id, task, result, reason="head_unresolved",
                detail="could not resolve the stage's HEAD commit",
            )

        counted = run_git(worktree, "rev-list", "--count", f"{anchor}..{head}")
        if counted.returncode != 0:
            return self._optimize_gate_unverified(
                run_id, task, result, reason="range_unreadable",
                detail=f"git rev-list {anchor}..{head} failed: "
                       f"{(counted.stderr or '').strip()[:200]}",
            )
        if counted.stdout.strip() in ("", "0"):
            # A clean no-op pass — including the stage's own ``impact: none`` exit. Nothing
            # to keep, nothing to revert, nothing to measure, so the benchmark is not run at
            # all; but the receipt still fires, so a skipped gate never reads as verified.
            return self._optimize_gate_result(
                run_id, task, result, event="optimize_benchmark_skipped", level="info",
                block={"status": "skipped", "reason": "no_changes", "reverted": False,
                       "anchor": anchor, "head": head,
                       **({"impact": impact} if isinstance(impact, str) else {})},
                strip_checkpoint=False,
            )

        dirty = run_git(worktree, "status", "--porcelain")
        if dirty.returncode == 0 and dirty.stdout.strip():
            # Leftovers survived the discard above (git refused it; the failure is already
            # evented). Measuring would hard-reset over them, so do not; the commit stays.
            return self._optimize_gate_unverified(
                run_id, task, result, reason="worktree_dirty",
                detail="uncommitted changes could not be discarded, so the before/after "
                       "measurement cannot be taken",
            )

        getter = getattr(self.project, "benchmark_cmd", None)
        if not callable(getter):
            return self._optimize_gate_unverified(
                run_id, task, result, reason="absent",
                detail="the project adapter declares no benchmark_cmd to check the pass with",
            )
        try:
            argv = list(getter() or [])
        except Exception as exc:  # noqa: BLE001 - an adapter getter cannot break record()
            return self._optimize_gate_unverified(
                run_id, task, result, reason="getter_raised",
                detail=f"benchmark_cmd raised ({type(exc).__name__}: {exc})",
            )
        if not argv or argv == ["true"]:
            return self._optimize_gate_unverified(
                run_id, task, result, reason="noop",
                detail="benchmark_cmd is the no-op sentinel",
            )

        # The commit's own files: what decides whether the benchmark can judge it, and what a
        # revert takes away. Read before anything moves the tree.
        changed = committed_files(worktree, anchor, head)
        bench_paths = self._declared_bench_paths()
        if (unreachable := bench_unreachable(changed, bench_paths)) is not None:
            return self._optimize_gate_result(
                run_id, task, result, event="optimize_benchmark_skipped", level="info",
                block={"status": "skipped", "reason": "bench_unreachable",
                       "detail": unreachable, "reverted": False,
                       "anchor": anchor, "head": head, "argv": argv,
                       "bench_paths": list(bench_paths or ()),
                       **_capped_files(changed or [], "changed_files")},
                strip_checkpoint=False,
            )

        tolerance, tolerance_notice = self._benchmark_tolerance()
        notices = [tolerance_notice] if tolerance_notice else []
        measured = {"anchor": anchor, "head": head, "argv": argv, "tolerance": tolerance}

        pair = self._measure_optimize_pair(worktree, argv, anchor=anchor, head=head)
        if pair.reason == "anchor_checkout_failed":
            # Nothing was measured, so the commit is kept unverified — but the gate just
            # tried to move the tree, so it must CONFIRM the commit is still checked out
            # before calling it kept (``restore_head``).
            return self._optimize_gate_unverified(
                run_id, task, result, reason=pair.reason, detail=pair.detail,
                notices=notices, restore_head=(worktree, head),
            )
        if pair.reason == "head_restore_failed":
            # The tree is stuck at the anchor: the commit is already not kept, and saying so
            # honestly beats reporting a keep that did not happen.
            return self._optimize_gate_result(
                run_id, task, result, event="optimize_benchmark_failed", level="warning",
                block={"status": "failed", "reason": pair.reason, "reverted": True, **measured,
                       "notices": notices, "detail": pair.detail, "legs": pair.legs},
                strip_checkpoint=True, worktree=worktree, anchor=anchor, changed=changed,
            )
        if pair.reason:
            base_block = {"reason": pair.reason, "reverted": False, **measured,
                          "notices": notices, "detail": pair.detail, "legs": pair.legs}
            if pair.before_ok:
                # Green and readable at the anchor, broken at the stage's commit: the pass
                # broke the measurement itself (a crash, a hang past the bound, garbled
                # output). That is a regression the benchmark DID observe — not kept.
                return self._optimize_gate_result(
                    run_id, task, result,
                    event="optimize_benchmark_failed", level="warning",
                    block={"status": "failed", **base_block}, strip_checkpoint=True,
                    worktree=worktree, anchor=anchor, revert=True, changed=changed,
                )
            # Already broken at the anchor: the benchmark cannot judge this pass either way,
            # so the reasoned change is kept, marked unverified.
            return self._optimize_gate_result(
                run_id, task, result,
                event="optimize_benchmark_unverified", level="warning",
                block={"status": "unverified", **base_block},
                strip_checkpoint=False,
            )

        verdict = compare_benchmarks(pair.before, pair.after, tolerance=tolerance)
        block = {
            "reason": verdict["reason"], "reverted": False, **measured,
            "metrics": verdict["metrics"], "notices": notices + verdict["notices"],
            "summary": format_metric_rows(verdict["metrics"]),
            "legs": pair.legs,
        }
        if verdict["reason"] == "no_metrics_compared":
            return self._optimize_gate_result(
                run_id, task, result, event="optimize_benchmark_unverified", level="warning",
                block={"status": "unverified",
                       "detail": "the before and after runs share no comparable metric",
                       **block},
                strip_checkpoint=False,
            )
        if verdict["kept"]:
            return self._optimize_gate_result(
                run_id, task, result, event="optimize_benchmark_verified", level="info",
                block={"status": "verified", **block}, strip_checkpoint=False,
            )

        # #665: slower once. Measure the whole pair again, back to back, before taking a
        # commit away for it. Exactly one re-run, and only on this path.
        again = self._measure_optimize_pair(worktree, argv, anchor=anchor, head=head)
        second: dict | None = None
        if again.reason:
            block["rerun"] = {"reason": again.reason, "detail": again.detail,
                              "legs": again.legs}
        else:
            second = compare_benchmarks(again.before, again.after, tolerance=tolerance)
            block["rerun"] = {
                "reason": second["reason"], "metrics": second["metrics"],
                "summary": format_metric_rows(second["metrics"]),
                "notices": second["notices"], "legs": again.legs,
            }
        if again.reason == "head_restore_failed":
            return self._optimize_gate_result(
                run_id, task, result, event="optimize_benchmark_failed", level="warning",
                block={**block, "status": "failed", "reason": again.reason, "reverted": True,
                       "detail": again.detail},
                strip_checkpoint=True, worktree=worktree, anchor=anchor, changed=changed,
            )
        if second is not None and (confirmed := confirmed_regressions(verdict, second)):
            return self._optimize_gate_result(
                run_id, task, result, event="optimize_benchmark_regressed", level="warning",
                block={"status": "regressed", **block, "regressed_metrics": confirmed},
                strip_checkpoint=True, worktree=worktree, anchor=anchor, revert=True,
                changed=changed,
            )
        return self._optimize_gate_unverified(
            run_id, task, result, reason="regression_not_confirmed",
            detail=unconfirmed_detail(verdict, second, again.detail),
            restore_head=(worktree, head), measured=block,
        )

    def _declared_bench_paths(self) -> Sequence[str] | None:
        """The adapter's ``bench_paths``, or None when it has none or reading it raises.
        ``bench_unreachable`` judges the shape: anything malformed means measure."""
        try:
            return getattr(self.project, "bench_paths", None)
        except Exception:  # noqa: BLE001 - an adapter property cannot break record()
            return None

    def _measure_optimize_pair(
        self, worktree: str, argv: list[str], *, anchor: str, head: str
    ) -> _BenchmarkPair:
        """Benchmark ``anchor``, then ``head``, leaving the tree at ``head``.

        A reset git refuses ends the pair: ``anchor_checkout_failed`` before anything ran, or
        ``head_restore_failed`` with the tree still at the anchor. The caller decides what
        each reason costs."""
        reset = run_git(worktree, "reset", "--hard", anchor)
        if reset.returncode != 0:
            return _BenchmarkPair(
                legs=[], reason="anchor_checkout_failed",
                detail=f"git reset --hard {anchor} failed: {(reset.stderr or '').strip()[:200]}",
            )
        before_leg = self._run_benchmark(worktree, argv, timeout_s=_BENCHMARK_TIMEOUT_S)
        before, before_error = parse_benchmark_output(before_leg["stdout"])
        legs = [_benchmark_leg_summary("before", before_leg)]

        restore = run_git(worktree, "reset", "--hard", head)
        if restore.returncode != 0:
            return _BenchmarkPair(
                legs=legs, reason="head_restore_failed",
                detail=f"git reset --hard {head} failed: {(restore.stderr or '').strip()[:200]}",
            )
        after_leg = self._run_benchmark(worktree, argv, timeout_s=_BENCHMARK_TIMEOUT_S)
        after, after_error = parse_benchmark_output(after_leg["stdout"])
        legs.append(_benchmark_leg_summary("after", after_leg))

        red = [leg["phase"] for leg in legs if leg["rc"] != 0]
        if red or before is None or after is None:
            errors = [
                f"{phase}: {err}"
                for phase, err in (("before", before_error), ("after", after_error)) if err
            ]
            return _BenchmarkPair(
                legs=legs, reason="benchmark_red" if red else "unreadable_output",
                detail="; ".join(
                    ([f"benchmark exited non-zero on the {'/'.join(red)} run"] if red else [])
                    + errors
                ),
                before_ok=before_leg["rc"] == 0 and before is not None,
            )
        return _BenchmarkPair(legs=legs, before=before, after=after, before_ok=True)

    def _discard_optimize_leftovers(
        self, run_id: str, task: Task, result: StageResult, worktree: str
    ) -> None:
        """Discard whatever the OPTIMIZE pass left UNCOMMITTED in the task worktree.

        The stage's contract is its commit. Leftover edits would otherwise ride into the
        deterministic TEST run and DELIVER's push as code the commit does not contain — the
        worst mix next to a kept-unverified commit — and they also block the benchmark,
        whose anchor measurement hard-resets the tree. So tracked files are restored to HEAD
        (``reset --hard HEAD``, which keeps the commit) and untracked, non-ignored files are
        removed (``clean -fd``, run in the worktree only; ignored build/dependency dirs are
        untouched). Never silent: a warning-grade ``optimize_leftovers_discarded`` names the
        paths, and a discard git refuses emits ``optimize_leftovers_discard_failed`` — the
        gate then sees the tree still dirty and keeps the commit unverified."""
        status = run_git(worktree, "status", "--porcelain", "-z", "--untracked-files=all")
        if status.returncode != 0 or not status.stdout.strip("\0").strip():
            return  # unreadable (the gate's own probes report that) or already clean
        paths: list[str] = []
        tokens = status.stdout.split("\0")
        i = 0
        while i < len(tokens):
            entry = tokens[i]
            i += 1
            if len(entry) < 4:
                continue
            paths.append(entry[3:])
            if entry[0] in "RC":
                i += 1  # a rename/copy's ORIGINAL path follows as its own token
        reset = run_git(worktree, "reset", "--hard", "HEAD")
        clean = run_git(worktree, "clean", "-fd")
        cap = 100
        event: dict = {
            "ts": _now(), "level": "warning", "run_id": run_id, "task_id": task.task_id,
            "stage": Stage.OPTIMIZE.value, "attempt": result.attempt,
            "paths": paths[:cap], "path_count": len(paths),
            "paths_truncated": len(paths) > cap,
        }
        failures = [
            f"git {' '.join(argv)}: {(proc.stderr or '').strip()[:200]}"
            for argv, proc in ((("reset", "--hard", "HEAD"), reset), (("clean", "-fd"), clean))
            if proc.returncode != 0
        ]
        if failures:
            event.update(type="optimize_leftovers_discard_failed", detail="; ".join(failures))
        else:
            event.update(
                type="optimize_leftovers_discarded",
                detail="uncommitted changes the OPTIMIZE pass left behind were discarded; "
                       "only the stage's commit carries forward",
            )
        self.store.append_event(run_id, event)

    def _optimize_gate_unverified(
        self, run_id: str, task: Task, result: StageResult, *,
        reason: str, detail: str, notices: list[dict[str, str]] | None = None,
        restore_head: tuple[str, str] | None = None, measured: dict | None = None,
    ) -> StageResult:
        """The advisory path: nothing could be measured, or a slower reading was not confirmed
        (#665), so the commit is KEPT, unverified.

        Keeping no longer needs proof — only a measured regression reverts — so an
        unmeasurable pass keeps its reasoned change and says loudly that nobody checked it
        (warning event, ``unverified`` status, an explicit PR heading). The project's
        review-time policy gates still run over the change.

        ``measured`` is the evidence block of a caller that did measure. ``reason``, ``detail``
        and the verdict fields here replace its own.

        ``restore_head=(worktree, head)`` is for a caller that already moved, or TRIED to move,
        the tree (a failed measurement reset, an unconfirmed regression): the commit is only "kept" if HEAD is confirmed at
        ``head``, so the gate re-asserts it and, if it cannot, fails the stage — calling a
        commit kept while the tree sits somewhere else would hand TEST/DELIVER a different
        tree than the verdict describes."""
        block: dict = {"notices": notices or [], **(measured or {}), "status": "unverified",
                       "reason": reason, "detail": detail, "reverted": False}
        veto: str | None = None
        if restore_head is not None:
            worktree, head = restore_head
            confirmed, why = self._optimize_head_confirmed(
                worktree, head, label="stage commit")
            if confirmed is False:
                run_git(worktree, "reset", "--hard", head)
                confirmed, why = self._optimize_head_confirmed(
                    worktree, head, label="stage commit")
            if confirmed is False:
                block["head_unconfirmed"] = why
                veto = f"{_OPTIMIZE_UNRESTORED_VETO} ({why})"
        return self._optimize_gate_result(
            run_id, task, result, event="optimize_benchmark_unverified", level="warning",
            block=block, strip_checkpoint=False, veto=veto,
        )

    @staticmethod
    def _optimize_head_confirmed(
        worktree: str | None, anchor: str, *, label: str = "anchor"
    ) -> tuple[bool | None, str]:
        """Is the worktree's HEAD CONFIRMED at ``anchor``? (#520 review.)

        Two uses: on a not-kept verdict, ``anchor`` is the last-good commit and a True means
        the stage's commit is really off HEAD; on the unverified-keep path after a failed
        measurement reset, ``anchor`` is the stage's own commit (``label="stage commit"``)
        and a True means the kept commit is still checked out.

        Returns ``(confirmed, detail)`` with three states, because "it is gone", "it may
        still be there" and "there is no tree to look in" are three different facts:

        * ``True``  — HEAD resolves to the same commit as ``anchor``: the reset really happened.
        * ``False`` — a real worktree whose HEAD is NOT the anchor, or whose anchor/HEAD could
          not be resolved at all. Fails toward "still there" on purpose: a commit that MIGHT
          be on the branch has to be treated as though it is, because the stages after this
          one read the worktree, not this verdict.
        * ``None``  — no worktree directory to inspect, so the gate has no subject and nothing
          it could have cleaned. Reported, never vetoed (the same posture
          ``_audit_commit_attribution`` takes on a missing worktree).

        Pure detection — no events, no mutation. The caller decides what each state costs."""
        if not worktree or not Path(worktree).is_dir():
            return None, f"worktree {worktree or '(unset)'} is not a directory to inspect"
        if not anchor:
            return False, "there is no anchor commit to reset the worktree to"
        head = run_git(worktree, "rev-parse", "HEAD^{commit}")
        if head.returncode != 0:
            return False, f"git rev-parse HEAD failed: {(head.stderr or '').strip()[:200]}"
        target = run_git(worktree, "rev-parse", f"{anchor}^{{commit}}")
        if target.returncode != 0:
            return False, (f"git rev-parse {anchor} failed: "
                           f"{(target.stderr or '').strip()[:200]}")
        if head.stdout.strip() != target.stdout.strip():
            return False, (f"HEAD is still {head.stdout.strip()[:12]}, not the {label} "
                           f"{target.stdout.strip()[:12]}")
        return True, ""

    def _optimize_gate_result(
        self, run_id: str, task: Task, result: StageResult, *,
        event: str, level: str, block: dict, strip_checkpoint: bool,
        worktree: str | None = None, anchor: str = "", revert: bool = False,
        veto: str | None = None, changed: list[str] | None = None,
    ) -> StageResult:
        """Apply one gate outcome: revert if asked, CONFIRM the revert, emit its single event,
        and fold the verdict block into the stage output.

        On every not-kept outcome (``strip_checkpoint``) the revert is verified rather than
        assumed, and ``block['reverted']`` is that verification — not merely the reset
        command's exit code. An unconfirmed revert additionally DOWNGRADES the result to a
        FAILURE (``_OPTIMIZE_UNREVERTED_VETO``): stripping the checkpoint keeps the unverified
        commit from becoming the anchor, but it does not take the commit off HEAD, and nothing
        between here and DELIVER re-reads the tree — so without the veto a regressing pass
        whose revert failed would ship as if it had been checked. A kept outcome can carry a
        caller-decided ``veto`` too (``_optimize_gate_unverified``'s unconfirmed restore).

        The event is appended directly rather than collected into ``record``'s atomic batch
        because the git reset it reports is an EXTERNAL side effect already taken — deferring
        the record of a reverted worktree until the locked commit would leave a window where
        the tree and the log disagree. No leg carries raw stdout into the block, so the event
        is the block verbatim rather than a thinned copy of it.

        A confirmed revert also puts ``optimize_reverted`` in the stage output (#564), which
        the fold carries into every later stage's context with its cause. ``changed`` is what
        the commit changed: a confirmed revert lists it, because a commit that measured slower
        may also have carried a fix nobody else will see go (#665)."""
        if revert and worktree and anchor:
            reset = run_git(worktree, "reset", "--hard", anchor)
            if reset.returncode != 0:
                block["revert_error"] = (reset.stderr or "").strip()[:200]
        if strip_checkpoint:
            confirmed, why = self._optimize_head_confirmed(worktree, anchor)
            block["reverted"] = confirmed is True
            if confirmed is not True:
                block["revert_unconfirmed"] = why
                # Only a REAL worktree earns the veto: with no tree to inspect there is
                # nothing the engine could have cleaned and nothing a retry's reset would
                # fix, so the warning event and the dropped checkpoint are the whole
                # remedy available. ``confirmed is False`` means the tree is there and the
                # commit may still be on it — that one must not report SUCCESS.
                if confirmed is False:
                    veto = f"{_OPTIMIZE_UNREVERTED_VETO} ({why})"
            elif changed is None:
                block["reverted_files_error"] = "git could not list the files the commit changed"
            else:
                block.update(_capped_files(changed, "reverted_files"))
        self.store.append_event(
            run_id,
            {"ts": _now(), "type": event, "level": level, "run_id": run_id,
             "task_id": task.task_id, "stage": Stage.OPTIMIZE.value,
             "attempt": result.attempt, **block},
        )
        out = dict(result.structured_output or {})
        out["benchmark"] = block
        # #564: only the engine may say a commit was reverted, so a model's value never folds.
        out.pop(OPTIMIZE_REVERT_KEY, None)
        if (revert_note := _optimize_revert_note(block)) is not None:
            out[OPTIMIZE_REVERT_KEY] = revert_note
        return result.model_copy(update={
            "structured_output": out,
            **({"checkpoint": None} if strip_checkpoint else {}),
            **({"status": ResultStatus.FAILURE, "error": veto} if veto else {}),
        })

    @staticmethod
    def _issue_fingerprint(issue: object) -> str:
        """Stable convergence key for one blocking issue (#15, ports the as-built
        ``file:description`` fingerprint, OC:993-999): normalized so cosmetic rewording
        of the same finding still matches.

        The rule itself now lives in ``review_workflow.issue_fingerprint`` (named
        ``fingerprint-v1`` on a ``ReviewPlan``) because the multi-agent panel must
        normalize identically to address a verdict at a finding (#73); this stays as the
        engine's spelling of the same call so convergence math reads unchanged."""
        return issue_fingerprint(issue)

    def _review_verdict(self, result: StageResult, task: Task) -> dict | None:
        """Interpret a completed REVIEW stage's verdict; None when there is nothing to act
        on (not the review stage, or approved / field omitted — fail-OPEN like the other
        soft gates: only an explicit ``approved=false`` triggers).

        Convergence auto-approval (#15, ports OC:985-1022): a re-review AFTER a fix
        cycle whose blocking issues are a SUBSET of the previous rejection's (no
        net-new findings) has converged — the loop is no longer finding new problems,
        so it auto-approves rather than parking. Guarded: never with a critical-severity
        issue, never over a vacuous-tests verdict, never on the first rejection.

        Restores the old severity gate (as-built ``orchestrator-common.sh:965``): when every
        blocking issue is a structured object explicitly marked ``severity=suggestion``,
        the rejection auto-approves (kind="auto_approved") instead of cycling — suggestions
        must not hold up an otherwise-approved PR.

        Also the independent test-validate half (#13): the reviewer — a different agent
        from the one that wrote the tests — reports ``tests_meaningful``; an explicit
        ``false`` REJECTS even an approved review. A missing or null answer does not reject
        here: ``state_machine.review_proof_gate`` has already sent an approval without proof
        back for another review, and one that stated a reason is evented as
        ``test_validation_skipped``.

        The #13 gate is suppressed for tasks with NO test surface (#41/#168): i.e. when
        ``change_class == "docs-only"`` (ENGINE-detected, not model-asserted) or when
        ``Stage.TEST`` is absent from the task's pipeline (micro tasks). A model cannot
        self-exempt: both signals are engine-set. An explicit ``approved=false`` still
        rejects normally — the exemption covers only the vacuous-tests criterion, never a
        substantive reviewer rejection. When the exemption discards an EXPLICIT reviewer
        ``false``, that suppression is no longer silent: ``record`` emits a warning-grade
        ``test_validation_skipped`` event for it (#261)."""
        if result.stage is not Stage.REVIEW:
            return None
        out = result.structured_output or {}
        approved_false = out.get("approved") is False  # explicit self-report only
        # #41/#168: a task with NO test surface has nothing for the #13 independent
        # test-validate gate to bite on, so a `tests_meaningful=false` verdict must NOT reject
        # it for lacking meaningful new tests. Two engine-side, non-fabricatable signals qualify
        # (never from a model's output — so a model can't self-exempt): (a) #41 a
        # deterministically-detected docs-only change (ENGINE-lane-only `change_class` tag);
        # (b) #168 no TEST stage in the pipeline (micro). An explicit `approved=false` still
        # rejects normally: this relaxes only the tests criterion, never a substantive reject.
        # The predicate itself is the pure ``state_machine.no_test_surface`` so the
        # #261 test_validation_skipped notice reads the SAME exemption (it reports when this
        # suppresses an explicit reviewer `false` — no second spelling to drift).
        tests_vacuous = out.get("tests_meaningful") is False and not no_test_surface(task)
        if not approved_false and not tests_vacuous:
            return None
        raw = out.get("issues")
        issues = raw if isinstance(raw, list) else []
        issues_text = [format_review_issue(i)[:300] for i in issues[:10]]
        if tests_vacuous:
            issues_text.append(
                "independent test-validate (#13): the reviewer judged the tests do not "
                "meaningfully exercise this change — add/adjust assertions so they "
                "would fail if the change regressed"
            )
        suggestions_only = (
            not tests_vacuous
            and bool(issues)
            and all(
                isinstance(i, dict) and str(i.get("severity", "")).lower() == "suggestion"
                for i in issues
            )
        )
        fingerprints = [self._issue_fingerprint(i) for i in issues]
        has_critical = any(
            isinstance(i, dict) and str(i.get("severity", "")).lower() == "critical"
            for i in issues
        )
        converged = (
            not tests_vacuous
            and not has_critical
            and task.review_cycles > 0  # only a re-review after a fix can converge
            and bool(fingerprints)
            and set(fingerprints) <= set(task.last_review_rejection)
        )
        if suggestions_only:
            kind = "auto_approved"
        elif converged:
            kind = "converged_auto_approved"
        else:
            kind = "rejected"
        # #614: the survivors the engine itself promoted to issues, by their verbatim
        # mutation text — what a fix cycle's re-review is told to re-apply.
        open_mutants = [
            str(i["mutation"]) for i in issues
            if isinstance(i, dict) and i.get("source") == "mutation_check"
            and str(i.get("mutation") or "").strip()
        ]
        return {"kind": kind, "issues_text": issues_text, "fingerprints": fingerprints,
                "open_mutants": open_mutants}

    @staticmethod
    def _review_fixups(result: StageResult) -> list[ReviewFixup]:
        """Return the bounded in-place rework requests a successful REVIEW asked for.

        Two origins, one list (#414).  The ``improvement`` idea has carried a ``fixup``
        disposition since #227; a ``non_blocking`` FINDING may now carry one too, because
        the reviewer is the first stage that can see the finished change and a trivial nit
        inside its blast radius had no actor before this — ``fix_now`` was read by nothing
        but the renderer, which then claimed it had been "fixed in place".

        The interactive lane is intentionally tolerated at this seam, so model fields are
        coerced and bounded just like evidence-out fields instead of assuming schema-perfect
        strings.  Only the explicit ``fixup`` disposition acts; every other disposition
        keeps the existing filing/completion-note behavior.  De-duplicated by fingerprint
        (a reviewer that states one nit as both the improvement and a finding gets one
        request, not two), improvement first so its hold semantics win a tie.
        """
        if result.stage is not Stage.REVIEW or result.status is not ResultStatus.SUCCESS:
            return []
        output = result.structured_output or {}
        candidates: list[tuple[Literal["improvement", "finding"], dict]] = []
        improvement = output.get("improvement")
        if isinstance(improvement, dict):
            candidates.append(("improvement", improvement))
        raw_findings = output.get("non_blocking")
        if isinstance(raw_findings, list):
            candidates += [("finding", f) for f in raw_findings if isinstance(f, dict)]
        fixups: list[ReviewFixup] = []
        seen: set[str] = set()
        for source, entry in candidates:
            disposition = str(entry.get("disposition") or "").strip().casefold()
            title = str(entry.get("title") or "").strip()[:200]
            if disposition != "fixup" or not title:
                continue
            fingerprint = issue_fingerprint(title)
            if fingerprint in seen:
                continue
            seen.add(fingerprint)
            fixups.append(ReviewFixup(
                title=title,
                detail=str(entry.get("detail") or "").strip()[:2000],
                fingerprint=fingerprint,
                source=source,
            ))
        return fixups

    @staticmethod
    def _carry_review_filings(
        task: Task, output: dict, *, review_cycle: int
    ) -> list[CarriedReviewFiling]:
        """Snapshot a superseded review's ``file`` requests onto ``task`` (#546).

        Called when a review's outcome re-runs REVIEW (a fix cycle, or a hold a human will
        release into a re-review), because the next review's output replaces this one and
        finalize files only from the survivor. Takes every ``non_blocking`` finding and the
        ``improvement`` whose disposition is explicitly ``file``, coerced the way the
        filing code coerces them. Skips an entry already carried (same kind + fingerprint)
        so a review that repeats itself across cycles is carried once. Returns the entries
        it added, for the caller to event."""
        candidates: list[tuple[Literal["finding", "improvement"], dict]] = []
        raw_findings = output.get("non_blocking")
        if isinstance(raw_findings, list):
            candidates += [("finding", f) for f in raw_findings if isinstance(f, dict)]
        improvement = output.get("improvement")
        if isinstance(improvement, dict):
            candidates.append(("improvement", improvement))
        have = {(c.kind, c.fingerprint) for c in task.carried_review_filings}
        added: list[CarriedReviewFiling] = []
        for kind, entry in candidates:
            title = str(entry.get("title") or "").strip()
            disposition = str(entry.get("disposition") or "").strip().casefold()
            if disposition != "file" or not title:
                continue
            fingerprint = issue_fingerprint(title)
            if (kind, fingerprint) in have:
                continue
            have.add((kind, fingerprint))
            carried = CarriedReviewFiling(
                kind=kind,
                title=title,
                detail=str(entry.get("detail") or "").strip(),
                fingerprint=fingerprint,
                review_cycle=review_cycle,
            )
            task.carried_review_filings.append(carried)
            added.append(carried)
        return added

    @staticmethod
    def _fixup_learning(fixup: ReviewFixup, *, repeated: bool = False) -> str:
        kind = "improvement" if fixup.source == "improvement" else "finding"
        suffix = " still requested" if repeated else ""
        detail = f" — {fixup.detail}" if fixup.detail else ""
        return f"review {kind} fixup{suffix}: {fixup.title}{detail}"

    def _remember_review_fixup(
        self, task: Task, fixup: ReviewFixup, *, attempt: int, cycle: int
    ) -> bool:
        """Put a fixup into the durable task/history plane and IMPLEMENT learnings.

        Returns True for a newly-recorded request.  A blocking rejection may revisit an
        already-scheduled fixup while independently earning another normal review cycle;
        carry that reminder into IMPLEMENT but do not duplicate the durable record.
        ``attempt`` and ``cycle`` name the REVIEW that asked and the fix cycle it opened; they
        are passed in because that REVIEW's record has already been reset by now.
        """
        existing = next(
            (saved for saved in task.review_fixups if saved.fingerprint == fixup.fingerprint),
            None,
        )
        task.learnings.append(Learning(
            kind="review_fixup", stage=Stage.REVIEW, attempt=attempt, review_cycle=cycle,
            text=self._fixup_learning(fixup, repeated=existing is not None),
        ))
        if existing is not None:
            return False
        task.review_fixups.append(fixup.model_copy(deep=True))
        return True

    def _apply_review_fixups(
        self, task: Task, fixups: list[ReviewFixup], *, attempt: int
    ) -> tuple[str, list[dict[str, object]]]:
        """Schedule an approved review's fixup batch, or dispose of what cannot run.

        ONE cycle for the whole batch (#414).  The per-task rework budget defaults to two
        cycles, so scheduling a cycle per request would let a handful of trivial nits
        exhaust it and park the task; the re-implement pass gets every request as a
        learning and lands them together.

        Reuses the existing bounded review-cycle budget and tail reset.  The standard
        pipelines all contain an IMPLEMENT→DELIVER→REVIEW tail; a bespoke pipeline
        without that order cannot honestly update and re-check the PR, so it holds instead
        of publishing the old false "applied" completion note.  A repeated fingerprint
        holds too: the first pass already had this exact instruction and another blind loop
        would be lossy.

        Returns ``(outcome, actions)``.  ``actions`` is one ``{fixup, disposition, reason}``
        per request, for the caller's events.  An EMPTY outcome means the engine changed no
        task state and the caller must continue to its normal completion path — the
        degraded case where every held request was a non-blocking finding.
        """
        held: list[tuple[ReviewFixup, str]] = []
        fresh: list[ReviewFixup] = []
        # Task-level ineligibility disqualifies the whole batch; a repeated fingerprint is
        # per-request, so a re-asked nit can be held while a new one still earns its cycle.
        batch_reason = self._review_fixup_tail_ineligibility(task)
        if batch_reason is None and task.review_cycles >= self.max_review_cycles:
            batch_reason = f"review rework budget exhausted ({task.review_cycles} cycles)"
        for fixup in fixups:
            if batch_reason is not None:
                held.append((fixup, batch_reason))
            elif any(saved.fingerprint == fixup.fingerprint for saved in task.review_fixups):
                held.append((fixup, "same fixup was requested again after its re-implement pass"))
            else:
                fresh.append(fixup)

        # An improvement hold parks the task (pre-#414 behavior, unchanged), and parking is
        # exclusive with scheduling — so when both are on the table the park wins and the
        # rest of the batch is held with it. Being parked at the human gate with the
        # requests recorded is the conservative outcome; a human releases it.
        if any(fixup.source == "improvement" for fixup, _ in held):
            actions = [
                {"fixup": fixup, "disposition": "held", "reason": reason}
                for fixup, reason in held
            ] + [
                {"fixup": fixup, "disposition": "held",
                 "reason": "held with an improvement fixup the engine could not apply"}
                for fixup in fresh
            ]
            first, first_reason = held[0]
            return self._hold_review_fixup(task, first, first_reason), actions

        actions = [
            {"fixup": fixup, "disposition": "held", "reason": reason}
            for fixup, reason in held
        ]
        if not fresh:
            # Every request was a finding the engine cannot schedule. Degrade rather
            # than park: stalling an approved task at the human gate over a nit would
            # block a headless batch, and the request stays loud in both durable channels
            # anyway — a warning-grade `review_fixup_held` per request, and a completion
            # note that renders the finding "requested in-place fixup — not applied".
            # Nothing is written to the task doc: an unapplied `ReviewFixup` record would
            # be swept to applied=True by the very next approving review, recreating the
            # false "fixed in place" claim this fixed. "" = no state change, so the caller
            # finishes the review on its normal path.
            return "", actions

        # Same session boundary as a rejecting review: an implementer must act from the
        # durable instruction, not continue inside the reviewer context that proposed it.
        task.session_ref = None
        task.session_provider = None
        task.session_stage = None
        reset = reset_for_fix_cycle(task, Stage.IMPLEMENT)
        if not reset:  # defensive counterpart to the pipeline membership guard above
            reason = "could not reset the pipeline from IMPLEMENT"
            actions = [
                {"fixup": fixup, "disposition": "held", "reason": reason} for fixup in fixups
            ]
            if any(fixup.source == "improvement" for fixup in fixups):
                return self._hold_review_fixup(task, fixups[0], reason), actions
            return "", actions  # findings degrade rather than park (see above)
        for fixup in fresh:
            self._remember_review_fixup(
                task, fixup, attempt=attempt, cycle=task.review_cycles + 1
            )
        actions += [
            {"fixup": fixup, "disposition": "scheduled",
             "reason": "re-running implement through review in place"}
            for fixup in fresh
        ]
        task.review_cycles += 1
        task.state = TaskState.RETRYING
        return "review_fixup_cycle", actions

    @staticmethod
    def _review_fixup_tail_ineligibility(task: Task) -> str | None:
        """Return a hold reason unless a fixup can be reimplemented and re-delivered.

        A fixup becomes durable application evidence only after the pipeline can run
        IMPLEMENT, DELIVER, and REVIEW in that order.  Both standalone and combined
        rejection/fixup paths use this result so bespoke pipelines surface an audit hold
        instead of later claiming an un-delivered change was applied.
        """
        required_tail = (Stage.IMPLEMENT, Stage.DELIVER, Stage.REVIEW)
        if not all(stage in task.pipeline for stage in required_tail):
            return "task pipeline has no IMPLEMENT→DELIVER→REVIEW tail for an in-place fixup"
        positions = tuple(task.pipeline.index(stage) for stage in required_tail)
        if positions != tuple(sorted(positions)):
            return "task pipeline does not order IMPLEMENT→DELIVER→REVIEW for a fixup"
        return None

    @staticmethod
    def _hold_review_fixup(task: Task, fixup: ReviewFixup, reason: str) -> str:
        """Park a fixup the engine cannot safely auto-apply, leaving REVIEW resumable.

        The human gate, reserved for an ``improvement`` fixup (#227): it is the one
        high-bar, deliberately-prioritized idea per review, so a request the engine cannot
        honor is worth a human's attention.  A non-blocking FINDING is degraded instead of
        parked — see ``_apply_review_fixups``.
        """
        rec = task.stages[Stage.REVIEW]
        rec.status = StageStatus.FAILED
        rec.error = f"review fixup held: {fixup.title} — {reason}"[:500]
        task.last_error = rec.error
        task.state = TaskState.BLOCKED_ON_HUMAN
        return "review_fixup_held"

    def _apply_review_rejection(self, task: Task, verdict: dict, *, attempt: int) -> str:
        """Dispose of a rejected review: a bounded fix cycle (re-open implement→…→review
        with the blocking issues as learnings) while cycles remain, else park the task at
        the human gate with the REVIEW record re-opened as FAILED — so an approve() leads
        to a re-review, never a zombie task with no next stage."""
        summary = "; ".join(verdict["issues_text"]) or "no issues listed"
        cycle = task.review_cycles + 1
        task.learnings.append(Learning(
            kind="review_rejection", stage=Stage.REVIEW, attempt=attempt, review_cycle=cycle,
            text=f"review rejected (cycle {cycle}) — blocking issues: {summary}",
        ))
        # The convergence key (#15): the NEXT re-review compares its issues against
        # this rejection's fingerprints — a subset (no net-new findings) auto-approves.
        task.last_review_rejection = list(verdict.get("fingerprints") or [])
        # #614: the surviving mutations behind this rejection, for the re-review to re-apply
        # (held or cycled, the next REVIEW is the one that checks they closed).
        task.open_mutants = list(verdict.get("open_mutants") or [])
        # Fix work must not inherit the reviewer's session (same rationale as warm-retry
        # OFF: a rejecting session's context is as likely poisoned as useful).
        task.session_ref = None
        task.session_provider = None
        task.session_stage = None
        if task.review_cycles < self.max_review_cycles:
            reset = reset_for_fix_cycle(task, Stage.IMPLEMENT)
            if reset:
                task.review_cycles += 1
                task.state = TaskState.RETRYING
                verdict["disposition"] = "fix_cycle"
                return "review_rejected_fix_cycle"
        # Cycles exhausted (or no implement stage in this pipeline to fix with): park.
        # Flip the (apply_result-completed) REVIEW record to FAILED so the pipeline still
        # has a next stage — after approve(), next_work re-dispatches REVIEW.
        rec = task.stages[Stage.REVIEW]
        rec.status = StageStatus.FAILED
        rec.error = f"review rejected: {summary}"[:500]
        task.last_error = rec.error
        task.state = TaskState.BLOCKED_ON_HUMAN
        verdict["disposition"] = "held"
        return "review_rejected_held"

    def _apply_fallthrough(self, task: Task, result: StageResult, reason: str) -> str:
        """Re-route a codex stage to claude because the codex provider was out (#7).

        Called only when ``record`` has decided a fallthrough applies (run opted in, the failed
        dispatch actually ran on codex, and this stage hasn't fallen through before). Mirrors
        the rate-limit re-queue's shape — the provider was unavailable, NOT the task, so the
        stage attempt is KEPT (RUNNING marker, no breaker, no retry burned) rather than counted
        against the task's budget. What it changes:

        - Marks the stage in ``fallthrough_stages`` so the Router picks claude on the next
          dispatch (one-way; a stage already here never routes back to codex).
        - Clears the codex ``session_ref``/``session_provider`` (#9): a codex thread id means
          nothing to claude, and next_work's provider-gate would drop it anyway — we clear it
          explicitly (and regression-test it) so the codex context never leaks to the claude
          attempt.
        - Resets the rate-limit / fallback-model state: a DIFFERENT provider gets a fresh
          cooldown budget and starts at claude's role-default model (no queued codex fallback).
        - Appends a learning so the claude attempt knows the prior codex context is gone and to
          work from the task description + learnings. The context/learnings plane itself is
          provider-neutral and carries over untouched; the pre-dispatch checkpoint reset (a
          RUNNING re-queue with no salvage) starts claude from the last good checkpoint.
        """
        stage = result.stage
        rec = task.stages[stage]
        rec.status = StageStatus.RUNNING  # provider was out, not the task — keep the attempt
        rec.completed_at = None
        rec.error = None
        task.state = TaskState.RETRYING
        task.updated_at = _now()
        task.fallthrough_stages = (*task.fallthrough_stages, stage)
        # The codex session must NOT ride onto the claude dispatch (#9).
        task.session_ref = None
        task.session_provider = None
        task.session_stage = None
        task.pending_fallback_model = None  # claude starts fresh at its role default
        task.not_before = None
        task.rate_limit_waits = 0  # a different provider — a fresh cooldown budget
        task.learnings.append(_attempt_learning(
            result,
            f"{stage.value} (attempt {result.attempt}): the codex provider was UNAVAILABLE "
            f"({reason}) — this stage is re-routed to claude. Any prior codex session/context "
            f"is NOT carried over; work from the task description and the learnings above."
        ))
        return "provider_fallthrough"

    def _apply_salvage(
        self, task: Task, result: StageResult, *, infra_only: bool = False
    ) -> None:
        """Salvage decision (#59): keep or discard the work a failed/timed-out attempt
        COMMITTED past the checkpoint, by failure KIND. Pure state — the git report was
        produced by the runner-side wrapper (``result.salvage``); this only reads it, sets
        the task's flag/counter, appends a retry learning, and emits an event. Called from
        both the failure path and the transient rate-limit re-queue. Silent (no flag, no
        event) when the attempt committed nothing past the anchor — a no-commits failure
        resets plainly. Uncommitted/dirty scraps are never salvaged (the wrapper reports
        commits only)."""
        salvage = result.salvage
        commits = list((salvage or {}).get("commits") or [])
        if not commits:
            return  # nothing committed past the checkpoint — plain reset, no salvage noise
        salvageable = self._work_not_implicated(result, infra_only=infra_only)
        shas = [str(c.get("sha", ""))[:9] for c in commits]
        total = int((salvage or {}).get("count") or len(commits))
        if salvageable and task.salvage_count < self.max_salvage_keeps:
            task.salvage_count += 1
            task.salvage_in_place = True  # next_work suppresses the reset -> work is kept
            shown = [
                f"{s} {str(c.get('subject', '')).strip()}"
                for s, c in zip(shas, commits, strict=True)
            ][:10]
            more = f"\n  (+{total - len(shown)} more)" if total > len(shown) else ""
            task.learnings.append(_attempt_learning(
                result,
                f"{result.stage.value} (attempt {result.attempt}): the previous attempt "
                f"COMMITTED work before it failed ({result.status.value}) — that work was "
                f"KEPT in your worktree, NOT discarded. Review these commits, keep what is "
                f"good, and fix what is not:\n  " + "\n  ".join(shown) + more
            ))
            self.store.append_event(
                task.run_id,
                {"ts": _now(), "type": "salvage_kept", "run_id": task.run_id,
                 "task_id": task.task_id, "stage": result.stage.value,
                 "kind": result.status.value, "attempt": result.attempt, "shas": shas,
                 "count": total, "keeps_used": task.salvage_count,
                 "keeps_budget": self.max_salvage_keeps},
            )
        else:
            # Not a salvageable kind (the committed code may BE the defect — e.g. a real
            # test failure) OR the keep budget is spent (kept once already and it didn't
            # unstick the retry): discard by leaving the flag clear so next_work resets to
            # the checkpoint as usual — no infinite pile of half-work.
            task.salvage_in_place = False
            reason = "budget_exhausted" if salvageable else "kind_not_salvageable"
            self.store.append_event(
                task.run_id,
                {"ts": _now(), "type": "salvage_discarded", "run_id": task.run_id,
                 "task_id": task.task_id, "stage": result.stage.value,
                 "kind": result.status.value, "attempt": result.attempt, "shas": shas,
                 "reason": reason, "keeps_used": task.salvage_count,
                 "keeps_budget": self.max_salvage_keeps},
            )

    @staticmethod
    def _work_not_implicated(result: StageResult, *, infra_only: bool) -> bool:
        """Shared #59/#8 predicate: does the failure KIND leave the prior attempt's
        artifacts trustworthy? True for a mechanical/environmental failure — a TIMEOUT or
        RATE_LIMITED (``SALVAGEABLE_FAILURE_STATUSES``) or an infra-classified one — where
        the WORK wasn't the problem; False for a content failure (SCHEMA_VIOLATION, a real
        test FAILURE, a review rejection) where the produced code/context may BE the defect.
        Salvage (keep the commits, #59) and warm retry (keep the session, #8) both hang off
        this one question, so the kind-set lives in exactly one place."""
        return result.status in SALVAGEABLE_FAILURE_STATUSES or infra_only

    def _settle_failed_session(
        self, task: Task, result: StageResult, *, run: Run, infra_only: bool, retrying: bool
    ) -> None:
        """Decide the fate of a failed attempt's provider session (warm-retry policy #8).

        DEFAULT is to clear it — the 2026-07-01 design pass (§2) decided fresh-after-failure
        because a failed attempt's context is as likely poisoned as useful, and the learnings
        already carry the distilled failure forward. Warm retry is the explicit, conservative
        opt-in: KEEP the session only when ALL of

          (a) the run opted in (``run.warm_retry``);
          (b) a retry actually follows (``retrying`` — a terminal fail-out reuses nothing);
          (c) the failure is mechanical/not-content (``_work_not_implicated`` — TIMEOUT,
              RATE_LIMITED, infra — never a SCHEMA_VIOLATION or a genuine test/review FAILURE);
          (d) the session's provider matches the provider the retry will route to (no
              cross-provider warmth — a #7 fallthrough re-routes the stage, so its session
              won't match and the retry is cold, composing correctly);
          (e) the WORKTREE still matches what the session remembers — see below.

        The crux (e), worktree/session coupling: a git (checkpoint) stage hard-resets the
        worktree to the last good checkpoint on retry UNLESS salvage kept the committed work.
        A warm session WITHOUT that salvage is a trap — the model's conversation remembers
        edits the reset just threw away. So on a checkpoint stage we keep the session only
        when salvage kept the work (``task.salvage_in_place``); a non-checkpoint stage (SCOPE
        / REVIEW — never resets the tree) is always safe. Net: warm session composes WITH
        salvage on git stages, and stands alone only where no reset can diverge them.

        The transports' session-lost fallback (a stale/gc'd id cold-starts a fresh call inside
        the same dispatch) remains the safety net if the kept id has since expired."""
        keep = (
            retrying
            and run.warm_retry
            # There must actually BE a session to carry — else "keep" is a no-op that would
            # emit a misleading warm_retry_used event (e.g. a deterministic/first stage).
            and bool(result.session_ref or task.session_ref)
            # #542: the kept ref must be one next_work will actually hand the retry — a
            # REVIEW that reported no ref of its own would otherwise "keep" the implementer's
            # session and event a warmth next_work then drops.
            and _session_resumable_by(
                result.stage, result.stage if result.session_ref else task.session_stage
            )
            and self._work_not_implicated(result, infra_only=infra_only)
            and self._warm_session_provider_ok(task, result)
            and self._warm_worktree_ok(task, result)
        )
        if not keep:
            task.session_ref = None
            task.session_provider = None
            task.session_stage = None
            return
        # Keep warm. Prefer the failed dispatch's OWN reported ref (the same-stage session it
        # was mid-work in); if the runner reported none, leave the threaded-in ref in place
        # (same "no ref reported keeps the prior one" rule as the success path).
        if result.session_ref:
            task.session_ref = result.session_ref
            task.session_provider = result.lane_used.provider
            task.session_stage = result.stage
        kind = result.status.value
        task.learnings.append(_attempt_learning(
            result,
            f"{result.stage.value} (attempt {result.attempt}): WARM RETRY — you are resuming "
            f"the failed attempt's own session, so its conversation context is intact. The "
            f"failure was {kind} (mechanical, not a content problem), NOT a rejection of the "
            f"work. Re-verify the prior work already in your worktree before continuing; if the "
            f"session has expired the tools will simply start fresh."
        ))
        self.store.append_event(
            task.run_id,
            {"ts": _now(), "type": "warm_retry_used", "run_id": task.run_id,
             "task_id": task.task_id, "stage": result.stage.value, "kind": kind,
             "attempt": result.attempt,
             "session_provider": (
                 task.session_provider.value if task.session_provider else None
             ),
             "session_ref": task.session_ref},
        )

    def _warm_session_provider_ok(self, task: Task, result: StageResult) -> bool:
        """(d): the session to reuse must be resumable by the retry's lane. The session was
        produced on ``result.lane_used`` (when the dispatch reported a ref) or carried over
        from a prior success (``task.session_provider``); the retry routes via the Router
        (which reflects any #7 fallthrough already recorded). Mirrors next_work's provider
        gate so the ``warm_retry_used`` event never claims warmth next_work would then drop."""
        retry_provider = self.router.lane_for(result.stage, task).provider
        sess_provider = result.lane_used.provider if result.session_ref else task.session_provider
        return sess_provider in (None, Provider.NONE, retry_provider)

    @staticmethod
    def _warm_worktree_ok(task: Task, result: StageResult) -> bool:
        """(e): keep the session only when the retry's worktree will still match it. A
        checkpoint (git-affecting) stage resets the tree to the last good checkpoint on
        retry unless salvage kept the work — so require ``salvage_in_place`` there. A
        non-checkpoint stage never resets the tree, so the session can't have diverged."""
        if not STAGE_SPECS[result.stage].checkpoint:
            return True
        return task.salvage_in_place

    def _handle_failure(
        self, task: Task, result: StageResult, *, run: Run, false_claim: bool = False
    ) -> str:
        """Decide what a FAILED (or otherwise non-successful) stage result does to the task,
        apply it, and return the outcome name recorded on ``stage_recorded``.

        Order: a rejected invocation fails the task at once; an infra-only failure takes
        the bounded environment-reset loop (same attempt, no breaker streak); then the
        circuit breaker or attempt budget fails the task; a red ENGINE-lane TEST reopens
        IMPLEMENT; anything else retries the stage. An ENGINE-lane TEST that reports
        ``failure_kinds == ["infra"]`` counts as infra whatever the project's classifier
        says, and sets ``Task.test_wait_for_quiet`` so its re-run waits until no other
        task is running TEST (#642).

        ``false_claim`` marks a result ``_stage_claim_gate`` failed (#590). The runner's output
        is then about a stage that went well, so it is never classified: text that looks like an
        infra error must not buy a free re-run, nor a listed inherited failure a fix cycle.
        """
        # #375: the provider CLI refused to PARSE the command the harness built (a removed or
        # misspelled flag). Terminal on the FIRST attempt, ahead of every other failure path:
        # the retry would re-send a byte-identical argv, so the whole attempt budget burns in
        # milliseconds and the breaker — seeing the identical signature twice — fails the task
        # anyway, just louder and later (run batch-369-371 lost a task whose DELIVER had
        # already pushed its PR that way). No signature is stacked (the streak belongs to code
        # failures), no salvage/infra-reset/cooldown applies (nothing ran), and no cross-
        # provider fallthrough: a bad argv is our bug to fix, not a provider to route around.
        if result.status is ResultStatus.INVOCATION_ERROR:
            task.state = TaskState.FAILED
            task.error_signatures = []  # never carry a poisoned streak into a re-queue
            task.learnings.append(_attempt_learning(
                result,
                f"{result.stage.value} (attempt {result.attempt}): the provider CLI rejected "
                f"the invocation itself ({result.lane_used.invocation}) — a harness bug, not a "
                f"provider failure, so no retry was spent. Fix the command the transport "
                f"builds: {result.error or 'no error text'}"
            ))
            # Terminal: nothing follows, so the session is cleared like any fail-out.
            self._settle_failed_session(task, result, run=run, infra_only=False, retrying=False)
            return "task_failed_invocation_rejected"
        failures = None
        if result.structured_output:
            failures = result.structured_output.get("failures")
        sig = error_signature(result.stage, failures=failures, error=result.error)
        # Best-effort taxonomy over a TEST failure via the project's classifier. An
        # infra-classed failure is an environment problem, not a code problem: it must
        # not stack the breaker's identical-code-failure streak, and (the #14 loop,
        # below) it earns an environment reset + a free re-run of the SAME attempt
        # instead of burning the retry budget on a broken runner.
        classified = [] if false_claim else self._classify_failure(result)
        # #642: the ENGINE-lane runner knows when a command timed out or never started, and
        # says so as ``failure_kinds: ["infra"]``. That is authoritative whatever the
        # project's classifier makes of the text: a scaffolded classifier only parses
        # ``FAILED <id>`` lines, so it returned nothing for ``<unit timeout>`` and two
        # timeouts on an overloaded host tripped the breaker on code that was fine.
        runner_infra = not false_claim and self._runner_reported_infra(result)
        infra_only = runner_infra or (
            bool(classified) and all(f.kind is FailureKind.INFRA for f in classified)
        )
        if not infra_only:
            task.error_signatures.append(sig)
        baseline = task.context.get("baseline_failures")
        task.learnings.append(_attempt_learning(
            result,
            self._failure_learning(result, failures, classified, infra_only, baseline)
        ))
        if classified or runner_infra:
            event: dict = {
                "ts": _now(), "type": "failure_classified", "run_id": task.run_id,
                "task_id": task.task_id, "stage": result.stage.value,
                "kinds": sorted({f.kind.value for f in classified}
                                | ({FailureKind.INFRA.value} if runner_infra else set())),
                "infra_only": infra_only,
            }
            if runner_infra:  # conditional, so a classifier-only event stays byte-identical
                event["runner_reported_infra"] = True
            self.store.append_event(task.run_id, event)
        # #642: an infra TEST failure is usually a host overloaded by concurrent suites, so
        # an immediate re-run would hit the same load. Hold the retry (whichever path below
        # takes it) until no other task is running TEST; ``dispatchable`` enforces it.
        if runner_infra and not task.test_wait_for_quiet:
            task.test_wait_for_quiet = True
            self.store.append_event(
                task.run_id,
                {"ts": _now(), "type": "test_retry_waiting_for_quiet", "run_id": task.run_id,
                 "task_id": task.task_id, "stage": result.stage.value,
                 "attempt": result.attempt,
                 "failures": list((result.structured_output or {}).get("failures") or [])[:10]},
            )

        # Salvage (#59): before any reset decision, if the failure's KIND doesn't implicate
        # the committed work (timeout / infra), KEEP the commits the attempt made past the
        # checkpoint so the retry builds on them. Sets the flag next_work reads to suppress
        # the reset. Runs for both the infra-reset re-run and the ordinary retry below.
        self._apply_salvage(task, result, infra_only=infra_only)

        # Infra-failure reset loop (#14, ports OC:3835-3860): reset the environment via
        # the project's infra_reset command, then re-run the SAME attempt (RUNNING marker
        # keeps the attempt number — a broken runner must not consume the code-fix
        # budget). Bounded by max_infra_resets; past the budget it falls through to the
        # normal failure path (the old persistent_infra_failure halt).
        if infra_only and task.infra_resets < self.max_infra_resets:
            reset_note = self._run_infra_reset(task)
            task.infra_resets += 1
            rec = task.stages[result.stage]
            rec.status = StageStatus.RUNNING
            rec.completed_at = None
            rec.error = None
            task.state = TaskState.RETRYING
            task.learnings.append(_attempt_learning(
                result,
                f"{result.stage.value} (attempt {result.attempt}): infrastructure "
                f"failure — environment reset ({reset_note}), re-running the same "
                f"attempt ({task.infra_resets}/{self.max_infra_resets} resets used)"
            ))
            self.store.append_event(
                task.run_id,
                {"ts": _now(), "type": "infra_reset", "run_id": task.run_id,
                 "task_id": task.task_id, "stage": result.stage.value,
                 "reset_result": reset_note, "resets_used": task.infra_resets,
                 "resets_budget": self.max_infra_resets},
            )
            self._settle_failed_session(task, result, run=run, infra_only=infra_only, retrying=True)
            return "stage_infra_reset_retry"

        # #624: a REVIEW that ran out of time was doing real work, not failing at it. Whatever
        # follows (a retry, or a hold for a human), the next REVIEW gets the long limit and
        # what this attempt had already run, so it continues instead of starting over.
        review_timed_out = (
            result.stage is Stage.REVIEW and result.status is ResultStatus.TIMEOUT
        )
        if review_timed_out:
            self._carry_timed_out_review(task, result)

        # Reuse the tested CircuitBreaker over the persisted signature streak.
        breaker = CircuitBreaker(self.breaker_threshold)
        for s in task.error_signatures:
            breaker.observe(s)
        # result.attempt is trustworthy: content_hash (which includes attempt) was
        # validated against the dispatched WorkItem, so it equals the engine's count.
        attempts_done = result.attempt + 1
        if (attempts_done >= task.max_attempts or breaker.tripped) and review_timed_out:
            # #624: no verdict is not a rejected change. Park for a human review the way a
            # held rejection does (REVIEW FAILED, so approve() re-dispatches it) instead of
            # failing a task whose code may be fine.
            task.error_signatures = []
            rec = task.stages[Stage.REVIEW]
            rec.status = StageStatus.FAILED
            rec.error = (
                f"review timed out on attempt {result.attempt}: no verdict, needs a human "
                f"review (the code may be fine)"
            )
            task.last_error = rec.error
            task.state = TaskState.BLOCKED_ON_HUMAN
            self._settle_failed_session(task, result, run=run, infra_only=infra_only,
                                        retrying=False)
            return "review_timed_out_held"
        if attempts_done >= task.max_attempts or breaker.tripped:
            task.state = TaskState.FAILED
            task.error_signatures = []  # don't carry a poisoned streak into a re-queue
            # Terminal: no retry follows, so the session is always cleared (retrying=False).
            self._settle_failed_session(task, result, run=run, infra_only=infra_only, retrying=False)
            return "task_failed_breaker" if breaker.tripped else "task_failed_max_attempts"
        # #541: a red ENGINE-lane TEST has nothing to retry with. Nobody edits anything between
        # attempts, so the identical code would go red identically, and no model is there to
        # fix its own regression the way a model TEST could. The implementer does it instead.
        if not false_claim and self._red_test_implicates_code(
            task, result, infra_only=infra_only
        ):
            if not self._reopen_implement(task, cause="test"):
                self._settle_failed_session(task, result, run=run, infra_only=infra_only,
                                            retrying=False)
                return "task_failed_max_attempts"
            self.store.append_event(
                task.run_id,
                {"ts": _now(), "type": "test_failed_fix_cycle", "run_id": task.run_id,
                 "task_id": task.task_id, "stage": result.stage.value,
                 "failures": list((result.structured_output or {}).get("failures") or [])[:10],
                 "cycles_used": task.test_fix_cycles,
                 "cycles_budget": task.max_attempts - 1},
            )
            return "test_failed_fix_cycle"
        task.state = TaskState.RETRYING
        self._settle_failed_session(task, result, run=run, infra_only=infra_only, retrying=True)
        return "stage_failed_will_retry"

    @staticmethod
    def _reopen_implement(task: Task, *, cause: str) -> bool:
        """Send the task back to IMPLEMENT for code a deterministic check found wrong: a red
        ENGINE-lane TEST (#541) or a red policy gate (#688). Both spend ``test_fix_cycles``.
        False means that budget is gone and the task is now FAILED."""
        if task.test_fix_cycles >= task.max_attempts - 1:
            task.state = TaskState.FAILED
            task.error_signatures = []
            return False
        reset_for_fix_cycle(task, Stage.IMPLEMENT, cause=cause)
        task.test_fix_cycles += 1
        task.state = TaskState.RETRYING
        # Same boundary as a review fix cycle: the implementer acts from the learning its
        # caller appended, not from inside a prior stage's session.
        task.session_ref = None
        task.session_provider = None
        task.session_stage = None
        return True

    def _carry_timed_out_review(self, task: Task, result: StageResult) -> None:
        """Set up the next REVIEW after a timed-out one (#624): raise the task's REVIEW
        budget to ``long`` and fold a digest of what this attempt ran into
        ``Task.review_progress`` (appended to an earlier timeout's, newest kept on overflow).

        The digest is read from the attempt's retained streams, which a timed-out dispatch
        does not report back, so the paths are rebuilt from the dispatch's own (attempt,
        cycle). Both steps are evented: ``review_budget_raised`` when the budget changed, and
        ``review_progress_carried`` always, with ``carried: 0`` and a reason when there was
        nothing to read (an interactive lane, or a stream that never got written)."""
        previous = task.review_budget
        if previous is not ReviewBudget.LONG:
            task.review_budget = ReviewBudget.LONG
            self.store.append_event(
                task.run_id,
                {"ts": _now(), "type": "review_budget_raised", "run_id": task.run_id,
                 "task_id": task.task_id, "stage": Stage.REVIEW.value,
                 "attempt": result.attempt,
                 "from": previous.value if previous is not None else None,
                 "to": ReviewBudget.LONG.value, "reason": "review_timed_out"},
            )
        cycle = task.log_cycle
        root = Path(self.store.root)
        streams: list[tuple[str, str]] = []
        unreadable = 0
        for path in attempt_stream_paths(
            root, task.task_id, Stage.REVIEW.value, result.attempt, cycle=cycle
        ):
            try:
                text = path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                unreadable += 1
                continue
            label = path.name.removesuffix(".stream.jsonl")
            streams.append((label, text))
        digest = review_progress_digest(streams)
        text = str(digest["text"])
        event: dict[str, object] = {
            "ts": _now(), "type": "review_progress_carried", "run_id": task.run_id,
            "task_id": task.task_id, "stage": Stage.REVIEW.value, "attempt": result.attempt,
            "streams": len(streams), "unreadable_streams": unreadable,
            "carried": digest["steps"], "dropped_steps": digest["dropped_steps"],
            "notes": digest["notes"], "dropped_notes": digest["dropped_notes"],
        }
        if not text:
            event["reason"] = "no_stream" if not streams else "nothing_recorded"
            event["level"] = "warning"
        else:
            section = f"### Attempt {result.attempt}\n{text}"
            combined = f"{task.review_progress}\n\n{section}" if task.review_progress else section
            trimmed = 0
            if len(combined) > _REVIEW_PROGRESS_MAX_CHARS:
                trimmed = len(combined) - _REVIEW_PROGRESS_MAX_CHARS
                combined = "[earlier progress cut]\n" + combined[trimmed:]
            task.review_progress = combined
            event["chars"] = len(combined)
            event["trimmed_chars"] = trimmed
        self.store.append_event(task.run_id, event)

    @staticmethod
    def _red_test_implicates_code(task: Task, result: StageResult, *, infra_only: bool) -> bool:
        """Is this a red ENGINE-lane TEST the implementer should fix (#541)?

        True only when the runner reached a verdict about the code: a run that never ran a
        command reports no failures, and one that only timed out or could not start reports
        ``infra`` alone. Those keep the ordinary same-stage retry, because the code was never
        shown to be wrong. A task with no IMPLEMENT stage has nobody to send it to."""
        if (
            result.stage is not Stage.TEST
            or result.status is not ResultStatus.FAILURE
            or Stage.TEST not in task.deterministic_stages
            or Stage.IMPLEMENT not in task.pipeline
            or infra_only
        ):
            return False
        out = result.structured_output or {}
        return bool(out.get("failures")) and out.get("failure_kinds") != ["infra"]

    def _run_infra_reset(self, task: Task) -> str:
        """Shell the project's ``infra_reset`` command in the task's worktree
        (best-effort, bounded). A deterministic project command, not a model call —
        the same class of work the ENGINE lane's setup runner does."""
        getter = getattr(self.project, "infra_reset", None)
        try:
            argv = getter() if callable(getter) else None
        except Exception:  # noqa: BLE001 - a project command surface must never break failure handling
            argv = None
        if not argv or argv == ["true"]:  # the no-op sentinel
            return "skipped (no infra_reset command)"
        cwd = task.context.get("worktree")
        if not (cwd and Path(cwd).is_dir()):  # a recorded-but-gone worktree must not
            cwd = None  # turn the reset itself into a FileNotFoundError
        try:
            proc = subprocess.run(  # noqa: S603
                argv, cwd=cwd, capture_output=True, text=True, timeout=300
            )
        except (OSError, subprocess.SubprocessError) as exc:
            return f"error ({type(exc).__name__})"
        return "ok" if proc.returncode == 0 else f"rc={proc.returncode}"

    @staticmethod
    def _runner_reported_infra(result: StageResult) -> bool:
        """True when an ENGINE-lane TEST failed ONLY on infra (#642): the deterministic
        runner records a command that timed out or could not start as a ``<label ...>``
        failure with ``failure_kinds == ["infra"]``. Limited to the ENGINE lane because
        there the runner, not a model, wrote ``failure_kinds``."""
        if result.stage is not Stage.TEST:
            return False
        if result.lane_used.execution_mode is not ExecutionMode.ENGINE:
            return False
        out = result.structured_output or {}
        return bool(out.get("failures")) and out.get("failure_kinds") == ["infra"]

    def _classify_failure(self, result: StageResult) -> list:
        """Run the project's failure classifier over a failed TEST result's output
        (raw output + error + the structured failing-test ids). Best-effort and
        engine-agnostic: no classifier / no text / a raising classifier all yield []."""
        if result.stage is not Stage.TEST:
            return []
        classifier = getattr(self.project, "classifier", None)
        if classifier is None:
            return []
        parts = [result.raw_output or "", result.error or ""]
        out = result.structured_output or {}
        if isinstance(out.get("failures"), list):
            parts.append("\n".join(str(f) for f in out["failures"]))
        text = "\n".join(p for p in parts if p).strip()
        if not text:
            return []
        try:
            return list(classifier.classify(text))
        except Exception:  # noqa: BLE001 - classification must never break failure handling
            return []

    @staticmethod
    def _failure_learning(
        result: StageResult,
        failures: object,
        classified: list,
        infra_only: bool,
        baseline: object = None,
    ) -> str:
        """One failed attempt's learning entry. Richer than a bare error string (the old
        system carried the stage trail + a log tail): the failing-test ids (kind-tagged
        when classified) and a bounded tail of the runner's output, so the retry starts
        from the failure's substance instead of re-discovering it. A failed result's outputs
        are never absorbed into the context, so a red TEST's ``validation_notes``, which carry
        the runner's output tail, ride along here for the implementer (#541)."""
        lines = [f"{result.stage.value} (attempt {result.attempt}): {result.error or 'failed'}"]
        kind_by_test = {f.test: f.kind.value for f in classified}
        if isinstance(failures, list) and failures:
            shown = [str(f)[:200] for f in failures[:10]]
            tagged = [f"{t} [{kind_by_test[t]}]" if t in kind_by_test else t for t in shown]
            more = f" (+{len(failures) - 10} more)" if len(failures) > 10 else ""
            lines.append(f"  failing: {'; '.join(tagged)}{more}")
            # Deterministic regression-vs-inherited split against the intake baseline
            # (ADR-035 parity): the retry must chase regressions, never inherited red.
            if result.stage is Stage.TEST and isinstance(baseline, list) and baseline:
                base_set = {str(b) for b in baseline}
                inherited = [str(f) for f in failures if str(f) in base_set]
                regressions = [str(f) for f in failures if str(f) not in base_set]
                if inherited:
                    lines.append(
                        f"  inherited from base (already failing before this change — "
                        f"do NOT fix): {'; '.join(inherited[:10])}"
                    )
                    lines.append(
                        f"  true regressions to fix: "
                        f"{'; '.join(regressions[:10]) if regressions else '(none — all failures are inherited)'}"
                    )
        elif classified:
            lines.append(
                "  classified: "
                + "; ".join(f"{f.test} [{f.kind.value}]" for f in classified[:10])
            )
        if infra_only:
            lines.append(
                "  NOTE: classified as an INFRASTRUCTURE failure (env/ports/browser), "
                "not a code failure — consider resetting the test environment before "
                "re-diagnosing the change itself."
            )
        notes = (result.structured_output or {}).get("validation_notes")
        if result.stage is Stage.TEST and isinstance(notes, str) and notes.strip():
            notes = notes.strip()
            prefix = "…" if len(notes) > 1500 else ""
            lines.append(f"  test run notes: {prefix}{notes[-1500:]}")
        tail = (result.raw_output or "").strip()
        if tail:
            clipped = tail[-500:]
            prefix = "…" if len(tail) > 500 else ""
            lines.append(f"  output tail: {prefix}{clipped}")
        return "\n".join(lines)

    # --- human approval gate (design pass §4) ----------------------------------
    def hold_for_approval(self, run_id: str, task_id: str, what: str) -> Task:
        """Park a task at the human gate. Refuses while a dispatch is outstanding
        (record the in-flight result first — a held task must be quiescent). If the
        result can never arrive because the run was killed mid-dispatch, use
        ``abandon()`` to release the lease and drive the task terminal instead. ``what``
        is persisted on the task so approval releases the exact pending checkpoint."""

        def _hold(t: Task) -> None:
            if t.state in TERMINAL_TASK_STATES:
                raise ContractError(f"task {task_id} is terminal ({t.state.value}); cannot hold")
            if t.pending_work_item_id is not None:
                raise ContractError(
                    f"task {task_id} has an outstanding dispatch {t.pending_work_item_id}; "
                    f"record its result before holding"
                )
            t.state = TaskState.BLOCKED_ON_HUMAN
            t.pending_approval_what = what

        # #199: commit the task mutation + its transition event atomically (event
        # appended first, task doc last) so a crash can never leave a held task with no
        # held_for_approval event — the same orphan gap dispatch closed via this primitive.
        task = self.store.commit_task_events(
            run_id, task_id, _hold,
            [{"ts": _now(), "type": "held_for_approval", "run_id": run_id,
              "task_id": task_id, "what": what}],
        )
        self._set_ref_state(run_id, task_id, TaskState.BLOCKED_ON_HUMAN)
        return task

    def approve(self, run_id: str, task_id: str, *, approved_by: str, what: str = "") -> Task:
        """Release a held task. The durable ``approval-<run>-<task>.json`` artifact IS
        the gate record (who/when/what) — prose norms stay documentation. A pending hold's
        identity takes precedence over the optional caller note and is recorded in both
        the task's approved-hold set and the artifact, preventing approval reuse across
        different checkpoints."""

        approved_what = what

        def _release(t: Task) -> None:
            nonlocal approved_what
            if t.state is not TaskState.BLOCKED_ON_HUMAN:
                raise ContractError(
                    f"task {task_id} is not held for approval (state {t.state.value})"
                )
            approved_what = t.pending_approval_what or what
            if t.pending_approval_what and t.pending_approval_what not in t.approved_holds:
                t.approved_holds.append(t.pending_approval_what)
            t.pending_approval_what = None
            # #409: the park episode is over, so the human-gate alert re-arms. A LATER park
            # (a re-review that rejects again, a second checkpoint) must alert even when it
            # lands on the same stage — the once-per-EPISODE contract, not once per run.
            # A terminal disposition (reject/abandon) deliberately doesn't clear: that task
            # can never park again, so there is nothing to re-arm.
            t.notified_blocks.clear()
            t.state = TaskState.PENDING

        def _approval_events(_t: Task) -> list[dict]:
            return [
                {"ts": _now(), "type": "approved", "run_id": run_id,
                 "task_id": task_id, "approved_by": approved_by, "what": approved_what}
            ]

        # #199: commit the release + its `approved` event atomically (event first, task
        # doc last), so a durable PENDING transition always has its event on disk. The
        # mutator's state guard runs inside the commit, so a rejected release still raises
        # BEFORE any approval artifact is written (no spurious gate record on the error path).
        task = self.store.commit_task_events(
            run_id, task_id, _release, _approval_events,
        )
        self.store.write_approval(
            run_id, task_id,
            {"approved_by": approved_by, "at": _now(), "what": approved_what, "run_id": run_id,
             "task_id": task_id},
        )
        self._set_ref_state(run_id, task_id, TaskState.PENDING)
        return task

    # --- alerting seam (#55) ----------------------------------------------------
    def emit_notification(self, run_id: str, kind: str, payload: dict) -> None:
        """Best-effort alerting: ALWAYS append a ``notification`` audit row (so the
        trail shows what was signalled even when no hook is installed), then call the
        project's optional duck-typed ``notify(kind, payload)`` hook.

        The hook is the seam the old bash monitor's email + desktop-notify plugs into.
        Like ``review_findings``/``publish_note`` it is getattr-called and NOT part of
        the versioned contract (no CONTRACT_VERSION bump). A raising hook is swallowed
        and evented (``notify_failed``) — an alert must NEVER break a run."""
        row = {"ts": _now(), "type": "notification", "run_id": run_id, "kind": kind}
        for key, value in payload.items():  # fold the payload for a self-describing row
            row.setdefault(key, value)
        self.store.append_event(run_id, row)
        hook = getattr(self.project, "notify", None)
        if not callable(hook):
            return
        try:
            hook(kind, payload)
        except Exception as exc:  # noqa: BLE001 - an alert hook must never break the run
            self.store.append_event(
                run_id,
                {"ts": _now(), "type": "notify_failed", "run_id": run_id,
                 "kind": kind, "error": str(exc)},
            )

    def _task_cost_facts(self, run_id: str, task_id: str) -> dict:
        """This task's metered spend, rolled up from the run's ledger rows (#359).

        #319-aware on purpose: an unmetered row contributes its ``cost_usd: 0.0`` to the
        total like any other, so the count of unmetered calls travels WITH the figure —
        without it an alert would render a confident ``$0.0000`` for a task whose usage was
        never recoverable, which reads as "free" when the truth is "unknown"."""
        return cost_rollup([r for r in self.run_rows(run_id) if r.get("task_id") == task_id])

    def _notification_facts(
        self, run_id: str, task: Task, *, pr_info: dict | None = None
    ) -> dict:
        """The shared, deterministic enrichment every per-task notification carries (#359):
        enough for a sink to render an ACTIONABLE alert — what landed, where the PR is, what
        it cost, and where the full trail lives — without the recipient re-opening `status`.

        Derived purely from durable state (the task doc + the cost ledger), so it is
        model-free and reproducible on replay. Load-bearing beyond email: the same richer
        payload improves the desktop sink and the ``notification`` audit row.

        TOTAL by construction — this runs INSIDE a terminal transition that has already
        mutated durable state and cannot be replayed, so an enrichment failure must never
        escape. The flat fields are plain attribute reads that cannot raise; the two derived
        blocks (stage roll-up, ledger scan — the latter does file I/O) are wrapped
        individually so one failing still yields the other, and a degraded payload is EVENTED
        rather than silently thinned (the "never silent" convention).

        #524 widened it so the mail says what the task was and what changed without a
        click: the issue link, labels and a bounded excerpt of the ask (from the task doc's
        snapshot, not a tracker call), the review outcome, per-stage model/tokens/cost, and —
        when the caller already read the PR — a bounded PR summary. ``pr_info`` is passed in
        rather than fetched here ON PURPOSE: only the completion path reads the PR (it
        already does, for #378's delivery evidence), and the failure/park paths must stay
        offline (#409), so this function never shells out to a tracker itself. The pure
        builders live in ``notification_facts``."""
        facts: dict = {
            "task_id": task.task_id,
            "title": task.title or None,
            "issue_number": task.issue_number,
            # Offline link via the optional source hook (#409); None thins the alert.
            "issue_url": self._issue_url(task.task_id),
            "labels": list(task.labels),
            "pr_url": task.pr_url,
            "pr_number": task.pr_number,
            "task_state": task.state.value,
            "attempt": task.attempt,
            "review_cycles": task.review_cycles,
            # Where the full trail lives — status/events.jsonl/stage-costs.jsonl/stages/.
            # Run logs are retained until the human prunes them, so this stays resolvable
            # long after the worktree and task branch are cleaned up.
            "run_dir": str(self.store.root),
        }
        try:
            issue = issue_facts(task.body)
            facts["issue_excerpt"] = issue["excerpt"]
            facts["issue_acceptance"] = issue["acceptance"]
        except Exception as exc:  # noqa: BLE001 - enrichment must never break the transition
            self._event_facts_degraded(run_id, task, "issue", exc)
        try:
            facts["stages"] = stage_facts(task)
        except Exception as exc:  # noqa: BLE001 - enrichment must never break the transition
            self._event_facts_degraded(run_id, task, "stages", exc)
        try:
            review = task.stages.get(Stage.REVIEW)
            output = (review.output or {}) if review else {}
            facts["review_approved"] = output.get("approved")
            facts["review"] = review_facts(task, output)
        except Exception as exc:  # noqa: BLE001 - enrichment must never break the transition
            self._event_facts_degraded(run_id, task, "review", exc)
        try:
            facts["cost"] = self._task_cost_facts(run_id, task.task_id)
        except Exception as exc:  # noqa: BLE001 - a ledger read must never break the transition
            self._event_facts_degraded(run_id, task, "cost", exc)
        if pr_info:
            try:
                facts["pr"] = pr_facts(pr_info)
            except Exception as exc:  # noqa: BLE001 - enrichment must never break the transition
                self._event_facts_degraded(run_id, task, "pr", exc)
        return facts

    def _event_facts_degraded(self, run_id: str, task: Task, part: str, exc: Exception) -> None:
        """Record that a notification payload went out MISSING one of its derived blocks —
        so a thin alert is explained by the trail instead of looking like there was nothing
        to report. Best-effort: even the event write is guarded, because this is the last
        line of defense inside an unreplayable terminal transition."""
        with contextlib.suppress(Exception):
            self.store.append_event(
                run_id,
                {"ts": _now(), "type": "notification_facts_degraded", "run_id": run_id,
                 "task_id": task.task_id, "part": part, "error": str(exc)},
            )

    # --- human gate alerting (#409) ---------------------------------------------
    def _issue_url(self, task_id: str) -> str | None:
        """Best-effort link to the task's source issue, via the optional duck-typed
        ``issue_url(task_id)`` task-source hook (#409).

        The engine must not learn what a tracker URL looks like — that is the adapter's
        business — so this is getattr-called like every other optional source hook, needs
        no ADAPTER_CONTRACT_VERSION bump, and degrades to ``None`` for a source that has
        no web address (or one whose hook raises). A missing link thins the alert; it
        never breaks the transition that produced it."""
        hook = getattr(getattr(self.project, "task_source", None), "issue_url", None)
        if not callable(hook):
            return None
        try:
            url = hook(task_id)
        except Exception:  # noqa: BLE001 - enrichment must never break the transition
            return None
        return str(url) if url else None

    def _blocked_notification(
        self, run_id: str, task: Task, *, stage: Stage | None, gate: str, reason: str | None
    ) -> dict:
        """The ``task_blocked`` payload every park site shares (#409).

        A park stalls the whole run until a human acts, so the alert has to be actionable
        on its own: the shared ``_notification_facts`` enrichment (title, issue number,
        run_dir, per-stage outcomes, cost) plus the gate-specific facts — which stage the
        task parked at, the gate identity, why — a link to the source issue, and the exact
        approve/reject/abandon commands. Built here rather than at each site so the three
        park paths cannot drift apart.

        ``stage`` is the stage the task stopped AT: the one it is held BEFORE for a
        ``hold_before`` checkpoint, the one whose result parked it otherwise. The
        distinction is carried explicitly in ``hold_before`` so a sink need not guess.
        ``release_commands`` is pure and cannot raise; the facts block is already
        self-guarding (a failed part is evented ``notification_facts_degraded``)."""
        stage_value = stage.value if stage is not None else None
        held_before = task.hold_before.value if task.hold_before is not None else None
        return {
            **self._notification_facts(run_id, task),
            "run_id": run_id,
            "kind": NOTIFY_TASK_BLOCKED,
            "summary": (
                f"task {task.task_id} BLOCKED_ON_HUMAN at {stage_value or 'the human gate'}"
                f" ({gate}) — needs a human decision"
            ),
            "stage": stage_value,
            "hold_before": held_before,
            "gate": gate,
            "reason": reason,
            "actions": release_commands(
                root=str(self.store.root), run_id=run_id, task_id=task.task_id, gate=gate
            ),
        }

    def _notify_blocked(
        self, run_id: str, task: Task, *, stage: Stage | None, gate: str, reason: str | None
    ) -> Task:
        """Alert ONCE per park episode that this task needs a human, and return the task
        (with the dedupe marker persisted when it was written).

        The marker is persisted BEFORE the emit: a duplicate mail is the failure mode this
        exists to prevent, so the ordering favors the marker landing. The authoritative
        "have we already alerted" test runs INSIDE the store mutation, against the task doc
        on disk — a caller holding a stale in-hand copy (the decomposition hold hands its
        task back up through ``record``, which then re-checks the parked state) must not be
        able to produce a second alert for one park. A marker write that fails still alerts
        — silence is worse than a possible repeat — and says so in the trail
        (``blocked_notification_marker_failed``) rather than dropping the fact."""
        key = f"{stage.value if stage is not None else '-'}:{gate}"
        if key in task.notified_blocks:
            return task
        already = False

        def _mark(t: Task) -> None:
            nonlocal already
            already = key in t.notified_blocks
            if not already:
                t.notified_blocks.append(key)

        try:
            task = self.store.update_task(run_id, task.task_id, _mark)
        except Exception as exc:  # noqa: BLE001 - alerting must never break a transition
            with contextlib.suppress(Exception):
                self.store.append_event(
                    run_id,
                    {"ts": _now(), "type": "blocked_notification_marker_failed",
                     "level": "warning", "run_id": run_id, "task_id": task.task_id,
                     "key": key, "error": str(exc)},
                )
        if already:
            return task
        self.emit_notification(
            run_id,
            NOTIFY_TASK_BLOCKED,
            self._blocked_notification(run_id, task, stage=stage, gate=gate, reason=reason),
        )
        return task

    # --- run pause (batch-wide circuit breaker, #58) ----------------------------
    def pause_run(self, run_id: str, reason: str) -> None:
        """Pause a run (no further scheduler dispatch until unpaused). Used by the
        batch-wide circuit breaker on systemic failure; also human-callable."""
        self.store.update_run(run_id, lambda r: setattr(r, "state", RunState.PAUSED))
        self.store.append_event(
            run_id,
            {"ts": _now(), "type": "run_paused", "run_id": run_id, "reason": reason},
        )

    def unpause_run(self, run_id: str, *, raise_budget_to: float | None = None) -> Run:
        """Release a paused run back to RUNNING (the human fixed the systemic cause).

        Budget-pause override (#34): a plain unpause of a run PAUSED because its budget was
        exhausted would immediately re-pause at the next dispatch (spend is still over the
        cap). So when the run is currently over budget, an unpause resolves it honestly:
          - ``raise_budget_to=X`` sets a NEW, higher ceiling and re-arms the soft warning
            (the human granted more budget — proceed until the new cap). Same contract as
            ``create_run``'s budget: a finite amount > 0, rejected here rather than stored
            as an unusable cap (#274);
          - otherwise the human is explicitly overriding the cap, so it is REMOVED
            (``budget_usd=None``) — no further hard stops this run.
        A breaker/other pause (not over budget) leaves the budget untouched, unless
        ``raise_budget_to`` is given explicitly."""
        raise_budget_to = _validated_budget(
            raise_budget_to, field="raise_budget_to", run_id=run_id
        )
        run = self.store.load_run(run_id)
        if run.state is not RunState.PAUSED:
            raise ContractError(f"run {run_id} is not paused (state {run.state.value})")
        over_budget = (
            run.budget_usd is not None
            and self.ledger.metered_spend(rows=self.run_rows(run_id)) >= run.budget_usd
        )

        def _mut(r: Run) -> None:
            r.state = RunState.RUNNING
            if raise_budget_to is not None:
                r.budget_usd = raise_budget_to
                r.budget_warning_sent = False  # re-arm the soft warning against the new cap
            elif over_budget:
                r.budget_usd = None  # explicit human override — drop the cap

        self.store.update_run(run_id, _mut)
        self.store.append_event(
            run_id,
            {"ts": _now(), "type": "run_unpaused", "run_id": run_id,
             "raised_budget_to": raise_budget_to,
             "budget_overridden": raise_budget_to is None and over_budget},
        )
        return self.store.load_run(run_id)

    # --- interactive supervisor context park (#259) ---------------------------
    def park_supervisor(
        self,
        run_id: str,
        *,
        reason: str,
        resume_command: str,
        context: dict | None = None,
    ) -> Run:
        """Park an interactive run only at a lease-free stage boundary.

        Unlike PAUSED (budget/breaker) and BLOCKED_ON_HUMAN (a decision gate), PARKED
        means the current Claude Code session lacks enough context to safely carry the
        next prompt. ``reason`` and ``resume_command`` are persisted in the run status
        and the single ``supervisor_parked`` audit event; ``context`` may retain the
        failed projection for diagnosis. Repeated calls are idempotent: one park episode
        has one event. The run state and event commit together with the event first, so a
        retry after an interrupted write repairs the document without duplicating the
        event. The park transition is serialized with fresh dispatch commits, and its
        state is revalidated under the run lock so it cannot overwrite a concurrent pause
        or finalization. Raises ``ContractError`` for missing handoff details, a paused or
        terminal run, or any outstanding dispatch lease.
        """
        with self.store.with_dispatch_lock(run_id):
            return self._park_supervisor_locked(
                run_id,
                reason=reason,
                resume_command=resume_command,
                context=context,
            )

    def _orphaned_supervisor_event(self, run_id: str, expected_type: str) -> dict | None:
        """The park/resume event this same transition already wrote, if its run-document
        commit was interrupted — otherwise ``None``.

        Both transitions commit events-first, so a crash between the event append and the
        document write leaves an event on disk that nothing reflects; the retry must reuse
        it rather than append a second one. Identity is the ORDER of the supervisor
        lifecycle events, NOT ``Run.updated_at``: an unrelated run mutation between the
        failed write and the retry bumps ``updated_at``, so a timestamp-derived key stops
        matching its own episode and the "idempotent lifecycle event" promise breaks.

        The trailing lifecycle event being the transition we are about to make is enough to
        identify it, because both callers have already established that the document is not
        in that state (``park`` returns early when already ``PARKED``; ``resume`` raises
        unless still ``PARKED``). A settled park/resume pair therefore never looks orphaned.
        """
        last = next(
            (
                event
                for event in reversed(self.store.read_events(run_id))
                if event.get("type") in _SUPERVISOR_LIFECYCLE_EVENTS
            ),
            None,
        )
        if last is not None and last.get("type") == expected_type:
            return last
        return None

    def _park_supervisor_locked(
        self,
        run_id: str,
        *,
        reason: str,
        resume_command: str,
        context: dict | None = None,
    ) -> Run:
        """Implement :meth:`park_supervisor` while the dispatch lock is held."""
        run = self.store.load_run(run_id)
        if run.state is RunState.PARKED:
            return run
        if not reason.strip() or not resume_command.strip():
            raise ContractError("supervisor park requires a reason and resume command")

        def _ensure_parkable(r: Run) -> None:
            if r.state is RunState.PAUSED:
                raise ContractError(
                    f"cannot supervisor-park paused run {run_id}; resolve its pause first"
                )
            if r.state in TERMINAL_RUN_STATES:
                raise ContractError(
                    f"cannot park terminal run {run_id} (state {r.state.value})"
                )

        _ensure_parkable(run)
        in_flight = self.in_flight(run_id)
        if in_flight:
            raise ContractError(
                "supervisor park requires a stage boundary with no dispatch leases; "
                f"still in flight: {in_flight}"
            )

        park_event: dict | None = None
        append_park_event = True

        def _park(r: Run) -> None:
            nonlocal append_park_event, park_event
            # A record/finalize, pause, or retire transition does not take the dispatch
            # lock. Revalidate the freshly locked run document so none of those can be
            # overwritten by the older snapshot validated above.
            _ensure_parkable(r)
            prior = self._orphaned_supervisor_event(run_id, "supervisor_parked")
            if prior is None:
                parked_at = _now()
                park_event = {
                    "ts": parked_at,
                    "type": "supervisor_parked",
                    "run_id": run_id,
                    "reason": reason,
                    "resume_command": resume_command,
                    "context": context,
                }
            else:
                # The event-first transaction was interrupted before its run-doc commit.
                # Reuse that episode's evidence and finish the document without appending
                # a duplicate event.
                append_park_event = False
                park_event = prior
            assert park_event is not None
            r.state = RunState.PARKED
            r.supervisor_parked_at = park_event["ts"]
            r.supervisor_park_reason = park_event["reason"]
            r.supervisor_resume_command = park_event["resume_command"]
            r.supervisor_context = park_event.get("context")

        return self.store.commit_run_events(
            run_id,
            _park,
            lambda _run: [park_event] if append_park_event and park_event is not None else [],
        )

    def resume_supervisor(
        self, run_id: str, *, supervisor_session_id: str | None = None
    ) -> Run:
        """Release a supervisor-context park after a fresh interactive handoff.

        The method clears the parked metadata, returns the run to ``RUNNING``, and emits
        ``supervisor_resumed``. The event is committed before the run document and a
        retry after an interrupted write reuses that event rather than emitting another.
        If the park recorded a session id, callers must provide a different
        ``supervisor_session_id``; this prevents the exhausted supervisor from immediately
        refilling the run. Raises ``ContractError`` unless the run is parked and that
        freshness check succeeds.
        """
        resume_event: dict | None = None
        append_resume_event = True

        def _resume(r: Run) -> None:
            nonlocal append_resume_event, resume_event
            if r.state is not RunState.PARKED:
                raise ContractError(f"run {run_id} is not parked (state {r.state.value})")
            previous_session = (
                r.supervisor_context.get("session_id")
                if isinstance(r.supervisor_context, dict)
                else None
            )
            if previous_session and not supervisor_session_id:
                raise ContractError(
                    "resuming this parked run requires a fresh supervisor context snapshot"
                )
            if previous_session and supervisor_session_id == previous_session:
                raise ContractError(
                    f"run {run_id} was parked by supervisor session {previous_session}; "
                    "resume it from a fresh Claude Code session"
                )
            prior = self._orphaned_supervisor_event(run_id, "supervisor_resumed")
            if prior is None:
                resume_event = {
                    "ts": _now(),
                    "type": "supervisor_resumed",
                    "run_id": run_id,
                    "previous_session_id": previous_session,
                    "session_id": supervisor_session_id,
                }
            else:
                append_resume_event = False
                resume_event = prior
            r.state = RunState.RUNNING
            r.supervisor_parked_at = None
            r.supervisor_park_reason = None
            r.supervisor_resume_command = None
            r.supervisor_context = None

        return self.store.commit_run_events(
            run_id,
            _resume,
            lambda _run: (
                [resume_event]
                if append_resume_event and resume_event is not None
                else []
            ),
        )

    # --- per-run ledger attribution (#281) -------------------------------------
    def run_rows(self, run_id: str) -> list[dict]:
        """Ledger rows attributed to ``run_id`` only. Every row carries ``run_id``
        (``cost_ledger._row``), so per-run reporting and budget maths filter BEFORE
        summing — defense in depth (#281): a ledger that (wrongly, or from a legacy
        shared-store layout) holds another run's rows can no longer inflate this run's
        cost summary or lane audit, nor corrupt its ``--budget-usd`` hard-PAUSE decision."""
        return [row for row in self.ledger.rows() if row.get("run_id") == run_id]

    # --- per-run cost budget (#34) ---------------------------------------------
    def _remaining_budget_fraction(self, run: Run) -> float:
        """Fraction of the run's budget still unspent (metered), clamped to [0, 1].
        1.0 when no budget is set (cost routing then always picks the top band)."""
        if not run.budget_usd:
            return 1.0
        spent = self.ledger.metered_spend(rows=self.run_rows(run.run_id))
        return max(0.0, min(1.0, (run.budget_usd - spent) / run.budget_usd))

    # --- capacity-aware model downgrade (#12) ----------------------------------
    def _observed_downshift_rate(
        self, stage: Stage, effort: Effort | None
    ) -> tuple[float | None, int | None]:
        """Empirical instability of a (stage, effort) group from run history (#155).

        Aggregates ``CostLedger.by_effort()`` across models for the resolved stage+effort
        and returns ``(observed_rate, sample_size)`` — ``observed_rate`` is the worse of the
        retry and failure rates (either signals a downshift that gets re-run, i.e. false
        economy), ``sample_size`` the pooled invocation count. Returns ``(None, None)`` when
        the group has no history so the caller falls back to the flat threshold. Effort is
        matched by the SAME label ``by_effort`` buckets under: an effort-less dispatch keys
        to ``(default)``, otherwise the Effort's string value (StrEnum)."""
        effort_label = "(default)" if effort is None else str(effort)
        invocations = retries = failures = 0
        for g in self.ledger.by_effort():
            if g.get("stage") == stage.value and g.get("effort") == effort_label:
                invocations += g.get("invocations", 0)
                retries += g.get("retries", 0)
                failures += g.get("failures", 0)
        if invocations <= 0:
            return None, None
        return max(retries, failures) / invocations, invocations

    def _capacity_downgrade(self, model: str) -> str:
        """The cheaper model ``capacity.downgrade_steps`` down the provider's fallback
        chain, floored at the chain's cheapest tier (never off the end). Reuses the SAME
        ``fallback_after`` chain the rate-limit fallback walks, so a downgrade and a
        subsequent rate-limit degrade compose along one ordering instead of two."""
        for _ in range(max(0, self.capacity.downgrade_steps)):
            nxt = self.models.fallback_after(model)
            if nxt is None:
                break  # already at the chain floor — nothing cheaper to drop to
            model = nxt
        return model

    def _estimate_from_labels(self, labels: list[str] | None) -> str | None:
        """Pull a size hint off a task's labels for cost routing: a ``size:``/``estimate:``
        prefixed label, or a bare size word (small/medium/large). None when absent."""
        for raw in labels or []:
            low = str(raw).strip().lower()
            for prefix in ("estimate:", "size:"):
                if low.startswith(prefix):
                    return low[len(prefix):].strip() or None
            if low in {"small", "medium", "large"}:
                return low
        return None

    def _budget_hard_stop(self, run_id: str) -> bool:
        """Budget gate consulted at each dispatch (#34). Emits the soft ``budget_warning``
        ONCE at ``budget_soft_fraction`` of metered spend, and on hard exhaustion PAUSES
        the run (distinct reason ``budget_exhausted``) and returns True so no new work is
        dispatched. No budget set -> always False. Idempotent: it won't re-pause an
        already-PAUSED run, so repeated calls across a tick emit at most one pause.
        Estimated spend (#616) counts, and each message says how much of it there is."""
        run = self.store.load_run(run_id)
        budget = run.budget_usd
        if budget is None:
            return False
        rows = self.run_rows(run_id)
        spent = self.ledger.metered_spend(rows=rows)
        estimated = estimated_share(rows)["estimated_cost_usd"]
        incl = f" (${estimated:.4f} of it estimated)" if estimated else ""
        if spent >= self.budget_soft_fraction * budget and not run.budget_warning_sent:
            self.store.update_run(
                run_id, lambda r: setattr(r, "budget_warning_sent", True)
            )
            self.emit_notification(
                run_id, "budget_warning",
                {"run_id": run_id, "kind": "budget_warning",
                 "spent_usd": round(spent, 4), "budget_usd": budget,
                 "fraction": round(spent / budget, 4),
                 "summary": f"run {run_id} budget at {spent / budget * 100:.0f}% — "
                            f"metered spend ${spent:.4f}{incl} of ${budget:.4f} "
                            f"(soft threshold {self.budget_soft_fraction * 100:.0f}%)"},
            )
        if spent >= budget:
            if run.state is not RunState.PAUSED:
                reason = (
                    f"budget_exhausted: metered spend ${spent:.4f}{incl} >= budget ${budget:.4f}"
                )
                self.pause_run(run_id, reason)
                self.emit_notification(
                    run_id, "run_paused",
                    {"run_id": run_id, "kind": "run_paused", "reason": reason,
                     "summary": f"run {run_id} PAUSED — budget exhausted "
                                f"(${spent:.4f}{incl} of ${budget:.4f} metered); "
                                f"`orchestrator unpause` (optionally --raise-budget) to resume"},
                )
            return True
        return False

    def _budget_status(self, run: Run, rows: list[dict] | None = None) -> dict | None:
        """The budget block for ``status`` output (None when no budget is set): metered
        spend vs. budget, the remaining fraction, and the routing/warning flags.
        ``estimated_usd`` is the part of ``spent_usd`` that is an estimate (#616)."""
        if run.budget_usd is None:
            return None
        budget = run.budget_usd
        rows = self.run_rows(run.run_id) if rows is None else rows
        spent = self.ledger.metered_spend(rows=rows)
        return {
            "budget_usd": budget,
            "spent_usd": round(spent, 4),
            "estimated_usd": round(estimated_share(rows)["estimated_cost_usd"], 4),
            "remaining_usd": round(budget - spent, 4),
            "fraction": round(spent / budget, 4) if budget else None,
            "soft_threshold": self.budget_soft_fraction,
            "route_by_cost": run.route_by_cost,
            "warning_sent": run.budget_warning_sent,
            "exhausted": spent >= budget,
        }

    def reject(self, run_id: str, task_id: str, *, rejected_by: str, reason: str) -> Task:
        """Confirm-and-close a held task the human agrees is infeasible.

        The symmetric counterpart to ``approve``: instead of overriding the gate and
        proceeding, it transitions the task to the terminal ``CLOSED_INFEASIBLE`` state
        (#53 — distinct from FAILED: a deliberate human close, not an execution failure)
        so the run can actually close. The durable ``rejection-<run>-<task>.json`` artifact
        IS the gate record (who/when/why).

        As an out-of-band transition (like ``approve``/``hold_for_approval``) this method
        performs the full set of post-transition run-level effects via the shared
        ``_finalize_task_terminal`` helper (#110): surface the rejection reason in the
        durable artifacts (evidence-out, #52/#109 — see below), cascade-block any
        dependents of the now-closed task, release its port block (best-effort, #5),
        harvest any learnings it accrued into the cross-run KB (best-effort, #72), and
        call ``_maybe_finalize_run`` so the run reaches a terminal state instead of
        staying open. No ``task_failed`` notification is emitted — a deliberate human
        close is not an execution failure.

        Evidence-out (best-effort, like ``_on_task_completed``): the human-readable task
        index gains a rejection line, and — when the task has an issue — a rejection note
        is published to the task source. Both surface the reason READ BACK from the
        persisted artifact via ``load_rejection`` (proving the record round-trips, #52),
        not just the in-hand argument.

        Raises ``ContractError`` if the task is not currently ``BLOCKED_ON_HUMAN``."""

        def _reject(t: Task) -> None:
            if t.state is not TaskState.BLOCKED_ON_HUMAN:
                raise ContractError(
                    f"task {task_id} is not held for approval (state {t.state.value})"
                )
            t.state = TaskState.CLOSED_INFEASIBLE

        # #199: commit the terminal transition + its `rejected` event atomically (event
        # first, task doc last) so a durably CLOSED_INFEASIBLE task always has its event.
        # The mutator's state guard runs inside the commit, so a non-held task raises
        # BEFORE the rejection artifact is written. write_rejection stays AFTER the commit
        # and BEFORE _finalize_task_terminal, which reads the artifact back (#52).
        task = self.store.commit_task_events(
            run_id, task_id, _reject,
            [{"ts": _now(), "type": "rejected", "run_id": run_id, "task_id": task_id,
              "rejected_by": rejected_by, "reason": reason}],
        )
        self.store.write_rejection(
            run_id, task_id,
            {"rejected_by": rejected_by, "at": _now(), "reason": reason, "run_id": run_id,
             "task_id": task_id},
        )
        self._set_ref_state(run_id, task_id, TaskState.CLOSED_INFEASIBLE)
        # Out-of-band transition (like approve/hold, not via record()), so it must perform
        # record()'s post-transition run-level effects itself. All of them — the rejection
        # evidence-out (#52), cascade, port release (#5), learnings harvest (#72), and
        # finalize — live in the shared helper so every operator finalize path (reject /
        # abandon / future) stays consistent (#110). disposition='rejected' ⇒ the helper
        # surfaces the rejection and emits NO task_failed notification (a deliberate human
        # close is not an execution failure — reject's existing silence is preserved).
        self._finalize_task_terminal(run_id, task, disposition="rejected", reason=reason)
        return task

    def _surface_rejection(self, run_id: str, task: Task) -> None:
        """Surface a rejection's reason in the durable human-readable artifacts, reading
        it BACK from the persisted ``rejection-*.json`` (via ``load_rejection``) so the
        write→read round-trip is exercised in production, not only in tests (#52)."""
        record = self.store.load_rejection(run_id, task.task_id) or {}
        reason = record.get("reason") or ""
        rejected_by = record.get("rejected_by")
        # Per-task stage index gets a rejection line under the task's (now closed) state.
        self.store.write_task_index(
            task.task_id, render_task_index(task, rejection_reason=reason)
        )
        # Publish a rejection note to the task source when there is an issue to comment on
        # (mirrors _publish_completion_note; a no-op when the adapter lacks publish_note).
        publish_note = getattr(self.project.task_source, "publish_note", None)
        if not callable(publish_note) or task.issue_number is None:
            return
        body = render_rejection_note(task, reason, rejected_by=rejected_by)
        try:
            publish_note(task.task_id, body, pr_url=task.pr_url)
        except Exception as exc:  # noqa: BLE001 - finalize must survive a flaky task source
            self.store.append_event(
                run_id,
                {"ts": _now(), "type": "rejection_note_failed", "run_id": run_id,
                 "task_id": task.task_id, "error": str(exc)},
            )
        else:
            self.store.append_event(
                run_id,
                {"ts": _now(), "type": "rejection_note_published", "run_id": run_id,
                 "task_id": task.task_id},
            )

    def _finalize_task_terminal(
        self, run_id: str, task: Task, *, disposition: Literal["rejected", "failed"], reason: str
    ) -> None:
        """Run the shared post-transition run-level effects every finalize path must
        perform after transitioning a task to a terminal state: the operator-invoked
        paths (``reject``, ``abandon``, and future ones like ``force_complete``) AND
        ``record``'s terminal-failure path, routed through here in #133/#182 so every
        terminal transition shares one choke point.

        These effects were previously re-implemented inline in each caller, so each new
        operator path was an opportunity to miss one (#110 — ``abandon`` originally missed
        the ``emit_notification`` and ``_surface_rejection`` that ``reject``/``record``
        carry). Centralising them makes the paths consistent and future ones correct by
        construction. In the SAME order the peer methods use:

          1. ``disposition == 'rejected'`` — surface the rejection reason (read back from
             the durable artifact) in the task index + task-source note, wrapped in the
             best-effort try/except that events ``rejection_evidence_failed`` so a flaky
             task source never escapes and skips the cascade/finalize below (#109);
          2. cascade-block dependents of the now-terminal task;
          3. release its port block (#5, best-effort);
          4. harvest any learnings it accrued into the cross-run KB (#72, best-effort);
          5. ``disposition == 'failed'`` — emit the ``task_failed`` alerting notification
             that ``record``'s terminal-failure path emits (#107). A ``rejected``
             disposition emits NO ``task_failed`` (a deliberate human close is not an
             execution failure — this preserves ``reject``'s existing silence);
          6. finalize the run so it reaches a terminal state instead of hanging open.
        """
        if disposition == "rejected":
            # Evidence-out — surface the rejection reason READ BACK from the durable
            # artifact (#52). Best-effort and wrapped: a flaky task source or render must
            # never escape and skip the cascade/finalize below.
            try:
                self._surface_rejection(run_id, task)
            except Exception as exc:  # noqa: BLE001 - evidence-out must never crash the close
                self.store.append_event(
                    run_id,
                    {"ts": _now(), "type": "rejection_evidence_failed", "run_id": run_id,
                     "task_id": task.task_id, "error": str(exc)},
                )
        self._cascade_from(run_id, task.task_id)
        self._release_ports(run_id, task)
        self._harvest_task_learnings(run_id, task)
        self._harvest_process_retrospective(run_id, task)
        if disposition == "failed":
            # Same alerting record()'s terminal-failure path fires (#55/#107): a task that
            # died is exactly the unattended-run event the old monitor alerted on. Always
            # appends the notification audit row even when no notify hook is installed.
            # #184: the alert reason is the caller's authoritative ``reason`` — NOT
            # ``task.last_error``, which is not authoritative for THIS terminal transition
            # (it holds the most recent FAILED/review-rejection error; #213 now clears it at
            # each attempt start, but the caller's reason is still the correct source here).
            # Each caller passes the reason for THIS transition (record: effective.error or
            # outcome; abandon: the abandon reason; reject: the human's reason).
            # #359: enriched with the SAME shared facts the success half carries, so a sink
            # can render an actionable failure alert (which stages ran, what they cost, where
            # the trail is) instead of a bare one-liner. The four original keys are spelled
            # AFTER the spread so they win: summary/stage/reason stay byte-compatible for
            # every existing consumer.
            stage = task.current_stage
            self.emit_notification(
                run_id, NOTIFY_TASK_FAILED,
                {**self._notification_facts(run_id, task),
                 "run_id": run_id, "task_id": task.task_id, "kind": NOTIFY_TASK_FAILED,
                 "summary": f"task {task.task_id} FAILED"
                            + (f" at {stage.value}" if stage else "")
                            + f": {reason}",
                 "stage": stage.value if stage else None,
                 "reason": reason},
            )
        self._maybe_finalize_run(run_id)

    def abandon(
        self,
        run_id: str,
        task_id: str,
        *,
        reason: str,
        disposition: Literal["failed", "rejected"] = "failed",
        min_idle_s: int = DEFAULT_ABANDON_MIN_IDLE_S,
        force: bool = False,
    ) -> Task:
        """Sanctioned finalize for a task whose run was killed mid-dispatch (#82).

        When a run dies mid-dispatch (supervisor killed, machine rebooted, human walked
        away) the task is left holding an outstanding lease (``pending_work_item_id``) that
        every state-changing path correctly refuses to step over: ``record`` demands the
        dispatch's matching result, ``hold`` refuses while a dispatch is outstanding, and
        ``reject`` demands an already-held task. The only prior escape was hand-crafting a
        synthetic lease-matching ``StageResult`` and feeding it to ``record`` — this is that
        escape, sanctioned and guarded.

        It synthesizes the abandonment INTERNALLY (a $0 cost-ledger row explicitly flagged
        unmetered rather than a confident measurement — #319, since the provider process may
        have burned real spend before being orphaned — raw output naming the reason, outcome
        ``dispatch_abandoned``) WITHOUT routing through
        ``record``'s retry/fallback machinery, clears the lease, bumps the stage counter, and
        transitions the task DIRECTLY to a terminal state — FAILED (``disposition='failed'``)
        or CLOSED_INFEASIBLE (``disposition='rejected'``, writing the same durable rejection
        artifact ``reject`` does). The task-doc mutation is applied under the per-task lock
        via ``commit_task_events`` (#108/#199 — the ``dispatch_abandoned`` event commits
        atomically with the task doc). It then runs the SAME post-transition run-level effects
        the other operator finalize paths do, via the shared ``_finalize_task_terminal``
        helper (#110): on ``rejected`` it surfaces the rejection (publishes a note + renders
        the read-back reason, #109); on ``failed`` it emits the ``task_failed`` alert
        ``record`` fires (#107); both cascade-block dependents, release ports, harvest
        learnings, and finalize the run so it reaches terminal instead of hanging open.

        It does NOT stop the provider process, which the operator must do separately. If that
        process reports later, ``record`` refuses the result and a live driver carries on (#594).

        Guards (all ``ContractError``):
          - nothing to abandon: the task has no outstanding dispatch;
          - the task is already terminal;
          - the dispatch appears ALIVE — its provider stream grew within ``min_idle_s`` of
            now (the #66 probe is the liveness sensor). ``force=True`` overrides this last
            guard: the operator asserting the dispatch is dead despite a recent stream write.
        """
        if disposition not in ("failed", "rejected"):
            raise ContractError(
                f"unknown abandon disposition {disposition!r} (expected 'failed' or 'rejected')"
            )
        task = self.store.load_task(run_id, task_id)
        if task.state in TERMINAL_TASK_STATES:
            raise ContractError(
                f"task {task_id} is terminal ({task.state.value}); nothing to abandon"
            )
        if task.pending_work_item_id is None:
            raise ContractError(
                f"task {task_id} has no outstanding dispatch to abandon "
                f"(state {task.state.value})"
            )
        stage = task.current_stage
        if stage is None:  # a lease without a current stage is a corrupt doc — refuse
            raise ContractError(
                f"task {task_id} holds a lease {task.pending_work_item_id} but has no "
                f"current stage; cannot abandon"
            )
        work_item_id = task.pending_work_item_id
        content_hash = task.pending_content_hash

        # Liveness guard (#66 probe as the sensor): refuse if the dispatch's provider stream
        # grew recently — it may still be running. ``last_event_at`` is the stream file mtime
        # (epoch seconds). A missing stream (interactive/ENGINE lane, or nothing teed) leaves
        # ``stream_last_grew`` None, so the guard is vacuous there and the abandon proceeds.
        snap = probe_current_stream(self.store.root, task_id, stage.value, tail_lines=0)
        stream_last_grew = snap.get("last_event_at") if snap else None
        if not force and isinstance(stream_last_grew, (int, float)):
            idle_s = time.time() - stream_last_grew
            if idle_s < min_idle_s:
                raise ContractError(
                    f"dispatch for task {task_id} appears alive: its stream last grew "
                    f"{idle_s:.0f}s ago (< min_idle_s {min_idle_s}s). Wait it out, lower "
                    f"--min-idle-s, or pass --force if you know the process is dead."
                )

        # Synthesize the lease-matching abandonment honestly. No model call COMPLETED, so the
        # lane_used invocation says exactly that and the token usage is empty. #319: empty is
        # not the same as zero here — an abandoned dispatch is the canonical unrecoverable-usage
        # case (the provider process was orphaned or killed before printing a usage report, and
        # it may have burned minutes of Opus first), so the row is flagged usage_recovered=False
        # and lands unpriced/unmetered rather than as a confident, metered $0.00. The figure
        # itself is unchanged — the engine has nothing to bill — but it now reads as UNKNOWN.
        # We reuse the intended lane cell (router) for accurate attribution.
        dispatched = task.stages[stage]
        lane = self.router.lane_for(stage, task)
        completed_at = _now()
        synthetic = StageResult(
            work_item_id=work_item_id,
            content_hash=content_hash or "",
            run_id=run_id,
            task_id=task_id,
            stage=stage,
            attempt=dispatched.attempt,
            model=ModelId(dispatched.model or ENGINE_MODEL),
            # #138: echo the dispatched effort (persisted by begin_stage) so the abandoned
            # cost-ledger row attributes effort symmetrically with model. None on effort-less
            # (ENGINE-lane / pre-#96) dispatches.
            effort=dispatched.effort,
            status=ResultStatus.FAILURE,
            raw_output=f"Dispatch abandoned (no model call completed): {reason}",
            lane_used=LaneUsed(
                execution_mode=lane.execution_mode,
                provider=lane.provider,
                invocation=f"abandoned: dispatch orphaned, no model call ({reason})",
            ),
            token_usage=TokenUsage(),
            usage_recovered=False,
            error=f"dispatch_abandoned: {reason}",
            completed_at=completed_at,
        )
        abandon_row = self.ledger.record(
            synthetic, duration_s=_elapsed_s(dispatched.started_at)
        )
        cost = abandon_row["cost_usd"]
        cost_metered = bool(abandon_row.get("metered", True))

        # Clear the lease and fold the abandonment into the stage record + task state DIRECTLY
        # (not via apply_result / record — an abandoned dispatch never converges, so none of
        # the retry/salvage/fallback machinery applies). #108: apply the mutation under the
        # per-task lock (a read-modify-write on the FRESH doc) so a concurrent writer can't
        # clobber the transition — the side-effecting reads/computation above (probe, synthetic
        # result, ledger row, lane) already ran outside the lock. #199: commit via
        # commit_task_events so the `dispatch_abandoned` event is appended (first) atomically
        # with the task-doc write (last) — no terminal task with a missing transition event.
        error = f"dispatch_abandoned: {reason}"

        def _abandon(t: Task) -> None:
            t.pending_work_item_id = None
            t.pending_content_hash = None
            t.pending_plan = False  # #288: the plan marker never outlives its lease
            t.pending_fallback_model = None
            d = t.stages[stage]
            d.status = StageStatus.FAILED
            d.completed_at = completed_at
            d.error = error
            d.provider = lane.provider
            d.lane = lane.execution_mode
            d.cost_usd = cost
            d.metered = cost_metered
            t.last_error = error
            t.state = (
                TaskState.CLOSED_INFEASIBLE if disposition == "rejected"
                else TaskState.FAILED
            )
            t.stage_counter += 1

        task = self.store.commit_task_events(
            run_id, task_id, _abandon,
            [{"ts": _now(), "type": "dispatch_abandoned", "run_id": run_id, "task_id": task_id,
              "stage": stage.value, "attempt": dispatched.attempt, "work_item_id": work_item_id,
              "reason": reason, "disposition": disposition,
              "stream_last_grew": stream_last_grew, "forced": force}],
        )
        seq = task.stage_counter
        payload = {
            "work_item_id": work_item_id,
            "stage": stage.value,
            "task_id": task_id,
            "attempt": dispatched.attempt,
            "status": synthetic.status.value,
            "outcome": "dispatch_abandoned",
            "model": synthetic.model,
            "effort": synthetic.effort,  # #151: surface effort alongside model, as the cost ledger does
            "lane_used": synthetic.lane_used.model_dump(),
            "cost_usd": cost,
            "raw_output": synthetic.raw_output,
            "error": synthetic.error,
            "completed_at": completed_at,
        }
        self.store.write_stage_log(task_id, seq, stage.value, payload)
        self.store.write_stage_markdown(task_id, seq, stage.value, render_stage(payload))
        # A rejected abandon writes the SAME durable rejection artifact reject() does (the
        # gate record), so status()/retrospective read the reason back the identical way.
        rejection_reason = None
        if disposition == "rejected":
            rejection_reason = reason
            self.store.write_rejection(
                run_id, task_id,
                {"rejected_by": "abandon", "at": completed_at, "reason": reason,
                 "run_id": run_id, "task_id": task_id},
            )
        # The task doc is already persisted by commit_task_events above; the index/ref-state
        # below are derived artifacts. A FAILED abandon renders the task index HERE. A REJECTED
        # abandon SKIPS this write (#132): _finalize_task_terminal → _surface_rejection
        # immediately re-renders the index from the READ-BACK rejection artifact, so an
        # inline write would be redundant (overwritten with identical content).
        if disposition == "failed":
            self.store.write_task_index(
                task_id, render_task_index(task, rejection_reason=rejection_reason)
            )
        self._set_ref_state(run_id, task_id, task.state)
        # (#199: the `dispatch_abandoned` event is emitted with the task-doc commit above.)
        # Shared out-of-band post-transition run-level effects (#110): the rejection
        # evidence-out (#109 — publishes a note + re-renders the index from the read-back
        # artifact), cascade-block, port release, learnings harvest, the task_failed alert
        # on the FAILED path (#107), and run finalize. Delegated so this path can never drift
        # from reject()'s (each new operator finalize path stays correct by construction).
        self._finalize_task_terminal(run_id, task, disposition=disposition, reason=reason)
        return task

    # --- retry a failed task in its own run (#698) ------------------------------
    def retry_task(
        self,
        run_id: str,
        task_id: str,
        *,
        reason: str,
        retried_by: str | None = None,
        alive: Callable[[int], bool] | None = None,
    ) -> dict:
        """Re-open a FAILED task at the stage that failed, with a fresh retry budget, and free
        the dependents its failure blocked. Returns what changed; the caller then re-runs the
        driver, because nothing is dispatched here.

        The branch, its commits, the worktree and every completed stage are kept (see
        ``reopen_failed_task``). A dependent that another dead task also blocks stays blocked.
        A finalized run goes back to RUNNING, and finalizes again later: the integration gate,
        the retrospective and the ``run_finalized`` alert all run anew. A PAUSED or PARKED run
        stays so, for its own command to release.

        Raises ``ContractError``, having written nothing, when the task is not FAILED, the run
        was retired, a driver still owns the run, or the task's worktree is gone.

        The failed task's document is written LAST, after the run document and the dependents.
        Until then it still reads FAILED, so running the command again after a crash finishes
        the job. States are read from the task documents, since the run's refs are a cache the
        interrupted call may already have moved. The dispatch lock is held throughout, so no
        dispatch sees the half-written state."""
        run = self.store.load_run(run_id)
        if task_id not in {ref.task_id for ref in run.task_refs}:
            raise ContractError(f"task {task_id} is not registered in run {run_id}")
        # Git is read before the lock, so it never makes another dispatch wait.
        head, clean, head_problem = self._worktree_commit(self.store.load_task(run_id, task_id))

        with self.store.with_dispatch_lock(run_id):
            run = self.store.load_run(run_id)
            docs = {ref.task_id: self.store.load_task(run_id, ref.task_id)
                    for ref in run.task_refs}
            states = {tid: doc.state for tid, doc in docs.items()}
            dag = Dag(run.dependency_graph)
            task = docs[task_id]
            if task.state is not TaskState.FAILED:
                hint = ""
                if task.state is TaskState.CASCADE_BLOCKED:
                    blockers = ", ".join(dag.dead_upstream(task_id, states))
                    hint = f"; it is blocked by {blockers}, so retry that instead"
                raise ContractError(
                    f"task {task_id} is not failed (state {task.state.value}){hint}"
                )
            stage = next_stage(task)
            if stage is None:
                raise ContractError(f"task {task_id} has no stage left to retry")
            worktree = task.context.get("worktree")  # unset when INTAKE is what failed
            if worktree and not Path(str(worktree)).is_dir():
                raise ContractError(
                    f"the worktree of task {task_id} is gone; restore it with "
                    f"`git worktree add {worktree} {task.context.get('branch')}`, then retry"
                )
            released, still_blocked = dag.release_on_retry(task_id, states)
            restored = {tid: _state_before_cascade(docs[tid]) for tid in released}
            failed_record = task.stages[stage]
            previous_error = failed_record.error or task.last_error
            previous_state = run.state

            def _reopen_run(r: Run) -> None:
                nonlocal previous_state
                # Checked under the run lock: a driver stamps its claim under it too.
                self._refuse_retry_of_run(r, alive=alive)
                previous_state = r.state
                for ref in r.task_refs:
                    if ref.task_id == task_id:
                        ref.state = TaskState.PENDING
                    elif ref.task_id in restored:
                        ref.state = restored[ref.task_id]
                if r.state in TERMINAL_RUN_STATES:
                    r.state = RunState.RUNNING

            def _run_events(r: Run) -> list[dict]:
                if r.state is previous_state:
                    return []
                return [{"ts": _now(), "type": "run_reopened", "run_id": run_id,
                         "previous_state": previous_state.value, "retried": task_id}]

            run = self.store.commit_run_events(run_id, _reopen_run, _run_events)
            for tid, state in restored.items():

                def _unblock(t: Task, state: TaskState = state) -> None:
                    t.state = state

                docs[tid] = self.store.commit_task_events(
                    run_id, tid, _unblock,
                    [{"ts": _now(), "type": "cascade_unblocked", "run_id": run_id,
                      "task_id": tid, "retried": task_id, "state": state.value}],
                )
            event = {
                "ts": _now(), "type": "task_retried", "run_id": run_id, "task_id": task_id,
                "stage": stage.value, "reason": reason, "retried_by": retried_by,
                "retry": task.retries + 1, "failed_attempt": failed_record.attempt,
                "previous_error": previous_error[:500] if previous_error else None,
                "kept_commit": head, "unblocked": released, "still_blocked": still_blocked,
            }
            if head is None and worktree:
                event["kept_commit_unknown"] = head_problem
            elif head is not None and not clean:
                event["uncommitted_changes"] = True

            def _reopen_task(t: Task) -> None:
                reopen_failed_task(t, anchor=head)

            docs[task_id] = self.store.commit_task_events(
                run_id, task_id, _reopen_task, [event]
            )
        for tid in (task_id, *released):
            self.store.write_task_index(tid, render_task_index(docs[tid]))
        return {
            "task_id": task_id, "stage": stage.value, "retry": docs[task_id].retries,
            "run_state": run.state.value, "unblocked": released, "still_blocked": still_blocked,
        }

    def _refuse_retry_of_run(self, run: Run, *, alive: Callable[[int], bool] | None) -> None:
        """Raise when ``run`` cannot take a retry (#698): it was retired, or a driver owns it.

        A claim on a running process, or on another machine, still counts as owned unless that
        driver logged its own exit. The exit must belong to the claim: the log also holds
        earlier drivers', and a new driver claims the run before it logs its start. A stale
        heartbeat proves nothing, since a loaded machine can delay one."""
        if run.state is RunState.SUPERSEDED:
            raise ContractError(
                f"run {run.run_id} was retired as superseded; retry the work in its successor"
            )
        claim = self.driver_claim(run.run_id, alive=alive, run=run)
        if claim["state"] not in ("live", "foreign_host"):
            return
        log = liveness_from_log(self.store.root, claim, run_id=run.run_id)
        if log["exited"] and _not_before(log["started_at"], claim["claimed_at"]):
            return
        raise ContractError(
            f"run {run.run_id} still has a driver (pid {claim['pid']} on {claim['host']}, "
            f"{claim['state']}); stop it before retrying a task"
        )

    # --- retire a superseded run (#257) ----------------------------------------
    def retire(
        self,
        run_id: str,
        *,
        reason: str,
        retired_by: str,
        superseded_by: str | None = None,
        force: bool = False,
    ) -> Run:
        """Sanctioned finalize for a whole run the human deliberately SUPERSEDED (#257).

        The gap this fills: every other finalize path is built for a different failure
        mode. ``abandon`` requires an outstanding lease (a cleanly-recorded run has none)
        and, on ``--disposition rejected``, publishes a "closed infeasible" note to the
        task source; ``reject`` requires an already-held task and publishes the same note.
        Both are wrong for a superseded run, whose issues are typically LIVE in the
        successor run. ``hold`` only silences the stale alarms — the run stays ``running``
        forever, and "blocked on human" is a lie when no human action is pending. So a
        superseded run could never reach terminal, permanently occupying the monitor's
        "needs you" list, which is exactly the signal that must stay unignorable.

        Run-level, not per-task: transitions EVERY non-terminal task (including
        ``BLOCKED_ON_HUMAN``, which no other path can drive terminal without a rejection
        artifact) to the terminal ``SUPERSEDED`` state, then finalizes the run to
        ``RunState.SUPERSEDED``. Already-terminal tasks are left exactly as they are — a
        task that genuinely COMPLETED or FAILED before the run was retired keeps its own
        honest outcome.

        No lease requirement (the common case is a cleanly-recorded run the human walked
        away from). When a lease IS outstanding, ``force=True`` is required: the operator
        asserting the dispatch is dead. The forced path then follows ``abandon``'s honesty
        (#319) — it clears the lease, marks the in-flight stage FAILED, and records an
        UNMETERED $0 cost-ledger row, because an orphaned provider process may have burned
        real spend before being retired, so the figure must read as UNKNOWN rather than as
        a confident zero. Unlike ``abandon`` there is no stream-liveness probe: retiring is
        a whole-run decision the human has already made out of band, and `force` is the
        explicit assertion the probe would otherwise be second-guessing.

        Per-task effects — enumerated rather than described as "the same as reject", since
        a peer's call chain is invisible in a plan and gets under-copied (the #110 lesson,
        where ``abandon`` shipped missing ``emit_notification`` and ``_surface_rejection``).
        This path deliberately runs a SUBSET of ``_finalize_task_terminal``'s chain:

          RUN — ``_release_ports`` (#5, best-effort: a retired task must not leak its port
                block) and ``_harvest_task_learnings`` (#72: a superseded task may still
                have learned something worth keeping), plus ``write_task_index`` and
                ``_set_ref_state`` so the derived artifacts match the doc.
          SKIP — ``_cascade_from``: a dependent of a superseded task is itself being
                superseded by this very call, and CASCADE_BLOCKED is an execution-failure
                state that would poison the run rollup and the batch circuit breaker.
          SKIP — ``write_rejection`` / ``_surface_rejection`` / the task source's
                ``publish_note``: NO task-source mutation is the defining property of this
                path. The issue is live in the successor run; "closed infeasible" on it
                would be actively wrong.
          SKIP — the ``task_failed`` notification: nothing failed, and re-alerting the
                operator is the opposite of what retiring is for.
          SKIP — ``_maybe_finalize_run``: its rollup is derived and failure-dominated,
                so a retired run containing one FAILED task would finalize FAILED. The
                run state here is DECLARED, and is set once at the end of this method.

        Raises ``ContractError`` if the run is already terminal, or if any task holds an
        outstanding lease and ``force`` is not set."""
        run = self.store.load_run(run_id)
        if run.state in TERMINAL_RUN_STATES:
            raise ContractError(
                f"run {run_id} is already terminal ({run.state.value}); nothing to retire"
            )
        # Load the authoritative task docs (TaskRef.state is an explicit derived cache, and
        # the lease lives on the task doc only).
        tasks = [self.store.load_task(run_id, ref.task_id) for ref in run.task_refs]
        non_terminal = [t for t in tasks if t.state not in TERMINAL_TASK_STATES]
        leased = [t.task_id for t in non_terminal if t.pending_work_item_id is not None]
        if leased and not force:
            raise ContractError(
                f"run {run_id} has {len(leased)} task(s) holding an outstanding dispatch "
                f"({', '.join(sorted(leased))}); a dispatch may still be running. Record "
                "the result, or pass --force if you know the process is dead."
            )
        for task in non_terminal:
            self._supersede_task(
                run_id, task, reason=reason, superseded_by=superseded_by, forced=force
            )
        retired_at = _now()

        def _retire(r: Run) -> None:
            r.state = RunState.SUPERSEDED
            r.superseded_at = retired_at
            r.superseded_by = superseded_by
            r.superseded_reason = reason
            r.retired_by = retired_by

        self.store.update_run(run_id, _retire)
        # The audit trail the operator reads later: why this run stops, who stopped it, and
        # where the work went — so a retired run is an explained stop, not a mystery
        # half-run. Emitted AFTER the run doc is durable, so the event never describes a
        # state that was not written.
        self.store.append_event(
            run_id,
            {"ts": retired_at, "type": "run_superseded", "run_id": run_id,
             "reason": reason, "retired_by": retired_by, "superseded_by": superseded_by,
             "retired_tasks": [t.task_id for t in non_terminal],
             "forced": force, "leased_tasks": sorted(leased)},
        )
        run = self.store.load_run(run_id)
        progress = run.progress()
        # The same "this run is done, stop watching it" ping every other finalize path
        # fires (#55), under its own kind so an operator can tell a retired run from a
        # completed one without parsing the summary.
        self.emit_notification(
            run_id, "run_superseded",
            {"run_id": run_id, "kind": "run_superseded", "state": run.state.value,
             "summary": f"run {run_id} retired as superseded — {len(non_terminal)} task(s) "
                        f"superseded of {progress.total}"
                        + (f", superseded by {superseded_by}" if superseded_by else "")
                        + f": {reason}",
             "reason": reason, "superseded_by": superseded_by, "retired_by": retired_by},
        )
        # A terminal run gets its final cost artifacts on every path (#281: this run's rows
        # only), then the lock sweep — no task can move again, so no writer remains. The
        # run LOG DIR itself is retained: retiring is about state, never cleanup.
        self._write_final_cost_artifacts(run_id, run)
        self.store.sweep_locks()
        return run

    def _supersede_task(
        self, run_id: str, task: Task, *, reason: str, superseded_by: str | None, forced: bool
    ) -> Task:
        """Drive ONE non-terminal task to the terminal ``SUPERSEDED`` state for ``retire``.

        Clearing the lease is unconditional (it is already ``None`` on the common,
        cleanly-recorded task) so a retired task can never be left holding one — including
        ``pending_plan``, whose marker must never outlive its lease (#288)."""
        task_id = task.task_id
        stage = task.current_stage
        work_item_id = task.pending_work_item_id
        error = f"superseded: {reason}"
        completed_at = _now()
        # The stage to charge and fold, or None when there is nothing in flight. A lease
        # WITHOUT a current stage is a corrupt doc: ``abandon`` refuses there because it
        # exists to finalize that one stage, but retire clears the lease and supersedes
        # anyway — refusing would leave the run unretireable, the exact trap this path
        # exists to open. There is simply no stage record to charge.
        in_flight = stage if (work_item_id is not None and stage is not None) else None
        cost: float | None = None
        cost_metered = True
        attempt: int | None = None
        lane = None
        if in_flight is not None:
            dispatched = task.stages[in_flight]
            attempt = dispatched.attempt
            lane = self.router.lane_for(in_flight, task)
            # Same honesty as abandon (#319): no model call COMPLETED, and the orphaned
            # process may have burned real spend, so the row lands UNMETERED
            # (usage_recovered=False) rather than as a confident, metered $0.00.
            synthetic = StageResult(
                work_item_id=work_item_id or "",
                content_hash=task.pending_content_hash or "",
                run_id=run_id,
                task_id=task_id,
                stage=in_flight,
                attempt=dispatched.attempt,
                model=ModelId(dispatched.model or ENGINE_MODEL),
                effort=dispatched.effort,
                status=ResultStatus.FAILURE,
                raw_output=f"Run retired as superseded (no model call completed): {reason}",
                lane_used=LaneUsed(
                    execution_mode=lane.execution_mode,
                    provider=lane.provider,
                    invocation=f"superseded: run retired mid-dispatch ({reason})",
                ),
                token_usage=TokenUsage(),
                usage_recovered=False,
                error=error,
                completed_at=completed_at,
            )
            row = self.ledger.record(synthetic, duration_s=_elapsed_s(dispatched.started_at))
            cost = row["cost_usd"]
            cost_metered = bool(row.get("metered", True))

        def _supersede(t: Task) -> None:
            t.pending_work_item_id = None
            t.pending_content_hash = None
            t.pending_plan = False  # #288: the plan marker never outlives its lease
            t.pending_fallback_model = None
            if in_flight is not None and lane is not None:
                d = t.stages[in_flight]
                d.status = StageStatus.FAILED
                d.completed_at = completed_at
                d.error = error
                d.provider = lane.provider
                d.lane = lane.execution_mode
                d.cost_usd = cost
                d.metered = cost_metered
                t.last_error = error
                t.stage_counter += 1
            t.state = TaskState.SUPERSEDED

        task = self.store.commit_task_events(
            run_id, task_id, _supersede,
            [{"ts": completed_at, "type": "task_superseded", "run_id": run_id,
              "task_id": task_id, "reason": reason, "superseded_by": superseded_by,
              "stage": stage.value if stage else None, "attempt": attempt,
              "work_item_id": work_item_id, "forced": forced}],
        )
        if in_flight is not None:
            seq = task.stage_counter
            payload = {
                "work_item_id": work_item_id,
                "stage": in_flight.value,
                "task_id": task_id,
                "attempt": attempt,
                "status": ResultStatus.FAILURE.value,
                "outcome": "superseded",
                "model": task.stages[in_flight].model,
                "effort": task.stages[in_flight].effort,
                "cost_usd": cost,
                "error": error,
                "completed_at": completed_at,
            }
            self.store.write_stage_log(task_id, seq, in_flight.value, payload)
            self.store.write_stage_markdown(task_id, seq, in_flight.value, render_stage(payload))
        # Derived artifacts, matching the now-durable doc. No rejection_reason is passed:
        # a superseded task has no rejection artifact and must not render as one.
        self.store.write_task_index(task_id, render_task_index(task))
        self._set_ref_state(run_id, task_id, TaskState.SUPERSEDED)
        self._release_ports(run_id, task)
        self._harvest_task_learnings(run_id, task)
        self._harvest_process_retrospective(run_id, task)
        return task
    # --- task spec snapshot refresh (#271) -------------------------------------
    def refresh_spec(
        self, run_id: str, task_id: str, *, force: bool = False, check_only: bool = False
    ) -> dict:
        """Re-read ``task_id``'s spec from the task source onto its Task doc (#271).

        A task's ``title``/``body`` are snapshotted ONCE, at ``add_task``, and every stage
        prompt for the rest of the run renders from that copy. The snapshot is deliberate —
        it is what makes a run reproducible and stage prompts byte-stable — but until now
        there was no sanctioned way to MOVE it: editing the upstream issue mid-run was
        silently a no-op, so the workarounds were rebuilding the run (discarding its
        history) or hand-patching the status JSON behind the engine's back (no event, no
        lock, no audit). This is that operation, guarded and evented.

        Deliberately NOT automatic: the engine never re-resolves the spec per stage. A
        refresh is an operator decision, recorded as one.

        Returns a JSON-safe report: ``{"task_id", "changed", "applied", "check_only",
        "leased_dispatch", "spec_captured_at", "spec_source_updated_at", "diff"}`` where
        ``diff`` is ``spec_refresh.diff_summary``'s block.

        ``check_only=True`` is a read-only dry run — resolve, diff, report, write nothing
        (no doc mutation, no event), so an operator can see what a refresh WOULD change
        before taking it.

        Guards (all ``ContractError``, modeled on :meth:`abandon`):

        - the task is terminal — no further stage will render a prompt, so a refresh would
          only rewrite the audit trail of what actually ran;
        - the task holds an outstanding dispatch lease (``pending_work_item_id``): that
          stage's prompt was ALREADY rendered from the old copy, so a refresh cannot reach
          it and would leave the in-flight stage's spec and the doc's spec disagreeing —
          exactly the #256 failure (a SCOPE plan contradicting its own task's spec).
          ``force=True`` overrides this one, for the operator who knows the leased stage's
          output will be discarded anyway; the override is stamped ``leased_dispatch`` on
          the event rather than being silent.

        A task whose claims were guessed from its issue text (``scope_files_inferred``, #428)
        and has not yet been admitted by the contention gate re-guesses them from the new
        text and events ``file_claims_inferred`` again; a task already holding its claim
        keeps it.

        Whether or not anything changed, a SUCCESSFUL (non-dry-run) refresh emits
        ``task_spec_refreshed`` — a no-op refresh is a receipt that the snapshot was
        verified against the source, and "verified identical" must not read like "never
        looked" (the #322 convention).
        """
        task = self.store.load_task(run_id, task_id)
        if task.state in TERMINAL_TASK_STATES:
            raise ContractError(
                f"task {task_id} is terminal ({task.state.value}); refusing to refresh its "
                "spec — no further stage will render a prompt from it"
            )
        leased = task.pending_work_item_id is not None
        if leased and not force and not check_only:
            raise ContractError(
                f"task {task_id} holds an outstanding dispatch ({task.pending_work_item_id} "
                f"on stage {task.current_stage.value if task.current_stage else '?'}) whose "
                "prompt was already rendered from the current snapshot — a refresh cannot "
                "reach it. Wait for the stage to land, or pass --force to refresh anyway "
                "(the in-flight stage keeps the old spec)."
            )
        # Resolve OUTSIDE the task lock: this is the network/subprocess call, and the
        # comparison below is pure. A source failure (unreachable, closed-issue refusal)
        # propagates to the caller unchanged — a refresh that could not read the source
        # must fail loudly, never quietly leave the snapshot in place.
        spec = self.project.task_source.resolve(task_id)
        diff = spec_diff_summary(task.title, task.body, spec.title, spec.body)
        source_updated_at = getattr(spec, "updated_at", None)
        report = {
            "task_id": task_id,
            "changed": diff["changed"],
            "applied": False,
            "check_only": check_only,
            "leased_dispatch": leased,
            "spec_captured_at": task.spec_captured_at,
            "spec_source_updated_at": source_updated_at,
            "diff": diff,
        }
        if check_only:
            return report

        refreshed_at = _now()
        new_title, new_body = spec.title, spec.body
        # Read outside the task lock, like the source call above: this runs project code.
        fresh_inference = (
            self._infer_claims(new_title, new_body) if task.scope_files_inferred else None
        )
        new_fingerprint = diff["new_fingerprint"]
        # The diff/guards above ran on a PRE-LOCK read, and the source round-trip between
        # them and the write is long enough for a scheduler tick to dispatch this very task.
        # Both are therefore re-decided inside the mutator against the doc actually being
        # overwritten, and ``applied_diff`` (not the pre-lock one) is what the event reports.
        applied_diff = diff
        reinferred: _InferredClaims | None = None
        keep_open_label: str | None = None

        def _refresh(t: Task) -> None:
            nonlocal applied_diff, reinferred, keep_open_label
            # Re-validate under the lock (#311's shape): raising here aborts the transaction
            # before any event append or doc write, so a refused refresh leaves no trace but
            # the caller's error — same outcome as the pre-check, just race-free.
            if t.state in TERMINAL_TASK_STATES:
                raise ContractError(
                    f"task {task_id} became terminal ({t.state.value}) while its spec was "
                    "being re-read; refusing to refresh"
                )
            if t.pending_work_item_id is not None and not force:
                raise ContractError(
                    f"task {task_id} was dispatched ({t.pending_work_item_id}) while its "
                    "spec was being re-read — that prompt is already rendered from the "
                    "current snapshot. Re-run once it lands, or pass --force."
                )
            applied_diff = spec_diff_summary(t.title, t.body, new_title, new_body)
            t.title = new_title
            t.body = new_body
            t.labels = [str(label) for label in (getattr(spec, "labels", None) or [])]
            # #613: a keep-open label added since registration counts from here on. Only ever
            # on: removing the label does not reopen the question, and a person's explicit
            # choice is not the label's to overrule.
            if not t.keep_issue_open and not t.keep_issue_open_pinned:
                keep_open_label = self._keep_open_label(t.labels)
                if keep_open_label is not None:
                    t.keep_issue_open = True
            t.spec_fingerprint = new_fingerprint
            t.spec_source_updated_at = source_updated_at
            # ``spec_captured_at`` moves too: it dates the copy the prompts render from,
            # and after this write that copy is THIS read. ``spec_refreshed_at`` is what
            # distinguishes a refreshed snapshot from an original add_task capture.
            t.spec_captured_at = refreshed_at
            t.spec_refreshed_at = refreshed_at
            # #428: claims GUESSED from the old text follow the new text, but only until
            # the gate has admitted the task — a held claim never changes, so a refresh can
            # neither hand back a path mid-task nor grab one another task is waiting for.
            if fresh_inference is not None and t.file_claim_acquired_at is None:
                reinferred = fresh_inference
                t.scope_files = list(reinferred.declaration.claims)
                t.scope_file_modes = dict(reinferred.declaration.modes)

        # #199 pattern: commit the doc mutation and its audit event as one unit under the
        # per-task lock, so a refreshed snapshot can never exist without its event. The
        # event is built from the MUTATED task (callable form) so its lease/stage fields
        # describe the state the refresh actually landed on.
        self.store.commit_task_events(
            run_id, task_id, _refresh,
            lambda t: [{
                "ts": refreshed_at, "type": "task_spec_refreshed", "run_id": run_id,
                "task_id": task_id, "changed": bool(applied_diff["changed"]),
                "leased_dispatch": t.pending_work_item_id is not None,
                "forced": bool(force and t.pending_work_item_id is not None),
                "stage": t.current_stage.value if t.current_stage else None,
                "source_updated_at": source_updated_at,
                "diff": applied_diff,
            }] + (
                _claims_inferred_events(run_id, task_id, reinferred, ts=refreshed_at)
                if reinferred is not None else []
            ) + (
                [_keep_issue_open_event(run_id, task_id, keep_open_label, ts=refreshed_at)]
                if keep_open_label is not None else []
            ),
        )
        report["applied"] = True
        report["changed"] = applied_diff["changed"]
        report["diff"] = applied_diff
        report["spec_captured_at"] = refreshed_at
        return report

    def spec_staleness(self, run_id: str, task_id: str, *, task: Task | None = None) -> dict:
        """Has ``task_id``'s upstream spec diverged from the snapshot the run renders from?

        The read-only sensor behind ``status --check-spec`` (#271). Resolves the task source
        and compares CONTENT fingerprints — not the source's ``updated_at``, which moves for
        edits that never touch title or body (a label, a comment) and which some sources
        cannot report at all.

        Never raises: a source that is unreachable, rate-limited, or refuses the issue (the
        GitHub source refuses a CLOSED one) returns ``{"spec_check_error": ...}`` so one
        unreachable task cannot take down a whole run's status dump. A task whose doc predates
        #271 has no stored fingerprint; its verdict is computed from the stored title/body
        directly, so it still gets a real answer rather than "unknown".
        """
        t = task if task is not None else self.store.load_task(run_id, task_id)
        out: dict = {
            "spec_captured_at": t.spec_captured_at,
            "spec_refreshed_at": t.spec_refreshed_at,
        }
        try:
            spec = self.project.task_source.resolve(task_id)
        except Exception as exc:  # noqa: BLE001 — a probe must degrade, never break status
            out["spec_stale"] = None
            out["spec_check_error"] = f"{type(exc).__name__}: {exc}"
            out["spec_source_updated_at"] = t.spec_source_updated_at
            return out
        # Prefer the stored fingerprint (it is what the snapshot was taken as), but fall back
        # to hashing the stored title/body for a pre-#271 doc — same answer, one extra hash.
        stored = t.spec_fingerprint or spec_fingerprint(t.title, t.body)
        current = spec_fingerprint(spec.title, spec.body)
        out["spec_stale"] = stored != current
        out["spec_source_updated_at"] = getattr(spec, "updated_at", None)
        if stored != current:
            out["spec_diff"] = spec_diff_summary(t.title, t.body, spec.title, spec.body)
        return out

    # --- driver claim / orphaned-lease reclaim (#313) --------------------------
    def driver_claim(
        self, run_id: str, *, alive: Callable[[int], bool] | None = None, run: Run | None = None
    ) -> dict:
        """Classify the run's recorded driver claim (#313). Read-only.

        Returns ``{"state", "host", "pid", "claimed_at", "reclaimable"}`` where ``state``
        is one of:

        - ``unclaimed`` — no driver ever stamped this run (e.g. it is being driven
          task-by-task through the CLI supervisor, whose background invocations hold real
          leases). NOT reclaimable: a lease with no known owner may still be live.
        - ``mine`` — the claim is this very process. Reclaimable: ``Scheduler.run``
          dispatches SYNCHRONOUSLY, so a lease this process left behind belongs to a tick
          that already returned/raised — nothing is still running against it.
        - ``dead`` — same host, and the pid is gone. Reclaimable: this is the killed-driver
          case the whole mechanism exists for.
        - ``live`` — same host, pid still running. NOT reclaimable — stealing a live
          driver's lease would double-dispatch the same stage.
        - ``foreign_host`` — claimed from another machine, where a local pid check means
          nothing. NOT reclaimable (fails safe). Decided by ``host_identity``, not the raw
          hostname, which macOS changes with the network (#602).

        ``alive`` injects the pid-liveness sensor (tests pass a stub); it defaults to a
        signal-0 probe that fails safe by reporting "alive" for anything it cannot answer.
        ``run`` lets a caller that already holds the run doc (``status``) skip re-loading it.
        """
        probe = alive or _pid_alive
        driver = (run if run is not None else self.store.load_run(run_id)).driver
        if driver is None:
            return {"state": "unclaimed", "host": None, "pid": None, "claimed_at": None,
                    "reclaimable": False}
        out = {"host": driver.host, "pid": driver.pid, "claimed_at": driver.claimed_at}
        if not is_this_machine(driver.host, driver.host_id):
            return {**out, "state": "foreign_host", "reclaimable": False}
        if driver.pid == os.getpid():
            return {**out, "state": "mine", "reclaimable": True}
        if probe(driver.pid):
            return {**out, "state": "live", "reclaimable": False}
        return {**out, "state": "dead", "reclaimable": True}

    def driver_liveness(
        self,
        run_id: str,
        *,
        alive: Callable[[int], bool] | None = None,
        run: Run | None = None,
    ) -> dict:
        """The driver claim (#313) PLUS what its own log says it was doing (#323).

        ``driver_claim`` answers "does that pid still exist"; a pid that exists says
        nothing about a loop that stopped looping, and a claim alone could not distinguish
        a driver sleeping out a capacity stall from a dead one. Merging in
        ``runs/<run>/driver.jsonl`` adds the last heartbeat, its age, the state it named,
        and whether the driver recorded an exit — so ``status`` shows a dead driver as
        visibly different from a working one.

        Reported by ``status`` as its ``driver`` block. The CLAIM's own fields
        (``state``/``reclaimable``) pass through unchanged: lease reclaim safety is decided
        by the pid probe, never by a heartbeat.
        """
        claim = self.driver_claim(run_id, alive=alive, run=run)
        return liveness_from_log(self.store.root, claim, run_id=run_id)

    def claim_run_driver(
        self, run_id: str, *, alive: Callable[[int], bool] | None = None
    ) -> dict:
        """Stamp THIS process as the run's driver (#313), unless a live foreign driver
        already holds it — in which case the existing claim is left untouched and returned.

        Persisted on the Run doc (not engine memory) because its whole purpose is to
        survive the process that wrote it: the NEXT driver reads it back to tell its own
        crashed leases from a live driver's (#206's persistence rule, for the same reason).
        The claim is never cleared on exit — a stale claim is the evidence, not litter.
        Returns the resulting claim classification.
        """
        current = self.driver_claim(run_id, alive=alive)
        if current["state"] == "live":
            return current  # someone else is driving; do not overwrite their ownership
        claimed_at = _now()
        pid, host = os.getpid(), socket.gethostname()

        def _claim(run: Run) -> None:
            run.driver = RunDriver(
                host=host, host_id=machine_id(), pid=pid, claimed_at=claimed_at
            )

        self.store.update_run(run_id, _claim)
        self.store.append_event(
            run_id,
            {"ts": claimed_at, "type": "driver_claimed", "run_id": run_id, "host": host,
             "pid": pid, "previous": current["state"], "previous_pid": current["pid"]},
        )
        return {"state": "mine", "host": host, "pid": pid, "claimed_at": claimed_at,
                "reclaimable": True}

    def reclaim_orphaned_dispatches(
        self, run_id: str, *, alive: Callable[[int], bool] | None = None
    ) -> dict:
        """Free the dispatch leases a KILLED driver left behind, so the run can continue
        at the SAME attempt (#313) — called at ``Scheduler.run`` startup.

        A driver killed mid-dispatch (Ctrl-C on the foreground ``run-headless``, a reboot)
        leaves each in-flight task RUNNING with ``pending_work_item_id`` set. Every normal
        path correctly refuses to step over that lease, so ``dispatchable()`` excluded the
        task and the next ``Scheduler.run`` had nothing to do and exited looking like a
        clean no-op. This is the third sanctioned lease-clearing path, alongside ``record``
        (the result arrived) and ``abandon`` (give up, terminally) — the one that RESUMES.

        Clearing the lease while leaving the stage record ``RUNNING`` is what makes the
        re-dispatch free: ``next_work`` derives the attempt from the persisted stage status
        (RUNNING -> re-dispatch the SAME attempt, and reset the worktree to the last
        successful checkpoint), so recovery costs no retry budget — unlike the
        hand-crafted ``timeout`` StageResult that was the only prior recovery.

        SAFETY — same-owner only. Nothing is reclaimed unless ``driver_claim`` says the
        recorded claim is ours or provably dead on this host; an unclaimed run, a live
        driver, or a foreign-host claim reclaims NOTHING (the caller reports that loudly
        instead). Stealing a live dispatch's lease would double-dispatch the stage.

        Never silent: each reclaim appends a ``dispatch_reclaimed`` event naming the
        retired ``work_item_id`` — the audit counterpart of ``lease_superseded``, so the
        #175 dispatch/record balance still closes out every ``stage_dispatched``. The
        task-doc mutation and its event commit together under the per-task lock (#199).

        Returns ``{"driver", "reclaimed", "skipped"}``: the claim classification, the
        per-task reclaim records, and any leased task that could not be reclaimed (a lease
        with no current stage is a corrupt doc — left for ``abandon``).
        """
        claim = self.driver_claim(run_id, alive=alive)
        reclaimed: list[dict] = []
        skipped: list[dict] = []
        if not claim["reclaimable"]:
            return {"driver": claim, "reclaimed": reclaimed, "skipped": skipped}
        run = self.store.load_run(run_id)
        for ref in run.task_refs:
            if ref.state in TERMINAL_TASK_STATES:
                continue
            task = self.store.load_task(run_id, ref.task_id)
            if task.pending_work_item_id is None:
                continue
            stage = task.current_stage
            if stage is None or stage not in task.stages:
                skipped.append({"task_id": ref.task_id, "reason": "no_current_stage",
                                "work_item_id": task.pending_work_item_id})
                continue
            work_item_id = task.pending_work_item_id
            attempt = task.stages[stage].attempt

            def _release(t: Task) -> None:
                t.pending_work_item_id = None
                t.pending_content_hash = None
                # #288: the panel-plan marker describes the dispatch that just died, so it
                # must not outlive its lease. `pending_fallback_model` is deliberately NOT
                # touched: it is consumed INTO a dispatch, so it is already None here, and
                # clearing it blindly could discard a fallback queued for the next one.
                t.pending_plan = False
                # The stage record stays RUNNING on purpose — that is what makes
                # next_work re-dispatch the SAME attempt from the last checkpoint.

            self.store.commit_task_events(
                run_id, ref.task_id, _release,
                [{"ts": _now(), "type": "dispatch_reclaimed", "severity": "warning",
                  "run_id": run_id, "task_id": ref.task_id, "stage": stage.value,
                  "attempt": attempt, "work_item_id": work_item_id,
                  "driver_state": claim["state"], "driver_pid": claim["pid"],
                  "reason": "driver died mid-dispatch; lease released for re-dispatch at "
                            "the same attempt"}],
            )
            reclaimed.append({"task_id": ref.task_id, "stage": stage.value,
                              "attempt": attempt, "work_item_id": work_item_id})
        return {"driver": claim, "reclaimed": reclaimed, "skipped": skipped}

    # --- resume / status ------------------------------------------------------
    def resume(self, run_id: str) -> dict:
        run = self.store.load_run(run_id)
        out = {}
        for ref in run.task_refs:
            task = self.store.load_task(run_id, ref.task_id)
            rp = resume_point(task)
            out[ref.task_id] = rp.value if rp else None
        return out

    def retrospective(self, run_id: str) -> dict:
        """Structured retrospective over the run's durable artifacts. Emitted for every
        finalized run (see ``_emit_retrospective``), so this is reached by clean and
        rejection-only runs too — not just failures."""
        run = self.store.load_run(run_id)
        tasks = [self.store.load_task(run_id, ref.task_id) for ref in run.task_refs]
        events = self.store.read_events(run_id)
        stage_logs = {t.task_id: self.store.read_stage_logs(t.task_id) for t in tasks}
        # #67: annotate any deliberately-closed (CLOSED_INFEASIBLE) tasks with the reason
        # read BACK from the durable rejection artifact, so a mixed failure+rejection run's
        # retrospective separates human closes from execution failures instead of ignoring
        # them. A rejection-only run (COMPLETED_WITH_REJECTIONS) now reaches here too, and
        # this is the section that keeps its retrospective from reading "no failures".
        rejections = {}
        for t in tasks:
            if t.state is TaskState.CLOSED_INFEASIBLE:
                record = self.store.load_rejection(run_id, t.task_id) or {}
                rejections[t.task_id] = {"title": t.title, "reason": record.get("reason")}
        return build_retrospective(run, tasks, events, stage_logs, rejections=rejections)

    @staticmethod
    def _slot_wait(
        task: Task, slot_events: Mapping[str, dict], driver: Mapping[str, object],
        age_s: float | None, *, now: datetime,
    ) -> tuple[dict | None, float | None]:
        """``task``'s wait for a machine test slot (#593) and its idle seconds for staleness.

        The wait is None unless the newest slot event opened one for the dispatch the task is
        on now: a killed driver never closes its wait, and the re-dispatch must not inherit it.
        ``waiter_gone`` marks a wait whose process died before the lease was reclaimed. Idle
        time is ``age_s``, counted from the slot's acquisition when that came later."""
        ev = slot_events.get(task.task_id)
        if (
            ev is None
            or task.pending_work_item_id is None
            or ev.get("work_item_id") != task.pending_work_item_id
        ):
            return None, age_s
        if ev["type"] == EV_WAIT_STARTED:
            # A per-task CLI run has no driver claim, so there the waiting pid itself answers.
            pid = ev.get("pid")
            gone = (
                isinstance(pid, int) and not _pid_alive(pid)
                if driver.get("state") == "unclaimed" else driver.get("alive") is False
            )
            return {"since": ev.get("ts"), "command": ev.get("command"),
                    "holder": ev.get("holder"), "waiter_gone": gone}, age_s
        try:
            held_s = max(0.0, (now - datetime.fromisoformat(str(ev.get("ts")))).total_seconds())
        except (ValueError, TypeError):
            return None, age_s
        return None, held_s if age_s is None else min(age_s, held_s)

    def status(
        self,
        run_id: str,
        *,
        stale_after_s: int = 1800,
        include_activity: bool = False,
        check_spec: bool = False,
    ) -> dict:
        """Poll a run. ``check_spec`` (#271, opt-in like ``include_activity``) additionally
        resolves each non-terminal task's spec from the task source and flags one whose
        upstream has diverged from the snapshot its prompts render from. Default-off because
        it costs one source round-trip per task — the cheap poll path stays offline and its
        output byte-for-byte unchanged.

        ``stale`` means no doc update for ``stale_after_s``, except for a task waiting at the
        same-file gate (#696): that one is flagged only when a blocker is hung
        (``_healthy_file_waits``) or the run's driver is dead."""
        run = self.store.load_run(run_id)
        progress = run.progress()
        now = datetime.now(UTC)
        # ONE events.jsonl read shared by the test-slot waits, the lease audit and the panel
        # block (#285) — the same discipline as the single ledger read below; status() is the
        # cheap poll path.
        events = self.store.read_events(run_id)
        slot_events = latest_slot_events(events)
        driver = self.driver_liveness(run_id, run=run)
        tasks = {}
        file_waits: dict[str, list[str]] = {}
        for ref in run.task_refs:
            task = self.store.load_task(run_id, ref.task_id)
            # Liveness: how long since this task last moved. A non-terminal task that
            # hasn't updated past the threshold is flagged STALE — the caller's cheap
            # stall signal (the old monitor's dead-process/no-progress checks had no
            # counterpart; nothing said a run was dead until a human went digging).
            age_s: float | None = None
            try:
                age_s = max(0.0, (now - datetime.fromisoformat(task.updated_at)).total_seconds())
            except (ValueError, TypeError):
                age_s = None
            # #593: the suite's own time is what may go stale, so a wait for a test slot (which
            # can be long, and during which the task doc does not change) is left out of it.
            slot_wait, idle_s = self._slot_wait(task, slot_events, driver, age_s, now=now)
            waiting_for_slot = slot_wait is not None and not slot_wait["waiter_gone"]
            task_status: dict = {
                "state": task.state.value,
                "current_stage": task.current_stage.value if task.current_stage else None,
                "stages": {s.value: r.status.value for s, r in task.stages.items()},
                "pr_url": task.pr_url,
                "seconds_since_update": round(age_s, 1) if age_s is not None else None,
                "stale": bool(
                    idle_s is not None
                    and idle_s > stale_after_s
                    and not waiting_for_slot
                    and task.state not in TERMINAL_TASK_STATES
                    and task.state is not TaskState.BLOCKED_ON_HUMAN
                    and run.state is not RunState.PARKED
                ),
            }
            if slot_wait is not None:
                task_status["test_slot_wait"] = slot_wait
            # #558: which tests TEST actually ran, so a green on an impacted subset never
            # reads as a full-suite green. Present only once a TEST result recorded a scope.
            test_rec = task.stages.get(Stage.TEST)
            test_out = (test_rec.output if test_rec is not None else None) or {}
            if test_out.get("test_scope"):
                task_status["test_scope"] = test_out["test_scope"]
                task_status["tests_selected"] = test_out.get("tests_selected")
            # #541: REVIEW's verdict on the tests, with how many mutations back it, so a pass
            # nobody proved is visible without opening the stage log.
            review_rec = task.stages.get(Stage.REVIEW)
            review_out = (review_rec.output if review_rec is not None else None) or {}
            if "tests_meaningful" in review_out:
                task_status["tests_meaningful"] = review_out["tests_meaningful"]
                task_status["proving_mutations"] = proving_mutation_count(review_out)
                # #614: and how many survived, split by whether one opened a fix cycle.
                survivors = surviving_mutant_disposition(review_out)
                task_status["surviving_mutations"] = (
                    len(survivors.blocking) + len(survivors.noted)
                )
                task_status["blocking_mutations"] = len(survivors.blocking)
                task_status["not_checked_mutations"] = len(survivors.not_checked)
            if task.quality_tier is not None:
                task_status.update({
                    "agent_role": task.agent_role,
                    "quality_tier": task.quality_tier.value,
                    "implementation_budget": (
                        task.implementation_budget.value
                        if task.implementation_budget is not None else None
                    ),
                })
            # #624: a raised REVIEW limit (pinned, or after a timeout) is visible in status.
            if task.review_budget is not None:
                task_status["review_budget"] = task.review_budget.value
            if task.decomposition_children:
                task_status["decomposition"] = {
                    "mapping": task.decomposition_mapping,
                    "children": task.decomposition_children,
                }
            # #377: a task held at the file-contention gate is idle for a REASON. Without
            # this the only symptom is a non-terminal task that never moves, which reads as
            # a stall; the blocker and the contended files say what it is actually waiting
            # for. ``scope_files`` rides along on a claim holder too, so the other half of
            # the picture (who owns what) is answerable from the same document.
            if task.file_contention_deferred_on and task.state not in TERMINAL_TASK_STATES:
                task_status["file_contention"] = {
                    "blocked_by": list(task.file_contention_deferred_on),
                    "files": list(task.scope_files),
                    # #426: the mode is half the answer to "why is this one waiting" — an
                    # append-only waiter is being held by a rewriter, not by another appender.
                    "modes": _claim_modes(task, task.scope_files),
                }
                # A leased task is past the gate, whatever its last recorded wait says.
                if task.pending_work_item_id is None:
                    file_waits[ref.task_id] = list(task.file_contention_deferred_on)
            elif task.scope_files and task.file_claim_acquired_at is not None:
                task_status["file_claim"] = {
                    "acquired_at": task.file_claim_acquired_at,
                    "files": list(task.scope_files),
                    "modes": _claim_modes(task, task.scope_files),
                }
            # #428: a claim guessed from the issue text says so, so an operator can tell it
            # from a SCOPE declaration. Added only when true, leaving a declared claim's
            # block exactly as it was.
            for block in ("file_contention", "file_claim"):
                if task.scope_files_inferred and block in task_status:
                    task_status[block]["inferred"] = True
            # A human-closed-infeasible task surfaces WHY it was closed — read back from the
            # durable rejection artifact (#52), so status output is self-explanatory.
            if task.state is TaskState.CLOSED_INFEASIBLE:
                record = self.store.load_rejection(run_id, ref.task_id)
                if record:
                    task_status["rejection_reason"] = record.get("reason")
            # In-flight activity (#66, opt-in): for a non-terminal task whose current stage has
            # a live provider stream (headless/codex lanes tee it), attach a LEAN snapshot —
            # what the model is doing + when its stream last grew. Default-off so existing
            # callers and the cheap cost-poll path are byte-for-byte unchanged; the tail (raw
            # lines) is deliberately NOT attached here to keep the status JSON small.
            # Only while a dispatch is leased (#538): between stages ``current_stage`` still
            # names the stage that FINISHED, so its old stream would read as a stalled one.
            if (
                include_activity
                and task.pending_work_item_id is not None
                and task.current_stage is not None
                and task.state not in TERMINAL_TASK_STATES
            ):
                snap = probe_current_stream(
                    self.store.root, ref.task_id, task.current_stage.value, tail_lines=0
                )
                if snap is not None:  # a provider stream exists (headless/codex lane)
                    last_at = snap.get("last_event_at")
                    task_status["activity"] = {
                        "current_activity": snap.get("current_activity"),
                        "events_seen": snap.get("events_seen"),
                        "last_event_at": last_at,
                        "seconds_since_event": (
                            round(max(0.0, time.time() - last_at), 1)
                            if isinstance(last_at, (int, float))
                            else None
                        ),
                    }
            # Spec staleness (#271, opt-in): does the upstream issue still say what this
            # task's snapshotted prompt says? Divergence used to be entirely invisible —
            # an amended issue reached nothing and nothing said so. Only for a task that
            # still has stages to render (a terminal task's snapshot is history, not
            # input), and never fatal: an unreachable source attaches spec_check_error.
            if check_spec and task.state not in TERMINAL_TASK_STATES:
                task_status["spec"] = self.spec_staleness(run_id, ref.task_id, task=task)
            tasks[ref.task_id] = task_status
        # #696: after the loop, because a wait is judged by its blockers' blocks. An unclaimed
        # run (driven task by task through the CLI) has no driver to be dead, and a foreign
        # host's is unknowable (``alive`` None); there the blockers alone decide.
        driver = self.driver_liveness(run_id, run=run)
        if driver["state"] == "unclaimed" or driver["alive"] is not False:
            for tid in _healthy_file_waits(file_waits, tasks, stale_after_s=stale_after_s):
                tasks[tid]["stale"] = False
        # One ledger read shared by the summary, the audit, and the cost-summary.md
        # refresh (status() used to read the ledger twice) — filtered to THIS run's rows
        # (#281 defense in depth), so a shared/legacy ledger can't inflate the report.
        rows = self.run_rows(run_id)
        summary = self.ledger.summary(rows=rows)
        budget = self._budget_status(run, rows)  # #34: None unless a budget is set
        self.store.write_run_artifact(
            "cost-summary.md", render_cost_summary(run_id, summary, budget=budget)
        )
        # cost-report.md (the richer per-stage/-task + session-reuse breakdown) is NOT
        # written here: status() is the cheap poll path and analysis() re-scans the whole
        # ledger. It is produced at run finalize and on demand via the `cost-report` CLI.
        # A poll of an already-terminal run just recreated a cost-artifact lock; sweep it
        # (safe only because the run is terminal — a mid-run poll leaves live locks alone).
        if run.state in TERMINAL_RUN_STATES:
            self.store.sweep_locks()
        return {
            "run_id": run_id,
            "run_state": run.state.value,
            "progress": progress.model_dump(),
            "tasks": tasks,
            "cost": summary,
            "budget": budget,  # #34: metered spend vs. budget (None when no budget set)
            # #259: a clean interactive handoff is run-level, not a stale task or a
            # human decision. The block is present only for the active park episode.
            "supervisor_parked": (
                {
                    "at": run.supervisor_parked_at,
                    "reason": run.supervisor_park_reason,
                    "resume_command": run.supervisor_resume_command,
                    "context": run.supervisor_context,
                }
                if run.state is RunState.PARKED
                else None
            ),
            # #313/#323: who is driving this run's scheduler loop, whether that process is
            # still alive, and what its own log says it was last doing (last heartbeat +
            # age + state) — so "the model went quiet", "the driver is sleeping out a
            # capacity stall", and "nobody is driving this run any more" are all
            # distinguishable from a poll (watch renders the difference).
            # #257: why a SUPERSEDED run stops, read off the Run doc (None on every other
            # run). Without it a retired run is a terminal mystery from a poll — the
            # explanation would live only in events.jsonl.
            "superseded": (
                {"reason": run.superseded_reason, "superseded_by": run.superseded_by,
                 "retired_by": run.retired_by, "at": run.superseded_at}
                if run.state is RunState.SUPERSEDED else None
            ),
            "driver": driver,
            "lane_audit": self.lane_audit(run_id, rows=rows),
            # #175: dispatch/record balance — flags orphaned leases (the #142 failure mode)
            # automatically at every poll / batch completion instead of by hand-count.
            "events_audit": self.events_audit(run_id, events=events),
            # #268/#285/#288: what the review panels had to cap or give up on — and whether a
            # requested panel ran at all — so a degraded review is visible from a poll
            # instead of only inside a stage log.
            "review_panel": self.review_panel_audit(run_id, events=events),
            # #357: a completion note that never reached a human — and the unfiled review
            # findings it was carrying, which have no other channel — so such a run does not
            # read as clean from a poll.
            "completion_notes": self.completion_notes_audit(run_id, events=events),
            # #380: best-effort engine self-improvement filing must not break finalization,
            # but its failures still need a human-facing surface rather than being recoverable
            # only by grepping events.jsonl.
            "meta_proposals": self.meta_proposals_audit(run_id, events=events),
        }

    def meta_proposals_audit(
        self, run_id: str, *, events: list[dict] | None = None
    ) -> dict:
        """What the meta-authoring seam reported for a run, and what it could not.

        A later success for the same proposal clears its earlier failure, while repeated
        failures are counted in ``attempts``. Detection-level failures have no cluster key,
        so they share the explicit ``detection`` bucket. Alongside the filing count, the
        quiet outcomes are counted too (#406): ``updated`` (new evidence commented onto the
        tracked issue), ``refiled`` (recurred after that issue closed), ``skipped``
        (already filed, nothing newer) and ``withheld`` (held under the recurrence floor).
        Without those, a run that suppressed evidence and a run with nothing to say both
        rendered as ``filed: 0``. Derived from the same events read as the other status
        audits; status remains an offline poll with no tracker round trip.
        """
        events = self.store.read_events(run_id) if events is None else events
        failures: dict[str, dict] = {}
        counts = {"filed": 0, "updated": 0, "refiled": 0, "skipped": 0, "withheld": 0}
        outcomes = {
            "meta_proposal_filed": "filed",
            "meta_proposal_updated": "updated",
            "meta_proposal_refiled": "refiled",
            "meta_proposal_skipped": "skipped",
            "meta_proposal_withheld": "withheld",
        }
        for ev in events:
            kind = ev.get("type")
            key = str(ev.get("key") or "detection")
            if kind == "meta_proposal_failed":
                prior = failures.get(key)
                failures[key] = {
                    "key": ev.get("key"),
                    "title": ev.get("title"),
                    "error": str(ev.get("error") or ""),
                    "attempts": int(prior["attempts"]) + 1 if prior else 1,
                }
            elif kind in outcomes:
                counts[outcomes[kind]] += 1
                # Any outcome for this cluster means the seam got through on a retry.
                failures.pop(key, None)
        current = [failures[key] for key in sorted(failures)]
        return {
            "failed": len(current),
            "failures": current,
            **counts,
            "clean": not current,
        }

    def completion_notes_audit(self, run_id: str, *, events: list[dict] | None = None) -> dict:
        """Which completion notes never reached a human, and what they were carrying (#357).

        The completion note is the ONLY channel for the review findings the engine
        deliberately does not file (``fix_now``/``drop``/over the #188 cap), and publishing
        it is a best-effort external call. On ``batch-codex-3`` every note failed and three
        valid ``fix_now`` findings were recoverable only by hand-reading per-stage JSON.

        Derived from the SAME single events read as the other audit blocks (no second source
        of truth). A task is undelivered when its last ``completion_note_*`` outcome is a
        failure OR its completion PR is closed, mismatched, or unverifiable (#378). A later
        successful receipt clears the corresponding failure, so the audit reports current
        state rather than run-history. ``unfiled_findings`` counts only findings carried by
        notes that are STILL undelivered; ``notes`` exposes each failure so a human polling
        the run can recover the payload without opening the log tree, and ``persist_failed``
        flags the worse case where even the durable artifact could not be written."""
        events = self.store.read_events(run_id) if events is None else events
        latest: dict[str, dict] = {}
        latest_delivery: dict[str, dict] = {}
        completed_with_pr: dict[str, str] = {}
        persist_failed_by_task: dict[str, int] = {}
        for ev in events:
            kind = ev.get("type")
            task_id = str(ev.get("task_id") or "unknown")
            if kind in ("completion_note_failed", "completion_note_published"):
                latest[task_id] = ev
            elif kind in _PR_EVIDENCE_EVENTS:
                latest_delivery[task_id] = ev
            elif kind == "task_completed" and ev.get("pr_url"):
                completed_with_pr[task_id] = str(ev["pr_url"])
            elif kind == "completion_note_persist_failed":
                persist_failed_by_task[task_id] = persist_failed_by_task.get(task_id, 0) + 1
        notes_by_task: dict[str, dict] = {
            task_id: {
                "task_id": task_id,
                "error": str(ev.get("error") or ""),
                "note_file": ev.get("note_file"),
                # Tolerate a pre-#357 event (no payload) — it reports 0 unfiled, never a
                # crash, and the note is still flagged as undelivered.
                "unfiled": ev.get("unfiled") or [],
            }
            for task_id, ev in sorted(latest.items())
            if ev.get("type") == "completion_note_failed"
        }
        delivery_invalid_by_task: dict[str, int] = {}
        for task_id, pr_url in completed_with_pr.items():
            evidence = latest_delivery.get(task_id)
            if evidence is None:
                evidence = {
                    "type": "completion_pr_unverified",
                    "pr_url": pr_url,
                    "error": "completed task has no PR validation receipt",
                }
            if evidence.get("type") not in (
                "completion_pr_invalid",
                "completion_pr_unverified",
                "completion_pr_validation_skipped",
            ):
                continue
            delivery_invalid_by_task[task_id] = 1
            detail = {
                "pr_url": evidence.get("pr_url") or pr_url,
                "state": evidence.get("state"),
                "head_ref": evidence.get("head_ref"),
                "head_sha": evidence.get("head_sha"),
                "expected_head_ref": evidence.get("expected_head_ref"),
                "expected_head_sha": evidence.get("expected_head_sha"),
            }
            error = str(evidence.get("error") or "completion PR evidence is invalid")
            note = notes_by_task.get(task_id)
            if note is None:
                notes_by_task[task_id] = {
                    "task_id": task_id,
                    "error": error,
                    "note_file": None,
                    "unfiled": [],
                    "delivery": detail,
                }
            else:
                note["error"] = f"{note['error']}; {error}" if note["error"] else error
                note["delivery"] = detail
        notes = [notes_by_task[key] for key in sorted(notes_by_task)]
        return {
            "undelivered": len(notes),
            "undelivered_by_task": {n["task_id"]: 1 for n in notes},
            "unfiled_findings": sum(len(n["unfiled"]) for n in notes),
            "notes": notes,
            "delivery_invalid": len(delivery_invalid_by_task),
            "delivery_invalid_by_task": dict(sorted(delivery_invalid_by_task.items())),
            "persist_failed": sum(persist_failed_by_task.values()),
            "persist_failed_by_task": dict(sorted(persist_failed_by_task.items())),
            "clean": not (notes or persist_failed_by_task),
        }

    def review_panel_audit(self, run_id: str, *, events: list[dict] | None = None) -> dict:
        """Compact per-run view of how the multi-agent REVIEW panels actually went (#268/#288).

        Three degradations, all derived from the SAME single events read (no second source of
        truth), so a run that asked for panels and got something thinner says so from a poll
        instead of only inside a stage log:

        - ``notices``/``by_notice``/``by_task`` — the panel ran but fell short of its plan (a
          verifier cap it hit, an inconclusive verifier, an unrecognized dedupe rule), one
          ``review_panel_notice`` event per normalized runner notice;
        - ``plan_not_executed``/``plan_not_executed_by_task`` (#288) — a plan-bearing REVIEW
          dispatch came back with no panel output at all, i.e. the lane declared
          ``supports_plan`` and its runner ignored the plan. Without this the review is
          byte-indistinguishable from a single-reviewer one;
        - ``workflow_skipped``/``workflow_skipped_by_reason`` — the engine itself declined to
          attach a plan (``review_workflow_skipped``: the lane cannot execute one, a cheap
          lane preset, capacity, a thinning budget).

        ``clean`` is False as soon as ANY of the three appears: each means the operator's
        ``review_workflow`` opt-in did not buy what it asked for somewhere in this run, which
        is precisely the signal a human polling a batch needs (findings stay blocking either
        way, and no verdict is changed by any of this)."""
        events = self.store.read_events(run_id) if events is None else events
        by_notice: dict[str, int] = {}
        by_task: dict[str, dict[str, int]] = {}
        not_executed_by_task: dict[str, int] = {}
        skipped_by_reason: dict[str, int] = {}
        for ev in events:
            kind_of = ev.get("type")
            task_id = str(ev.get("task_id") or "unknown")
            if kind_of == "review_panel_notice":
                kind = str(ev.get("notice") or "unknown")
                by_notice[kind] = by_notice.get(kind, 0) + 1
                by_task.setdefault(task_id, {})
                by_task[task_id][kind] = by_task[task_id].get(kind, 0) + 1
            elif kind_of == "review_plan_not_executed":
                not_executed_by_task[task_id] = not_executed_by_task.get(task_id, 0) + 1
            elif kind_of == "review_workflow_skipped":
                reason = str(ev.get("reason") or "unknown")
                skipped_by_reason[reason] = skipped_by_reason.get(reason, 0) + 1
        return {
            "notices": sum(by_notice.values()),
            "by_notice": dict(sorted(by_notice.items())),
            "by_task": {t: dict(sorted(k.items())) for t, k in sorted(by_task.items())},
            # #288: a panel was requested and the runner did not deliver one.
            "plan_not_executed": sum(not_executed_by_task.values()),
            "plan_not_executed_by_task": dict(sorted(not_executed_by_task.items())),
            # The engine's own honest declines to attach a plan, by reason.
            "workflow_skipped": sum(skipped_by_reason.values()),
            "workflow_skipped_by_reason": dict(sorted(skipped_by_reason.items())),
            "clean": not (by_notice or not_executed_by_task or skipped_by_reason),
        }

    def lane_audit(self, run_id: str, *, rows: list[dict] | None = None) -> dict:
        """Every recorded model call ran on a sanctioned, attributed lane.

        Generalized beyond 3a: 'sanctioned' = the registry's served (mode, provider)
        cells, so the audit holds for headless/codex once those runners are
        registered. The failure mode it catches is a hidden/unattributed call —
        not a deliberately-selected lane (target.md §4: attribution, not abstinence)."""
        rows = self.run_rows(run_id) if rows is None else rows
        sanctioned = {f"{m.value}:{p.value}" for (m, p) in self.registry.sanctioned()}
        by_lane: dict[str, int] = {}
        unattributed = 0
        for row in rows:
            lane = row.get("lane") or "UNKNOWN"
            prov = row.get("provider") or "UNKNOWN"
            key = f"{lane}:{prov}"
            by_lane[key] = by_lane.get(key, 0) + 1
            if lane == "UNKNOWN" or prov == "UNKNOWN":
                unattributed += 1
        off_lane = sum(n for k, n in by_lane.items() if k not in sanctioned)
        return {
            "total_calls": len(rows),
            "by_lane": by_lane,
            "sanctioned_lanes": sorted(sanctioned),
            "unattributed": unattributed,
            "off_lane": off_lane,
            "clean": unattributed == 0 and off_lane == 0,
        }

    def events_audit(self, run_id: str, *, events: list[dict] | None = None) -> dict:
        """Balance every dispatch lease against its terminal event (#175).

        The #142 orphan bug — superseded leases inflating ``stage_dispatched`` over
        ``stage_recorded`` (29 vs 23) — was caught only because a human hand-counted the
        timeline. This makes that check automatic and self-describing: each
        ``stage_dispatched`` opens a ``work_item_id`` that must be closed by exactly one of
        ``stage_recorded`` / ``lease_superseded`` / ``dispatch_abandoned`` /
        ``dispatch_reclaimed`` (#313 — a killed driver's lease released for re-dispatch), OR still be a
        live outstanding lease (a dispatch currently in flight on a non-terminal task). A
        dispatched lease with no closing event that is not outstanding is an ORPHAN and gets
        flagged — the regression this audit exists to surface at batch completion / CI
        instead of during a manual post-run inspection of production logs.

        Robust to pre-#175 logs: a ``stage_recorded`` written before this change carries no
        ``work_item_id`` and cannot be joined by id, so those are counted and the orphan
        list is conservatively discounted by that many — old, known-good history never
        false-flags.

        Also returns a ``continuity`` block (#314): how many ``stage_dispatched`` events
        resumed a provider session (``session_ref`` set) vs. started fresh, over just the
        dispatches that carry the field at all (pre-#314 events are ``unknown`` and excluded
        from ``rate``, so old logs read as "no data" rather than a false 0%).

        ... and a ``contention`` block (#426): how many times the declared-file gate deferred
        a task, over which paths, and how many of those deferrals held an append-only waiter.
        #377 shipped that gate deliberately over-strict pending real batch data; this is the
        readout that makes the strictness re-judgeable from any finished run instead of by
        hand-grepping ``events.jsonl``.
        """
        events = self.store.read_events(run_id) if events is None else events
        dispatched: dict[str, dict] = {}  # work_item_id -> opening dispatch info
        closed: dict[str, str] = {}  # work_item_id -> closing event type
        recorded_no_wid = 0  # pre-#175 stage_recorded rows without a joinable lease id
        counts = {"stage_dispatched": 0, "stage_recorded": 0, "lease_superseded": 0,
                  "dispatch_abandoned": 0, "dispatch_reclaimed": 0}
        # #314: session continuity, measured off the dispatch events. `session_ref` is only
        # stamped since #314, and an ABSENT key is not the same fact as an explicit null —
        # reading absence as "no session" is exactly the bug this reports (a pre-#314 run
        # would score a confident 0% when continuity was working the whole time). So a
        # dispatch that predates the field counts as UNKNOWN and is excluded from the rate.
        resumed = 0
        continuity_known = 0
        continuity_unknown = 0
        for ev in events:
            etype = ev.get("type")
            if etype in counts:
                counts[etype] += 1
            wid = ev.get("work_item_id")
            if etype == "stage_dispatched":
                if "session_ref" in ev:
                    continuity_known += 1
                    if ev.get("session_ref"):
                        resumed += 1
                else:
                    continuity_unknown += 1
                if wid:
                    dispatched[wid] = {"task_id": ev.get("task_id"),
                                       "stage": ev.get("stage"),
                                       "attempt": ev.get("attempt")}
            elif etype in ("stage_recorded", "lease_superseded", "dispatch_abandoned",
                           "dispatch_reclaimed"):
                if wid:
                    # First close wins: a later duplicate can't unflag an already-closed lease.
                    closed.setdefault(wid, etype)
                elif etype == "stage_recorded":
                    recorded_no_wid += 1

        # Live in-flight leases (held by a non-terminal task) are legitimately unclosed
        # mid-run — discount them so a status() poll of a running batch never false-flags.
        # A terminal task must NOT hold a lease, so those are deliberately NOT discounted.
        outstanding: set[str] = set()
        try:
            run = self.store.load_run(run_id)
            for ref in run.task_refs:
                if ref.state in TERMINAL_TASK_STATES:
                    continue
                doc = self.store.load_task(run_id, ref.task_id)
                if doc.pending_work_item_id is not None:
                    outstanding.add(doc.pending_work_item_id)
        except Exception:  # noqa: BLE001 - the audit is best-effort; a bad load must not raise
            pass

        orphans = [
            {"work_item_id": wid, **info}
            for wid, info in dispatched.items()
            if wid not in closed and wid not in outstanding
        ]
        # Pre-#175 logs: a work_item_id-less stage_recorded closed SOME dispatch we can't
        # attribute by id. Conservatively drop that many orphans (avoid false positives on
        # old history); new runs stamp every stage_recorded, so recorded_no_wid == 0 and the
        # list is exact.
        if recorded_no_wid and orphans:
            orphans = orphans[recorded_no_wid:]
        return {
            "dispatched": counts["stage_dispatched"],
            "recorded": counts["stage_recorded"],
            "superseded": counts["lease_superseded"],
            "abandoned": counts["dispatch_abandoned"],
            # #313: leases released by the startup reclaim. Counted separately from
            # `superseded` so a resumed-after-kill run is legible as such, and so the
            # dispatched == recorded + superseded + abandoned + reclaimed + outstanding
            # balance still closes.
            "reclaimed": counts["dispatch_reclaimed"],
            "outstanding": len(outstanding),
            "orphans": orphans,
            "clean": not orphans,
            # #314: how many dispatches resumed a provider session, over the dispatches that
            # can answer the question at all. `rate` is None (not 0.0) when nothing is
            # measurable, so "no data" never renders as "continuity never engaged".
            "continuity": {
                "resumed": resumed,
                "fresh": continuity_known - resumed,
                "known": continuity_known,
                "unknown": continuity_unknown,
                "rate": (resumed / continuity_known) if continuity_known else None,
            },
            # #426: how much parallelism the file-contention gate actually cost this run,
            # and how much of that the append/rewrite rule deliberately kept.
            "contention": summarize_contention(events),
        }

    # --- helpers --------------------------------------------------------------
    def _deterministic_context(
        self, task: Task, *, stage: Stage | None = None, run: Run | None = None
    ) -> dict:
        """The structured task context a deterministic ENGINE-lane runner reads — the
        SAME facts the model lanes receive through the rendered prompt: the engine-owned
        folded context plane (branch/worktree/baseline_failures/pr_url/…) plus the task
        fields the TEST/DELIVER runners need (issue_number/title/body/task_id). Includes
        ``review_cycles`` when set (#68): the deterministic DELIVER runner uses it to
        annotate a reused PR's advisory comment with which fix cycle re-pushed the branch.
        For the INTAKE stage of a batch task with DAG dependencies (#216) it also carries
        ``dep_branches`` — the branch names of this task's COMPLETED deps — so the setup
        runner can compose their code into the dependent's worktree before its gate runs.
        Purely engine-derived, so no project-specific logic reaches a model call and it
        stays reconstructible on replay. ``setdefault`` lets a folded value win over the
        task field (e.g. a deliver-folded pr_url) without clobbering it."""
        ctx = dict(task.context)
        ctx.setdefault("task_id", task.task_id)
        if task.title:
            ctx.setdefault("title", task.title)
        if task.body:
            ctx.setdefault("body", task.body)
        if task.issue_number is not None:
            ctx.setdefault("issue_number", task.issue_number)
        if task.pr_url:
            ctx.setdefault("pr_url", task.pr_url)
        if task.pr_number is not None:
            ctx.setdefault("pr_number", task.pr_number)
        # #68: the fix-cycle count lets the deterministic DELIVER runner annotate a REUSED
        # PR with which review cycle re-pushed it (best-effort comment; never load-bearing).
        if task.review_cycles:
            ctx.setdefault("review_cycles", task.review_cycles)
        # #613: the deterministic DELIVER runner writes `Part of #N` and repairs the PR. Only
        # when set, so every other task's context stays byte-identical.
        if task.keep_issue_open:
            ctx["keep_issue_open"] = True
        # #667: the branch the deterministic DELIVER runner opens, or retargets, the PR against.
        if stage is Stage.DELIVER and (pr_base := self._expected_pr_base(task)):
            ctx["pr_base"] = pr_base
        # #661: the text the deterministic DELIVER runner puts in the PR description.
        if stage is Stage.DELIVER and task.pr_notes:
            ctx["pr_notes"] = task.pr_notes
        # #216: at INTAKE, compose the tree of every COMPLETED DAG dependency into the
        # dependent's worktree. The edge only ORDERS execution; without this the dependent
        # is branched off the run base and its per-PR gate never sees a sibling's shared
        # type/signature change. Empty (and so a byte-identical no-op) for a single-task
        # run, a task with no deps, or a later stage.
        if stage is Stage.INTAKE and run is not None:
            dep_branches = self._dep_branches(run, task)
            if dep_branches:
                ctx["dep_branches"] = dep_branches
        # #655: the TEST runner narrows a fix cycle that changed no product code since this.
        if stage is Stage.TEST and task.review_fix_base_sha:
            ctx["review_fix_base_sha"] = task.review_fix_base_sha
        # #671: a base was merged in after INTAKE, so this stage's runner measures what is
        # already red on it. ``baseline_lint`` rides along because it is not a context key.
        if stage in (Stage.TEST, Stage.DELIVER) and task.baseline_refresh is not None:
            ctx["baseline_refresh"] = {
                **task.baseline_refresh.model_dump(), "baseline_lint": list(task.baseline_lint),
            }
        return ctx

    def _dep_branches(self, run: Run, task: Task) -> list[str]:
        """Branch names of this task's satisfied DAG dependencies (#216), in graph order,
        for the deterministic INTAKE runner to git-merge into the dependent's worktree.
        Sourced from each such dep's intake-folded ``branch`` context key. A decomposed
        dep contributes its leaf children's branches instead, recursively (#670). Skips a
        dep that is unloadable, not yet satisfied, or has no resolvable branch — so a
        task whose deps aren't all composable yet degrades to today's base-only behavior
        rather than failing. Each branch is listed once. Returns ``[]`` (a clean no-op) when
        the task has no deps."""
        deps = run.dependency_graph.get(task.task_id) or []
        branches: list[str] = []
        for dep_id in deps:
            try:
                dep = self.store.load_task(run.run_id, dep_id)
            except Exception:  # noqa: BLE001 - an unloadable dep is skipped, never fatal
                continue
            # A NO_CHANGE_NEEDED dep has no commits of its own, but its branch can hold the
            # dependencies INTAKE merged into it, so it is composed like a completed one.
            if dep.state not in DEPENDENCY_SATISFIED_STATES:
                continue
            # An umbrella's own branch, if its INTAKE cut one before SCOPE split it, never
            # gets a commit. Its graph entry is its leaf children, and each leaf's branch
            # already contains the siblings it was built on.
            if dep.decomposition_children:
                branches.extend(self._dep_branches(run, dep))
                continue
            branch = (dep.context or {}).get("branch")
            if isinstance(branch, str) and branch:
                branches.append(branch)
        return list(dict.fromkeys(branches))

    def _port_env_for_task(self, task: Task) -> dict[str, str] | None:
        """The per-task port env (#5) to export into this task's stage subprocess, or None.
        Sourced from the intake-folded ``port_base``/``port_count`` context keys; a clean
        None before intake allocates OR when the project doesn't opt into ports."""
        base = (task.context or {}).get("port_base")
        if base is None or not project_needs_ports(self.project):
            return None
        try:
            count = int((task.context or {}).get("port_count") or 0)
            return port_env_for(self.project, int(base), count)
        except (TypeError, ValueError):
            return None

    def _reserve_ports_after_retry(self, run_id: str, task: Task, stage: Stage) -> dict | None:
        """Reserve a new port block for a retried task that has none (#698), as INTAKE did the
        first time, and put it in ``task.context`` so this dispatch's prompt and env carry it.

        Returns the event to commit with the dispatch, or None when there is nothing to do. A
        failure is reported in that event and never stops the dispatch."""
        if (
            stage is Stage.INTAKE
            or task.context.get("port_base") is not None
            or not project_needs_ports(self.project)
        ):
            return None
        event: dict = {"ts": _now(), "run_id": run_id, "task_id": task.task_id,
                       "stage": stage.value, "retry": task.retries}
        try:
            registry = registry_for_project(self.project)
            base = registry.allocate(run_id, task.task_id, pid=os.getpid())
        except Exception as exc:  # noqa: BLE001 - ports are best-effort, as they are at INTAKE
            return {**event, "type": "ports_allocation_failed", "level": "warning",
                    "error": str(exc)}
        if base is None:
            return {**event, "type": "ports_allocation_failed", "level": "warning",
                    "error": "no free port block in the project's range"}
        task.context["port_base"] = base
        task.context["port_count"] = registry.block_size
        return {**event, "type": "ports_allocated", "port_base": base,
                "port_count": registry.block_size}

    def _release_ports(self, run_id: str, task: Task) -> None:
        """Best-effort release of a terminal task's port block (#5). Guarded on the task
        actually holding one (``port_base`` in context) so a no-op project never touches the
        registry, and fully wrapped: releasing ports must NEVER break task finalize."""
        if (task.context or {}).get("port_base") is None:
            return
        try:
            registry_for_project(self.project).release(run_id, task.task_id)
            self.store.append_event(
                run_id,
                {"ts": _now(), "type": "ports_released", "run_id": run_id,
                 "task_id": task.task_id, "port_base": task.context.get("port_base")},
            )
        except Exception as exc:  # noqa: BLE001 - release is best-effort; never break finalize
            with contextlib.suppress(Exception):
                self.store.append_event(
                    run_id,
                    {"ts": _now(), "type": "ports_release_failed", "run_id": run_id,
                     "task_id": task.task_id, "error": str(exc)},
                )

    def reclaim_stale_ports(self, run_id: str | None = None) -> int:
        """Free port blocks left by crashed/terminal runs (#5) — called at scheduler
        startup. Host-wide (it prunes EVERY run's stale blocks, not just ``run_id``): a
        block is stale when its task is terminal in its status store, its owning pid is
        gone, or it has aged past the registry TTL. Opt-in + best-effort: a no-op for a
        project without port needs, and a swallowed error for anything that raises."""
        if not project_needs_ports(self.project):
            return 0

        def _is_terminal(rid: str, tid: str) -> bool:
            try:
                return self.store.load_task(rid, tid).state in TERMINAL_TASK_STATES
            except Exception:  # noqa: BLE001 - an unloadable run is left to pid/TTL to reclaim
                return False

        try:
            freed = registry_for_project(self.project).reclaim_stale(_is_terminal)
        except Exception:  # noqa: BLE001 - reclaim is best-effort startup hygiene
            return 0
        if freed and run_id is not None:
            with contextlib.suppress(Exception):
                self.store.append_event(
                    run_id,
                    {"ts": _now(), "type": "ports_reclaimed", "run_id": run_id,
                     "count": len(freed),
                     "blocks": [{"run_id": a.run_id, "task_id": a.task_id, "base": a.base}
                                for a in freed[:20]]},
                )
        return len(freed)

    def _project_commands(self) -> dict[str, str]:
        """The project's stable shell commands, folded into the prompt's cache-stable
        prefix (was decorative — declared on ProjectConfig, consumed by nothing). Only
        the generic Protocol methods are called, so the engine stays project-agnostic.
        Each maps a label to a joined command string; a command that raises/returns
        empty is simply omitted (tolerant)."""
        out: dict[str, str] = {}
        for label, getter in (
            ("install", self.project.install_cmd),
            (_UNIT_SUITE_LABEL, self.project.test_unit_cmd),
            # e2e/shell were declared on the adapter but invisible to prompts — the
            # model could never learn the project HAS an e2e suite. Optional (getattr):
            # a minimal adapter without them still works.
            ("test (e2e)", getattr(self.project, "test_e2e_cmd", None)),
            ("test (shell)", getattr(self.project, "test_shell_cmd", None)),
            ("typecheck", self.project.typecheck_cmd),
        ):
            if getter is None:
                continue
            try:
                argv = getter()
            except Exception:  # noqa: BLE001 - a project command surface must never block dispatch
                continue
            if argv and argv != ["true"]:  # skip the no-op sentinel, not just empty
                out[label] = " ".join(argv)
        return out

    def _set_ref_state(self, run_id: str, task_id: str, state: TaskState) -> None:
        def mut(run: Run) -> None:
            for ref in run.task_refs:
                if ref.task_id == task_id:
                    ref.state = state

        self.store.update_run(run_id, mut)

    def _on_task_completed(self, run_id: str, task: Task) -> None:
        # Evidence-out (matches the work-in seam): mark_complete + file follow-ups from the
        # review's non-blocking findings + the improvement idea, then publish a completion
        # note. ALL of it is best-effort and wrapped: a flaky `gh`, a malformed review
        # payload (e.g. a non-string field on the un-validated interactive lane), or a
        # render error must NEVER escape record() and skip the task_completed event /
        # finalize — the task is already COMPLETED and the result can't be replayed.
        #
        # Two separately-guarded steps (#357), not one: the completion note is the ONLY
        # channel for the findings the engine deliberately does not file, so a failure while
        # marking complete / filing follow-ups must not also cost us the note.
        followups: list[dict] = []
        improvement_ref: str | None = None
        optimize_refs: list[dict] = []
        carried_improvements: list[dict] = []
        note_md: str | None = None
        ts = self.project.task_source
        pr_info = self._record_completion_pr_evidence(run_id, task, ts)
        # #604: before REVIEW's filings, which are deduped against it, and guarded on its own,
        # so a raising mark_complete cannot lose the work the task reported leaving undone.
        cut_filings = self._file_cut_work(run_id, task, ts)
        cut_fps = {fp for fp, filing in cut_filings.items() if filing["ref"]}
        try:
            if task.pr_url or task.decomposition_children:
                ts.mark_complete(task.task_id, task.pr_url)
            followups = self._file_review_followups(run_id, task, ts, skip_fingerprints=cut_fps)
            # #188 dedup: don't file the improvement as a separate enhancement when it is
            # the same observation the reviewer also emitted as a (now-filed) non-blocking
            # finding (the #186/#187 class — one idea, filed twice). Fingerprint the filed
            # titles and suppress a matching improvement.
            # Dedup the improvement only against ACTUALLY-filed follow-ups (#190): a finding
            # whose file_followup raised is appended with ref=None, and must NOT suppress an
            # identically-titled improvement — otherwise a filing failure leaves neither in
            # the tracker (the note records it, but the backlog entry is silently lost).
            filed_fps = cut_fps | {
                self._issue_fingerprint(f["title"]) for f in followups if f.get("ref") is not None
            }
            improvement_ref = self._file_review_improvement(run_id, task, ts, skip_fingerprints=filed_fps)
            # #519: the OPTIMIZE pass's un-applied architectural suggestions, deduped against
            # everything this same finalize actually filed — the improvement included, since
            # the reviewer and the optimizer read the same diff and can land on the same idea.
            if improvement_ref is not None:
                filed_fps.add(self._issue_fingerprint(self._review_improvement_title(task)))
            # #546: ideas an earlier review pass filed-marked before a fix cycle replaced it.
            carried_improvements = self._file_carried_improvements(
                run_id, task, ts, skip_fingerprints=filed_fps
            )
            optimize_refs = self._file_optimize_suggestions(
                run_id, task, ts, skip_fingerprints=filed_fps
            )
        except Exception as exc:  # noqa: BLE001 - evidence-out must never crash finalize
            self.store.append_event(
                run_id,
                {"ts": _now(), "type": "evidence_out_failed", "run_id": run_id,
                 "task_id": task.task_id, "error": str(exc)},
            )
        # A cut item with no issue of its own may still have one that REVIEW or OPTIMIZE filed.
        filed_elsewhere = [*followups, *carried_improvements, *optimize_refs]
        if improvement_ref is not None:
            filed_elsewhere.append({"title": self._review_improvement_title(task),
                                    "ref": improvement_ref})
        for other in filed_elsewhere:
            filing = cut_filings.get(self._issue_fingerprint(str(other.get("title") or "")))
            if filing is not None and not filing["ref"] and other.get("ref"):
                filing["ref"] = other["ref"]
        try:
            # Rendered ONCE here and handed to both consumers (#359): the task source's
            # completion note and the alerting payload's "what was done" prose. The engine
            # never calls a model, so reusing this already-published artifact is what keeps
            # the alert descriptive without authoring new prose.
            #
            # Rendered in THIS block, not the one above (#357): the note is the only channel
            # for the findings the engine deliberately does not file, so a failure while
            # marking complete / filing follow-ups must not also cost us the note. Both
            # inputs default to empty/None, so a block-1 failure still yields a valid — if
            # thinner — note rather than none at all.
            # The ledger roll-up for the note's Total line is the same figure the alert's
            # ``cost`` block carries (#524), so the note and the mail quote one number.
            cost_total: dict | None = None
            with contextlib.suppress(Exception):
                cost_total = self._task_cost_facts(run_id, task.task_id)
            note_md = render_completion_note(
                task, followups, improvement_ref, optimize_refs, cost_total,
                carried_improvements=carried_improvements,
                unmet_pr_ask=self._unmet_pr_ask(task)[0] if task.pr_url else None,
                cut_filings=cut_filings,
            )
            self._publish_completion_note(run_id, task, ts, note_md, followups, cut_filings)
        except Exception as exc:  # noqa: BLE001 - evidence-out must never crash finalize
            self.store.append_event(
                run_id,
                {"ts": _now(), "type": "evidence_out_failed", "run_id": run_id,
                 "task_id": task.task_id, "error": str(exc)},
            )
        self.store.append_event(
            run_id,
            {"ts": _now(), "type": "task_completed", "run_id": run_id,
             "task_id": task.task_id, "pr_url": task.pr_url,
             "followups_filed": len(followups), "improvement_filed": improvement_ref is not None,
             "carried_improvements_filed": sum(1 for c in carried_improvements if c["ref"]),
             "optimize_suggestions_filed": sum(
                 1 for r in optimize_refs if not r.get("deduped")
             ),
             "review_fixups_applied": sum(fixup.applied for fixup in task.review_fixups),
             "cut_work_filed": len(cut_fps)},
        )
        # Alerting (#359): the success half of the per-task pair, symmetric with the
        # ``task_failed`` that ``_terminal_effects`` fires. Emitted from THIS choke point
        # (not ``_terminal_effects``, which only runs the failed/rejected dispositions)
        # because it is the one place every completed task passes through exactly once —
        # ``record``'s success path AND ``_complete_ready_umbrellas``' decomposition parents.
        # Deliberately per-task and immediate rather than coalesced into a ``run_finalized``
        # digest: the whole point is proactive notice BEFORE the batch ends.
        summary = f"task {task.task_id} COMPLETED"
        if task.title:
            summary += f" — {task.title}"
        if task.pr_url:
            summary += f" ({task.pr_url})"
        if task.pr_url and pr_info is None:
            # The PR exists but could not be described (no hook, or the read failed and was
            # evented as completion_pr_*): the mail goes out without its PR summary, and the
            # trail says why it is thinner than it could be.
            self._event_facts_degraded(
                run_id, task, "pr",
                RuntimeError("PR could not be described; see the completion_pr_* event"),
            )
        self.emit_notification(
            run_id, NOTIFY_TASK_COMPLETED,
            {**self._notification_facts(run_id, task, pr_info=pr_info),
             "run_id": run_id, "task_id": task.task_id, "kind": NOTIFY_TASK_COMPLETED,
             "summary": summary,
             # #524: WHAT was filed, not only how many — a mail that says "3 follow-ups"
             # still sends the reader to the tracker to find them.
             "followups": [
                 {"title": f.get("title"), "ref": f.get("ref")} for f in followups
             ],
             "followups_filed": len(followups),
             "improvement_ref": improvement_ref,
             "optimize_suggestion_refs": [r["ref"] for r in optimize_refs if r.get("ref")],
             "note_md": _bounded(note_md, NOTIFY_NOTE_MAX_CHARS)},
        )

    def _on_task_no_change(self, run_id: str, task: Task) -> None:
        """Evidence-out for a task that ended NO_CHANGE_NEEDED (#682).

        Posts IMPLEMENT's finding on the source issue and alerts with it. It never calls
        ``mark_complete``: nothing was implemented and nothing reviewed the claim, so the
        issue stays open and closing it is a human's call. Best-effort like
        ``_on_task_completed``: the task is already terminal and cannot be replayed."""
        note_md: str | None = None
        summary: str | None = None
        ts = self.project.task_source
        # #604: code that is already on the base can still leave a step for a person.
        cut_filings = self._file_cut_work(run_id, task, ts)
        try:
            summary = no_change_summary(task)
            note_md = render_no_change_note(task, cut_filings)
            self._publish_completion_note(run_id, task, ts, note_md, [], cut_filings)
        except Exception as exc:  # noqa: BLE001 - evidence-out must never crash finalize
            self.store.append_event(
                run_id,
                {"ts": _now(), "type": "evidence_out_failed", "run_id": run_id,
                 "task_id": task.task_id, "error": str(exc)},
            )
        self.store.append_event(
            run_id,
            {"ts": _now(), "type": "task_no_change_needed", "run_id": run_id,
             "task_id": task.task_id, "summary": summary,
             "cut_work_filed": sum(1 for filing in cut_filings.values() if filing["ref"])},
        )
        # The task_completed kind, not a new one: a sink filtered to the existing kinds must
        # still deliver it. ``task_state`` tells the two endings apart.
        title = f" — {task.title}" if task.title else ""
        self.emit_notification(
            run_id, NOTIFY_TASK_COMPLETED,
            {**self._notification_facts(run_id, task),
             "run_id": run_id, "task_id": task.task_id, "kind": NOTIFY_TASK_COMPLETED,
             "summary": f"task {task.task_id} NO CHANGE NEEDED{title} (issue left open)",
             "no_change_summary": summary,
             "note_md": _bounded(note_md, NOTIFY_NOTE_MAX_CHARS)},
        )

    def _record_completion_pr_evidence(
        self, run_id: str, task: Task, task_source: object
    ) -> dict | None:
        """Best-effort live proof that ``task.pr_url`` actually delivered this head (#378).

        Returns the described PR (None when there is no PR, no hook, or the read failed) so
        the completion alert reuses this one read for its PR summary (#524) instead of
        calling the tracker a second time. The return carries ``delivery_problem`` — the
        joined invalidity reasons, or None when the PR validated — so the alert never says
        "merge" for a PR this check rejected.

        OPEN is valid only for the task branch (and, when a DELIVER checkpoint exists, its
        exact head). MERGED is valid only when GitHub's preserved PR head SHA equals the
        delivered checkpoint; a stale merged URL cannot prove later fix commits shipped.
        Failures never undo the already-durable task transition, but they make the
        completion audit non-clean instead of letting ``undelivered: 0`` lie. An unpushed
        DELIVER checkpoint is caught earlier, as a stage failure, by ``_deliver_push_gate``
        (#500); this is the backstop for what that cannot see (a PR closed or retargeted
        after DELIVER, or a push check that could not run).
        """
        if not task.pr_url:
            return None
        describe_pr = getattr(task_source, "describe_pr", None)
        if not callable(describe_pr):
            error = "task source has no PR lifecycle hook"
            self.store.append_event(
                run_id,
                {"ts": _now(), "type": "completion_pr_validation_skipped",
                 "level": "warning", "run_id": run_id,
                 "task_id": task.task_id, "pr_url": task.pr_url,
                 "reason": error, "error": error},
            )
            return None
        expected_ref = str((task.context or {}).get("branch") or "")
        checkpoint = task.last_checkpoint if isinstance(task.last_checkpoint, dict) else {}
        expected_sha = str(checkpoint.get("sha") or "")
        try:
            info = describe_pr(task.pr_url) or {}
        except Exception as exc:  # noqa: BLE001 - evidence-out must never break completion
            self.store.append_event(
                run_id,
                {"ts": _now(), "type": "completion_pr_unverified", "level": "warning",
                 "run_id": run_id, "task_id": task.task_id, "pr_url": task.pr_url,
                 "expected_head_ref": expected_ref or None,
                 "expected_head_sha": expected_sha or None, "error": str(exc)},
            )
            return None
        state = str(info.get("state") or "").upper()
        head_ref = str(info.get("head_ref") or "")
        head_sha = str(info.get("head_sha") or "")
        reasons: list[str] = []
        if state not in ("OPEN", "MERGED"):
            reasons.append(f"PR state is {state or 'unknown'}, not OPEN or delivered MERGED")
        if expected_ref and head_ref != expected_ref:
            reasons.append(f"PR head {head_ref or 'unknown'} does not match {expected_ref}")
        if expected_sha and head_sha != expected_sha:
            reasons.append(
                f"PR head SHA {head_sha or 'unknown'} does not match delivered {expected_sha}"
            )
        if state == "MERGED" and not expected_sha:
            reasons.append("MERGED PR cannot be tied to this run without a DELIVER checkpoint")
        # #667: a PR merged into any other branch delivered nothing, whatever its state says.
        base_ref = str(info.get("base_ref") or "")
        expected_base = self._expected_pr_base(task)
        if expected_base and base_ref and (
            wrong_base := deliver_base_mismatch(expected_base, base_ref, task.pr_url)
        ):
            reasons.append(wrong_base)
        # #613: the DELIVER gate saw the PR body as it stood then; anything that rewrote it
        # later (a review-stage edit) could bring the keyword back. Report-only, as all of
        # this check is: the task has already completed.
        if task.keep_issue_open and task.issue_number is not None:
            closing, problem = self._read_closing_issues(task_source, task.pr_url)
            if closing is None:
                self.store.append_event(
                    run_id,
                    {"ts": _now(), "type": "deliver_keep_open_unverified", "level": "warning",
                     "run_id": run_id, "task_id": task.task_id, "checked_at": "completion",
                     "issue_number": task.issue_number, "pr_url": task.pr_url,
                     "error": problem},
                )
            elif veto := keep_open_violation(task.issue_number, closing):
                reasons.append(veto)
        payload = {
            "ts": _now(),
            "type": "completion_pr_invalid" if reasons else "completion_pr_validated",
            "run_id": run_id,
            "task_id": task.task_id,
            "pr_url": task.pr_url,
            "state": state or None,
            "head_ref": head_ref or None,
            "head_sha": head_sha or None,
            "expected_head_ref": expected_ref or None,
            "expected_head_sha": expected_sha or None,
            "base_ref": base_ref or None,
            "expected_base_ref": expected_base,
        }
        if reasons:
            payload.update({"level": "warning", "error": "; ".join(reasons)})
        self.store.append_event(run_id, payload)
        if not isinstance(info, dict):
            return None
        # The alert must not tell the reader to merge a PR this check just judged invalid
        # (closed, head mismatch): the verdict travels with the described PR.
        return {**info, "delivery_problem": "; ".join(reasons) or None}

    def _followup_cap(self, run_id: str, task: Task) -> int:
        """How many issues THIS task may file from one evidence-out pass (#191/#196).

        Cap precedence: per-task override > run-wide default (set at create_run) > engine
        constructor default. A cheap single run read at filing time (mirrors the
        route_by_capacity pattern) so a run-wide baseline survives the per-command CLI
        process boundary that rebuilds the engine.

        Shared by the review follow-ups, the OPTIMIZE suggestions (#519) and the cut work (#604)
        so the filing paths cannot drift onto different caps. Each path counts its OWN filings against it:
        the cap bounds one kind of evidence turning into a hydra, and a task that both
        reviewed and optimized has genuinely two kinds to report.
        """
        if task.max_filed_followups is not None:
            return task.max_filed_followups
        run = self.store.load_run(run_id)
        return (
            run.max_filed_followups
            if run.max_filed_followups is not None
            else self.max_filed_followups
        )

    def _file_cut_work(
        self, run_id: str, task: Task, task_source: object
    ) -> dict[str, dict[str, str | None]]:
        """File the work this task reported leaving undone, one issue per item (#604).

        Human steps go first, so the cap (``_followup_cap``, counted for this path alone) cannot
        leave out a step only a person can do in favor of code work. Issues are unlabeled: the
        engine cannot tell a bug from a docs gap, and triage finds them by their ``Source:`` line.

        Returns ``{fingerprint: {"ref", "reason"}}``, where ``reason`` says why an item has no
        issue. Never raises. An item missing from the result was not reached, and the completion
        note lists it as unfiled."""
        filings: dict[str, dict[str, str | None]] = {}
        if not task.cut_work:
            return filings
        try:
            keyed = getattr(task_source, "file_followup_keyed", None)
            plain = getattr(task_source, "file_followup", None)
            can_file = callable(keyed) or callable(plain)
            cap = self._followup_cap(run_id, task)
            for index, item in enumerate(filing_order(task.cut_work)):
                event = {"ts": _now(), "run_id": run_id, "task_id": task.task_id,
                         "title": item.title, "kind": item.kind}
                if not can_file or index >= cap:
                    reason = "over per-task cap" if can_file else "the task source cannot file issues"
                    filings[item.fingerprint] = {"ref": None, "reason": reason}
                    self.store.append_event(
                        run_id, {**event, "type": "cut_work_not_filed", "level": "warning",
                                 "reason": reason})
                    continue
                body = issue_body(
                    item, run_id=run_id, task_id=task.task_id, pr_url=task.pr_url)
                try:
                    if callable(keyed):
                        ref = keyed(
                            title=item.title, body=body,
                            idempotency_key=f"cut-work:{run_id}:{task.task_id}:{item.fingerprint}",
                        )
                    else:
                        assert callable(plain)
                        ref = plain(title=item.title, body=body)
                    if not ref:
                        raise RuntimeError("the task source returned no reference")
                except Exception as exc:  # noqa: BLE001 - finalize must survive a flaky task source
                    filings[item.fingerprint] = {"ref": None, "reason": "filing failed"}
                    self.store.append_event(
                        run_id, {**event, "type": "cut_work_failed", "level": "warning",
                                 "error": str(exc)})
                    continue
                filings[item.fingerprint] = {"ref": str(ref), "reason": None}
                self.store.append_event(run_id, {**event, "type": "cut_work_filed", "ref": ref})
        except Exception as exc:  # noqa: BLE001 - evidence-out must never crash finalize
            self.store.append_event(
                run_id,
                {"ts": _now(), "type": "evidence_out_failed", "run_id": run_id,
                 "task_id": task.task_id, "error": str(exc)},
            )
        return filings

    @staticmethod
    def _review_improvement_title(task: Task) -> str:
        review = task.stages.get(Stage.REVIEW)
        improvement = (review.output or {}).get("improvement") if review else None
        return str(improvement.get("title") or "").strip() if isinstance(improvement, dict) else ""

    def _file_review_followups(
        self, run_id: str, task: Task, task_source: object,
        skip_fingerprints: Collection[str] = (),
    ) -> list[dict]:
        """File non-blocking review findings as UNLABELED follow-up issues — but only
        the ones that clear the #188 filing threshold, so task completion doesn't become a
        hydra. A finding is filed only when its ``disposition`` is explicitly ``file`` AND
        the filing cap (``Task.max_filed_followups``, falling
        back to the run-wide ``Run.max_filed_followups`` then the engine-wide default —
        #191/#196) is not yet reached; ``fixup``/``fix_now``/``drop`` findings and cap
        overflow are skipped here and surfaced in the completion note's "Noted, not
        filed" section instead (nothing is silently dropped). A ``fixup`` finding is
        not filed because the engine APPLIES it in place (#414), not because it was
        judged unworthy of a ticket. Returns ``[{"title", "ref"}]`` for the FILED findings; a no-op
        when the adapter lacks ``file_followup`` or the review reported none.

        Findings an EARLIER review marked ``file`` before a fix cycle replaced it (#546,
        ``Task.carried_review_filings``) are filed after the final review's own, against the
        same cap — unless the final review restated them (any disposition: the last reviewer
        saw the finished change, so its call wins), which is evented as
        ``review_filing_carried_deduped``. One over the cap is listed in the completion note
        like any other overflow.

        ``skip_fingerprints`` are the cut-work issues this finalize already filed (#604). A
        finding with the same title is evented as ``followup_deduped``, and takes none of the cap."""
        file_followup = getattr(task_source, "file_followup", None)
        if not callable(file_followup):
            return []
        review = task.stages.get(Stage.REVIEW)
        findings = (review.output or {}).get("non_blocking") if review else None
        carried = [c for c in task.carried_review_filings if c.kind == "finding"]
        if not findings and not carried:
            return []
        if not isinstance(findings, list):
            findings = []
        cap = self._followup_cap(run_id, task)
        filed: list[dict] = []

        def _already_filed(title: str) -> bool:
            if issue_fingerprint(title) not in skip_fingerprints:
                return False
            self.store.append_event(
                run_id,
                {"ts": _now(), "type": "followup_deduped", "run_id": run_id,
                 "task_id": task.task_id, "title": title, "reason": "already filed as cut work"},
            )
            return True

        def _file(title: str, body: str) -> None:
            try:
                # No label: a review nit may be a bug, a docs gap, or an enhancement, and
                # the engine cannot tell which. triage-followups matches on the body footer,
                # not a label, and the human assigns a real one at triage (#367 follow-up).
                ref = file_followup(title=title, body=body)
            except Exception as exc:  # noqa: BLE001 - finalize must survive a flaky task source
                self.store.append_event(
                    run_id,
                    {"ts": _now(), "type": "followup_failed", "run_id": run_id,
                     "task_id": task.task_id, "title": title, "error": str(exc)},
                )
                filed.append({"title": title, "ref": None})
                return
            self.store.append_event(
                run_id,
                {"ts": _now(), "type": "followup_filed", "run_id": run_id,
                 "task_id": task.task_id, "title": title, "ref": ref},
            )
            filed.append({"title": title, "ref": ref})

        for finding in findings:
            if not isinstance(finding, dict):
                continue
            title = str(finding.get("title") or "").strip()  # coerce: a model may emit non-strings
            if not title:
                continue
            # #188/#228 gate: filing is opt-in. Absent, empty, unrecognized, fix-in-place,
            # and drop dispositions are surfaced in the completion note, not filed.
            disposition = str(finding.get("disposition") or "").strip().casefold()
            if disposition != "file" or _already_filed(title):
                continue
            # #188 cap: past the per-task limit, additional `file` findings are also noted,
            # not filed — the completion note lists them as "over per-task cap".
            if len(filed) >= cap:
                continue
            body = (
                f"{str(finding.get('detail') or '').strip()}\n\n"
                f"_Filed automatically from the {task.task_id} review "
                f"({task.pr_url or 'PR'}) as a non-blocking follow-up._"
            )
            _file(title, body)
        restated = self._final_review_fingerprints(task)
        for c in carried:
            if c.fingerprint in restated:
                self._event_carried_deduped(run_id, task, c)
                continue
            if _already_filed(c.title):
                continue
            if len(filed) >= cap:
                continue  # listed in the completion note's "Noted, not filed" (#188)
            body = (
                f"{c.detail}\n\n"
                f"_Filed automatically from the {task.task_id} review "
                f"({task.pr_url or 'PR'}) as a non-blocking follow-up — raised by review "
                f"pass {c.review_cycle + 1}, before a fix cycle replaced that review._"
            )
            _file(c.title, body)
        return filed

    @staticmethod
    def _final_review_fingerprints(task: Task) -> set[str]:
        """Fingerprints of every titled entry the surviving review emitted — each
        ``non_blocking`` finding and the ``improvement``, whatever their disposition. A
        carried request the final reviewer restated is that reviewer's to dispose of (#546)."""
        review = task.stages.get(Stage.REVIEW)
        output = (review.output or {}) if review else {}
        entries = [f for f in output.get("non_blocking") or [] if isinstance(f, dict)]
        if isinstance(output.get("improvement"), dict):
            entries.append(output["improvement"])
        titles = (str(e.get("title") or "").strip() for e in entries)
        return {issue_fingerprint(t) for t in titles if t}

    def _event_carried_deduped(self, run_id: str, task: Task, c: CarriedReviewFiling) -> None:
        """Record that a carried request was not filed because the final review restated it."""
        self.store.append_event(
            run_id,
            {"ts": _now(), "type": "review_filing_carried_deduped", "run_id": run_id,
             "task_id": task.task_id, "kind": c.kind, "title": c.title,
             "fingerprint": c.fingerprint, "review_cycle": c.review_cycle,
             "reason": "restated by the final review"},
        )

    def _file_carried_improvements(
        self, run_id: str, task: Task, task_source: object, skip_fingerprints: set[str],
    ) -> list[dict]:
        """File the improvement ideas earlier review passes marked ``file`` before a fix
        cycle replaced them (#546). Returns ``[{"title", "ref"}]`` (ref None when filing
        failed) for each one attempted, and adds every filed fingerprint to
        ``skip_fingerprints`` so later filings in the same finalize dedupe against it.

        Skipped, with an event, when the final review restated the idea
        (``review_filing_carried_deduped``) or something this finalize already filed has
        the same fingerprint (``improvement_deduped``)."""
        file_followup = getattr(task_source, "file_followup", None)
        if not callable(file_followup):
            return []
        restated = self._final_review_fingerprints(task)
        out: list[dict] = []
        for c in task.carried_review_filings:
            if c.kind != "improvement":
                continue
            if c.fingerprint in restated:
                self._event_carried_deduped(run_id, task, c)
                continue
            if c.fingerprint in skip_fingerprints:
                self.store.append_event(
                    run_id,
                    {"ts": _now(), "type": "improvement_deduped", "run_id": run_id,
                     "task_id": task.task_id, "title": c.title, "carried": True},
                )
                continue
            body = (
                f"{c.detail}\n\n"
                f"_Filed automatically from the {task.task_id} review "
                f"({task.pr_url or 'PR'}) — the run's own improvement idea (self-improvement "
                f"loop), raised by review pass {c.review_cycle + 1} before a fix cycle "
                f"replaced that review._"
            )
            try:
                ref = file_followup(title=c.title, body=body, labels=["enhancement"])
            except Exception as exc:  # noqa: BLE001 - finalize must survive a flaky task source
                self.store.append_event(
                    run_id,
                    {"ts": _now(), "type": "improvement_failed", "run_id": run_id,
                     "task_id": task.task_id, "title": c.title, "error": str(exc),
                     "carried": True},
                )
                out.append({"title": c.title, "ref": None})
                continue
            self.store.append_event(
                run_id,
                {"ts": _now(), "type": "improvement_filed", "run_id": run_id,
                 "task_id": task.task_id, "title": c.title, "ref": ref, "carried": True},
            )
            skip_fingerprints.add(c.fingerprint)
            out.append({"title": c.title, "ref": ref})
        return out

    def _file_review_improvement(
        self, run_id: str, task: Task, task_source: object,
        skip_fingerprints: set[str] | None = None,
    ) -> str | None:
        """File the review's single forward-looking improvement idea as an ``enhancement``
        issue (the self-improvement loop). Returns the
        issue ref, or None when the adapter lacks ``file_followup``, the review had none,
        or the improvement was suppressed.

        Suppression cases (all return None):

        * (#223/#228) The improvement does not carry an explicit ``file`` disposition —
          the reviewer did not opt it into a standing issue.  An
          ``improvement_not_filed`` event is emitted so the decision is auditable.
          ``fixup`` is normally consumed by #227's pre-finalize rework loop; this remains
          a defensive no-file gate for legacy/hand-built completed task documents.  The
          other non-file dispositions are noted in the completion note.
        * (#188) The idea fingerprint-matches an already-filed follow-up
          (``skip_fingerprints``) — one observation must not be filed twice as both a
          non-blocking finding and an enhancement."""
        file_followup = getattr(task_source, "file_followup", None)
        if not callable(file_followup):
            return None
        review = task.stages.get(Stage.REVIEW)
        improvement = (review.output or {}).get("improvement") if review else None
        if not isinstance(improvement, dict):
            return None
        title = str(improvement.get("title") or "").strip()  # coerce: a model may emit non-strings
        if not title:
            return None
        # #223/#228 disposition gate: filing is opt-in.  A live `fixup` is handled before
        # finalize by #227; every non-file disposition is suppressed here.
        disposition = str(improvement.get("disposition") or "").strip().casefold()
        if disposition != "file":
            event_disposition = disposition if "disposition" in improvement else None
            self.store.append_event(
                run_id,
                {"ts": _now(), "type": "improvement_not_filed", "run_id": run_id,
                 "task_id": task.task_id, "title": title,
                 "disposition": event_disposition},
            )
            return None
        if skip_fingerprints and self._issue_fingerprint(title) in skip_fingerprints:
            self.store.append_event(
                run_id,
                {"ts": _now(), "type": "improvement_deduped", "run_id": run_id,
                 "task_id": task.task_id, "title": title},
            )
            return None
        body = (
            f"{str(improvement.get('detail') or '').strip()}\n\n"
            f"_Filed automatically from the {task.task_id} review "
            f"({task.pr_url or 'PR'}) — the run's own improvement idea (self-improvement loop)._"
        )
        try:
            ref = file_followup(title=title, body=body, labels=["enhancement"])
        except Exception as exc:  # noqa: BLE001 - finalize must survive a flaky task source
            self.store.append_event(
                run_id,
                {"ts": _now(), "type": "improvement_failed", "run_id": run_id,
                 "task_id": task.task_id, "title": title, "error": str(exc)},
            )
            return None
        self.store.append_event(
            run_id,
            {"ts": _now(), "type": "improvement_filed", "run_id": run_id,
             "task_id": task.task_id, "title": title, "ref": ref},
        )
        return ref

    def _file_optimize_suggestions(
        self, run_id: str, task: Task, task_source: object,
        skip_fingerprints: set[str] | None = None,
    ) -> list[dict]:
        """File the OPTIMIZE pass's architectural suggestions as ``enhancement`` issues (#519).

        The stage deliberately does NOT apply these — a process-pool restructure or a
        different lock strategy is a redesign, and a task that starts doing one has stopped
        being the task. Filing them is what keeps "don't do it here" from meaning "lose the
        idea", so this is the same shape as the review's ``improvement``: filing is opt-in on
        an explicit ``file`` disposition, bounded by the per-task cap (``_followup_cap``), and
        deduped by title against what this same finalize already filed (``skip_fingerprints``
        — the follow-ups and the improvement), so one observation is never two issues. The
        dedupe is checked BEFORE the cap so that what a suppressed duplicate is CALLED does
        not depend on how much budget earlier suggestions consumed.

        Returns ``[{"title", "ref"}]`` for the FILED suggestions, ``ref`` None when the filing
        call itself raised (the #190 rule: a failed filing must not look like a suppression),
        plus a ``{"title", "deduped": True}`` entry per suppressed duplicate — the completion
        note needs those to say "already filed above" instead of mislabeling a suppressed
        duplicate as cap overflow, which would invite a human to file it a second time.
        A no-op when the adapter has no ``file_followup`` or the stage ran/returned nothing —
        a project that never opts into OPTIMIZE never reaches the loop at all.

        The suggestion schema has no title field (its shape is ``{description, rationale,
        disposition}``), so the issue title is the description's leading line, bounded — which
        also makes the dedupe fingerprint stable for the same suggestion restated at length.
        """
        file_followup = getattr(task_source, "file_followup", None)
        if not callable(file_followup):
            return []
        record = task.stages.get(Stage.OPTIMIZE)
        suggestions = (record.output or {}).get("suggestions") if record else None
        if not suggestions or not isinstance(suggestions, list):
            return []
        cap = self._followup_cap(run_id, task)
        filed: list[dict] = []  # real filings only — what the cap counts
        deduped: list[dict] = []
        for suggestion in suggestions:
            if not isinstance(suggestion, dict):
                continue
            # coerce: a model may emit non-strings, and the interactive lane validates nothing
            description = str(suggestion.get("description") or "").strip()
            if not description:
                continue
            title = suggestion_title(description)
            disposition = str(suggestion.get("disposition") or "").strip().casefold()
            if disposition != "file":
                # Surfaced in the completion note (``unfiled_suggestions``) too, so the
                # event is the audit trail rather than the only channel.
                self.store.append_event(
                    run_id,
                    {"ts": _now(), "type": "optimize_suggestion_not_filed", "run_id": run_id,
                     "task_id": task.task_id, "title": title,
                     "disposition": disposition or None,
                     "reason": "disposition is not 'file'"},
                )
                continue
            # Dedupe BEFORE the cap, and independent of it: a duplicate is never filed
            # either way, but the ORDER decides what the note and the event call it. With
            # the cap checked first, an earlier suggestion that exhausts the budget makes a
            # later duplicate read as "over per-task cap" — which invites a human to raise
            # the cap and file a second copy of an issue that already exists.
            if skip_fingerprints and self._issue_fingerprint(title) in skip_fingerprints:
                self.store.append_event(
                    run_id,
                    {"ts": _now(), "type": "optimize_suggestion_deduped", "run_id": run_id,
                     "task_id": task.task_id, "title": title},
                )
                # Deliberately NOT counted against the cap: a duplicate already has an issue,
                # so suppressing it must not also cost a later suggestion its budget.
                deduped.append({"title": title, "deduped": True})
                continue
            if len(filed) >= cap:
                self.store.append_event(
                    run_id,
                    {"ts": _now(), "type": "optimize_suggestion_not_filed", "run_id": run_id,
                     "task_id": task.task_id, "title": title,
                     "disposition": disposition, "reason": "over per-task cap"},
                )
                continue
            body = (
                f"{description}\n\n"
                f"{str(suggestion.get('rationale') or '').strip()}\n\n"
                f"_Filed automatically from the {task.task_id} OPTIMIZE pass "
                f"({task.pr_url or 'PR'}) — an architectural change that pass deliberately "
                "did not apply._"
            )
            try:
                ref = file_followup(title=title, body=body, labels=["enhancement"])
            except Exception as exc:  # noqa: BLE001 - finalize must survive a flaky task source
                self.store.append_event(
                    run_id,
                    {"ts": _now(), "type": "optimize_suggestion_failed", "run_id": run_id,
                     "task_id": task.task_id, "title": title, "error": str(exc)},
                )
                filed.append({"title": title, "ref": None})
                continue
            self.store.append_event(
                run_id,
                {"ts": _now(), "type": "optimize_suggestion_filed", "run_id": run_id,
                 "task_id": task.task_id, "title": title, "ref": ref},
            )
            filed.append({"title": title, "ref": ref})
        return [*filed, *deduped]

    def _run_verification_commands(
        self, cwd: str | Path, *, timeout_s: int, run_id: str | None = None
    ) -> tuple[list[dict], list[dict]]:
        """Run every non-noop verification command declared by the project adapter.

        Shared by the pre-merge batch integration gate and the post-merge trunk gate so
        the two integrity checks cannot drift onto different command sets. A missing,
        raising, or no-op command getter is returned in ``skipped`` rather than silently
        disappearing; an invocation error is a red command result, never an exception.

        Each test command holds one of this machine's test slots, as TEST's do (#593); its
        ``timeout_s`` starts once it has one. ``run_id`` is the run whose events.jsonl records
        a wait; without it the limit applies unrecorded.
        """
        commands: list[dict] = []
        skipped: list[dict] = []
        suite_limit, _ = resolve_suite_limit(self.project)  # TEST reports an unusable one
        on_event = partial(self.store.append_event, run_id) if run_id is not None else None
        for name, getter in (
            ("test_unit", self.project.test_unit_cmd),
            ("test_e2e", getattr(self.project, "test_e2e_cmd", None)),
            ("test_shell", getattr(self.project, "test_shell_cmd", None)),
            ("typecheck", self.project.typecheck_cmd),
            ("types", getattr(self.project, "types_cmd", None)),
        ):
            if getter is None:
                skipped.append({"name": name, "reason": "absent"})
                continue
            try:
                argv = getter()
            except Exception:  # noqa: BLE001 - an adapter getter cannot break either gate
                skipped.append({"name": name, "reason": "getter_raised"})
                continue
            if not argv or argv == ["true"]:
                skipped.append({"name": name, "reason": "noop"})
                continue
            slot = (
                suite_slot(suite_limit, SlotUser(run_id=run_id), command=name,
                           on_event=on_event)
                if name.startswith("test_") else contextlib.nullcontext()
            )
            try:
                with slot:
                    proc = subprocess.run(  # noqa: S603
                        argv, cwd=str(cwd), capture_output=True, text=True, timeout=timeout_s
                    )
                rc = proc.returncode
                tail, truncated = _tail((proc.stdout or "") + (proc.stderr or ""))
            except (OSError, subprocess.SubprocessError) as exc:
                rc = -1
                tail, truncated = f"error ({type(exc).__name__}): {exc}", False
            commands.append(
                {
                    "name": name,
                    "argv": list(argv),
                    "rc": rc,
                    "output_tail": tail,
                    "truncated": truncated,
                }
            )
        return commands, skipped

    def _run_batch_install(
        self, cwd: str | Path, *, timeout_s: int
    ) -> tuple[dict | None, dict | None]:
        """Prepare a fresh composite worktree using only the adapter's install argv."""
        getter = getattr(self.project, "install_cmd", None)
        if getter is None:
            return None, {"name": "install", "reason": "absent"}
        try:
            argv = getter()
        except Exception:  # noqa: BLE001 - a project getter cannot escape finalization
            return None, {"name": "install", "reason": "getter_raised"}
        if not argv or argv == ["true"]:
            return None, {"name": "install", "reason": "noop"}
        try:
            proc = subprocess.run(  # noqa: S603
                argv, cwd=str(cwd), capture_output=True, text=True, timeout=timeout_s
            )
            rc = proc.returncode
            tail, truncated = _tail((proc.stdout or "") + (proc.stderr or ""))
        except (OSError, subprocess.SubprocessError) as exc:
            rc = -1
            tail, truncated = f"error ({type(exc).__name__}): {exc}", False
        return {
            "name": "install", "argv": list(argv), "rc": rc,
            "output_tail": tail, "truncated": truncated,
        }, None

    def _batch_branch_entries(
        self, run: Run
    ) -> tuple[list[dict], list[dict], list[dict]]:
        """Completed leaf-task branches in stable dependency order, plus every omission.

        Decomposition umbrellas deliberately have no branch of their own. Failed/rejected
        tasks and a completed non-code task can likewise have nothing to compose; keeping
        those omissions in the result makes the gate's exact input auditable without
        turning an expected umbrella into a false red.
        """
        ref_order = {ref.task_id: index for index, ref in enumerate(run.task_refs)}
        remaining = set(ref_order)
        ordered: list[str] = []
        while remaining:
            ready = [
                task_id
                for task_id in remaining
                if not (set(run.dependency_graph.get(task_id, ())) & remaining)
            ]
            # The graph was validated on task registration; retain a defensive fallback so
            # a legacy/corrupt graph cannot wedge finalization forever.
            if not ready:
                ready = list(remaining)
            ready.sort(key=ref_order.__getitem__)
            ordered.extend(ready)
            remaining.difference_update(ready)

        entries: list[dict] = []
        skipped_tasks: list[dict] = []
        input_errors: list[dict] = []
        states = {ref.task_id: ref.state for ref in run.task_refs}
        for task_id in ordered:
            if states[task_id] is not TaskState.COMPLETED:
                skipped_tasks.append(
                    {"task_id": task_id, "reason": f"state_{states[task_id].value}"}
                )
                continue
            try:
                task = self.store.load_task(run.run_id, task_id)
            except Exception as exc:  # noqa: BLE001 - report an unreadable branch input
                input_errors.append(
                    {"task_id": task_id, "reason": f"task_unreadable:{type(exc).__name__}"}
                )
                continue
            if task.decomposition_children:
                skipped_tasks.append({"task_id": task_id, "reason": "decomposition_umbrella"})
                continue
            branch = (task.context or {}).get("branch")
            if not isinstance(branch, str) or not branch.strip():
                target = input_errors if Stage.INTAKE in task.pipeline else skipped_tasks
                target.append({"task_id": task_id, "reason": "no_branch"})
                continue
            entries.append({"task_id": task_id, "branch": branch.strip()})
        return entries, skipped_tasks, input_errors

    @staticmethod
    def _git_command_result(name: str, argv: list[str], proc: subprocess.CompletedProcess) -> dict:
        tail, truncated = _tail((proc.stdout or "") + (proc.stderr or ""))
        return {
            "name": name,
            "argv": argv,
            "rc": proc.returncode,
            "output_tail": tail,
            "truncated": truncated,
        }

    @staticmethod
    def _remove_scratch_worktree(repo_root: str, scratch: Path) -> dict:
        """Best-effort physical and administrative cleanup for a gate worktree."""
        cleanup: dict = {"attempted": True, "rc": None}
        try:
            removed = run_git(repo_root, "worktree", "remove", "--force", str(scratch))
        except (OSError, subprocess.SubprocessError) as exc:
            cleanup.update(rc=-1, error=f"{type(exc).__name__}: {exc}")
        else:
            cleanup.update(rc=removed.returncode)
            if removed.returncode != 0:
                tail, truncated = _tail((removed.stdout or "") + (removed.stderr or ""))
                cleanup.update(output_tail=tail, truncated=truncated)
        # Clear a stale administrative entry even if removal failed; TemporaryDirectory
        # handles the physical path best-effort after this method returns.
        with contextlib.suppress(Exception):
            run_git(repo_root, "worktree", "prune")
        return cleanup

    def _compose_batch_branches(
        self, entries: list[dict], *, timeout_s: int, run_id: str
    ) -> tuple[list[dict], list[dict], dict]:
        """Compose ``entries`` over current trunk and verify the disposable worktree."""
        commands: list[dict] = []
        skipped: list[dict] = []
        cleanup: dict = {"attempted": False, "rc": None}
        repo_candidate = str(getattr(self.project, "repo_root", None) or ".")
        try:
            top = run_git(repo_candidate, "rev-parse", "--show-toplevel")
        except (OSError, subprocess.SubprocessError) as exc:
            commands.append(
                {"name": "repo_check", "argv": ["git", "rev-parse", "--show-toplevel"],
                 "rc": -1, "output_tail": f"error ({type(exc).__name__}): {exc}",
                 "truncated": False}
            )
            return commands, skipped, cleanup
        commands.append(
            self._git_command_result(
                "repo_check", ["git", "rev-parse", "--show-toplevel"], top
            )
        )
        if top.returncode != 0:
            return commands, skipped, cleanup
        repo_root = top.stdout.strip()

        with tempfile.TemporaryDirectory(
            prefix="sous-batch-integration-", ignore_cleanup_errors=True
        ) as temp_root:
            scratch = Path(temp_root) / "worktree"
            add_argv = ["git", "worktree", "add", "--detach", str(scratch), "HEAD"]
            try:
                add = run_git(repo_root, "worktree", "add", "--detach", str(scratch), "HEAD")
            except (OSError, subprocess.SubprocessError) as exc:
                commands.append(
                    {"name": "scratch_setup", "argv": add_argv, "rc": -1,
                     "output_tail": f"error ({type(exc).__name__}): {exc}",
                     "truncated": False}
                )
                cleanup = self._remove_scratch_worktree(repo_root, scratch)
                return commands, skipped, cleanup
            commands.append(self._git_command_result("scratch_setup", add_argv, add))
            if add.returncode != 0:
                cleanup = self._remove_scratch_worktree(repo_root, scratch)
                return commands, skipped, cleanup

            try:
                composition_green = True
                for entry in entries:
                    branch = entry["branch"]
                    merge_args = (
                        "-c", "user.name=sous integration gate",
                        "-c", "user.email=sous-integration@invalid",
                        "-c", "commit.gpgSign=false",
                        "merge", "--no-edit", "--no-verify", branch,
                    )
                    merge_argv = ["git", *merge_args]
                    try:
                        merge = run_git(str(scratch), *merge_args)
                    except (OSError, subprocess.SubprocessError) as exc:
                        commands.append(
                            {"name": f"merge:{entry['task_id']}", "argv": merge_argv,
                             "rc": -1,
                             "output_tail": f"error ({type(exc).__name__}): {exc}",
                             "truncated": False}
                        )
                        composition_green = False
                        break
                    commands.append(
                        self._git_command_result(f"merge:{entry['task_id']}", merge_argv, merge)
                    )
                    if merge.returncode != 0:
                        with contextlib.suppress(Exception):
                            run_git(str(scratch), "merge", "--abort")
                        composition_green = False
                        break
                if composition_green:
                    install, install_skip = self._run_batch_install(
                        scratch, timeout_s=timeout_s
                    )
                    if install_skip is not None:
                        skipped.append(install_skip)
                    if install is not None:
                        commands.append(install)
                    if install is None or install["rc"] == 0:
                        verification, verification_skips = self._run_verification_commands(
                            scratch, timeout_s=timeout_s, run_id=run_id
                        )
                        commands.extend(verification)
                        skipped.extend(verification_skips)
                    else:
                        skipped.append({"name": "verification", "reason": "install_red"})
                else:
                    skipped.append({"name": "verification", "reason": "composition_red"})
            finally:
                cleanup = self._remove_scratch_worktree(repo_root, scratch)
        return commands, skipped, cleanup

    def batch_integration_gate(self, run_id: str, *, timeout_s: int = 1800) -> dict:
        """Pre-merge batch gate (#370): compose completed branches, verify, report, file.

        A dedicated lock spans composition through filing. Concurrent/repeated finalizers
        therefore run the expensive gate once and cannot create duplicate tracker issues.
        A retry of a failed task (#698) changes what the batch contains, so a receipt from
        before the latest one does not count and the gate runs again.
        The detailed result is retained as ``batch-integration-gate.json`` in the run log.
        """
        artifact = self.store.root / "batch-integration-gate.json"
        lock_key = self.store.root / f"batch-integration-{run_id}"
        with self.store.with_lock(lock_key):
            prior_receipt = next(
                (
                    event
                    for event in _since_last_retry(self.store.read_events(run_id))[0]
                    if event.get("type")
                    in {"batch_integration_gate_ran", "batch_integration_gate_skipped"}
                ),
                None,
            )
            if prior_receipt is not None:
                with contextlib.suppress(OSError, ValueError, TypeError):
                    result = json.loads(artifact.read_text(encoding="utf-8"))
                    result["deduped"] = True
                    return result
                return {
                    "run_id": run_id,
                    "green": bool(prior_receipt.get("green", True)),
                    "deduped": True,
                    "filed": prior_receipt.get("filed"),
                }

            run = self.store.load_run(run_id)
            entries, skipped_tasks, input_errors = self._batch_branch_entries(run)
            if len(run.task_refs) < 2:
                reason = "single_task_run"
                result = {
                    "run_id": run_id, "green": True, "reason": reason,
                    "branches": entries, "skipped_tasks": skipped_tasks,
                    "input_errors": input_errors, "commands": [], "failing": [],
                    "skipped": [], "cleanup": None, "filed": None, "deduped": False,
                }
                self.store.write_run_artifact(
                    "batch-integration-gate.json", json.dumps(result, indent=2)
                )
                self.store.append_event(
                    run_id,
                    {"ts": _now(), "type": "batch_integration_gate_skipped",
                     "run_id": run_id, "green": True, "reason": reason,
                     "branch_count": len(entries), "skipped_tasks": skipped_tasks},
                )
                return result

            if input_errors:
                commands = [
                    {"name": f"branch_input:{error['task_id']}", "argv": [], "rc": -1,
                     "output_tail": error["reason"], "truncated": False}
                    for error in input_errors
                ]
                failing = [command["name"] for command in commands]
                result = {
                    "run_id": run_id, "green": False, "reason": "branch_inputs_invalid",
                    "branches": entries, "skipped_tasks": skipped_tasks,
                    "input_errors": input_errors, "commands": commands, "failing": failing,
                    "skipped": [{"name": "verification", "reason": "branch_inputs_invalid"}],
                    "cleanup": None, "filed": None, "deduped": False,
                }
                self.store.append_event(
                    run_id,
                    {"ts": _now(), "type": "batch_integration_gate_red", "run_id": run_id,
                     "failing": failing, "branches": entries,
                     "input_errors": input_errors},
                )
                result["filed"] = self._file_batch_integration_fix(
                    run_id, commands, failing, entries
                )
                self.store.write_run_artifact(
                    "batch-integration-gate.json", json.dumps(result, indent=2)
                )
                self.store.append_event(
                    run_id,
                    {"ts": _now(), "type": "batch_integration_gate_ran", "run_id": run_id,
                     "green": False, "failing": failing, "branches": entries,
                     "commands": [{"name": c["name"], "rc": c["rc"]} for c in commands],
                     "skipped": result["skipped"], "filed": result["filed"]},
                )
                return result

            if len(entries) < 2:
                reason = (
                    "fewer_than_two_completed_branches"
                )
                result = {
                    "run_id": run_id, "green": True, "reason": reason,
                    "branches": entries, "skipped_tasks": skipped_tasks,
                    "input_errors": [], "commands": [], "failing": [], "skipped": [],
                    "cleanup": None, "filed": None, "deduped": False,
                }
                self.store.write_run_artifact(
                    "batch-integration-gate.json", json.dumps(result, indent=2)
                )
                self.store.append_event(
                    run_id,
                    {"ts": _now(), "type": "batch_integration_gate_skipped",
                     "run_id": run_id, "green": True, "reason": reason,
                     "branch_count": len(entries), "skipped_tasks": skipped_tasks},
                )
                return result

            commands, skipped, cleanup = self._compose_batch_branches(
                entries, timeout_s=timeout_s, run_id=run_id
            )
            failing = [command["name"] for command in commands if command["rc"] != 0]
            green = not failing
            result = {
                "run_id": run_id, "green": green, "reason": None,
                "branches": entries, "skipped_tasks": skipped_tasks,
                "input_errors": [], "commands": commands, "failing": failing,
                "skipped": skipped,
                "cleanup": cleanup, "filed": None, "deduped": False,
            }
            if not green:
                self.store.append_event(
                    run_id,
                    {"ts": _now(), "type": "batch_integration_gate_red", "run_id": run_id,
                     "failing": failing, "branches": entries},
                )
                result["filed"] = self._file_batch_integration_fix(
                    run_id, commands, failing, entries
                )
            self.store.write_run_artifact(
                "batch-integration-gate.json", json.dumps(result, indent=2)
            )
            self.store.append_event(
                run_id,
                {"ts": _now(), "type": "batch_integration_gate_ran", "run_id": run_id,
                 "green": green, "failing": failing, "branches": entries,
                 "commands": [{"name": c["name"], "rc": c["rc"]} for c in commands],
                 "skipped": skipped, "filed": result["filed"]},
            )
            return result

    def _file_batch_integration_fix(
        self, run_id: str, commands: list[dict], failing: list[str], branches: list[dict]
    ) -> str | None:
        """Best-effort, crash-idempotent filing for a red pre-merge batch gate.

        The intent is durable before the external side effect. A recovery that finds an
        intent without a receipt asks the task source to create-or-look-up the follow-up
        under the same key, closing the crash window between those two operations.

        After a retry of a failed task (#698) the gate runs again: red for the same operations
        is the bug already filed, so that one is returned, and anything else files a new bug
        under its own key.
        """
        all_events = self.store.read_events(run_id)
        events, retry_round = _since_last_retry(all_events)
        prior = next(
            (
                event
                for event in events
                if event.get("type") == "batch_integration_gate_fix_filed"
            ),
            None,
        )
        if prior is not None:
            return prior.get("ref")
        same = next(
            (
                event
                for event in reversed(all_events)
                if event.get("type") == "batch_integration_gate_fix_filed"
                and sorted(event.get("failing") or []) == sorted(failing)
            ),
            None,
        )
        if same is not None:
            self.store.append_event(
                run_id,
                {"ts": _now(), "type": "batch_integration_gate_fix_reused", "run_id": run_id,
                 "ref": same.get("ref"), "failing": failing, "retry_round": retry_round},
            )
            return same.get("ref")
        task_source = getattr(self.project, "task_source", None)
        file_followup = getattr(task_source, "file_followup", None)
        file_followup_keyed = getattr(task_source, "file_followup_keyed", None)
        if not callable(file_followup) and not callable(file_followup_keyed):
            return None
        title = f"Pre-merge batch integration gate red: {', '.join(failing)} (run {run_id})"
        lines = [
            f"The pre-merge integration gate for run `{run_id}` is **red**. The completed "
            "task branches do not compose into a verified batch, even though each task was "
            "reviewed independently (#370).",
            "",
            f"**Failing operations:** {', '.join(failing) or 'unknown'}",
            "",
        ]
        for command in commands:
            if command["rc"] == 0:
                continue
            trunc = " (last lines only)" if command.get("truncated") else ""
            lines.extend(
                [
                    f"### `{command['name']}` — rc={command['rc']}",
                    f"`{' '.join(command['argv'])}`",
                    "",
                    f"```\n{command['output_tail']}\n```{trunc}",
                    "",
                ]
            )
        lines.append("**Completed branches composed in dependency order:**")
        lines.extend(
            f"- `{entry['task_id']}` — `{entry['branch']}`" for entry in branches
        )
        lines.extend(["", "_Filed automatically by the pre-merge batch gate (#370)._"])
        intent = next(
            (
                event
                for event in events
                if event.get("type") == "batch_integration_gate_fix_filing_intent"
            ),
            None,
        )
        idempotency_key = (
            str(intent["idempotency_key"])
            if intent is not None and intent.get("idempotency_key")
            else f"batch-integration-gate-fix:{run_id}"
            + (f":retry{retry_round}" if retry_round else "")
        )
        recovering = intent is not None
        if not recovering:
            self.store.append_event(
                run_id,
                {"ts": _now(), "type": "batch_integration_gate_fix_filing_intent",
                 "run_id": run_id, "title": title,
                 "idempotency_key": idempotency_key, "failing": failing},
            )
        if recovering and not callable(file_followup_keyed):
            self.store.append_event(
                run_id,
                {"ts": _now(), "type": "batch_integration_gate_fix_recovery_skipped",
                 "run_id": run_id, "title": title,
                 "idempotency_key": idempotency_key,
                 "reason": "task_source_has_no_keyed_followup_hook"},
            )
            return None
        try:
            if callable(file_followup_keyed):
                ref = file_followup_keyed(
                    title=title,
                    body="\n".join(lines),
                    labels=["bug"],
                    idempotency_key=idempotency_key,
                )
            else:
                assert callable(file_followup)
                ref = file_followup(
                    title=title,
                    body="\n".join(lines),
                    labels=["bug"],
                )
            if not ref:
                raise RuntimeError("file_followup returned no reference")
        except Exception as exc:  # noqa: BLE001 - finalization survives a flaky task source
            self.store.append_event(
                run_id,
                {"ts": _now(), "type": "followup_failed", "run_id": run_id,
                 "title": title, "idempotency_key": idempotency_key,
                 "error": str(exc)},
            )
            return None
        self.store.append_event(
            run_id,
            {"ts": _now(), "type": "batch_integration_gate_fix_filed", "run_id": run_id,
             "title": title, "ref": ref, "idempotency_key": idempotency_key,
             "failing": failing},
        )
        return ref

    def trunk_gate(
        self, run_id: str, *, cwd: str | Path, file_fix: bool = True,
        timeout_s: int = 1800,
    ) -> dict:
        """Post-merge integrity gate (#229): shell the PROJECT ADAPTER's declared
        verification commands over an already-merged trunk checkout (``cwd``) and,
        when trunk is red and ``file_fix`` is set, auto-file a single remediation task
        so a cross-task integration break is caught before a human reads CI.

        Runs the always-present ``test_unit_cmd``/``typecheck_cmd`` pair plus the
        optional ``test_shell_cmd``/``test_e2e_cmd`` and the duck-typed ``types_cmd``
        (the static-typing leg distinct from the linter, #243) when the adapter declares
        them non-noop — each via ``subprocess.run`` mirroring ``_run_infra_reset``. The
        engine stays project-agnostic (only adapter argv, never a hardcoded
        pytest/ruff/mypy) and NEVER calls a model. A gate with no runnable command (every
        command the ``['true']`` sentinel) has nothing to fail and is reported green.

        Every leg the gate does NOT run — an adapter without the method (a pre-#243 adapter
        has no ``types_cmd``), a getter that raised, or the ``['true']``/empty no-op
        sentinel — is recorded in ``skipped:[{name, reason}]`` (never-silent), so a reader
        can distinguish an absent/skipped leg from one that ran green.

        Returns a rollup ``{run_id, green, cwd, commands:[{name, argv, rc, output_tail,
        truncated}], failing, skipped, file_fix, filed, deduped}``. ``green`` is every command
        exiting 0; a command whose invocation raises (missing binary, timeout) is recorded
        red with the error in its tail. Best-effort filing mirrors ``_file_review_followups``
        (``ref=None`` + a ``followup_failed`` event on a raising task source, never a crash)
        and dedups on a prior ``trunk_gate_fix_filed`` event so a re-invocation never files
        the fix twice.

        A ``cwd`` that is not an existing directory is a misconfigured invocation, not a
        red trunk: the gate reports red (synthetic ``cwd_check`` command, ``rc=-1``) and
        emits ``trunk_gate_error``/``reason=cwd_not_found`` rather than silently running the
        commands against the process's own cwd — and files nothing (there is nothing to
        remediate)."""
        cwd_path = Path(cwd)
        # Caller contract (never-silent): the invoker must ensure the merged-trunk checkout
        # exists. If it does not, `subprocess.run(cwd=None, …)` would silently verify the
        # PROCESS's own cwd — a different tree than requested — and could report green while
        # having tested the wrong checkout. The gate must never verify a tree other than the
        # one it was asked to. So a missing cwd is reported red (a misconfigured invocation),
        # with nothing to remediate — the invocation itself is wrong, not the trunk — hence no
        # filing. The CLI still exits non-zero on `green=False` so it can't be mistaken for a
        # pass.
        if not cwd_path.is_dir():
            self.store.append_event(
                run_id,
                {"ts": _now(), "type": "trunk_gate_error", "run_id": run_id,
                 "cwd": str(cwd_path), "reason": "cwd_not_found"},
            )
            return {
                "run_id": run_id, "green": False, "cwd": str(cwd_path),
                "commands": [{"name": "cwd_check", "argv": [], "rc": -1,
                              "output_tail": f"cwd not found: {cwd_path}",
                              "truncated": False}],
                "failing": ["cwd_check"], "file_fix": file_fix, "filed": None,
                "deduped": False,
            }
        commands, skipped = self._run_verification_commands(
            cwd_path, timeout_s=timeout_s, run_id=run_id
        )

        # `all([])` is True: a gate with nothing to run is not "red" — auto-filing on an
        # empty command set would be a false alarm, so an empty gate reports green.
        green = all(c["rc"] == 0 for c in commands)
        failing = [c["name"] for c in commands if c["rc"] != 0]
        self.store.append_event(
            run_id,
            {"ts": _now(), "type": "trunk_gate_ran", "run_id": run_id, "cwd": str(cwd_path),
             "green": green, "failing": failing,
             "commands": [{"name": c["name"], "rc": c["rc"]} for c in commands],
             "skipped": skipped},
        )
        result: dict = {
            "run_id": run_id, "green": green, "cwd": str(cwd_path), "commands": commands,
            "failing": failing, "skipped": skipped, "file_fix": file_fix, "filed": None,
            "deduped": False,
        }
        if green:
            return result

        # Red: state the red rollup regardless of whether we go on to file.
        self.store.append_event(
            run_id,
            {"ts": _now(), "type": "trunk_gate_red", "run_id": run_id, "cwd": str(cwd_path),
             "failing": failing},
        )
        if not file_fix:
            return result

        # Light dedup (never-silent): a prior successful filing for this run means the fix
        # task already exists — skip a second one and say so, rather than spawn duplicates.
        prior = next(
            (e for e in self.store.read_events(run_id)
             if e.get("type") == "trunk_gate_fix_filed"),
            None,
        )
        if prior is not None:
            result["deduped"] = True
            result["filed"] = prior.get("ref")
            self.store.append_event(
                run_id,
                {"ts": _now(), "type": "trunk_gate_fix_skipped_duplicate", "run_id": run_id,
                 "existing_ref": prior.get("ref")},
            )
            return result

        result["filed"] = self._file_trunk_gate_fix(run_id, commands, failing)
        return result

    def _file_trunk_gate_fix(
        self, run_id: str, commands: list[dict], failing: list[str]
    ) -> str | None:
        """File the single post-merge remediation issue for a red trunk (#229). Best-effort
        exactly like ``_file_review_followups``: a missing/raising ``file_followup`` yields
        ``ref=None`` (with a ``followup_failed`` event on a raise) and never crashes; a
        successful filing emits ``trunk_gate_fix_filed`` — also the dedup marker."""
        task_source = getattr(self.project, "task_source", None)
        file_followup = getattr(task_source, "file_followup", None)
        if not callable(file_followup):
            return None
        title = f"Post-merge trunk gate red: {', '.join(failing) or 'unknown'} (run {run_id})"
        body = self._render_trunk_gate_fix_body(run_id, commands, failing)
        try:
            ref = file_followup(title=title, body=body, labels=["bug"])
        except Exception as exc:  # noqa: BLE001 - the gate must survive a flaky task source
            self.store.append_event(
                run_id,
                {"ts": _now(), "type": "followup_failed", "run_id": run_id,
                 "title": title, "error": str(exc)},
            )
            return None
        self.store.append_event(
            run_id,
            {"ts": _now(), "type": "trunk_gate_fix_filed", "run_id": run_id,
             "title": title, "ref": ref, "failing": failing},
        )
        return ref

    def _render_trunk_gate_fix_body(
        self, run_id: str, commands: list[dict], failing: list[str]
    ) -> str:
        """The remediation issue body: the failing command names + output tails, the run id,
        and the batch's task/PR-URL list so the fixer has the integration context (#216/#229)."""
        lines = [
            f"The post-merge trunk gate for run `{run_id}` is **red**: the merged trunk fails "
            f"verification even though each task's PR was individually green — a cross-task "
            f"integration break (#216/#229).",
            "",
            f"**Failing commands:** {', '.join(failing) or 'unknown'}",
            "",
        ]
        for c in commands:
            if c["rc"] == 0:
                continue
            trunc = " (last lines only)" if c.get("truncated") else ""
            lines += [
                f"### `{c['name']}` — rc={c['rc']}",
                f"`{' '.join(c['argv'])}`",
                "",
                f"```\n{c['output_tail']}\n```{trunc}",
                "",
            ]
        batch = self._batch_task_pr_list(run_id)
        if batch:
            lines.append("**Batch tasks merged into this trunk:**")
            lines += [f"- `{e['task_id']}` — {e['pr_url'] or '(no PR)'}" for e in batch]
            lines.append("")
        lines.append("_Filed automatically by the post-merge trunk gate (#229)._")
        return "\n".join(lines)

    def _batch_task_pr_list(self, run_id: str) -> list[dict]:
        """The run's ``task_id``/PR-URL pairs, for trunk-gate remediation context.
        Best-effort: a missing run or an unreadable task doc degrades to fewer/absent
        entries rather than crashing the gate's filing path."""
        out: list[dict] = []
        try:
            run = self.store.load_run(run_id)
        except Exception:  # noqa: BLE001 - context enrichment must never break filing
            return out
        for ref in run.task_refs:
            try:
                doc = self.store.load_task(run_id, ref.task_id)
            except Exception:  # noqa: BLE001 - one unreadable task doc must not drop the rest
                out.append({"task_id": ref.task_id, "pr_url": None})
                continue
            out.append({"task_id": ref.task_id, "pr_url": doc.pr_url})
        return out

    def _publish_completion_note(
        self, run_id: str, task: Task, task_source: object, body: str,
        followups: list[dict], cut_filings: Mapping[str, Mapping[str, str | None]],
    ) -> None:
        """Persist the run's completion evidence, then publish it via the adapter's
        ``publish_note`` hook. Failure is logged, never fatal to finalize.

        Persist-then-publish (#357): the note carries the review findings the engine
        deliberately does NOT file (``fix_now``/``drop``/over the #188 cap), so publishing
        was a single point of failure for that whole class of output — on ``batch-codex-3``
        every note failed and three valid findings reached nobody. The rendered note is now
        written to ``stages/<task>/completion-note.md`` FIRST, and always — including when
        the adapter exposes no ``publish_note`` hook at all — so the payload is durable
        independent of delivery. Both outcomes are evented with the unfiled findings inline
        (``completion_note_published`` / ``completion_note_failed``), so ``events.jsonl``
        alone answers "what did this run tell me that I never saw?" and a delivered note
        never reads like one that was never attempted.

        Takes the ALREADY-RENDERED note (#359) rather than rendering it here: the caller
        also feeds the same markdown to the ``task_completed`` alert, and rendering it twice
        would risk the note published to the PR and the note mailed to the operator drifting
        apart. ``followups`` and ``cut_filings`` (what ``_file_cut_work`` returned) are still
        needed to compute the unfiled set for the events."""
        unfiled = unfiled_cut_work(task, cut_filings) + unfiled_findings(
            (task.stages[Stage.REVIEW].output or {}) if Stage.REVIEW in task.stages else {},
            followups,
            task.review_fixups,
            task.carried_review_filings,
            filed_cut_work(cut_filings),
        )
        note_file: str | None = None
        try:
            note_file = str(self.store.write_completion_note(task.task_id, body))
        except Exception as exc:  # noqa: BLE001 - an unwritable log dir must not break finalize
            self.store.append_event(
                run_id,
                {"ts": _now(), "type": "completion_note_persist_failed", "level": "warning",
                 "run_id": run_id, "task_id": task.task_id, "error": str(exc)},
            )
        publish_note = getattr(task_source, "publish_note", None)
        if not callable(publish_note):
            return
        try:
            publish_note(task.task_id, body, pr_url=task.pr_url)
        except Exception as exc:  # noqa: BLE001 - finalize must survive a flaky task source
            self.store.append_event(
                run_id,
                {"ts": _now(), "type": "completion_note_failed", "level": "warning",
                 "run_id": run_id, "task_id": task.task_id, "error": str(exc),
                 # The payload, not just the fact of the failure: an undelivered note's
                 # unfiled findings have no other channel to a human.
                 "note_file": note_file, "unfiled": unfiled, "unfiled_count": len(unfiled)},
            )
        else:
            self.store.append_event(
                run_id,
                {"ts": _now(), "type": "completion_note_published", "run_id": run_id,
                 "task_id": task.task_id, "note_file": note_file,
                 "unfiled_count": len(unfiled)},
            )

    def _maybe_publish_progress(self, run_id: str, task: Task) -> None:
        """Mid-run progress commentary (#64): if the run opted in (``progress_comments``)
        and the task source exposes ``publish_progress``, upsert a compact progress body onto
        the driving issue/PR. Throttled per (run, task) and best-effort — a missing hook, a
        disabled run, or a RAISING hook NEVER breaks record() (mirrors ``publish_note``);
        each attempt is evented (``progress_published`` / ``progress_publish_failed``)."""
        run = self.store.load_run(run_id)
        if not getattr(run, "progress_comments", False):
            return
        publish = getattr(self.project.task_source, "publish_progress", None)
        if not callable(publish) or task.issue_number is None:
            return
        # Throttle: skip a rapid successive publish unless the task is now terminal — the
        # final state must always land, whatever the timing.
        key = (run_id, task.task_id)
        now = time.monotonic()
        last = self._last_progress_at.get(key)
        if (
            not task.is_terminal
            and last is not None
            and (now - last) < self.progress_throttle_s
        ):
            return
        marker = f"orchestrator:progress:{task.task_id}"
        body = render_progress(task)
        try:
            publish(task.task_id, body, marker=marker, pr_url=task.pr_url)
        except Exception as exc:  # noqa: BLE001 - progress commentary must never break a run
            self.store.append_event(
                run_id,
                {"ts": _now(), "type": "progress_publish_failed", "run_id": run_id,
                 "task_id": task.task_id, "error": str(exc)},
            )
            return
        self._last_progress_at[key] = now
        self.store.append_event(
            run_id,
            {"ts": _now(), "type": "progress_published", "run_id": run_id,
             "task_id": task.task_id, "target": "pr" if task.pr_url else "issue",
             "task_state": task.state.value},
        )

    # --- cross-run learnings KB (#72) ----------------------------------------
    def _learnings_kb_enabled(self) -> bool:
        """Feature gate: the engine param AND the live ``ORCHESTRATOR_NO_LEARNINGS_KB``
        env escape hatch (read here, not cached, so a run can be toggled by environment)."""
        if not self.use_learnings_kb:
            return False
        return os.environ.get("ORCHESTRATOR_NO_LEARNINGS_KB", "").strip().lower() not in (
            "1", "true", "yes", "on",
        )

    def _learnings_kb_path(self) -> Path:
        """The per-project KB file. Default ``<runs-root>/learnings-kb.jsonl``, where the
        runs-root is this run's SHARED root (#523): the project level above the date dir
        for a ``<project>/<date>/<run>`` store, the parent for a legacy ``runs/<run>`` one.
        A project may override via ``learnings_kb_path`` and ops via the
        ``ORCHESTRATOR_LEARNINGS_KB_PATH`` env var (both in resolve_kb_path)."""
        return resolve_kb_path(shared_root_for(self.store.root), self.project)

    def _task_labels(self, task: Task) -> list[str]:
        """Best-effort issue labels for KB recall (enriches the title tokens). Wrapped: a
        flaky/absent task source must never break a dispatch, so any failure yields []."""
        try:
            spec = self.project.task_source.resolve(task.task_id)
            return [str(x) for x in (getattr(spec, "labels", None) or [])]
        except Exception:  # noqa: BLE001 - recall enrichment must never break next_work
            return []

    def _recall_prior_learnings(self, task: Task) -> list[dict] | None:
        """Deterministic KB recall for a fresh task at intake: query by the task's title
        tokens (+ any reachable issue labels). Best-effort — a missing/corrupt KB or a raising
        query yields None (no fold), never an exception.

        This one recall serves every stage's prompt, and each stage is shown only its own
        lessons (#676). So the query names no stage, and at most two of the five hits may be
        about the same one; otherwise lessons for one stage can leave the others none.
        What matched but was left out is counted on ``prior_learnings_recalled``."""
        try:
            path = self._learnings_kb_path()
            if not path.exists():
                return None
            title_tokens = _kb_tokenize(task.title)
            for label in self._task_labels(task):
                title_tokens.extend(_kb_tokenize(label))
            query = {
                "files": list(task.context.get("files_changed") or []),
                "stage": None,
                "failure_kind": None,
                "title_tokens": title_tokens,
            }
            hits, skipped = recall_learnings(path, query, limit=5, per_stage=2)
            if hits or any(skipped.values()):
                self.store.append_event(
                    task.run_id,
                    {"ts": _now(), "type": "prior_learnings_recalled", "run_id": task.run_id,
                     "task_id": task.task_id, "count": len(hits),
                     **{f"skipped_{reason}": n for reason, n in skipped.items()}},
                )
            return hits or None
        except Exception as exc:  # noqa: BLE001 - recall must never break a dispatch
            self.store.append_event(
                task.run_id,
                {"ts": _now(), "type": "learnings_recall_failed", "run_id": task.run_id,
                 "task_id": task.task_id, "error": str(exc)},
            )
            return None

    def _harvest_task_learnings(self, run_id: str, task: Task) -> None:
        """Harvest a finished task's learnings into the durable KB (best-effort). Only tasks
        that actually LEARNED something have non-empty learnings — a clean first-pass task
        harvests nothing (harvest_from_task returns []), so no noise and no event. NEVER
        breaks finalize: a raising/corrupt KB is swallowed + evented.

        #384/#676: capacity/rate-limit notices and merge-conflict logs are dropped at harvest
        rather than persisted as learnings. That drop is not silent — the receipt carries
        ``skipped_capacity`` and ``skipped_merge_conflict``, and it is emitted even when EVERY
        learning was dropped (written empty), so "harvested nothing" and "filtered everything"
        never read alike."""
        if not self._learnings_kb_enabled():
            return
        skipped = sum(1 for text in task.learning_texts if is_capacity_notice(text))
        conflicts = sum(1 for text in task.learning_texts if is_merge_conflict_log(text))
        amended: list[dict] = []
        try:
            kb_path = self._learnings_kb_path()
            written = harvest_from_task(kb_path, task, run_id)
            if task.retries:  # #698: rows from the earlier ending still carry its outcome
                amended = append_amendments(kb_path, outcome_amendments(
                    read_kb_entries(kb_path), run_id=run_id, task=task))
        except Exception as exc:  # noqa: BLE001 - KB harvest must never break finalize
            self.store.append_event(
                run_id,
                {"ts": _now(), "type": "learnings_harvest_failed", "run_id": run_id,
                 "task_id": task.task_id, "error": str(exc)},
            )
            return
        if written or skipped or conflicts:
            self.store.append_event(
                run_id,
                {"ts": _now(), "type": "learnings_harvested", "run_id": run_id,
                 "task_id": task.task_id, "count": len(written),
                 "skipped_capacity": skipped, "skipped_merge_conflict": conflicts},
            )
        if amended:
            self.store.append_event(
                run_id,
                {"ts": _now(), "type": "learnings_outcome_amended", "run_id": run_id,
                 "task_id": task.task_id, "count": len(amended),
                 "task_outcome": task.state.value},
            )

    def _harvest_process_retrospective(self, run_id: str, task: Task) -> None:
        """Persist REVIEW's process lesson for deterministic cross-run recurrence checks."""
        if not self._learnings_kb_enabled():
            return
        try:
            written = harvest_process_retrospective(self._learnings_kb_path(), task, run_id)
        except Exception as exc:  # noqa: BLE001 - evidence harvest must never break finalize
            self.store.append_event(
                run_id,
                {"ts": _now(), "type": "process_harvest_failed", "run_id": run_id,
                 "task_id": task.task_id, "error": str(exc)},
            )
            return
        if written:
            self.store.append_event(
                run_id,
                {"ts": _now(), "type": "process_harvested", "run_id": run_id,
                 "task_id": task.task_id, "count": len(written)},
            )

    def _meta_proposals_path(self) -> Path:
        """Return the filing ledger beside the resolved cross-run learnings KB."""
        return self._learnings_kb_path().with_name("meta-proposals.jsonl")

    def _file_meta_proposals(self, run_id: str) -> None:
        """Report recurring process complaints through the engine's task source.

        A cluster is filed once, then KEPT CURRENT rather than going quiet (#406): later
        evidence is appended as a comment to the tracked issue, and a recurrence after
        that issue was CLOSED files a fresh one. Every decision leaves a receipt, because
        the failure this replaces was silent — a run that suppressed a dozen accumulated
        lessons and a run with genuinely nothing new produced identical (empty) logs. The
        ledger row carries the evidence watermark that separates those two cases.

        Detection and reporting are best-effort run-finalize effects. A successful tracker
        reference is ledgered; a missing/raising hook is non-fatal and leaves the cluster
        eligible for a later run to retry. Each cluster's ledger read, external call, and
        ledger append share one guard so concurrent finalizers cannot file duplicates.
        """
        if not self._learnings_kb_enabled():
            return
        try:
            entries = read_kb_entries(self._learnings_kb_path())
            proposals = recurring_proposals(entries)
            withheld = withheld_clusters(entries)
            ledger_path = self._meta_proposals_path()
        except Exception as exc:  # noqa: BLE001 - detection is best-effort evidence-out
            self.store.append_event(
                run_id,
                {"ts": _now(), "type": "meta_proposal_failed", "severity": "warning",
                 "run_id": run_id,
                 "error": str(exc)},
            )
            return
        # The min_runs floor is a real suppression, so it gets a receipt too: a
        # single-run cluster is invisible outside the KB JSONL without one.
        for cluster in withheld:
            self.store.append_event(
                run_id,
                {"ts": _now(), "type": "meta_proposal_withheld", "run_id": run_id,
                 "key": cluster["key"], "title": proposal_title(cluster),
                 "runs": cluster["runs"], "evidence": len(cluster["evidence"]),
                 "reason": "below min_runs threshold"},
            )
        file_followup = getattr(self.meta_task_source, "file_followup", None)
        if not callable(file_followup):
            for proposal in proposals:
                self.store.append_event(
                    run_id,
                    {"ts": _now(), "type": "meta_proposal_failed", "severity": "warning",
                     "run_id": run_id, "key": proposal["key"],
                     "title": proposal_title(proposal),
                     "error": "engine task source has no file_followup hook"},
                )
            return
        for proposal in proposals:
            title = proposal_title(proposal)
            try:
                with proposal_filing_guard(ledger_path, proposal["key"]) as filing:
                    event = self._report_meta_proposal(
                        proposal, filing, title=title, ledger_path=ledger_path,
                        run_id=run_id, file_followup=file_followup,
                    )
            except Exception as exc:  # noqa: BLE001 - filing must never break finalize
                self.store.append_event(
                    run_id,
                    {"ts": _now(), "type": "meta_proposal_failed", "severity": "warning",
                     "run_id": run_id,
                     "key": proposal["key"], "title": title, "error": str(exc)},
                )
                continue
            self.store.append_event(run_id, event)

    def _report_meta_proposal(
        self,
        proposal: dict,
        filing: dict | None,
        *,
        title: str,
        ledger_path: Path,
        run_id: str,
        file_followup: Callable[..., str | None],
    ) -> dict:
        """Carry ONE cluster to the tracker and return the event describing what happened.

        Called with the cluster's filing guard held, so the ledger row it was handed
        cannot change underneath it. Raises on any failure — the caller turns that into
        the warning-grade ``meta_proposal_failed`` receipt and leaves the cluster
        eligible for a later run.
        """
        key = str(proposal["key"])
        base = {"ts": _now(), "run_id": run_id, "key": key, "title": title}
        watermark = evidence_watermark(proposal)
        total = len(proposal["evidence"])

        if filing is None:
            ref = file_followup(
                title=title,
                body=proposal_body(proposal),
                labels=["meta-authoring", "enhancement"],
            )
            self._ledger_meta_filing(
                ledger_path, key, ref, run_id=run_id, action="filed", watermark=watermark
            )
            return {**base, "type": "meta_proposal_filed", "ref": str(ref),
                    "evidence": total}

        prior_ref = str(filing.get("ref") or "")
        fresh = new_evidence(proposal, filing)
        if not fresh:
            # Clean and never-looked must not read alike (#322): say the cluster was
            # examined and how much evidence its filed issue already covers.
            return {**base, "type": "meta_proposal_skipped", "ref": prior_ref,
                    "evidence": total,
                    "evidence_reported": int(filing.get("evidence_count") or 0),
                    "reason": "no evidence newer than the last filing"}

        if self._tracked_issue_state(prior_ref) == "closed":
            # The lesson was addressed and recurred anyway: genuinely new work, not a
            # duplicate of a resolved issue.
            ref = file_followup(
                title=title,
                body=proposal_body(proposal, prior_ref=prior_ref),
                labels=["meta-authoring", "enhancement"],
            )
            self._ledger_meta_filing(
                ledger_path, key, ref, run_id=run_id, action="refiled",
                watermark=watermark, prior_ref=prior_ref,
            )
            return {**base, "type": "meta_proposal_refiled", "ref": str(ref),
                    "prior_ref": prior_ref, "new_evidence": len(fresh), "evidence": total}

        comment_on_ref = getattr(self.meta_task_source, "comment_on_ref", None)
        if not callable(comment_on_ref):
            raise RuntimeError(
                f"engine task source has no comment_on_ref hook; {len(fresh)} new "
                f"evidence row(s) for {prior_ref} were not reported"
            )
        comment_on_ref(prior_ref, proposal_update_body(proposal, fresh, prior_ref=prior_ref))
        self._ledger_meta_filing(
            ledger_path, key, prior_ref, run_id=run_id, action="updated",
            watermark=watermark,
        )
        return {**base, "type": "meta_proposal_updated", "ref": prior_ref,
                "new_evidence": len(fresh), "evidence": total}

    def _ledger_meta_filing(
        self,
        ledger_path: Path,
        key: str,
        ref: str | None,
        *,
        run_id: str,
        action: str,
        watermark: dict,
        prior_ref: str | None = None,
    ) -> None:
        """Record one advanced watermark, refusing to leave an unreceipted side effect.

        A tracker call that produced no ref, or an append the ledger declines (another
        finalizer already recorded this exact evidence), is an error rather than a quiet
        success: the caller re-reports the cluster on a later run instead.
        """
        if not ref:
            raise RuntimeError("task source returned no reference")
        row = {"key": key, "ref": str(ref), "filed_at": _now(), "run_id": run_id,
               "action": action, **watermark}
        if prior_ref:
            row["prior_ref"] = prior_ref
        if not append_filing(ledger_path, row):
            raise RuntimeError("proposal filing claim was not recorded")

    def _tracked_issue_state(self, ref: str) -> str | None:
        """Return an engine-filed issue's state, or ``None`` when it cannot be determined.

        Unknown deliberately behaves like OPEN at the call site: commenting on a possibly
        closed issue is recoverable, while re-filing a still-open one creates a duplicate.
        """
        describe = getattr(self.meta_task_source, "describe_issue", None)
        if not ref or not callable(describe):
            return None
        try:
            return str((describe(ref) or {}).get("state") or "").strip().lower() or None
        except Exception:  # noqa: BLE001 - a tracker lookup must not break finalize
            return None

    def _emit_retrospective(self, run_id: str) -> None:
        """Write ``retrospective.md`` and harvest its distilled patterns — for EVERY
        finalized run, not only a FAILED one.

        This used to be gated on ``RunState.FAILED`` ("nothing to retrospect on a clean
        run"). That premise was wrong, and measurably so: across 26 finalized runs only 2
        emitted a retrospective, while the learnings KB accumulated 18 review-rejection
        entries — every one of them from a run that finished GREEN. A run that burned three
        review cycles, retried a stage, and shipped is exactly the run worth retrospecting;
        "did it end green" is not the same question as "did it go smoothly", and only the
        first one was being asked. The KB's cross-run recall is fed from here, so the gate
        was starving the loop that makes each run teach the next.

        Deterministic (a fold over the run's own durable artifacts — no model call), so a
        clean run pays nothing but the write. On a genuinely uneventful run the document
        honestly says ``_No failures recorded._`` and ``_harvest_retrospective`` finds no
        distilled pattern to persist — a thin artifact, not a misleading one.

        Best-effort in the same sense as ``_harvest_task_learnings``: a raising retrospective
        must never break finalize, since the run's real work is already done and its state
        already written. The emission event is deduped on a prior one so a repeat
        ``_maybe_finalize_run`` (an out-of-band ``reject()`` after every task went terminal)
        rewrites the artifact idempotently without appending a second receipt. A finalize
        after a retry (#698) covers new work, so it does get its own."""
        try:
            retro = self.retrospective(run_id)
            self.store.write_run_artifact("retrospective.md", render_retrospective(retro))
        except Exception as exc:  # noqa: BLE001 - a retrospective must never break finalize
            self.store.append_event(
                run_id,
                {"ts": _now(), "type": "retrospective_failed", "run_id": run_id,
                 "error": str(exc)},
            )
            return
        already = any(
            ev.get("type") == "retrospective_emitted"
            for ev in _since_last_retry(self.store.read_events(run_id))[0]
        )
        if not already:
            self.store.append_event(
                run_id,
                {"ts": _now(), "type": "retrospective_emitted", "run_id": run_id,
                 "run_state": retro.get("run_state")},
            )
        # #72: harvest the retrospective's distilled cross-task patterns into the KB too
        # (the per-task learnings were harvested at each task's finalize). Idempotent on its
        # own — ``append_kb_learnings`` dedupes — so it is safe on a repeat finalize.
        self._harvest_retrospective(run_id, retro)

    def _harvest_retrospective(self, run_id: str, retro: dict) -> None:
        """Harvest the failure retrospective's DISTILLED cross-task patterns into the KB
        (#72 tie-in). The per-task learnings were already harvested at task finalize; this
        adds the recurring/cross-task signatures the retrospective aggregates. Best-effort."""
        if not self._learnings_kb_enabled():
            return
        entries: list[dict] = []
        conflicts = 0
        for pat in retro.get("patterns", []):
            # Only genuinely distilled patterns are worth persisting cross-run: a signature
            # that recurred (breaker plateau) or spanned tasks (systemic) — not a one-off.
            if not (pat.get("cross_task") or (pat.get("occurrences") or 0) >= 2):
                continue
            stage = pat.get("stage")
            span = ", across tasks" if pat.get("cross_task") else ""
            # #384: a pattern with no sample error distils to "recurring failure at scope
            # (2x): no sample error" — a row that teaches a later task nothing while still
            # matching it on stage at recall. Persist only patterns that carry substance,
            # and never a capacity/rate-limit notice (an infra event, not a lesson).
            sample = str(pat.get("sample_error") or "").strip()
            if not sample:
                continue
            text = f"recurring failure at {stage} ({pat.get('occurrences')}x{span}): {sample}"
            if is_capacity_notice(text):
                continue
            if is_merge_conflict_log(text):  # #676: one old branch's conflict, not a lesson
                conflicts += 1
                continue
            entries.append(
                {"run_id": run_id, "task_id": None, "kind": "failure", "stage": stage,
                 "failure_kind": None, "files": [], "text": text}
            )
        if not entries and not conflicts:
            return
        try:
            written = append_kb_learnings(self._learnings_kb_path(), entries)
        except Exception as exc:  # noqa: BLE001 - KB harvest must never break finalize
            self.store.append_event(
                run_id,
                {"ts": _now(), "type": "learnings_harvest_failed", "run_id": run_id,
                 "error": str(exc)},
            )
            return
        if written or conflicts:
            self.store.append_event(
                run_id,
                {"ts": _now(), "type": "learnings_harvested", "run_id": run_id,
                 "source": "retrospective", "count": len(written),
                 "skipped_merge_conflict": conflicts},
            )

    def _cascade_from(self, run_id: str, failed_task_id: str) -> None:
        """Transitively cascade-block every dependent of a failed task (fix D14)."""
        run = self.store.load_run(run_id)
        if not run.dependency_graph:
            return
        states = {ref.task_id: ref.state for ref in run.task_refs}
        states[failed_task_id] = TaskState.FAILED
        blocked = Dag(run.dependency_graph).transitive_cascade(failed_task_id, states)
        for tid in blocked:
            self.store.update_task(
                run_id, tid, lambda t: setattr(t, "state", TaskState.CASCADE_BLOCKED)
            )
            self._set_ref_state(run_id, tid, TaskState.CASCADE_BLOCKED)
            self.store.append_event(
                run_id,
                {"ts": _now(), "type": "cascade_blocked", "run_id": run_id,
                 "task_id": tid, "caused_by": failed_task_id},
            )

    def _write_final_cost_artifacts(self, run_id: str, run: Run) -> None:
        """Write a terminal run's cost artifacts (the per-record write was removed for
        O(N^2)) — this run's rows only (#281 defense in depth). Shared by the derived
        finalize rollup and the declared ``retire`` path (#257), so a retired run gets the
        same durable cost record as any other terminal run."""
        rows = self.run_rows(run_id)
        self.store.write_run_artifact(
            "cost-summary.md",
            render_cost_summary(
                run_id, self.ledger.summary(rows=rows),
                budget=self._budget_status(run, rows),  # #34
            ),
        )
        self.store.write_run_artifact(
            "cost-report.md", render_cost_report(run_id, self.ledger.analysis(rows=rows))
        )

    def _finalize_roster(self, run: Run) -> list[dict]:
        """Per-task roster for the ``run_finalized`` alert (#359): ``{task_id, state, title,
        pr_url, issue_number, issue_url, cost}`` per task, in run order (the last three
        added by #524 so the digest links each task's issue and shows what it cost). A task
        with a #378 PR-evidence receipt also carries ``pr_state`` and ``delivery_verified``,
        so the digest counts only verified, unmerged PRs as ready to merge.

        ``TaskRef`` carries only the state cache, so the PR url and title come from the task
        DOCS — N reads, taken once at the single finalize transition (the same path already
        scans the whole ledger for the cost artifacts). Best-effort per task AND overall: a
        finalize must never be broken by an unreadable task doc, so an unloadable task
        degrades to its ref-level facts rather than losing the whole roster."""
        roster: list[dict] = []
        rows: list[dict] = []
        with contextlib.suppress(Exception):
            rows = self.run_rows(run.run_id)
        # The latest #378 PR-evidence receipt per task, so the digest can tell a PR that is
        # ready to merge from one already merged or one whose delivery failed validation.
        evidence: dict[str, dict] = {}
        with contextlib.suppress(Exception):
            for ev in self.store.read_events(run.run_id):
                if ev.get("type") in _PR_EVIDENCE_EVENTS:
                    evidence[str(ev.get("task_id"))] = ev
        for ref in run.task_refs:
            entry: dict = {"task_id": ref.task_id, "state": ref.state.value,
                           "title": None, "pr_url": None, "issue_number": None,
                           "issue_url": self._issue_url(ref.task_id), "cost": None}
            with contextlib.suppress(Exception):
                task = self.store.load_task(run.run_id, ref.task_id)
                entry["title"] = task.title or None
                entry["pr_url"] = task.pr_url
                entry["issue_number"] = task.issue_number
            with contextlib.suppress(Exception):
                entry["cost"] = cost_rollup([r for r in rows if r.get("task_id") == ref.task_id])
            if receipt := evidence.get(ref.task_id):
                entry["pr_state"] = receipt.get("state")
                entry["delivery_verified"] = receipt.get("type") == "completion_pr_validated"
            roster.append(entry)
        return roster

    def _finalize_run_facts(self, run: Run) -> dict:
        """The ``run_finalized`` headline block (#524): ``counts`` (tasks per state plus
        total), ``duration_s`` (run creation to now) and ``cost`` (the whole run's ledger
        roll-up, unmetered count alongside per #319). Each part is guarded on its own and a
        failed one is evented, because this runs inside the finalize transition."""
        facts: dict = {}
        for part, build in (
            ("counts", lambda: run_counts(run)),
            ("duration_s", lambda: run_duration_s(run.created_at, _now())),
            ("cost", lambda: cost_rollup(self.run_rows(run.run_id))),
        ):
            try:
                facts[part] = build()
            except Exception as exc:  # noqa: BLE001 - finalize must never break on enrichment
                with contextlib.suppress(Exception):
                    self.store.append_event(
                        run.run_id,
                        {"ts": _now(), "type": "notification_facts_degraded",
                         "run_id": run.run_id, "task_id": None, "part": part,
                         "error": str(exc)},
                    )
        return facts

    def _maybe_finalize_run(self, run_id: str) -> None:
        """Finalize the run once every task is terminal (multi-task aware)."""
        run = self.store.load_run(run_id)
        if not run.task_refs or not all(r.state in TERMINAL_TASK_STATES for r in run.task_refs):
            return
        # #257: a SUPERSEDED run state is DECLARED by the human via retire(), not derived
        # from the task states — so this rollup must never recompute over it. Without the
        # guard, a retired run containing one FAILED task would be rewritten to FAILED by
        # any later call, contradicting the run_superseded event and the Run doc's own
        # reason. Retiring is terminal in both senses: no task moves, and no rollup rules.
        if run.state is RunState.SUPERSEDED:
            return
        # Honest three-way run-level rollup (#67). An execution failure (FAILED or
        # CASCADE_BLOCKED) on ANY task dominates → the run is FAILED, even if other tasks
        # were also rejected (a mixed run must not be softened to a non-failure). With NO
        # execution failure but at least one deliberate human close (CLOSED_INFEASIBLE), the
        # run is COMPLETED_WITH_REJECTIONS: done, nothing broke, but not everything shipped —
        # neither the false-alarm FAILED nor the "all delivered" COMPLETED. Otherwise every
        # task completed cleanly → COMPLETED. NO_CHANGE_NEEDED (#682) is neither a failure
        # nor a rejection: the work is on the base, so it leaves the run COMPLETED.
        any_failed = any(
            r.state in (TaskState.FAILED, TaskState.CASCADE_BLOCKED) for r in run.task_refs
        )
        any_rejected = any(r.state is TaskState.CLOSED_INFEASIBLE for r in run.task_refs)
        if any_failed:
            new_state = RunState.FAILED
        elif any_rejected:
            new_state = RunState.COMPLETED_WITH_REJECTIONS
        else:
            new_state = RunState.COMPLETED
        integration_gate: dict | None = None
        if run.state is not new_state:
            # #370: the last per-task approval is not evidence that the branches compose.
            # Build and verify the completed batch BEFORE announcing finalization. The gate
            # is report-and-file: red is carried in the final evidence but does not rewrite
            # the honest task-derived run rollup (nor does the engine merge any PR).
            try:
                integration_gate = self.batch_integration_gate(run_id)
            except Exception as exc:  # noqa: BLE001 - integration evidence cannot wedge finalize
                integration_gate = {
                    "green": False,
                    "failing": ["gate_error"],
                    "error": f"{type(exc).__name__}: {exc}",
                }
                self.store.append_event(
                    run_id,
                    {"ts": _now(), "type": "batch_integration_gate_error",
                     "severity": "warning", "run_id": run_id,
                     "error": integration_gate["error"]},
                )
            self.store.update_run(run_id, lambda r: setattr(r, "state", new_state))
            self.store.append_event(
                run_id,
                {"ts": _now(), "type": "run_finalized", "run_id": run_id,
                 "state": new_state.value,
                 "integration_gate": {
                     "green": integration_gate.get("green"),
                     "failing": integration_gate.get("failing", []),
                     "filed": integration_gate.get("filed"),
                 }},
            )
            # Alerting (#55): the "batch is done" ping. Emitted at the finalize
            # transition so it fires exactly once, on every path that finalizes a run
            # (scheduler, engine-lane record, and the out-of-band reject()).
            progress = run.progress()
            self.emit_notification(
                run_id, NOTIFY_RUN_FINALIZED,
                {"run_id": run_id, "kind": NOTIFY_RUN_FINALIZED, "state": new_state.value,
                 "summary": f"run {run_id} finalized {new_state.value} — "
                            f"{progress.completed}/{progress.total} tasks completed"
                            + (f", {progress.no_change_needed} needed no change"
                               if progress.no_change_needed else ""),
                 # #359: the per-task roster, so a sink can render a batch DIGEST — which
                 # task landed where — instead of only a completed/total count that says
                 # nothing about which of N tasks shipped.
                 "run_dir": str(self.store.root),
                 "tasks": self._finalize_roster(run),
                 # #524: the run-level headline — states, wall time, and total spend.
                 **self._finalize_run_facts(run),
                 "integration_gate": {
                     "green": integration_gate.get("green"),
                     "failing": integration_gate.get("failing", []),
                     "filed": integration_gate.get("filed"),
                 }},
            )
        self._write_final_cost_artifacts(run_id, run)
        self._emit_retrospective(run_id)
        # Process observations from every terminal task are now durable. Detect recurrence
        # only at the run boundary, and ledger successful filings so replay is idempotent.
        self._file_meta_proposals(run_id)
        # Every task is terminal → no more writers → sweep the now-idle lock sentinels
        # (done LAST, after the final artifact writes that recreate their own locks).
        self.store.sweep_locks()
