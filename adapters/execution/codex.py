"""Codex in-process runner (target.md §4 — the codex provider, fix-forward §2 #5).

Drives ``codex exec`` as a subprocess and bills OpenAI. The headline fix-forward
vs. the as-built: success requires **FULL JSON-Schema validation** of the structured
output, not the as-built "top-level required keys present" heuristic — so codex can
be a primary route without silently accepting malformed output. Codex is always
headless (codex×interactive is an honest empty cell).
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

from jsonschema import Draft202012Validator

from orchestrator.host_slots import EventSink
from orchestrator.ports.execution import EXPLICIT_EMPTY, SUPPORTED, CapabilityDescriptor
from orchestrator.ports.project import ProjectConfig
from orchestrator.schemas.enums import ExecutionMode, Provider, ResultStatus
from orchestrator.schemas.work import StageResult, WorkItem

from .review_isolation import ReviewIsolation
from .test_verdict import verify_test_verdict
from .transport import (
    RawResult,
    Transport,
    checkpointing_transport,
    codex_cli_transport,
    is_invocation_rejected,
    is_provider_unavailable,
    is_rate_limited,
    to_stage_result,
)

# schema_ref -> JSON Schema dict (or None if unknown -> can't full-validate).
SchemaProvider = Callable[[str], dict | None]


class CodexRunner:
    def __init__(
        self, transport: Transport | None = None, schema_provider: SchemaProvider | None = None,
        *, review_project: ProjectConfig | None = None, on_event: EventSink | None = None,
        baseline_cache_dir: str | Path | None = None,
    ) -> None:
        # The real transport gets the checkpoint protocol (design pass §3); an
        # injected transport is the caller's choice (tests wrap explicitly).
        self._transport = transport or checkpointing_transport(codex_cli_transport())
        self._schema_provider = schema_provider
        self._review_isolation = ReviewIsolation(review_project)
        # The project whose declared test commands decide a TEST stage's verdict.
        self._project = review_project
        self._on_event = on_event  # test-slot wait events of that verdict run (#593)
        self._baseline_cache_dir = baseline_cache_dir  # where that run shares baselines (#671)

    def capabilities(self) -> list[CapabilityDescriptor]:
        return [
            CapabilityDescriptor(
                execution_mode=ExecutionMode.HEADLESS,
                provider=Provider.CODEX,
                in_process=True,
                schema_enforced=True,
                # supports_plan stays False (#73 design §5): `codex exec` has no sub-agent
                # primitive, so this cell can't fan a REVIEW plan out below the seam. The
                # engine therefore never attaches one here and codex keeps dispatching the
                # single-reviewer prompt — lane and content_hash stay consistent.
                # #272: the transport translates ToolPolicy into codex's sandbox mode. #301
                # uses workspace-write only after moving REVIEW into an independent disposable
                # checkout; every non-isolated write-denying call remains read-only.
                enforces_tool_policy=True,
                verifies_worktree_origin=True,
                verifies_test_verdict=self._project is not None,
                status=SUPPORTED,
            ),
            # codex never runs in-session — declare the empty cell honestly.
            CapabilityDescriptor(
                execution_mode=ExecutionMode.INTERACTIVE,
                provider=Provider.CODEX,
                in_process=False,
                status=EXPLICIT_EMPTY,
            ),
        ]

    def dispatch(self, work: WorkItem) -> StageResult:
        with self._review_isolation.session(work, self._transport) as transport:
            raw: RawResult = transport(work)
        status = self._verdict(work, raw)
        raw, status = verify_test_verdict(
            work, raw, status, self._project, on_event=self._on_event,
            baseline_cache_dir=self._baseline_cache_dir,
        )
        return to_stage_result(work, raw, status, mode=ExecutionMode.HEADLESS, provider=Provider.CODEX)

    def _verdict(self, work: WorkItem, raw: RawResult) -> ResultStatus:
        if raw.exit_code != 0 or raw.error:
            if raw.exit_code == 124:
                return ResultStatus.TIMEOUT
            # codex refused to PARSE the command we built (clap exits 2 on a usage error) —
            # a harness bug, not a provider one (#375). Checked ahead of the provider/rate
            # fallbacks and terminal in the engine: a retry re-sends the same unparseable
            # argv, which is how a removed `--full-auto` burned a whole attempt budget in
            # under a second and tripped the breaker on run batch-369-371.
            if is_invocation_rejected(raw):
                return ResultStatus.INVOCATION_ERROR
            # The codex PROVIDER itself is out (CLI missing / auth expired) — checked before
            # the rate-limit/failure fallbacks so a persistently-unavailable provider surfaces
            # as PROVIDER_UNAVAILABLE, which the engine can cross-provider-fall-through on (#7)
            # instead of burning retries against a codex that will never answer.
            if is_provider_unavailable(raw):
                return ResultStatus.PROVIDER_UNAVAILABLE
            if is_rate_limited(raw):
                return ResultStatus.RATE_LIMITED  # engine retries on a cheaper model
            return ResultStatus.FAILURE
        # Output must be a JSON object (a list/scalar is not a valid stage result).
        if not isinstance(raw.structured_output, dict):
            return ResultStatus.SCHEMA_VIOLATION
        # TIGHTENED: full schema validation, not just required-keys-present.
        schema = self._schema_provider(work.schema_ref) if self._schema_provider else None
        if schema is not None and next(
            iter(Draft202012Validator(schema).iter_errors(raw.structured_output)), None
        ):
            return ResultStatus.SCHEMA_VIOLATION
        return ResultStatus.SUCCESS
