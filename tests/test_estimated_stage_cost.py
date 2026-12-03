"""#616: a headless claude stage killed before its final usage report is ESTIMATED, not dropped.

Live on ``pred-1141-1291`` (cperler/prediction#1291): two IMPLEMENT attempts hit the 30-minute
timeout. The CLI's final ``result`` event (``total_cost_usd``/``modelUsage``) never came, so both
rows were unmetered $0 and the run total and ``--budget-usd`` missed about $7. Every assistant
message in the persisted stream still carries its own ``usage``, which prices the attempt.

What is pinned here:

* each message id counts once, per model, and only past the last result event;
* the row is ``metered: "estimated"``, distinct from true and false, and counts toward the total
  and the budget;
* the CLI's NEXT report for that session already includes the killed call, so it is not charged
  twice and raises no false price-mismatch warning;
* every place that shows a total says when part of it is an estimate;
* a stream with no usable usage stays unmetered.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

import adapters.execution.transport as T
from adapters.execution.headless_claude import HeadlessClaudeRunner
from adapters.execution.review_panel import _dispatch_sub, _sum_usage
from adapters.execution.transport import RawResult, claude_cli_transport
from adapters.project.email_sink import _money, _money_cell, _stage_cost
from orchestrator.cost_ledger import CostLedger, cost_mismatch
from orchestrator.dashboard import dashboard_snapshot, render_dashboard
from orchestrator.engine import Engine
from orchestrator.model_table import DEFAULT_MODEL_TABLE
from orchestrator.panel_report import _add_call, _finish_call_bucket, _new_call_bucket
from orchestrator.render import (
    aggregate_cost_cell,
    render_by_effort,
    render_completion_note,
    render_cost_report,
    render_cost_summary,
    render_progress,
)
from orchestrator.schemas.enums import (
    ExecutionLane,
    ExecutionMode,
    Provider,
    ResultStatus,
    Stage,
)
from orchestrator.schemas.status import Task
from orchestrator.schemas.work import LanePolicy, StageResult, TokenUsage, WorkItem
from orchestrator.status_store import StatusStore
from orchestrator.web_dashboard import INDEX_HTML
from tests.conftest import FakeProject, make_result

OPUS, SONNET, HAIKU = "claude-opus-5-5", "claude-sonnet-5-5", "claude-haiku-4-5"
_HEADLESS = LanePolicy(execution_mode=ExecutionMode.HEADLESS, provider=Provider.CLAUDE)


def _wi(wid: str = "wi-1", *, stage: Stage = Stage.IMPLEMENT, model: str = OPUS) -> WorkItem:
    return WorkItem.create(
        id=wid, run_id="r1", task_id="t1", stage=stage, prompt="p", schema_ref=stage.value,
        model=model, lane_policy=_HEADLESS, created_at="2026-11-01T00:00:00Z", timeout_s=60,
    )


def _msg(mid: str, *, model: str = OPUS, read: int = 0, write: int = 0, inp: int = 0,
         out: int = 0, session: str = "s1") -> dict:
    """One assistant event in the CLI's real shape (1h cache writes)."""
    return {
        "type": "assistant", "session_id": session, "parent_tool_use_id": None,
        "message": {
            "id": mid, "model": model, "content": [{"type": "text", "text": "x"}],
            "usage": {
                "input_tokens": inp, "cache_creation_input_tokens": write,
                "cache_read_input_tokens": read, "output_tokens": out,
                "cache_creation": {"ephemeral_5m_input_tokens": 0,
                                   "ephemeral_1h_input_tokens": write},
            },
        },
    }


def _result_event(model_usage: dict[str, dict], cost: float, *, turns: int = 3,
                  session: str = "s1") -> dict:
    return {
        "type": "result", "subtype": "success", "is_error": False, "num_turns": turns,
        "session_id": session, "total_cost_usd": cost, "modelUsage": model_usage,
        "usage": {"input_tokens": 0, "output_tokens": 0},
    }


