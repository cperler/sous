"""Headless × claude in-process runner (target.md §4 — the always-works lane).

Drives the model via ``claude -p`` as a subprocess (through the injectable ``Transport``
seam in ``transport.py``, so another headless client can be substituted) and returns a
StageResult. Unlike the interactive shim, this runs in-process, so the engine/scheduler
can dispatch it directly (the headless run target). Under the anticipated billing
change this lane bills credit/at API rates — a cost property of the (headless, claude)
cell, not a prohibition.

It is also the reference lane for the multi-agent REVIEW workflow (#73): a plan-bearing
WorkItem is handed to ``review_panel.run_review_panel``, which fans the plan out into finder
and verifier sub-calls over this same transport and returns one StageResult.
"""

from __future__ import annotations

from pathlib import Path

from orchestrator.host_slots import EventSink
from orchestrator.ports.execution import SUPPORTED, CapabilityDescriptor
from orchestrator.ports.project import ProjectConfig
from orchestrator.schemas.enums import ExecutionMode, Provider
from orchestrator.schemas.work import StageResult, WorkItem

from .review_isolation import ReviewIsolation
from .review_panel import run_review_panel
from .test_verdict import verify_test_verdict
from .transport import (
    RawResult,
    Transport,
    checkpointing_transport,
    classify_raw,
    claude_cli_transport,
    to_stage_result,
)


class HeadlessClaudeRunner:
    def __init__(
        self, transport: Transport | None = None, *, review_project: ProjectConfig | None = None,
        on_event: EventSink | None = None, baseline_cache_dir: str | Path | None = None,
    ) -> None:
        # The real transport gets the checkpoint protocol (design pass §3); an
        # injected transport is the caller's choice (tests wrap explicitly).
        self._transport = transport or checkpointing_transport(claude_cli_transport())
        self._review_isolation = ReviewIsolation(review_project)
        # The project whose declared test commands decide a TEST stage's verdict.
        self._project = review_project
        self._on_event = on_event  # test-slot wait events of that verdict run (#593)
        self._baseline_cache_dir = baseline_cache_dir  # where that run shares baselines (#671)

    def capabilities(self) -> list[CapabilityDescriptor]:
        return [
            CapabilityDescriptor(
                execution_mode=ExecutionMode.HEADLESS,
                provider=Provider.CLAUDE,
                in_process=True,
                schema_enforced=True,  # via --json-schema
                # #73: the reference lane for a multi-agent REVIEW — the transport can fan a
                # plan's finders/verifiers out as sub-calls within one dispatch (design §2/§5).
                supports_plan=True,
                # #272: the transport translates a ToolPolicy into `--disallowedTools`, which
                # is enforced even under `--dangerously-skip-permissions` (probed: the tool is
                # absent from the toolset, not merely prompted for).
                enforces_tool_policy=True,
                # #626: `--disallowedTools "Bash(<command>)"` refuses that one command.
                enforces_command_denials=True,
                verifies_worktree_origin=True,
                verifies_test_verdict=self._project is not None,
                status=SUPPORTED,
            )
        ]

    def dispatch(self, work: WorkItem) -> StageResult:
        # #73: a plan-bearing dispatch fans out below the seam (finders → dedupe → adversarial
        # verify) and returns one StageResult carrying sub_results/sub_calls. Everything else
        # takes the single-call path below, byte-for-byte as before — the plan-less path is the
        # permanent fallback, not scaffolding.
        with self._review_isolation.session(work, self._transport) as transport:
            if work.plan is not None:
                return run_review_panel(work, transport)
            raw: RawResult = transport(work)
        status = classify_raw(raw)  # engine retries RATE_LIMITED on a cheaper model
        raw, status = verify_test_verdict(
            work, raw, status, self._project, on_event=self._on_event,
            baseline_cache_dir=self._baseline_cache_dir,
        )
        return to_stage_result(work, raw, status, mode=ExecutionMode.HEADLESS, provider=Provider.CLAUDE)
