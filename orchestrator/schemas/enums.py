"""Frozen enums shared across the engine contracts (§4/§7 of target.md).

These names are load-bearing: the status-file schema, the WorkItem/StageResult
contract, and the state machine all key off them. Changing a value is a schema
change and must bump SCHEMA_VERSION.
"""

from __future__ import annotations

from enum import StrEnum
from typing import NewType

# The model id an attribution field carries (WorkItem/StageResult.model). An OPEN
# newtype over ``str`` — deliberately NOT a closed StrEnum: the model roster is
# project-configurable and ids are RETIRED over time, so a StageResult/record naming a
# since-removed model must still load (the backward-compat regression documented in
# commit 956bec1 that kept the model half of #161 open). The newtype tightens intent at
# the type layer — a model id is not just any string — while staying byte-identical to a
# bare str at runtime (it serializes/hashes/compares exactly as its value), so no
# SCHEMA_VERSION bump. ``model_table`` keeps its own open-string keying for the same
# configurable/retired-id tolerance.
ModelId = NewType("ModelId", str)

# v2: Task carries its own `pipeline` (ordered stage list); v1 docs derive it from
# execution_lane on load (2026-07-01 design pass §1).
# v3: deterministic stages (e.g. intake) run on the non-model ENGINE lane
# (ExecutionMode.ENGINE × Provider.NONE); additive — pre-v3 docs never name it.
# v4: SIMPLIFY extends the stage vocabulary; v3 task maps gain a pending record while
# retaining their exact stored pipeline.
# v5: OPTIMIZE extends it the same way (#519) — an opt-in measured-speed pass. Same additive
# shape as v4: a v4 task map gains a pending ``optimize`` record and keeps its exact pipeline,
# so a pre-#519 run never acquires the stage retroactively.
SCHEMA_VERSION = "5"

# ---- compatibility policy (#275) ------------------------------------------------------
#
# Before #275 ``schema_version`` was an unconstrained string that documented intent without
# protecting anything: a status doc marked "999" carrying a field this engine has never
# heard of loaded fine, and the next write dropped the unknown field while faithfully
# preserving the misleading version. The policy below makes the field load-bearing in both
# directions — OLD is migrated, NEW is refused — for the two planes that carry it:
#
#   * STATUS docs (Run/Task, persisted under ``runs/<run>/``) are long-lived and read by
#     future engines, so they are MIGRATED forward from every version this engine has ever
#     written (``MIGRATABLE_STATUS_VERSIONS``) and REFUSED when they come from the future.
#   * The WORK plane (WorkItem/StageResult) is in-flight wire traffic between the engine
#     and a runner, not an archive: nothing re-reads yesterday's WorkItem. There is
#     therefore exactly ONE supported wire version (``SCHEMA_VERSION``) and no migration
#     ladder — a result on any other version is refused at the engine boundary
#     (``Engine._lease_mismatch``) rather than guessed at.
#
# Unknown FIELDS are refused too (``extra="forbid"`` on the status and work models). The two
# halves are deliberately paired: version-gating alone still lets a same-version writer
# smuggle a field through, and forbidding extras alone turns every future doc into an opaque
# validation error instead of the explicit "this run was written by a newer engine" refusal.

# Status-doc versions this engine can read and migrate forward to SCHEMA_VERSION. "0" is the
# synthetic name for a doc with NO ``schema_version`` key at all (the original pre-versioning
# shape); every entry must have an explicit migration test (tests/test_schema_compat.py).
MIGRATABLE_STATUS_VERSIONS = ("0", "1", "2", "3", "4")

# Every status-doc version this engine accepts: the migratable ladder plus the current one.
SUPPORTED_STATUS_VERSIONS = frozenset((*MIGRATABLE_STATUS_VERSIONS, SCHEMA_VERSION))

# The single WorkItem/StageResult wire version this engine speaks (see above — no ladder).
SUPPORTED_WORK_VERSIONS = frozenset({SCHEMA_VERSION})


def is_future_version(version: str) -> bool:
    """Is ``version`` newer than this engine's ``SCHEMA_VERSION``?

    Versions are decimal integers rendered as strings ("3"), so the comparison is numeric —
    "10" is newer than "9", which a string compare would get backwards the first time the
    major hits double digits. A version that is NOT a decimal integer is not orderable and
    so is not classified as future here; callers treat unparseable and future alike (both
    are refused), but the distinction gives the human a precise error message.
    """
    try:
        return int(version) > int(SCHEMA_VERSION)
    except ValueError:
        return False