def _stream(*events: dict) -> str:
    return "".join(json.dumps(e) + "\n" for e in events)


def _timed_out(tmp_path: Path, monkeypatch, stdout: str, work: WorkItem) -> StageResult:
    """The REAL transport and runner over a stream the watchdog cut off."""
    def fake(argv, *, timeout, cwd, tee_path, env=None, **_kw):
        raise subprocess.TimeoutExpired(argv, timeout or 0, output=stdout, stderr="")
    monkeypatch.setattr(T, "_run_teed", fake)
    return HeadlessClaudeRunner(
        transport=claude_cli_transport(run_log_root=tmp_path)
    ).dispatch(work)


def _ledger(tmp_path: Path) -> CostLedger:
    return CostLedger(tmp_path / "stage-costs.jsonl")


# --- reading the stream --------------------------------------------------------------------


def test_timeout_is_priced_from_the_streams_messages(tmp_path, monkeypatch) -> None:
    stream = _stream(
        {"type": "system", "subtype": "init", "session_id": "s1"},
        # One event per content block, each repeating the message's whole usage.
        _msg("m1", read=100_000, write=50_000, inp=2, out=8),
        _msg("m1", read=100_000, write=50_000, inp=2, out=8),
        _msg("m1", read=100_000, write=50_000, inp=2, out=8),
        _msg("m2", read=150_000, write=10_000, inp=2, out=3),
    ) + '{"type":"assistant","message":{"id":"m3","mod'  # the line the kill tore
    result = _timed_out(tmp_path, monkeypatch, stream, _wi())
    row = _ledger(tmp_path).record(result, duration_s=1800.0)

    assert result.status is ResultStatus.TIMEOUT
    assert row["input_tokens"] == 4 and row["output_tokens"] == 11
    assert row["cache_read_tokens"] == 250_000
    assert row["cache_write_1h_tokens"] == 60_000 and row["cache_write_tokens"] == 0
    assert row["cost_usd"] == DEFAULT_MODEL_TABLE.cost_usd(
        OPUS, TokenUsage(input=4, output=11, cache_read=250_000, cache_write_1h=60_000))
    assert row["metered"] == "estimated" and row["priced"] is True
    assert row["session_ref"] == "s1" and row["duration_s"] == 1800.0
    assert row["provider_cost_usd"] is None  # the provider never stated a figure


def test_each_model_gets_its_own_estimated_row(tmp_path, monkeypatch) -> None:
    # Messages name the dated snapshot; modelUsage and the price table use the undated id.
    stream = _stream(
        _msg("m1", read=1000),
        _msg("m2", model="claude-haiku-4-5-20251001", read=2000),
        _msg("m3", model="<synthetic>"),  # the CLI's own zero-usage notice, not a call
    )
    ledger = _ledger(tmp_path)
    view = ledger.record(_timed_out(tmp_path, monkeypatch, stream, _wi()))

    assert [(r["model"], r["cache_read_tokens"], r["metered"]) for r in ledger.rows()] == [
        (OPUS, 1000, "estimated"), (HAIKU, 2000, "estimated")]
    assert view["metered"] == "estimated" and view["cache_read_tokens"] == 3000
    assert view["cost_usd"] == pytest.approx(sum(r["cost_usd"] for r in ledger.rows()))


@pytest.mark.parametrize("stream", [
    "",
    _stream({"type": "system", "subtype": "init", "session_id": "s1"}),
    _stream({"type": "assistant", "message": {"id": "m1", "model": OPUS, "content": []}}),
    _stream(_msg("m1")),  # a usage block, but nothing in it
    _stream({"type": "assistant", "message": None}),
])
def test_no_usable_usage_stays_unmetered(tmp_path, monkeypatch, stream) -> None:
    result = _timed_out(tmp_path, monkeypatch, stream, _wi())
    ledger = _ledger(tmp_path)
    row = ledger.record(result)
    assert result.usage_recovered is False and result.estimated_usage is None
    assert row["metered"] is False and row["priced"] is False and row["cost_usd"] == 0.0
    assert ledger.summary()["estimated_calls"] == 0


