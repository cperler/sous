"""The execution-adapter seam (target.md §4): WorkItem + StageResult.

The engine emits a ``WorkItem`` and consumes a ``StageResult``. It never imports
a runner — execution modes communicate only through these two versioned artifacts,
which is what makes the modes interchangeable and a run resumable across a session
death. Every dispatch (interactive subagent, headless ``claude -p``, codex, or the
former one-shot path) produces exactly one StageResult, so an unattributed model
call is structurally impossible (closes as-built D6).

Every model here is ``frozen=True, extra="forbid"``. Frozen because these two artifacts are
immutable once emitted; extra-forbidding (#275) because this is a CROSS-LANGUAGE seam — the
JS interactive shim and the headless/codex transports all hand-assemble result JSON, so a
misspelled or invented key is a real and recurring failure mode (``run_targets/workflow_shim.js``
shipped ``schema_version: '1'`` against an engine speaking "4"). Pydantic's default would
ignore such a key, and the engine would then act on a result whose author believed it had
said something the engine never read. Forbidding makes the mismatch fail loudly at the seam
instead. The version half of the same policy is enforced in ``Engine._lease_mismatch``:
unlike the persisted status docs there is no migration ladder here, because a WorkItem is
in-flight wire traffic rather than an archive — exactly one wire version is supported
(``SUPPORTED_WORK_VERSIONS``), and a result on any other is refused.
"""

from __future__ import annotations

import hashlib
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from .enums import (
    SCHEMA_VERSION,
    Effort,
    ExecutionMode,
    ModelId,
    PermissionPosture,
    Provider,
    ResultStatus,
    Stage,
)


class LanePolicy(BaseModel):
    """The (mode, provider) cell the engine wants this WorkItem run on."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    execution_mode: ExecutionMode
    provider: Provider
    allow_fallback: bool = False


class LaneUsed(BaseModel):
    """The lane a runner actually used — ground truth for cost attribution."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    execution_mode: ExecutionMode
    provider: Provider
    invocation: str  # literal call string, e.g. "agent(model=...)" / "claude -p ..."