class Stage(StrEnum):
    """The stage VOCABULARY (target.md §6.1): the dispatchable stage kinds, each with a
    StageSpec. The execution *sequence* is per-task (``Task.pipeline``) — this enum is
    not a sequence, and new node types extend the vocabulary additively."""

    INTAKE = "intake"
    SCOPE = "scope"
    IMPLEMENT = "implement"
    SIMPLIFY = "simplify"
    OPTIMIZE = "optimize"
    TEST = "test"
    DELIVER = "deliver"
    REVIEW = "review"


# Canonical display order for stage records. SIMPLIFY is opt-in through a decomposed
# child's full quality tier and OPTIMIZE through the project's agent roster (#519); the
# standing FULL lane remains the deliberate six-stage pipeline and is declared explicitly
# below.
STAGE_ORDER: tuple[Stage, ...] = (
    Stage.INTAKE,
    Stage.SCOPE,
    Stage.IMPLEMENT,
    Stage.SIMPLIFY,
    Stage.OPTIMIZE,
    Stage.TEST,
    Stage.DELIVER,
    Stage.REVIEW,
)


class ExecutionMode(StrEnum):
    INTERACTIVE = "interactive"
    HEADLESS = "headless"
    ENGINE = "engine"  # deterministic, in-process, no model call (e.g. intake setup)


class Effort(StrEnum):
    """Per-dispatch reasoning-effort vocabulary (#96): a second routing lever beside the
    model — hard stages (scope/implement) run high, mechanical stages (deliver) low. The
    engine only NAMES the level; each execution adapter translates it best-effort into its
    provider's own flag (claude ``--effort``, codex ``model_reasoning_effort``), and the
    deterministic ENGINE lane carries none. Additive vocabulary — pre-#96 docs/WorkItems
    simply have no effort, which every consumer treats as "provider default"."""

    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"


# Cheapest -> most expensive: the downshift ordering the capacity lever walks (#96),
# the effort sibling of model_table's fallback chain.
EFFORT_ORDER: tuple[Effort, ...] = (Effort.LOW, Effort.MEDIUM, Effort.HIGH)


def effort_below(effort: Effort | None) -> Effort | None:
    """One step DOWN the effort ordering (high -> medium -> low), or None at the floor /
    when unset — the effort analog of ``ModelTable.fallback_after``. The capacity
    DOWNGRADE band tries this lever BEFORE a model downgrade (#96). The value is always
    resolved to an ``Effort`` before the call (#161/#202), so no ``str`` coercion here."""
    if effort is None:
        return None
    idx = EFFORT_ORDER.index(effort)
    return EFFORT_ORDER[idx - 1] if idx > 0 else None


def resolve_effort(name: str) -> Effort:
    """Normalize/validate an ``--effort`` input to the Effort vocabulary — the single
    place effort input is checked before it lands on a Task pin (mirrors
    ``resolve_model_alias`` for ``--model``, #84)."""
    try:
        return Effort(name.strip().lower())
    except ValueError:
        valid = ", ".join(e.value for e in Effort)
        raise ValueError(f"unknown effort {name!r}; valid values: {valid}") from None


class PermissionPosture(StrEnum):
    """How a dispatch's PERMISSION gate is set (#304) — the sibling of ``ToolPolicy``.

    ``ToolPolicy`` says which tools may exist; this says what happens to a tool call that
    would normally require a human's approval. Non-interactive dispatch has no human, so
    the only two honest answers are "pre-grant everything" and "pre-grant exactly what the
    posture allows, refuse the rest" — a prompt is never an option (it would hang the run
    until the stage timeout).

    Provider-neutral like ``Effort``: the engine only NAMES the posture and each execution
    adapter translates it (claude ``--dangerously-skip-permissions`` vs. an ``--allowedTools``
    pre-grant, codex ``--full-auto`` vs. ``--sandbox read-only``). No provider flag name ever
    appears in ``orchestrator/``.

    BYPASS is the historical constant and stays the lane default, so every dispatch that
    declares no tool posture emits a byte-identical pre-#304 argv."""

    # Grant every tool without asking (claude `--dangerously-skip-permissions`). What every
    # headless dispatch did unconditionally before #304.
    BYPASS = "bypass"
    # Pre-grant ONLY the tools the dispatch's ``ToolPolicy`` allows; anything else falls back
    # to the provider's normal gate, which in a non-interactive run refuses rather than
    # prompts. Chosen for a write-denying stage: a reviewer that may not edit the tree has no
    # business holding blanket permission over everything else either.
    RESTRICTED = "restricted"