@pytest.mark.parametrize("returncode", [143, 0])
def test_a_stream_that_just_ends_is_estimated_too(tmp_path, monkeypatch, returncode) -> None:
    stdout = _stream(_msg("m1", read=1000))
    monkeypatch.setattr(T, "_run_teed", lambda *a, **k: (returncode, stdout, "killed"))
    raw = claude_cli_transport(run_log_root=tmp_path)(_wi())
    assert raw.structured_output is None
    assert raw.estimated_usage == {OPUS: TokenUsage(cache_read=1000)}
    assert raw.session_ref == "s1"


def test_a_complete_report_is_never_estimated(tmp_path, monkeypatch) -> None:
    # The messages before a result event are already in its figures.
    stream = _stream(
        _msg("m1", read=1000),
        _result_event({OPUS: {"cacheReadInputTokens": 1000, "outputTokens": 500}}, 0.01),
        _msg("m1", read=1000),  # a late block of a message already reported
    )
    result = _timed_out(tmp_path, monkeypatch, stream, _wi())
    row = _ledger(tmp_path).record(result)
    assert result.estimated_usage is None
    assert row["metered"] is True and row["cache_read_tokens"] == 1000


# --- the session's cumulative report -------------------------------------------------------


def test_next_report_of_the_session_does_not_charge_the_killed_call_again(
    tmp_path, monkeypatch
) -> None:
    # The shape of pred-lingering-2 #660: a haiku TEST killed mid-session, then a sonnet
    # DELIVER whose cumulative modelUsage carries TEST's full spend.
    ledger = _ledger(tmp_path)
    first = {OPUS: {"cacheReadInputTokens": 500_000, "outputTokens": 6_000}}
    opus_cost = DEFAULT_MODEL_TABLE.cost_usd(OPUS, TokenUsage(cache_read=500_000, output=6_000))
    ledger.record(_timed_out(tmp_path, monkeypatch, _stream(_result_event(first, opus_cost)),
                             _wi("wi-impl")))

    killed = ledger.record(_timed_out(
        tmp_path, monkeypatch,
        _stream(_msg("h1", model="claude-haiku-4-5-20251001", read=2_800_000, out=98)),
        _wi("wi-test", stage=Stage.TEST, model=HAIKU)))
    assert killed["metered"] == "estimated"

    haiku = TokenUsage(cache_read=2_800_000, output=17_000)  # the real output count
    sonnet = TokenUsage(cache_read=300_000, output=1_000)
    total = (opus_cost + DEFAULT_MODEL_TABLE.cost_usd(HAIKU, haiku)
             + DEFAULT_MODEL_TABLE.cost_usd(SONNET, sonnet))
    view = ledger.record(_timed_out(tmp_path, monkeypatch, _stream(_result_event({
        **first,
        HAIKU: {"cacheReadInputTokens": 2_800_000, "outputTokens": 17_000},
        SONNET: {"cacheReadInputTokens": 300_000, "outputTokens": 1_000},
    }, total)), _wi("wi-deliver", stage=Stage.DELIVER, model=SONNET)))

    late = next(r for r in ledger.rows()
                if r["work_item_id"] == "wi-deliver" and r["model"] == HAIKU)
    assert late["cache_read_tokens"] == 0  # not charged twice
    assert late["output_tokens"] == 17_000 - 98  # what the floor missed is recovered here
    assert ledger.metered_spend() == pytest.approx(total, abs=1e-5)
    # Both sides of the price cross-check exclude the killed call, so it stays quiet.
    assert view["provider_cost_usd"] == pytest.approx(view["cost_usd"], abs=1e-5)
    assert cost_mismatch(view) is None