class ToolPolicy(BaseModel):
    """The tool POSTURE a dispatch runs under (#272) — provider-neutral, like ``Effort``.

    The engine states the posture in its own vocabulary ("may this stage write files?")
    and each execution adapter TRANSLATES it into its provider's primitive (claude
    ``--disallowedTools``, codex ``--sandbox``). No claude tool name ever appears in the
    engine, so a new provider only has to teach its own transport the translation.

    Defaults are the historical posture (everything allowed), so a dispatch without a
    policy is byte-identical to the pre-#272 argv on every lane."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    # May the dispatch mutate files through its file-writing tools? False for REVIEW: a
    # reviewer's job is to read and report, and nothing but a prompt convention used to
    # stop it editing the very tree it was judging (#272).
    allow_file_writes: bool = True
    # May the dispatch run shell commands? Deliberately left True for REVIEW — the issue's
    # explicit trade-off: an adversarial verifier refutes a finding by RUNNING the suite,
    # and taking Bash away would materially weaken the review. Retaining it does mean a
    # write-denied dispatch can still write via the shell, so this posture is a guard
    # against inadvertent mutation, NOT a sandbox (see the transport translation notes).
    allow_command_execution: bool = True
    # Exact shell commands this dispatch may not run, with command execution otherwise
    # allowed (#626). IMPLEMENT carries the project's declared whole-suite command, because
    # TEST runs it next and waiting on it here is how IMPLEMENT kept hitting its time limit.
    # A lane that cannot translate this says so (``enforces_command_denials``).
    denied_commands: tuple[str, ...] = ()


class TokenUsage(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    input: int = 0
    output: int = 0
    cache_read: int = 0
    # Cache writes at the 5-minute TTL (billed ``cache_write_mult`` x input).
    cache_write: int = 0
    # Cache writes at the 1-hour TTL (#557), DISJOINT from ``cache_write`` and billed
    # ``cache_write_1h_mult`` x input. The headless claude CLI writes 1h entries, so pricing
    # them at the 5m multiplier under-recorded every cache-heavy stage.
    cache_write_1h: int = 0

    def __add__(self, other: TokenUsage) -> TokenUsage:
        return TokenUsage(
            input=self.input + other.input,
            output=self.output + other.output,
            cache_read=self.cache_read + other.cache_read,
            cache_write=self.cache_write + other.cache_write,
            cache_write_1h=self.cache_write_1h + other.cache_write_1h,
        )

    def total(self) -> int:
        """Every token counted, across all four buckets."""
        return self.input + self.output + self.cache_read + self.cache_write + self.cache_write_1h


# What a cost figure rests on, as the ledger row's and the stage record's ``metered`` value:
# True is the provider's own report, False means no usage was recovered (the 0.0 is an unknown,
# #319), and "estimated" was priced from the stream's per-message usage because the call died
# before its final report (#616). An estimate COUNTS toward totals and budgets, as a floor.
# Readers that only separate known from unknown test ``metered is False``.
ESTIMATED: Literal["estimated"] = "estimated"
Metered = bool | Literal["estimated"]


class FinderSpec(BaseModel):
    """One independent finder lens in a multi-agent REVIEW plan (#73 design §1).

    Each finder is a fully engine-rendered prompt for a single lens
    (correctness/spec/design/tests); the runner dispatches them blind to each other and
    validates every sub-call against ``schema_ref`` (``review_findings``). ``agent`` is the
    persona the runner injects (None => the base reviewer persona)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    lens: str
    prompt: str  # fully rendered by the engine, like WorkItem.prompt
    agent: str | None = None
    schema_ref: str


class ReviewPlan(BaseModel):
    """The engine-authored, runner-executed plan for a multi-agent REVIEW (#73 design §1).

    CONTENT, not routing: it is part of what the work *is* (which finders run, how findings
    are verified and deduped), so it folds into ``compute_content_hash`` and two dispatches
    with different finder sets are different work. It is explicitly NOT routing metadata like
    ``session_ref``/``cwd`` and must NOT join any content-hash exclusion set."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    finders: tuple[FinderSpec, ...]
    verify_template: str  # prompt template with mechanical slots the runner fills per finding
    # Fully rendered by the engine from its view of the change. The runner substitutes this
    # verbatim; it must not try to reconstruct change context from a model-authored finding.
    diff_hint: str = "the change under review in this working tree"
    verify_schema_ref: str
    dedupe_rule: str


class SubCall(BaseModel):
    """One model sub-call inside a single dispatch (#73 design §2/§4) — a finder or a
    verifier — so no model call is unattributed even below the WorkItem seam. The ledger
    writes one row per SubCall (priced from the engine model_table, never this self-report)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    phase: str  # discriminator, e.g. "find:code" / "verify:3"
    model: ModelId
    usage: TokenUsage = Field(default_factory=TokenUsage)
    duration_s: float
    session_id: str | None = None
    stream_file: str | None = None
    # Corrective schema-retries the transport spent inside THIS sub-call (#32 semantics, one
    # level down): a `_schema_retry_loop` run against one finder's output rides that finder's
    # own count, so its ledger row — not the dispatch, and not a sibling sub-call — carries the
    # extra turns (design §4). 0 on the first-try-valid path and on lanes without the loop.
    schema_retries: int = 0
    # Same honest-unknown flag as ``StageResult.usage_recovered`` (#319), one level down: a
    # finder/verifier sub-call whose usage could not be read writes ITS row unpriced/unmetered
    # instead of a confident $0, and ``_dispatch_view``'s ``all(...)`` propagates that to the
    # dispatch aggregate.
    usage_recovered: bool = True
    # Same per-model, session-cumulative claude report as ``StageResult.model_usage`` (#557),
    # one level down. Each panel sub-call runs in a FRESH session, so its cumulative figure
    # is already that sub-call's own spend: the ledger prices it as-is (``session=None``),
    # with no de-cumulation against prior rows.
    model_usage: dict[str, TokenUsage] | None = None
    provider_session_cost_usd: float | None = None
    # Same stream estimate as ``StageResult.estimated_usage`` (#616), one level down.
    estimated_usage: dict[str, TokenUsage] | None = None

    @property
    def total_usage(self) -> TokenUsage:
        """Every token seen for this call: reported plus estimated (#616)."""
        return sum((self.estimated_usage or {}).values(), self.usage)


def compute_content_hash(
    *,
    stage: Stage,
    prompt: str,
    schema_ref: str,
    model: ModelId,
    lane_policy: LanePolicy,
    attempt: int,
    effort: Effort | None = None,
    plan: ReviewPlan | None = None,
) -> str:
    """Idempotency key for a dispatch.

    Includes ``attempt`` so a retry (which mutates the prompt by appending
    learnings) never collides with the prior attempt's key, even in the
    degenerate case where the rendered prompt is byte-identical (target.md §4).

    ``effort`` (#96) is part of a dispatch's identity exactly like ``model`` — the same
    prompt at a different reasoning effort is a different call. It is appended ONLY when
    set, so an effort-less dispatch hashes byte-identically to the pre-#96 formula and an
    in-flight pre-#96 lease still verifies on record.

    ``plan`` (#73) is CONTENT, folded the same append-only way: a REVIEW dispatch's finder
    set is part of what the work *is*, so two plans with different finders yield different
    hashes. It is appended ONLY when set — a plan-less dispatch hashes byte-identically to
    the pre-#73 formula WITHOUT any exclusion (plan is NOT routing metadata like
    session_ref/cwd and must never join a content-hash exclusion set — design §1 Identity).
    """

    lane = f"{lane_policy.execution_mode.value}:{lane_policy.provider.value}"
    parts = [stage.value, prompt, schema_ref, model, lane, str(attempt)]
    if effort is not None:
        parts.append(effort)
    if plan is not None:
        parts.append(plan.model_dump_json())
    blob = "\x1f".join(parts)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


class WorkItem(BaseModel):
    """Engine -> runner. Immutable once emitted."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    schema_version: str = SCHEMA_VERSION
    id: str
    content_hash: str
    run_id: str
    task_id: str
    stage: Stage
    attempt: int = 0
    prompt: str  # fully rendered by the engine
    schema_ref: str  # key/path the runner fetches; the engine does not interpret it
    # #161/#202: an OPEN ``ModelId`` newtype over str (not a closed enum) — a retired id
    # still loads. Serializes/hashes byte-identically to the bare-str shape.
    model: ModelId
    # Reasoning effort this dispatch runs at (#96): an Effort value ("low"/"medium"/"high"),
    # or None for the provider default (every pre-#96 dispatch). Routing CONTENT like
    # ``model`` — it is folded into content_hash — translated per execution adapter
    # (claude ``--effort``, codex ``model_reasoning_effort``); deterministic ENGINE-lane
    # stages never carry one. #161/#202: tightened from ``str | None`` to ``Effort | None``
    # — pydantic coerces a bare "high" to Effort.HIGH at construction; StrEnum serializes as
    # its value, so the stored shape is unchanged (no SCHEMA_VERSION bump).
    effort: Effort | None = None
    agent: str | None = None  # persona the runner dispatches (from the project roster)
    lane_policy: LanePolicy
    timeout_s: int | None = None
    # Working directory the runner executes in — the task's worktree (folded from
    # intake's output). None => the runner's process CWD. Dispatch/environment metadata
    # (like timeout_s), NOT part of content_hash: it is derived from the same durable
    # state the prompt is, so it never changes a dispatch's identity.
    cwd: str | None = None
    # Provider session to resume (design pass §2). ROUTING METADATA, not content: the
    # rendered prompt MUST stay fully self-contained — continuity may only make a stage
    # cheaper or richer, never correct. Excluded from content_hash for the same reason
    # as timeout_s/cwd. A transport that cannot resume (codex today) ignores it; a lost
    # session falls back to a fresh one inside the same dispatch.
    session_ref: str | None = None
    # Checkpoint protocol (design pass §3) — both engine-derived bookkeeping, excluded
    # from content_hash like timeout_s/cwd/session_ref:
    #   checkpoint_tag: the tag the runner-side wrapper creates at HEAD after a
    #     successful git-affecting stage (`git tag -f` — a crash between tag and record
    #     re-runs the stage and overwrites it; git state never short-circuits the
    #     state machine).
    #   reset_to: the last-good checkpoint tag; the wrapper hard-resets the worktree to
    #     it BEFORE dispatch (retry/crash-resume only), so attempts never inherit a
    #     failed attempt's debris.
    checkpoint_tag: str | None = None
    reset_to: str | None = None
    # Salvage protocol (#59) — the last-good checkpoint tag the runner-side wrapper diffs
    # (``<salvage_anchor>..HEAD``) on a FAILED/TIMED-OUT result to report any commits the
    # attempt made past it, so the engine can KEEP that work for the retry instead of
    # resetting it away. Always populated on a checkpoint stage (independent of reset_to,
    # which is only set on a discard); engine-derived bookkeeping, excluded from
    # content_hash like checkpoint_tag/reset_to. None off a checkpoint stage / no anchor.
    salvage_anchor: str | None = None
    # Read-only task context the deterministic ENGINE-lane runners read STRUCTURALLY
    # (the folded context plane — state_machine CONTEXT_KEYS — plus the few task fields
    # deterministic TEST/DELIVER need: baseline_failures, issue_number, title, pr_url).
    # It is the SAME durable state the prompt is rendered from, so it is excluded from
    # content_hash like cwd/session_ref/checkpoint_tag. The model lanes ignore it (they
    # read the rendered prompt); it is populated only for deterministic stages, None
    # otherwise. NEVER a channel for correctness the prompt lacks — a convenience so a
    # script doesn't have to re-parse its own rendered prompt.
    context: dict | None = None
    # Extra environment variables to export into the stage's subprocess (#5: per-task port
    # block — ORCHESTRATOR_PORT_BASE/COUNT/PORT + any project-specific names). The runner
    # merges these OVER the inherited process env when it shells the model CLI / test
    # commands, so parallel worktrees don't collide on fixed dev/test-server ports. Engine-
    # derived from the same durable task context the prompt is (the folded port_base), so —
    # like cwd/context — it is excluded from content_hash: it never changes a dispatch's
    # identity. None (the default) means "inherit the process env unchanged".
    env: dict[str, str] | None = None
    # Multi-agent REVIEW plan (#73 design §1): the finder set + verify/dedupe rules the
    # runner executes below the seam. CONTENT, not routing — folded into content_hash so
    # two dispatches with different finder sets are different work; explicitly NOT excluded
    # like session_ref/cwd/context. None (the default) is a plan-less dispatch, which hashes
    # byte-identically to the pre-#73 formula.
    plan: ReviewPlan | None = None
    # RUNNER-SCOPED sub-call discriminator (#73): the phase a panel driver stamps on the
    # sub-WorkItems it derives from a plan-bearing item (``find:code``, ``verify:3``), so each
    # sub-call's provider stream tees to its own file. Dispatch metadata like ``cwd``/
    # ``session_ref`` — EXCLUDED from ``compute_content_hash`` (it names where a call's evidence
    # lands, never what the work IS) — and NEVER set by the engine: the engine emits one
    # WorkItem per dispatch and only the runner fans it out below the seam.
    phase: str | None = None
    # Tool posture for this dispatch (#272): provider-neutral, translated per execution
    # adapter (claude `--disallowedTools`, codex `--sandbox`). Set from
    # ``STAGE_SPECS[stage].tool_policy`` on model lanes only, plus IMPLEMENT's denied suite
    # command (#626); None (the default) on the deterministic ENGINE lane and every other
    # stage that declares no posture.
    #
    # DISPATCH METADATA — excluded from ``compute_content_hash`` alongside
    # ``cwd``/``timeout_s``/``session_ref``. Why that is safe rather than convenient: the
    # policy is derived deterministically from the stage (already in the hash) and the
    # resolved lane (also in the hash, via ``lane_policy``), so no two dispatches of the
    # same work can legitimately disagree about it — there is nothing for the hash to
    # discriminate. A denied command (#626) is named in the prompt, so the hash covers it
    # too. Excluding it also keeps every content_hash byte-identical to pre-#272,
    # so an in-flight REVIEW lease still verifies on ``record``.
    tool_policy: ToolPolicy | None = None
    # Permission posture for this dispatch (#304): the LANE's declared default
    # (``CapabilityDescriptor.permission_posture``), downgraded to RESTRICTED by a
    # write-denying ``tool_policy``. None (the default) means "unstamped" — a WorkItem built
    # outside the engine (a direct-transport caller, a pre-#304 doc on resume) — and every
    # transport resolves it from ``tool_policy`` alone, which is exactly what it did before
    # the field existed. Dispatch metadata, excluded from ``compute_content_hash`` for the
    # same reason as ``tool_policy``: it is derived from the stage and the lane, both already
    # hashed, so no two dispatches of the same work can legitimately disagree about it.
    permission_posture: PermissionPosture | None = None
    # True only on the runner's disposable copy for a REVIEW call (#301). Codex's sole tool
    # posture primitive is a process sandbox, so this lets its transport use workspace-write
    # inside the throwaway checkout: verification commands may create caches/build outputs,
    # while the task's live tree remains unreachable. Runner metadata, never engine-authored
    # content, and therefore excluded from ``compute_content_hash`` like ``cwd``/``env``.
    workspace_isolated: bool = False
    # ``Task.review_cycles + Task.test_fix_cycles + Task.base_sync_cycles`` at dispatch (#546,
    # #541, #585): any kind of fix cycle restarts the re-run stages at attempt 0, so this is what keeps their
    # stream/stderr/prompt files from overwriting the earlier pass's (see
    # ``stream_probe.stream_basename``). Dispatch
    # metadata like ``phase`` — it names where a call's evidence lands, never what the work
    # IS — so it is excluded from ``compute_content_hash``.
    review_cycle: int = 0
    created_at: str  # ISO-8601 UTC; stamped by the engine

    @classmethod
    def create(
        cls,
        *,
        id: str,
        run_id: str,
        task_id: str,
        stage: Stage,
        prompt: str,
        schema_ref: str,
        model: ModelId,
        lane_policy: LanePolicy,
        created_at: str,
        effort: Effort | None = None,
        agent: str | None = None,
        attempt: int = 0,
        timeout_s: int | None = None,
        cwd: str | None = None,
        session_ref: str | None = None,
        checkpoint_tag: str | None = None,
        reset_to: str | None = None,
        salvage_anchor: str | None = None,
        context: dict | None = None,
        env: dict[str, str] | None = None,
        plan: ReviewPlan | None = None,
        tool_policy: ToolPolicy | None = None,
        permission_posture: PermissionPosture | None = None,
        workspace_isolated: bool = False,
        review_cycle: int = 0,
    ) -> WorkItem:
        """Build a WorkItem with its content_hash derived consistently."""

        return cls(
            id=id,
            content_hash=compute_content_hash(
                stage=stage,
                prompt=prompt,
                schema_ref=schema_ref,
                model=model,
                lane_policy=lane_policy,
                attempt=attempt,
                effort=effort,
                plan=plan,
            ),
            effort=effort,
            agent=agent,
            run_id=run_id,
            task_id=task_id,
            stage=stage,
            attempt=attempt,
            prompt=prompt,
            schema_ref=schema_ref,
            model=model,
            lane_policy=lane_policy,
            timeout_s=timeout_s,
            cwd=cwd,
            session_ref=session_ref,
            checkpoint_tag=checkpoint_tag,
            reset_to=reset_to,
            salvage_anchor=salvage_anchor,
            context=context,
            env=env,
            plan=plan,
            tool_policy=tool_policy,
            permission_posture=permission_posture,
            workspace_isolated=workspace_isolated,
            review_cycle=review_cycle,
            created_at=created_at,
        )


class RefreshedHalf(BaseModel):
    """How one half (lint or tests) of a baseline refresh ended (#671).

    ``measured``: taken at the synced base. ``not_needed``: the merged tree has nothing the
    recorded baseline does not already explain, so the base was not measured. ``not_measured``:
    it should have been and could not be, with the ``reason``; the half stays due."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    outcome: Literal["measured", "not_needed", "not_measured"]
    reason: str = ""


class BaselineRefresh(BaseModel):
    """What a runner found at the base a sync merged in (#671), for the fold to add to the
    task's baselines. A half that is None was not decided by this stage and stays due."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    base_tip: str  # echoes the request this answers
    base_sha: str  # the trunk commit measured: ``base_tip``, or a later one the branch contains
    lint: RefreshedHalf | None = None
    tests: RefreshedHalf | None = None
    # A red lint leg that was read is listed even when the other leg could not be measured.
    lint_entries: tuple[str, ...] = ()
    failures: tuple[str, ...] = ()
    flaky: tuple[str, ...] = ()


class StageResult(BaseModel):
    """Runner -> engine. The engine advances a task only after recording one."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    schema_version: str = SCHEMA_VERSION
    work_item_id: str
    content_hash: str
    run_id: str
    task_id: str
    stage: Stage
    attempt: int = 0
    # the model id the runner used — priced by the single model_table. #161/#202: an OPEN
    # ``ModelId`` newtype (not a closed enum) so a result naming a retired id still loads.
    model: ModelId
    # The reasoning effort the dispatch ran at (#96), echoed from the WorkItem so the
    # cost-ledger row and stage events can attribute effort alongside model. Pure audit
    # metadata — it never feeds a verdict or a transition. None on effort-less dispatches
    # (every pre-#96 result) and the deterministic ENGINE lane. #161/#202: tightened from
    # ``str | None`` to ``Effort | None`` (StrEnum serializes as its value — stored shape
    # unchanged).
    effort: Effort | None = None
    status: ResultStatus
    structured_output: dict | None = None
    raw_output: str | None = None
    # Provider-reported time when a RATE_LIMITED call should be dispatchable again,
    # normalized by the execution adapter to an aware ISO-8601 timestamp. The engine may
    # use this correctness metadata to park the SAME attempt; None retains the blind fixed
    # cooldown. Optional for backward compatibility with lanes that cannot report a reset.
    rate_limit_reset_at: str | None = None
    lane_used: LaneUsed
    # The provider session the runner used or created (design pass §2) — absorbed by
    # the engine on SUCCESS and threaded into the task's next WorkItem. None on
    # providers/lanes without session support.
    session_ref: str | None = None
    # {"tag": ..., "sha": ...} stamped by the runner-side checkpoint wrapper after a
    # successful git-affecting stage (design pass §3); absorbed into
    # task.last_checkpoint. None when the stage doesn't checkpoint or tagging failed
    # (fail-open: a missing checkpoint only means no reset anchor later).
    checkpoint: dict | None = None
    # Salvage report (#59): committed work the failed/timed-out attempt made past the
    # last checkpoint — ``{"anchor", "count", "commits": [{"sha", "subject"}, ...]}`` —
    # stamped by the runner-side wrapper (a pure git read of ``anchor..HEAD``). None when
    # the stage succeeded, made no commits past the anchor, or has no anchor. The engine
    # reads it to decide, by failure KIND, whether to keep that work for the retry.
    salvage: dict | None = None
    # How many corrective schema-retries the transport spent salvaging a malformed structured
    # output before this result (headless×claude schema-validate-and-retry, #32). 0 on the
    # first-try-valid path (the common case) and on lanes without the loop. Pure audit metadata
    # — like session_ref/checkpoint it rides RawResult -> StageResult and is recorded on the
    # cost-ledger row; it never feeds a verdict or a state transition.
    schema_retries: int = 0
    # Paths (relative to the run root) the runner teed this call's FULL raw provider stdout /
    # stderr to, under the per-stage log dir — ``{"stream": ..., "stderr": ...}`` (or
    # ``{"error": ...}`` when the best-effort tee failed) (#56). Pure audit metadata: it lets a
    # human jump from a recorded failure to the raw stream; it never feeds a verdict or a
    # transition. None on lanes without a provider stream (interactive/ENGINE) or when no
    # teeing wrapper is installed.
    stream_files: dict | None = None
    # The stage persona the codex transport injected into the task worktree's AGENTS.md for this
    # dispatch (#74 codex persona parity) — ``{"agent", "path"}`` (or ``{"agent", "error"}`` on a
    # best-effort failure). Pure audit metadata: it rides RawResult -> StageResult -> the stage
    # log (like ``stream_files``), so a human can see which persona a codex-routed stage ran with;
    # it never feeds a verdict or a transition. None on the claude lane (persona arrives via the
    # CLI's ``--agent``) and when no agent resolved.
    persona_injected: dict | None = None
    # Multi-agent REVIEW sub-call output (#73 design §2), populated only by a plan-bearing
    # dispatch:
    #   sub_results: the raw, UNFOLDED panel output ``{findings_by_lens, verdicts}`` the
    #     engine's deterministic synthesis fold consumes at record() to produce canonical
    #     review.json. None on every non-workflow dispatch.
    #   sub_calls: one SubCall per model call inside the dispatch (each finder / verifier),
    #     so no model call is unattributed below the seam — the ledger writes one row per
    #     SubCall. None on single-call dispatches.
    sub_results: dict | None = None
    sub_calls: tuple[SubCall, ...] | None = None
    # Warning-grade runner evidence that must reach the engine event stream.  Execution
    # adapters return notices rather than writing events themselves, preserving the
    # engine-owned-I/O boundary.  Used first by worktree-origin verification (#381), but
    # intentionally generic so adapters never need to smuggle warnings through prose.
    execution_notices: tuple[dict[str, object], ...] = ()
    # #671: the baselines at a base merged in after INTAKE, measured by the in-process runner
    # of a TEST or ENGINE-lane DELIVER. A field of its own, never read from
    # ``structured_output``: a model must not be able to excuse its own errors.
    baseline_refresh: BaselineRefresh | None = None
    token_usage: TokenUsage = Field(default_factory=TokenUsage)
    # Did ``token_usage`` come from a usage report the PROVIDER actually returned (#319)?
    # False means the call ran but its usage could not be read (killed before the terminal
    # event, a timeout with no partial result), so the zeros are an UNKNOWN, not a measured
    # $0 — the ledger writes such a row ``priced=False``/``metered=False`` rather than
    # asserting a confident $0.0000 for a call that may have cost real money. True (the
    # default) on every metered success, on genuinely-$0 lanes (deterministic ENGINE), and on
    # a call that never dispatched at all (missing CLI binary — nothing was spent). Also True
    # for a call priced from ``estimated_usage`` below: an estimate is not an unknown.
    usage_recovered: bool = True
    # The claude CLI's per-model usage (``modelUsage``) and ``total_cost_usd`` from the
    # call's final result event (#557). Both are CUMULATIVE over the provider session, which
    # a task's stages chain through via ``--resume`` — so the ledger prices this stage's
    # DELTA against what the session's prior rows already charged, one row per model.
    # None on lanes/CLIs that do not report them (the ledger then prices ``token_usage``).
    model_usage: dict[str, TokenUsage] | None = None
    provider_session_cost_usd: float | None = None
    # #616: per-model tokens summed from the stream's own messages, for the part of a call the
    # provider never reported because it was killed first. Unlike ``model_usage`` this is the
    # call's OWN spend, not session-cumulative, and it is disjoint from both fields above: the
    # ledger adds it on top and marks the call's rows ``metered: "estimated"``. A floor, since
    # streamed output counts read low. None whenever the provider's report was complete.
    estimated_usage: dict[str, TokenUsage] | None = None
    cost_usd: float | None = None
    pricing_ref: str | None = None
    error: str | None = None
    completed_at: str  # ISO-8601 UTC

    @property
    def ok(self) -> bool:
        return self.status is ResultStatus.SUCCESS

    @property
    def total_usage(self) -> TokenUsage:
        """Every token seen for this dispatch: reported plus estimated (#616)."""
        return sum((self.estimated_usage or {}).values(), self.token_usage)