class Provider(StrEnum):
    CLAUDE = "claude"
    CODEX = "codex"
    NONE = "none"  # no model provider — the ENGINE lane's deterministic runner


class StageStatus(StrEnum):
    PENDING = "pending"
    RUNNING = "running"
    COMPLETED = "completed"
    SKIPPED = "skipped"
    FAILED = "failed"


class TaskState(StrEnum):
    PENDING = "pending"
    RUNNING = "running"
    BLOCKED = "blocked"
    CASCADE_BLOCKED = "cascade_blocked"
    RETRYING = "retrying"
    COMPLETED = "completed"
    FAILED = "failed"
    # Held at a human gate (design pass §4): NON-terminal, not dispatchable, does not
    # cascade. Exit is Engine.approve(), which writes a durable approval artifact —
    # the HARD-CHECKPOINT norm as a mechanism instead of prose.
    BLOCKED_ON_HUMAN = "blocked_on_human"
    # Human confirmed the held task is infeasible and closed it (Engine.reject(), #53):
    # a TERMINAL state distinct from FAILED. "a human decided this shouldn't be done" is
    # a deliberate close, NOT an execution failure — so status/cost retrospectives can
    # tell the two apart, and the batch circuit breaker never counts it as a failure.
    CLOSED_INFEASIBLE = "closed_infeasible"
    # The human retired the whole RUN as superseded (Engine.retire(), #257): a TERMINAL
    # state distinct from both FAILED and CLOSED_INFEASIBLE. The work was neither executed
    # to failure nor judged infeasible — it was rebuilt elsewhere (typically a successor
    # run), so the task simply stops here. Critically it carries NO task-source mutation:
    # a superseded task's issue is normally live in the successor run, so publishing the
    # "closed infeasible" note reject() publishes would be actively wrong. Like
    # CLOSED_INFEASIBLE it is not a failure, so the batch circuit breaker never counts it.
    SUPERSEDED = "superseded"
    # IMPLEMENT found the work already done on the base and committed nothing (#682): a
    # TERMINAL success that shipped no code. Distinct from COMPLETED because there is no PR
    # and nothing verified the claim, so the source issue stays open for a human to close.
    NO_CHANGE_NEEDED = "no_change_needed"


# Terminal task states — the DAG/state machine treats these as "done".
# BLOCKED_ON_HUMAN is deliberately NOT terminal: a held task keeps its run open.
# CLOSED_INFEASIBLE IS terminal (a human closed the task): it counts for run-finalization
# and dispatchability exactly like the other terminals, but is semantically not a failure.
# SUPERSEDED IS terminal for the same reason (#257): a retired run must be able to REACH
# terminal — the whole point of the operator path is that the run stops occupying the
# monitor's attention budget — and a non-terminal "superseded" would reproduce the very
# `hold` workaround it replaces.
TERMINAL_TASK_STATES: frozenset[TaskState] = frozenset(
    {
        TaskState.COMPLETED,
        TaskState.FAILED,
        TaskState.CASCADE_BLOCKED,
        TaskState.CLOSED_INFEASIBLE,
        TaskState.SUPERSEDED,
        TaskState.NO_CHANGE_NEEDED,
    }
)

# Terminal states that satisfy a dependent: the work it waited for is available to it, either
# on the dependency's branch or (#682) already on the base. Every "is this dependency done?"
# check reads this set, so the scheduler, the edge validation and INTAKE cannot disagree.
DEPENDENCY_SATISFIED_STATES: frozenset[TaskState] = frozenset(
    {TaskState.COMPLETED, TaskState.NO_CHANGE_NEEDED}
)