def test_a_session_whose_first_call_was_killed_still_has_a_provider_baseline(
    tmp_path, monkeypatch
) -> None:
    ledger = _ledger(tmp_path)
    killed = ledger.record(_timed_out(tmp_path, monkeypatch, _stream(_msg("m1", read=1_000_000)),
                                      _wi("wi-0")))
    full = TokenUsage(cache_read=3_000_000, output=1_000)
    cost = DEFAULT_MODEL_TABLE.cost_usd(OPUS, full)
    row = ledger.record(_timed_out(tmp_path, monkeypatch, _stream(_result_event(
        {OPUS: {"cacheReadInputTokens": 3_000_000, "outputTokens": 1_000}}, cost)), _wi("wi-1")))
    assert row["cache_read_tokens"] == 2_000_000
    assert row["provider_cost_usd"] == pytest.approx(cost - killed["cost_usd"])


def test_a_resumed_streams_opening_echo_does_not_hide_the_spend(tmp_path, monkeypatch) -> None:
    # A resumed session can print a zero-turn result first, re-reporting the earlier stages.
    # It made a killed stage look fully reported: a measured $0.
    ledger = _ledger(tmp_path)
    usage = {OPUS: {"cacheReadInputTokens": 500_000, "outputTokens": 6_000}}
    ledger.record(_timed_out(tmp_path, monkeypatch, _stream(_result_event(usage, 0.22)),
                             _wi("wi-scope", stage=Stage.SCOPE)))
    row = ledger.record(_timed_out(
        tmp_path, monkeypatch,
        _stream(_result_event(usage, 0.22, turns=0), _msg("m1", read=700_000)), _wi("wi-impl")))
    assert row["metered"] == "estimated"
    assert row["cache_read_tokens"] == 700_000 and row["output_tokens"] == 0


def test_replaying_an_estimated_result_appends_nothing(tmp_path, monkeypatch) -> None:
    result = _timed_out(tmp_path, monkeypatch, _stream(
        _msg("m1", read=1000), _msg("m2", model=HAIKU, read=1000)), _wi())
    ledger = _ledger(tmp_path)
    first = ledger.record(result)
    assert ledger.record(StageResult.model_validate_json(result.model_dump_json()))[
        "cost_usd"] == first["cost_usd"]
    assert len(ledger.rows()) == 2


@pytest.mark.parametrize("reported", [{OPUS: TokenUsage(cache_read=900, output=50)}, None])
def test_killed_schema_retry_keeps_the_first_calls_report(tmp_path, reported) -> None:
    # The first call finished with invalid output; its corrective follow-up was killed. With or
    # without a per-model report, the dispatch costs both calls.
    schema = json.dumps({"type": "object", "required": ["ok"]})
    first = RawResult({"bad": 1}, usage=TokenUsage(cache_read=900, output=50), session_ref="s1",
                      model_usage=reported, provider_session_cost_usd=0.5 if reported else None)
    killed = RawResult(None, exit_code=124, error="timed out", session_ref="s1",
                       estimated_usage={OPUS: TokenUsage(cache_read=1000, output=2)})
    raw = T._schema_retry_loop(first, _wi(), schema, 2, lambda *_: killed, additive_usage=True)
    row = _ledger(tmp_path).record(HeadlessClaudeRunner(transport=lambda _: raw).dispatch(_wi()))
    assert row["cache_read_tokens"] == 1900 and row["output_tokens"] == 52
    assert row["metered"] == "estimated"


def test_a_killed_panel_sub_call_is_estimated_on_its_own_row(tmp_path) -> None:
    def call(raw: RawResult, phase: str):
        return _dispatch_sub(_wi(stage=Stage.REVIEW), lambda _: raw, phase=phase, prompt="p",
                             schema_ref="review_findings", agent=None)[1]

    ok = call(RawResult({}, usage=TokenUsage(cache_read=10)), "find:code")
    killed = call(RawResult(None, exit_code=124,
                            estimated_usage={OPUS: TokenUsage(cache_read=1000)}), "find:spec")
    unknown = call(RawResult(None, exit_code=124, usage_recovered=False), "find:tests")
    assert _sum_usage([ok, killed]).cache_read == 1010

    ledger = _ledger(tmp_path)
    base = make_result(_wi(stage=Stage.REVIEW), status=ResultStatus.TIMEOUT)
    view = ledger.record(base.model_copy(update={"sub_calls": (ok, killed)}))
    assert [(r["phase"], r["metered"]) for r in ledger.rows()] == [
        ("find:code", True), ("find:spec", "estimated")]
    assert view["metered"] == "estimated"
    # An unknown sub-call outranks an estimated one.
    view = ledger.record(base.model_copy(
        update={"work_item_id": "wi-2", "sub_calls": (ok, killed, unknown)}))
    assert view["metered"] is False


# --- the run total, the budget and the task doc --------------------------------------------


class _NotifyProject(FakeProject):
    def __init__(self) -> None:
        super().__init__()
        self.notifications: list[tuple[str, dict]] = []

    def notify(self, kind: str, payload: dict) -> None:
        self.notifications.append((kind, payload))


_EST = {OPUS: TokenUsage(cache_read=10_000_000)}  # $2.00 at opus cache-read rates


def _estimated_run(tmp_path: Path, *, budget: float | None = None) -> tuple[Engine, Task]:
    """A run whose SCOPE attempt timed out and was estimated at $2.00."""
    eng = Engine(StatusStore(tmp_path), _ledger(tmp_path), _NotifyProject())
    eng.create_run("r1", ExecutionLane.FULL, budget_usd=budget)
    eng.add_task("r1", "t1")
    eng.record("r1", make_result(eng.next_work("r1", "t1")))  # intake, $0 engine lane
    scope = eng.next_work("r1", "t1")
    assert scope is not None and scope.stage is Stage.SCOPE
    eng.record("r1", make_result(
        scope, status=ResultStatus.TIMEOUT, error="timed out after 60s", tokens=TokenUsage(),
        mode=ExecutionMode.HEADLESS, provider=Provider.CLAUDE,
    ).model_copy(update={"estimated_usage": _EST, "model": OPUS}))
    return eng, eng.store.load_task("r1", "t1")


def test_budget_pauses_on_estimated_spend_and_says_so(tmp_path) -> None:
    eng, _ = _estimated_run(tmp_path, budget=1.5)
    assert eng.next_work("r1", "t1") is None
    assert eng.store.load_run("r1").state.value == "paused"
    sent = {kind: p["summary"] for kind, p in eng.project.notifications}  # type: ignore[attr-defined]
    assert "$2.0000 of it estimated" in sent["budget_warning"]
    assert "$2.0000 of it estimated" in sent["run_paused"]


def test_status_reports_how_much_is_estimated(tmp_path) -> None:
    eng, _ = _estimated_run(tmp_path, budget=10.0)
    status = eng.status("r1")
    assert status["cost"]["total_cost_usd"] == pytest.approx(2.0)
    assert status["cost"]["estimated_calls"] == 1
    assert status["cost"]["estimated_cost_usd"] == pytest.approx(2.0)
    assert status["cost"]["unmetered_calls"] == 0
    assert status["budget"]["spent_usd"] == status["budget"]["estimated_usd"] == 2.0
    md = (tmp_path / "cost-summary.md").read_text()
    assert "Includes an estimate: 1 call(s), **$2.0000** of the total" in md
    assert "$2.0000 of the spend is estimated" in md


def test_stage_record_keeps_the_estimate_through_the_store(tmp_path) -> None:
    _, task = _estimated_run(tmp_path)
    rec = task.stages[Stage.SCOPE]
    assert rec.metered == "estimated" and rec.cost_usd == pytest.approx(2.0)
    for md in (render_progress(task), render_completion_note(task)):
        assert "≥$2.0000 est." in md
    assert "includes 1 stage(s) estimated" in render_progress(task)
    assert "1 stage(s) estimated" in render_completion_note(task)
    assert "1 call(s) estimated" in render_completion_note(
        task, cost_total={"usd": 2.0, "invocations": 2, "unmetered_calls": 0,
                          "estimated_calls": 1})