class RunState(StrEnum):
    PENDING = "pending"
    RUNNING = "running"
    COMPLETED = "completed"
    # #67: every task terminal, NONE failed by execution, but at least one was deliberately
    # closed-infeasible by a human (reject → CLOSED_INFEASIBLE). Honest middle rollup: the
    # run is DONE and nothing broke (so not FAILED), but not everything shipped (so not
    # COMPLETED, which reads as "all delivered"). A terminal, non-failure end state.
    COMPLETED_WITH_REJECTIONS = "completed_with_rejections"
    FAILED = "failed"
    PAUSED = "paused"
    # #259: a clean interactive-lane handoff boundary. No task is awaiting a human
    # decision and no dispatch lease is held; a fresh supervisor may resume the run.
    # Non-terminal by design — the work remains live, merely without enough context in
    # the session that was driving it.
    PARKED = "parked"
    # #257: the human retired the run as superseded (Engine.retire()). Declared, not
    # derived: unlike the three rollups above — which _maybe_finalize_run computes from the
    # task states — this one is asserted by the operator, so it does NOT follow the
    # "execution failure dominates" rule. A retired run whose tasks include a FAILED one is
    # still SUPERSEDED, because the honest headline is "a human stopped this run", not
    # "this run failed". The reason and successor run id live on the Run doc.
    SUPERSEDED = "superseded"


# Terminal run states: the run has finalized and no task will move again.
TERMINAL_RUN_STATES: frozenset[RunState] = frozenset(
    {
        RunState.COMPLETED,
        RunState.COMPLETED_WITH_REJECTIONS,
        RunState.FAILED,
        RunState.SUPERSEDED,
    }
)


class ResultStatus(StrEnum):
    """Outcome of one model dispatch, as reported by a runner."""

    SUCCESS = "success"
    SCHEMA_VIOLATION = "schema_violation"
    FAILURE = "failure"
    TIMEOUT = "timeout"
    RATE_LIMITED = "rate_limited"  # transient: re-dispatch on a cheaper model (graceful fallback)
    # The PROVIDER itself is unavailable (codex CLI missing / auth expired) — distinct from a
    # task FAILURE: the provider never ran the task, so retrying it in-provider is futile. The
    # engine may cross-provider-fall through to claude when the run opts in (#7); with the flag
    # off it degrades to a normal FAILURE (retry-then-fail), so pre-#7 behavior is unchanged.
    PROVIDER_UNAVAILABLE = "provider_unavailable"
    # The provider CLI rejected the ARGV ITSELF — a usage/parse error raised before any model
    # ran (#375: codex-cli 0.147.0 removed `--full-auto`, so both attempts of a stage died in
    # the same second on a byte-identical command and the breaker lost the task). This is a
    # HARNESS bug, not a flaky provider: nothing about a retry changes the command, so the
    # engine fails the task immediately rather than spending the attempt budget on it.
    INVOCATION_ERROR = "invocation_error"


class ExecutionLane(StrEnum):
    """Run modes — which collapsed stages execute (ported from full/lite/micro)."""

    FULL = "full"
    LITE = "lite"
    MICRO = "micro"


class QualityTier(StrEnum):
    """Per-child quality pipeline emitted by SCOPE decomposition.

    ``full`` adds SIMPLIFY and REVIEW, ``light`` retains REVIEW without SIMPLIFY,
    and ``none`` runs neither quality pass.  All tiers still run TEST and DELIVER.
    """

    FULL = "full"
    LIGHT = "light"
    NONE = "none"


class ImplementationBudget(StrEnum):
    """Per-task IMPLEMENT wall-clock budget.

    Set by a SCOPE decomposition child, by SCOPE for a large task it chose not to split,
    or pinned at ``add-task`` / in a batch plan (#615). The engine maps ``standard`` to
    the project's IMPLEMENT default (30 minutes unless the adapter declares
    ``implement_timeout_s``), ``short`` to 15 minutes and ``long`` to 60 minutes (never
    below the project default). The value is persisted on the task, so every later
    subcommand reads the same limit.
    """

    STANDARD = "standard"
    SHORT = "short"
    LONG = "long"


class ReviewBudget(StrEnum):
    """Per-task REVIEW wall-clock budget (#624), the REVIEW sibling of ``ImplementationBudget``.

    ``standard`` is the project's REVIEW default (10 minutes unless the adapter declares
    ``review_timeout_s``) and turns off diff-size scaling. ``long`` is 30 minutes, never
    below the project default. Unset, a diff large enough is reviewed on the long limit
    anyway. Pinned at ``add-task`` / in a batch plan, and raised to ``long`` by the engine
    when a REVIEW attempt times out. Persisted on the task.
    """

    STANDARD = "standard"
    LONG = "long"


# Lane PRESETS: named pipelines (ported from full/lite/micro). A lane is resolved to a
# concrete task.pipeline at add_task; the engine sequences on the pipeline, not the lane.
LANE_STAGES: dict[ExecutionLane, tuple[Stage, ...]] = {
    ExecutionLane.FULL: (
        Stage.INTAKE,
        Stage.SCOPE,
        Stage.IMPLEMENT,
        Stage.TEST,
        Stage.DELIVER,
        Stage.REVIEW,
    ),
    ExecutionLane.LITE: (Stage.INTAKE, Stage.IMPLEMENT, Stage.TEST, Stage.DELIVER, Stage.REVIEW),
    ExecutionLane.MICRO: (Stage.INTAKE, Stage.IMPLEMENT, Stage.DELIVER, Stage.REVIEW),
}

# Stages a preset runs on the $0 deterministic ENGINE lane BY DEFAULT (#68, promoting #33's
# opt-in; #541 for FULL): running the suite is mechanical on every lane, so TEST never burns a
# model call by default. The meaningfulness judgment a model TEST kept not making is a
# required REVIEW output instead, so a pipeline that runs deterministic TEST keeps a model
# REVIEW. The micro/lite presets also adopt the deterministic DELIVER; FULL keeps model DELIVER
# for its docstring pass. Resolved at add_task; an explicit --deterministic-stages (`none` for
# model stages), a cost-routing decision, or the project's ``model_test_stage`` opt-in
# overrides it. Intersected with the stage set that actually runs, so MICRO (no TEST stage)
# gets DELIVER only.
_DETERMINISTIC_BY_DEFAULT: dict[ExecutionLane, frozenset[Stage]] = {
    ExecutionLane.FULL: frozenset({Stage.TEST}),
    ExecutionLane.LITE: frozenset({Stage.TEST, Stage.DELIVER}),
    ExecutionLane.MICRO: frozenset({Stage.TEST, Stage.DELIVER}),
}
LANE_DETERMINISTIC_STAGES: dict[ExecutionLane, tuple[Stage, ...]] = {
    lane: tuple(s for s in stages if s in _DETERMINISTIC_BY_DEFAULT[lane])
    for lane, stages in LANE_STAGES.items()
}


# The stage OPTIMIZE follows when a project opts in (#519). SIMPLIFY when the pipeline has one
# (the stage order the issue asks for), else IMPLEMENT — the change it measures must already
# exist, and TEST must still run after it, so the slot is "last code-writing stage before the
# verification tail" rather than a fixed index.
_OPTIMIZE_AFTER: tuple[Stage, ...] = (Stage.SIMPLIFY, Stage.IMPLEMENT)


def with_optimize(pipeline: tuple[Stage, ...]) -> tuple[Stage, ...]:
    """``pipeline`` with OPTIMIZE inserted after SIMPLIFY (else after IMPLEMENT) — the
    opt-in stage's position (#519).

    Pure and idempotent, so the engine can apply it to a lane preset, a cost-routed preset,
    and a decomposition child's quality-tier pipeline through one call site. Returns the
    pipeline UNCHANGED when OPTIMIZE is already present (an explicit pin that names it wins)
    or when neither anchor stage is in it — a pipeline that writes no code has nothing to
    optimize, and inserting the stage there would dispatch an agent at a tree it never
    changed."""
    if Stage.OPTIMIZE in pipeline:
        return pipeline
    for anchor in _OPTIMIZE_AFTER:
        if anchor in pipeline:
            idx = pipeline.index(anchor) + 1
            return (*pipeline[:idx], Stage.OPTIMIZE, *pipeline[idx:])
    return pipeline


class FailureKind(StrEnum):
    """Failure-classifier taxonomy buckets (concrete patterns live in project-config)."""

    UNIT = "unit"
    E2E = "e2e"
    SHELL = "shell"
    INFRA = "infra"
    UNKNOWN = "unknown"