def test_stage_record_tokens_include_the_estimate(tmp_path) -> None:
    result = make_result(_wi(), tokens=TokenUsage(input=5, output=7)).model_copy(
        update={"estimated_usage": {OPUS: TokenUsage(input=10), HAIKU: TokenUsage(output=1)}})
    assert result.total_usage == TokenUsage(input=15, output=8)


# --- every other place a total is shown ----------------------------------------------------


def test_cost_reports_say_the_total_includes_an_estimate(tmp_path) -> None:
    eng, _ = _estimated_run(tmp_path)
    report = render_cost_report("r1", eng.ledger.analysis())
    assert "Total cost: **$2.0000**" in report and "Includes an estimate: 1 call(s)" in report
    by_effort = render_by_effort("r1", eng.ledger.by_effort())
    assert "≥$2.0000 est." in by_effort and "1 call(s) in this table are estimated" in by_effort


def test_measured_runs_gain_no_estimate_wording(tmp_path) -> None:
    ledger = _ledger(tmp_path)
    ledger.record(make_result(_wi(), tokens=TokenUsage(input=1000)))
    for md in (render_cost_summary("r1", ledger.summary()),
               render_cost_report("r1", ledger.analysis()),
               render_by_effort("r1", ledger.by_effort())):
        assert "estimate" not in md and "est." not in md


def test_aggregate_cell() -> None:
    assert aggregate_cost_cell(2.0, 0, 3, 1) == "≥$2.0000 est."
    assert aggregate_cost_cell(2.0, 1, 3, 1) == "≥$2.0000 est."
    assert aggregate_cost_cell(2.0, 0, 3, 0) == "$2.0000"


@pytest.mark.parametrize("width", [80, 140])
def test_dashboard_says_the_spend_includes_an_estimate(tmp_path, width) -> None:
    root = tmp_path / "r1"
    root.mkdir()
    _estimated_run(root)
    snap = dashboard_snapshot(
        tmp_path,
        engine_factory=lambda run_root, project_ref=None: Engine(
            StatusStore(run_root), CostLedger(run_root / "stage-costs.jsonl"), FakeProject()),
    )
    row = snap["runs"][0]
    assert row["estimated_calls"] == snap["header"]["estimated_calls"] == 1
    assert row["cost_breakdown"]["by_stage"]["scope"]["estimated_calls"] == 1
    scope = next(s for s in row["tasks"][0]["stages"] if s["stage"] == "scope")
    assert scope["metered"] == "estimated" and scope["estimated_calls"] == 1
    out = render_dashboard(snap, width=width)
    assert "including 1 call(s) estimated" in " ".join(out.split())
    assert "≥$2.0000 est." in out


def test_web_page_has_the_same_rules() -> None:
    assert '"≥$" + cost.toFixed(4) + " est."' in INDEX_HTML
    assert "estimatedNote(row.estimated_calls)" in INDEX_HTML
    assert "hd.estimated_calls" in INDEX_HTML


def test_email_cost_figures_name_the_estimate() -> None:
    cost = {"usd": 2.0, "invocations": 3, "unmetered_calls": 0, "estimated_calls": 1}
    assert "INCLUDES AN ESTIMATE: 1 call(s)" in (_money(cost) or "")
    assert _money_cell(cost) == "≥$2.0000 est."
    assert _stage_cost({"lane": "headless", "metered": "estimated", "cost_usd": 2.0}) == (
        "≥$2.0000 est.")


def test_panel_report_counts_an_estimate_as_a_floor() -> None:
    bucket = _new_call_bucket()
    _add_call(bucket, {"cost_usd": 2.0, "priced": True, "metered": "estimated"})
    _finish_call_bucket(bucket)
    assert bucket["estimated_calls"] == 1 and bucket["unmetered_calls"] == 0
    assert bucket["total_cost_usd"] == 2.0 and bucket["cost_is_floor"] is True
