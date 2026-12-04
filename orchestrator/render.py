"""Human-readable Markdown renderers (target.md §6.4 cost-summary + observability).

The engine persists structured JSON as the contract; these render the same data
into the Markdown artifacts the as-built system produced (cost-summary.md, a
per-task stage index, per-stage prose). Pure functions — text in, Markdown out —
so they are trivially testable and the engine just writes their output.
"""

from __future__ import annotations

from collections.abc import Collection, Mapping

from .benchmark_gate import format_metric_rows
from .schemas.enums import STAGE_ORDER, ExecutionMode, Stage, StageStatus
from .schemas.status import CarriedReviewFiling, ReviewFixup, StageRecord, Task
from .schemas.work import ESTIMATED
from .stream_probe import looks_like_event_stream, readable_text_from_stream

# Effort rows read high→low (then the effort-less '(default)' bucket, then any unknown
# label) rather than alphabetically, so the per-effort spend table scans in intensity order.
_EFFORT_RANK = {"high": 0, "medium": 1, "low": 2, "(default)": 3}


def _effort_sort_key(effort: str) -> tuple[int, str]:
    return (_EFFORT_RANK.get(effort, 4), effort)


def _cost_cell(rec: StageRecord) -> str:
    """Cost column for a stage row. The deterministic ENGINE lane runs no model, so its
    genuine $0 is tagged ``$0 (engine)`` (#68/#120) — a visible deterministic-stage win, not
    a bare $0 that reads as free-because-unmetered. The interactive lane can't meter
    per-stage cost in-session, so it records 0.0 — render that as ``n/a`` rather than
    ``$0.0000``. Metered lanes (headless/codex) show the real figure — UNLESS that stage's
    own usage was never recoverable (#319: an attempt killed before its provider printed a
    usage report), in which case its 0.0 is an unknown and prints as ``n/a (unmetered)``. One
    priced from its stream instead (#616) is a floor and prints as ``≥$X est.``. The
    ENGINE lane is checked first and unconditionally: it runs no model, so its $0 is a true
    measurement no matter what the flag says."""
    if rec.lane is ExecutionMode.ENGINE:
        return "$0 (engine)"
    if rec.lane is ExecutionMode.INTERACTIVE:
        return "n/a"
    if not rec.metered:
        return "n/a (unmetered)"
    if not isinstance(rec.cost_usd, (int, float)):
        return "—"
    return f"≥${rec.cost_usd:.4f} est." if rec.metered == ESTIMATED else f"${rec.cost_usd:.4f}"


def aggregate_cost_cell(
    cost: float | None, unmetered: int, invocations: int, estimated: int = 0
) -> str:
    """Cost cell for an AGGREGATE of ledger rows (a by-effort group, a whole run) — the
    table-cell sibling of ``render_cost_summary``'s prose caveat (#319/#331).

    An unmetered row contributes ``cost_usd: 0.0`` to whatever bucket it lands in, so a bare
    ``$0.0000`` from a bucket that is all-unmetered reads as "free" and a bare ``$1.23`` from
    a partly-unmetered bucket reads as exact when it is only a floor. Four cases:
    everything metered → the plain figure; some unmetered → ``≥$X`` (a floor); all unmetered
    → ``n/a (unmetered)`` (unknown, NOT $0); some estimated (#616) → ``≥$X est.``, a
    floor that does include those calls."""
    if not isinstance(cost, (int, float)):
        return "—"
    if unmetered and invocations and unmetered >= invocations:
        return "n/a (unmetered)"
    if estimated:
        return f"≥${cost:.4f} est."
    if unmetered:
        return f"≥${cost:.4f}"
    return f"${cost:.4f}"


def _estimate_caveat(summary: dict) -> list[str]:
    """Disclosure line when a run total includes estimated calls (#616); silent otherwise."""
    calls = summary.get("estimated_calls") or 0
    if not calls:
        return []
    return [
        f"- ⚠️ Includes an estimate: {calls} call(s), "
        f"**${summary.get('estimated_cost_usd') or 0.0:.4f}** of the total, ended before the "
        f"provider's final usage report and were priced from the usage in their streams. "
        f"Streamed output counts read low, so this is a floor.",
    ]


def _effort_cell(rec: StageRecord) -> str:
    """Effort column for a stage row (#159): the reasoning effort the stage ran at, the
    sibling of ``model``. Shows high vs medium after any capacity downshift; ``—`` on
    effort-less rows (deterministic ENGINE-lane stages, specs without a default)."""
    return rec.effort.value if rec.effort is not None else "—"


def _accounting_caveat(accounting: dict) -> list[str]:
    """Disclosure line(s) when the summed rows are not all from the current pricing regime.

    Gated on the rows the #350 defect could actually have mispriced (``legacy_affected_*``),
    not merely on old ones: pre-fix CLAUDE rows are old and correct, and warning about them
    would put a 20x-overstatement notice on runs with nothing wrong. Silent otherwise, so the
    artifact gains nothing in the normal path.

    Says which part is unreliable and in which direction it errs — the pre-#350 regime
    OVERSTATED codex spend, so the true number is lower, not merely unknown."""
    affected = accounting.get("legacy_affected_rows") or 0
    if not affected:
        return []
    affected_cost = accounting.get("legacy_affected_cost_usd") or 0.0
    total_legacy = accounting.get("legacy_rows") or affected
    scope = (
        "every codex row" if affected == total_legacy and not accounting.get("mixed")
        else f"{affected} codex row(s)"
    )
    return [
        f"- ⚠️ Accounting regime: {scope} in this ledger predate the #350 pricing fix "
        f"(v{accounting.get('current', 2) - 1}), which OVERSTATED codex spend by roughly 20x "
        f"— ${affected_cost:.4f} of the total comes from them. Not comparable with runs "
        f"priced under v{accounting.get('current', 2)}; the true figure is lower.",
    ]


def render_cost_summary(run_id: str, summary: dict, budget: dict | None = None) -> str:
    """Render `ledger.summary()` into cost-summary.md.

    ``budget`` (the engine's per-run budget block, #34) adds a spent/budget/remaining line
    when a budget is set — so the cost artifact surfaces the cap, not just the raw total."""
    # Defensive: a present-but-None value or a partial by_model bucket must not crash
    # the render (it runs at run finalization).
    total_cost = summary.get("total_cost_usd") or 0.0
    unmetered = summary.get("unmetered_calls") or 0
    invocations = summary.get("total_invocations") or 0
    # HONESTY: unmetered calls have UNKNOWN cost — a bare $0.0000 total would read as
    # "this run was free". Say what is metered and what isn't. Two ways a call lands here:
    # the interactive lane cannot meter per-call usage at all (#54), and any lane can lose a
    # call's usage report when it dies before printing one (#319) — a failed attempt that may
    # have spent real money. Neither is $0, so the wording names neither lane specifically.
    if unmetered and unmetered == invocations:
        cost_line = (f"- Total cost: **n/a — all {unmetered} call(s) are unmetered** "
                     f"(no per-call usage was recorded for them: an interactive-lane run "
                     f"billed to the session's subscription, or calls that died before "
                     f"reporting usage — not $0)")
    elif unmetered:
        cost_line = (f"- Total cost: **${total_cost:.4f}** (metered calls only — "
                     f"⚠️ {unmetered} unmetered call(s) have UNKNOWN cost and are NOT "
                     f"included; the true total is higher)")
    else:
        cost_line = f"- Total cost: **${total_cost:.4f}**"
    lines = [
        f"# Cost summary — {run_id}",
        "",
        f"- Invocations: **{invocations}**",
        cost_line,
    ]
    lines += _estimate_caveat(summary)
    lines += _accounting_caveat(summary.get("accounting") or {})
    if budget:
        b = budget.get("budget_usd") or 0.0
        spent = budget.get("spent_usd") or 0.0
        frac = budget.get("fraction") or 0.0
        state = "⛔ EXHAUSTED" if budget.get("exhausted") else "within budget"
        estimated = budget.get("estimated_usd") or 0.0
        incl = f"; ${estimated:.4f} of the spend is estimated" if estimated else ""
        lines.append(
            f"- Budget (metered): **${spent:.4f} / ${b:.4f}** "
            f"({frac * 100:.0f}% used — {state}; ${budget.get('remaining_usd') or 0.0:.4f} remaining{incl})"
        )
    wall_s = summary.get("total_wall_s") or 0.0
    if wall_s:
        lines.append(f"- Wall time (in model calls): **{wall_s / 60.0:.1f} min**")
    # Deterministic ENGINE-lane line item (#68/#120): make the $0 deterministic-stage win a
    # visible figure — invocations the engine ran itself, at no model cost — rather than a
    # saving an operator has to reconstruct by scanning stage-costs.jsonl by hand.
    engine_lane = summary.get("engine_lane") or {}
    if engine_lane.get("invocations"):
        lines.append(
            f"- Deterministic (engine) lane: **{engine_lane['invocations']} invocation(s) "
            f"at $0 (engine)** — ran in-process, no model call"
        )
    lines += [
        "",
        "| Model | Invocations | Input tok | Output tok | Cost (USD) |",
        "|---|---:|---:|---:|---:|",
    ]
    for model, m in sorted(summary.get("by_model", {}).items()):
        lines.append(
            f"| `{model}` | {m.get('invocations', 0)} | {m.get('input_tokens', 0)} | "
            f"{m.get('output_tokens', 0)} | ${(m.get('cost_usd') or 0.0):.4f} |"
        )
    # Per-effort spend (#145/#152): spend split by reasoning effort alongside per-model, so
    # an operator sees how much high-effort stages consume vs medium/low when tuning defaults.
    by_effort_spend = summary.get("by_effort_spend") or {}
    if by_effort_spend:
        lines += [
            "",
            "| Effort | Invocations | Cost (USD) |",
            "|---|---:|---:|",
        ]
        for effort in sorted(by_effort_spend, key=_effort_sort_key):
            e = by_effort_spend[effort]
            lines.append(
                f"| `{effort}` | {e.get('invocations', 0)} | "
                f"${(e.get('cost_usd') or 0.0):.4f} |"
            )
    lines += ["", "_Priced from the single model table; raw rows in `stage-costs.jsonl`._", ""]
    return "\n".join(lines)


def render_cost_report(run_id: str, analysis: dict) -> str:
    """Render `ledger.analysis()` into cost-report.md (per-stage/-task + reuse win).

    The headline total (#319) is qualified when any row is unmetered — an unrecoverable-
    usage row still sums into ``analysis["total_cost_usd"]`` at its ``cost_usd: 0.0``, so a
    bare total would understate spend while looking exact. Same honesty rule as
    ``render_cost_summary``, applied to this artifact too (the acceptance criteria name it
    explicitly)."""
    reuse = analysis.get("session_reuse", {})
    total = analysis.get("total_cost_usd") or 0.0
    uncached = reuse.get("uncached_cost_usd") or 0.0
    net = reuse.get("net_win_usd") or 0.0
    # Same honesty rule as render_cost_summary (#319): an unmetered call has UNKNOWN cost,
    # and it sits in these rows contributing 0.0. Saying so is the difference between "this
    # run cost $2.43" and "this run cost at least $2.43" — the latter being the true claim
    # when a failed attempt's usage report was never recovered.
    unmetered = analysis.get("unmetered_calls") or 0
    invocations = analysis.get("total_invocations") or 0
    if unmetered and unmetered == invocations:
        total_line = (f"- Total cost: **n/a — all {unmetered} call(s) are unmetered** "
                      f"(no per-call usage was recorded for them — not $0)")
    elif unmetered:
        total_line = (f"- Total cost: **${total:.4f}** (metered calls only — "
                      f"⚠️ {unmetered} unmetered call(s) have UNKNOWN cost and are NOT "
                      f"included; the true total is higher)")
    else:
        total_line = f"- Total cost: **${total:.4f}**"
    lines = [
        f"# Cost report — {run_id}",
        "",
        total_line,
        *_estimate_caveat(analysis),
        *_accounting_caveat(analysis.get("accounting") or {}),
        "",
        "## Session-reuse win",
        "",
        "_The collapsed-stage thesis: chaining stages in one session serves input from "
        "the prompt cache. This is what that saved vs. an uncached run._",
        "",
        f"- Cache hit ratio (input-side): **{(reuse.get('cache_hit_ratio') or 0.0) * 100:.1f}%**",
        f"- Uncached counterfactual: **${uncached:.4f}**",
        f"- Net session-reuse win: **${net:.4f}** (**{reuse.get('win_pct') or 0.0:.1f}%** of uncached)",
        f"  - cache-read savings: ${reuse.get('cache_read_savings_usd') or 0.0:.4f}",
        f"  - cache-write premium: −${reuse.get('cache_write_premium_usd') or 0.0:.4f}",
        f"- Tokens: {reuse.get('fresh_input_tokens', 0)} fresh in · "
        f"{reuse.get('cache_read_tokens', 0)} cache-read · "
        f"{reuse.get('cache_write_tokens', 0)} cache-write · "
        f"{reuse.get('output_tokens', 0)} out",
    ]
    if reuse.get("unpriced_models"):
        lines.append(
            f"- ⚠️ Excluded from the counterfactual (no price in the model table): "
            f"{', '.join(f'`{m}`' for m in reuse['unpriced_models'])}"
        )
    lines += _cost_breakdown_table("By stage", "Stage", analysis.get("by_stage", {}))
    lines += _cost_breakdown_table("By task", "Task", analysis.get("by_task", {}))
    lines += ["", "_Priced from the single model table; raw rows in `stage-costs.jsonl`._", ""]
    return "\n".join(lines)


def render_by_effort(run_id: str, agg: list[dict]) -> str:
    """Render `ledger.by_effort()` into an effort-tuning table keyed by stage/effort/model (#141).

    One row per (stage, effort, model) group with calls, cost, avg duration, retry-rate and
    failure-rate — the empirical evidence for validating or revising the per-stage effort
    defaults from #96. Groups arrive pre-ordered (stage, then effort, then model).

    Cost cells carry the same honesty rule as every other cost artifact (#319/#331): a group
    holding unmetered rows sums their ``0.0`` into its total, so it renders as ``≥$X`` (a
    floor) or ``n/a (unmetered)`` when nothing in it was metered. Tuning effort defaults off
    a silently-understated dollar figure would draw exactly the wrong conclusion — a stage
    whose expensive attempts died before reporting usage would look cheap."""
    lines = [
        f"# Cost by effort — {run_id}",
        "",
        "_Per-stage reasoning effort (#96) validated against real spend: does a given "
        "stage/effort actually cost, retry, or fail more? Evidence to tune the #96 defaults._",
        "",
        "| Stage | Effort | Model | Calls | Cost (USD) | Avg dur (s) | Retry rate | Failure rate |",
        "|---|---|---|---:|---:|---:|---:|---:|",
    ]
    unmetered_total = estimated_total = 0
    for g in agg:
        unmetered = int(g.get("unmetered") or 0)
        unmetered_total += unmetered
        estimated = int(g.get("estimated") or 0)
        estimated_total += estimated
        cost_cell = aggregate_cost_cell(
            g.get("cost_usd") or 0.0, unmetered, int(g.get("invocations") or 0), estimated
        )
        lines.append(
            f"| `{g.get('stage', 'unknown')}` | `{g.get('effort', '(default)')}` | "
            f"`{g.get('model', 'unknown')}` | {g.get('invocations', 0)} | "
            f"{cost_cell} | {(g.get('avg_duration_s') or 0.0):.1f} | "
            f"{(g.get('retry_rate') or 0.0) * 100:.0f}% | {(g.get('failure_rate') or 0.0) * 100:.0f}% |"
        )
    if unmetered_total:
        lines += [
            "",
            f"_⚠️ {unmetered_total} call(s) in this table are unmetered — no per-call usage "
            f"was recorded for them (an interactive-lane run billed to the session's "
            f"subscription, or a call that died before reporting usage). They contribute "
            f"$0 to their group, so a `≥$` cost is a FLOOR and `n/a (unmetered)` means "
            f"unknown, not free._",
        ]
    if estimated_total:
        lines += [
            "",
            f"_⚠️ {estimated_total} call(s) in this table are estimated: they ended before the "
            f"provider's final usage report and were priced from their streams. Their spend IS "
            f"in the cost, as a floor (`≥$X est.`)._",
        ]
    lines += ["", "_Priced from the single model table; raw rows in `stage-costs.jsonl`._", ""]
    return "\n".join(lines)


def _cost_breakdown_table(heading: str, col: str, buckets: dict) -> list[str]:
    """Shared per-stage / per-task table body, ordered by descending cost."""
    lines = [
        "",
        f"## {heading}",
        "",
        f"| {col} | Calls | Fresh in | Cache read | Cache write | Out | Cost (USD) |",
        "|---|---:|---:|---:|---:|---:|---:|",
    ]
    ordered = sorted(buckets.items(), key=lambda kv: kv[1].get("cost_usd") or 0.0, reverse=True)
    for key, b in ordered:
        lines.append(
            f"| `{key}` | {b.get('invocations', 0)} | {b.get('input_tokens', 0)} | "
            f"{b.get('cache_read_tokens', 0)} | {b.get('cache_write_tokens', 0)} | "
            f"{b.get('output_tokens', 0)} | ${(b.get('cost_usd') or 0.0):.4f} |"
        )
    return lines


def render_retrospective(retro: dict) -> str:
    """Render `build_retrospective()` into retrospective.md.

    The heading follows the content: every finalized run now gets a retrospective, so a
    green run's document must not announce itself as a "Failure retrospective" — a title
    that contradicts its own totals line is how a reader learns to stop trusting it."""
    t = retro.get("totals", {})
    troubled = bool(
        retro.get("failed_tasks")
        or retro.get("cascade_blocked_tasks")
        or retro.get("patterns")
    )
    kind = "Failure retrospective" if troubled else "Run retrospective"
    lines = [
        f"# {kind} — {retro.get('run_id', '?')}",
        "",
        f"Run state: **{retro.get('run_state', '?')}** — "
        f"{t.get('completed', 0)} completed · {t.get('failed', 0)} failed · "
        f"{t.get('cascade_blocked', 0)} cascade-blocked · "
        f"{t.get('closed_infeasible', 0)} closed-infeasible · "
        f"{t.get('superseded', 0)} superseded · "
        f"{t.get('no_change_needed', 0)} no change needed of {t.get('total', 0)} tasks.",
    ]

    failed = retro.get("failed_tasks", [])
    if failed:
        lines += ["", "## Failed tasks", ""]
        for f in failed:
            reason = (f.get("terminal_reason") or "failed").replace("_", " ")
            lines.append(
                f"### `{f['task_id']}` — {f.get('title') or '(no title)'}"
            )
            lines.append(
                f"- Failed at **{f.get('failing_stage') or '?'}** after "
                f"**{f.get('attempts', 0)}** attempt(s) — _{reason}_"
            )
            if f.get("final_error"):
                lines.append(f"- Final error: `{str(f['final_error'])[:300]}`")
            if f.get("blocked_dependents"):
                lines.append(
                    f"- Blocked dependents: {', '.join(f'`{d}`' for d in f['blocked_dependents'])}"
                )
            if f.get("learnings"):
                lines += ["- What the retries learned:"]
                lines += [f"  {i + 1}. {ln}" for i, ln in enumerate(f["learnings"])]
            lines.append("")

    if retro.get("cascade_blocked_tasks"):
        blocked = ", ".join(f"`{t}`" for t in retro["cascade_blocked_tasks"])
        lines += [f"## Cascade-blocked (never ran): {blocked}", ""]

    # #67: deliberately-closed tasks are NOT failures — surface them separately (with the
    # human's reason) so a mixed run's retrospective doesn't silently drop them.
    rejected = retro.get("rejected_tasks", [])
    if rejected:
        lines += ["## Closed as infeasible (human-rejected, not failures)", ""]
        for r in rejected:
            reason = r.get("reason") or "(no reason recorded)"
            lines.append(f"- `{r['task_id']}` — {r.get('title') or '(no title)'}: _{reason}_")
        lines.append("")

    # #682: successes that shipped nothing. Listed because each leaves an issue open that a
    # human still has to check and close.
    no_change = retro.get("no_change_tasks", [])
    if no_change:
        lines += ["", "## No change needed (work already on the base; issues left open)", ""]
        for n in no_change:
            summary = " ".join(str(n.get("summary") or "(no summary recorded)").split())
            lines.append(f"- `{n['task_id']}` — {n.get('title') or '(no title)'}: {summary}")
        lines.append("")

    patterns = retro.get("patterns", [])
    if patterns:
        lines += [
            "## Recurring failure patterns",
            "",
            "| Sig | Stage | Occurrences | Tasks | Plateau | Cross-task | Sample |",
            "|---|---|---:|---|:---:|:---:|---|",
        ]
        for p in patterns:
            sample = (p.get("sample_error") or "").replace("|", "\\|").replace("\n", " ")[:80]
            lines.append(
                f"| `{p['signature']}` | {p['stage']} | {p['occurrences']} | "
                f"{', '.join(p['tasks'])} | {'✓' if p['within_task_plateau'] else ''} | "
                f"{'✓' if p['cross_task'] else ''} | {sample} |"
            )
        lines.append("")
    elif not failed:
        lines += ["", "_No failures recorded._", ""]

    return "\n".join(lines)


def format_review_issue(issue: object) -> str:
    """One blocking review issue → a compact one-line string, for learnings and the
    completion note. Tolerates both contract shapes: a plain string, or the structured
    ``{severity, file, line, description, suggested_fix}`` object (any subset)."""
    if not isinstance(issue, dict):
        return str(issue).strip()
    where = str(issue.get("file") or "").strip()
    if where and issue.get("line") is not None:
        where += f":{issue['line']}"
    parts = [
        p for p in (
            str(issue.get("severity") or "").strip(),
            where,
            str(issue.get("description") or "").strip(),
        ) if p
    ]
    text = " — ".join(parts) if parts else str(issue)
    fix = str(issue.get("suggested_fix") or "").strip()
    if fix:
        text += f" (suggested fix: {fix})"
    return text


def _md_scalar(v: object) -> str:
    if isinstance(v, bool):
        return "yes" if v else "no"
    if v is None or v == [] or v == {}:
        return "—"
    return str(v)


# A dict's natural heading field: when present, the object renders as a titled block
# (bold lead + its other fields nested) rather than a flat `key: value` bullet list —
# so a list of {title, detail} findings reads as titled notes, not an undifferentiated run.
_LEAD_KEYS = ("title", "name")


def _lead_key(d: dict) -> str | None:
    return next((k for k in _LEAD_KEYS if isinstance(d.get(k), str) and d[k].strip()), None)


def _render_struct(obj: object, depth: int = 0) -> list[str]:
    """A stage's structured output as readable Markdown — not a JSON dump.

    The machine-exact copy lives in the sibling ``NN-<stage>.json``; this is the human
    view. Scalars become ``**key:** value`` bullets; a dict carrying a ``title``/``name``
    leads with that as a bold heading and renders its prose fields as continuation
    paragraphs; object items in a list are separated by a blank line so they don't blur."""
    pad = "  " * depth
    out: list[str] = []
    if isinstance(obj, dict):
        lead = _lead_key(obj)
        if lead is not None:
            out.append(f"{pad}- **{obj[lead]}**")
            for k, v in obj.items():
                if k == lead:
                    continue
                if isinstance(v, str) and v.strip():
                    out.append(f"{pad}  {v}")  # prose continuation under the heading
                elif isinstance(v, (dict, list)) and v:
                    out.append(f"{pad}  - **{k}:**")
                    out += _render_struct(v, depth + 2)
                else:
                    out.append(f"{pad}  - **{k}:** {_md_scalar(v)}")
        else:
            for k, v in obj.items():
                if isinstance(v, (dict, list)) and v:
                    out.append(f"{pad}- **{k}:**")
                    out += _render_struct(v, depth + 1)
                else:
                    out.append(f"{pad}- **{k}:** {_md_scalar(v)}")
    elif isinstance(obj, list):
        for i, item in enumerate(obj):
            if isinstance(item, (dict, list)) and item:
                if i and isinstance(item, dict):
                    out.append("")  # separate object items so titled blocks don't merge
                out += _render_struct(item, depth)
            else:
                out.append(f"{pad}- {_md_scalar(item)}")
    else:
        out.append(f"{pad}- {_md_scalar(obj)}")
    return out


def render_stage(payload: dict) -> str:
    """Render one stage's durable record (the write_stage_log payload) to Markdown.

    The Markdown is the *human* view (readable header + result bullets + any narrative);
    the full, machine-exact record is the sibling ``NN-<stage>.json``. No JSON is embedded
    here on purpose."""
    lane = payload.get("lane_used") or {}
    lane_str = f"{lane.get('execution_mode', '?')}:{lane.get('provider', '?')}"
    cost = payload.get("cost_usd")
    cost_str = f"${cost:.4f}" if isinstance(cost, (int, float)) else "n/a"
    lines = [
        f"# {payload.get('stage', '?')} — {payload.get('task_id', '?')} "
        f"(attempt {payload.get('attempt', 0)})",
        "",
        f"- Status: **{payload.get('status', '?')}** ({payload.get('outcome', '')})",
        f"- Model: `{payload.get('model', '?')}` ({lane_str})",
        f"- Cost: {cost_str}",
        f"- Completed: {payload.get('completed_at', '')}",
    ]
    if payload.get("error"):
        lines += ["", f"**Error:** {payload['error']}"]
    if payload.get("structured_output") is not None:
        lines += ["", "## Result", "", *_render_struct(payload["structured_output"])]
    if isinstance(payload.get("panel_summary"), dict):
        lines += ["", *_render_panel_summary(payload["panel_summary"])]
    # #288: the honest counterpart to a missing `## Review panel` — this dispatch DID carry a
    # multi-agent plan and the runner returned no panel, so the review below is a single
    # reviewer's despite the run opting into the panel. Defensive on the key like everything
    # else here (a stage log is a durable artifact an older/newer engine may have written).
    if payload.get("review_plan_not_executed"):
        lines += [
            "",
            "## Review panel",
            "",
            "- **Panel requested but NOT executed** — this dispatch carried a multi-agent "
            "review plan and the runner returned no panel output, so the verdict above is a "
            "single reviewer's (see the `review_plan_not_executed` event).",
        ]
    if payload.get("raw_output"):
        lines += ["", "## Commentary", "", *_commentary(str(payload["raw_output"]), payload)]
    lines.append("")
    return "\n".join(lines)


def _render_panel_summary(summary: dict) -> list[str]:
    """The ``## Review panel`` section of a stage record (#285).

    Present only when the stage log carries a ``panel_summary`` — i.e. a multi-agent REVIEW
    dispatch the engine folded; a single-reviewer review has no such section at all. The
    point is the question the raw ``sub_results`` never answered for a human: did each lens
    earn its cost (unique vs. shared findings, how often lenses agreed), and did the panel
    actually verify what it found (verdict tallies, the cap, inconclusive verifiers)?

    Defensive on every key: a stage log is a durable, replayable artifact, so a summary
    written by an older/newer engine must render rather than raise."""
    raw_lenses = summary.get("lenses")
    lenses: dict = raw_lenses if isinstance(raw_lenses, dict) else {}
    raw_verdicts = summary.get("verdicts")
    verdicts: dict = raw_verdicts if isinstance(raw_verdicts, dict) else {}
    lines = [
        "## Review panel",
        "",
        f"- Fan-out: {_num(summary, 'finders')} finder(s), {_num(summary, 'verifiers')} "
        "verifier(s)",
        f"- Findings: {_num(summary, 'findings')} distinct, "
        f"{_num(summary, 'agreed')} raised by 2+ lenses (agreement)",
        f"- Verdicts: {_num(verdicts, 'confirmed')} confirmed, "
        f"{_num(verdicts, 'refuted')} refuted, "
        f"{_num(summary, 'inconclusive')} inconclusive",
    ]
    if summary.get("cap_hit"):
        lines.append(
            f"- **Verifier cap hit** — {_num(summary, 'cap_dropped')} blocking finding(s) "
            "went unverified (they stay blocking)"
        )
    if lenses:
        lines += ["", "| Lens | Findings | Unique | Shared |", "|---|---:|---:|---:|"]
        lines += [
            f"| {lens} | {_num(row, 'total')} | {_num(row, 'unique')} | {_num(row, 'shared')} |"
            for lens, row in lenses.items()
            if isinstance(row, dict)
        ]
    notices = summary.get("notices")
    if isinstance(notices, list) and notices:
        lines += ["", "**Runner notices**", ""]
        lines += [
            f"- `{n.get('notice', '?')}` — {n.get('detail', '')}"
            for n in notices if isinstance(n, dict)
        ]
    return lines


def _num(source: dict, key: str) -> int | str:
    """One counter from a (possibly foreign-shaped) summary dict — the value if it is a
    plain integer, else ``?`` so a malformed record renders honestly instead of lying."""
    value = source.get(key)
    return value if isinstance(value, int) and not isinstance(value, bool) else "?"


def _stream_pointer(payload: dict) -> str | None:
    """The relpath of the stage's retained full provider stream (``stream_files["stream"]``),
    for the Commentary pointer line — or None when no stream was teed."""
    sf = payload.get("stream_files")
    if isinstance(sf, dict) and isinstance(sf.get("stream"), str) and sf["stream"]:
        return sf["stream"]
    return None


def _commentary(raw: str, payload: dict) -> list[str]:
    """The ``## Commentary`` body for a stage's raw_output. Normally the raw_output IS the
    model's readable final text (transport puts it there since #93), rendered verbatim. But an
    OLD-style (pre-#93) or replayed payload may still carry a whole JSONL event stream — dumping
    that into the human view is the #93 regression. So if it still LOOKS like an event stream,
    extract the readable text instead and add a pointer to the retained full stream."""
    if not looks_like_event_stream(raw):
        return [raw]
    extracted = readable_text_from_stream(raw)
    pointer = _stream_pointer(payload)
    body = [extracted] if extracted else [
        "_(the model produced no final text; the raw provider event stream is elided here)_"
    ]
    if pointer:
        body += ["", f"_Full provider event stream: `{pointer}`_"]
    return body


def render_task_index(task: Task, rejection_reason: str | None = None) -> str:
    """Render a per-task stage index (stages/<task>/index.md).

    ``rejection_reason`` (set only for a CLOSED_INFEASIBLE task) adds a line stating why a
    human closed the task as infeasible — so the human-readable index explains the close,
    not just the terminal state."""
    pr = f" — PR: {task.pr_url}" if task.pr_url else ""
    lines = [
        f"# Task {task.task_id} — {task.title or '(no title)'}",
        "",
        f"State: **{task.state.value}**{pr}",
    ]
    if rejection_reason:
        lines.append(f"Closed as infeasible: _{rejection_reason}_")
    lines += [
        "",
        "| # | Stage | Status | Model | Effort | Cost |",
        "|---:|---|---|---|---|---:|",
    ]
    for seq, stage in enumerate(STAGE_ORDER, start=1):
        rec = task.stages[stage]
        model = f"`{rec.model}`" if rec.model else "—"
        lines.append(
            f"| {seq:02d} | {stage.value} | {rec.status.value} | {model} | "
            f"{_effort_cell(rec)} | {_cost_cell(rec)} |"
        )
    lines.append("")
    return "\n".join(lines)


# Why a non-blocking finding was NOT filed as an issue, keyed by its disposition. The
# completion note renders these as prose; `unfiled_findings` returns them as data.
#
# Every string here is a statement of fact a human will act on, so none of them may claim
# work the engine did not do (#414). `fix_now` used to read "fixed in place (boy-scout)"
# while NOTHING read the disposition but this table — on run ff-v1-b29 two correct findings
# were reported fixed, shipped unfixed to main, and were caught only by a hand-audit. A
# human told a finding is handled stops looking, which is strictly worse than silence.
_UNFILED_REASON = {
    "fix_now": "noted for in-place handling, not applied",
    "drop": "noted, not tracked",
}
# A `fixup` finding (#414) IS acted on, so its reason depends on evidence rather than on
# the disposition alone: applied only when a durable `ReviewFixup` record says a later
# review approved the re-implement pass. Mirrors the improvement side's wording.
#
# Matched by TITLE, the same way the improvement fixup below is: `review_workflow` imports
# this module, so importing `issue_fingerprint` back would be a cycle. The engine caps a
# request title at 200 chars when it builds the record, so the comparison caps too.
_FIXUP_APPLIED_REASON = "applied in place, not filed"
_FIXUP_UNAPPLIED_REASON = "requested in-place fixup — not applied"
_FILED_AS_CUT_WORK = "already filed as cut work"  # #604
_FIXUP_TITLE_CAP = 200  # keep in sync with Engine._review_fixups' title bound

# An OPTIMIZE suggestion (#519) has no title field — its shape is
# ``{description, rationale, disposition}`` — so the issue title and the note's line are both
# the description's leading line, bounded. Shared by the engine's filing path and the note so
# the two can never name the same suggestion differently, which is also what keeps the
# engine's title-fingerprint dedupe meaningful for a description restated at length.
_SUGGESTION_TITLE_CAP = 200


def suggestion_title(description: str) -> str:
    """One-line, bounded issue title for an OPTIMIZE suggestion's ``description`` (#519)."""
    first = description.strip().splitlines()[0].strip() if description.strip() else ""
    if len(first) <= _SUGGESTION_TITLE_CAP:
        return first
    return first[: _SUGGESTION_TITLE_CAP - 1].rstrip() + "…"


def unfiled_suggestions(
    optimize: dict | None, filed: list[dict] | None = None
) -> list[dict]:
    """The OPTIMIZE pass's architectural suggestions the engine did NOT file, as data (#519).

    The same nothing-silently-dropped rule ``unfiled_findings`` implements for review
    findings: a suggestion with no/``drop``/unrecognized disposition, or a ``file`` one past
    the per-task cap, has no issue, so the completion note is its only channel to a human.

    Pure (the fold/state-machine convention): computes and returns what was dropped; the
    engine call site is what emits the events. ``filed`` is what the engine reports it decided
    about — its real filings AND its suppressed duplicates (``deduped``) — matched by title,
    since that is what both sides derive from the description.

    Cap overflow is reported as such: a ``file`` suggestion the engine reports nothing about
    was dropped by the cap, because every other reason to skip one is either a disposition
    this function reads for itself or a decision the engine reported.
    """
    filed_titles = {str(f.get("title") or "").strip() for f in (filed or [])}
    out: list[dict] = []
    for suggestion in (optimize or {}).get("suggestions") or []:
        if not isinstance(suggestion, dict):
            continue
        # coerce: a model may emit non-strings, and the interactive lane validates nothing
        title = suggestion_title(str(suggestion.get("description") or ""))
        if not title or title in filed_titles:
            continue
        disposition = str(suggestion.get("disposition") or "").strip().casefold()
        if disposition == "file":
            reason = "over per-task cap"
        elif disposition == "drop":
            reason = "noted, not tracked"
        elif disposition:
            reason = "unrecognized disposition — not filed"
        else:
            reason = "no disposition given — not filed"
        out.append({"title": title, "disposition": disposition, "reason": reason})
    return out


# What the engine's OPTIMIZE benchmark verdict means to a human reading the PR (#520). The
# heading has to answer "did this pass ship?" without a glossary, because the stage's own
# `files_changed` is misleading on a reverted status. The keep rule is "no measured
# regression", so a kept pass says that, and a measured speedup says so on top.
_BENCHMARK_HEADINGS = {
    "verified": "### Speed pass kept — no regression measured",
    "regressed": "### Speed pass REVERTED — it measured slower (engine-measured)",
    "failed": "### Speed pass REVERTED — the change broke the benchmark",
    "unverified": "### Speed pass kept UNVERIFIED — the benchmark could not check it",
    "skipped": "### Speed pass committed nothing",
    # Pre-redesign statuses: runs recorded when a win was required and unmeasurable meant
    # reverted. Kept so an old run's note still renders truthfully.
    "no_win": "### Speed pass REVERTED — no measured win (engine-measured)",
    "unavailable": "### Speed pass REVERTED — nothing to verify it with",
}
_BENCHMARK_IMPROVED_HEADING = "### Speed pass kept — measured faster, no regression"
_BENCHMARK_SKIPPED_NO_IMPACT_HEADING = (
    "### Speed pass committed nothing — not on a latency-sensitive path"
)
# #665: verdicts whose REASON changes what happened to the commit, so the status heading above
# would be wrong ("committed nothing") or would hide why it is unverified.
_BENCHMARK_REASON_HEADINGS = {
    "bench_unreachable":
        "### Speed pass kept, not measured — the benchmark does not cover the changed files",
    "regression_not_confirmed":
        "### Speed pass kept UNVERIFIED — it measured slower once and a re-run did not confirm it",
}
# Reverted files listed in the note; the rest are counted.
_REVERTED_FILES_SHOWN = 20
# OPTIMIZE never dispatched: every changed file matched a non-code glob (orchestrator/non_code.py).
_OPTIMIZE_SKIPPED_NON_CODE_HEADING = "### Speed pass skipped — only non-code files changed"
# Statuses whose commit the engine did NOT keep: only these claim a revert in their heading.
_BENCHMARK_NOT_KEPT = frozenset({"regressed", "failed", "no_win", "unavailable"})
# Pre-redesign verdicts measured against a required-improvement bar, not a regression band.
_BENCHMARK_LEGACY = frozenset({"no_win", "unavailable"})

# A not-kept verdict whose revert the engine could NOT confirm. The headings above all claim a
# revert, so reading one off ``status`` alone would print "REVERTED" over a commit still
# sitting on the branch — a false statement in the artifact a human merges from.
_BENCHMARK_UNREVERTED_HEADING = (
    "### Speed pass NOT KEPT and NOT REVERTED — its commit is still on the branch"
)


def _reverted_file_lines(benchmark: dict) -> list[str]:
    """What a confirmed revert took off the branch (#665). Nothing for a run recorded before
    the engine listed the files."""
    if error := benchmark.get("reverted_files_error"):
        return [f"- reverted files: unknown ({error})"]
    files = benchmark.get("reverted_files")
    if not isinstance(files, list) or not files:
        return []
    shown = files[:_REVERTED_FILES_SHOWN]
    left = int(benchmark.get("reverted_files_count") or len(files)) - len(shown)
    return ["- reverted files: " + ", ".join(f"`{f}`" for f in shown)
            + (f" and {left} more" if left > 0 else "")]


def _benchmark_lines(benchmark: object) -> list[str]:
    """The engine-measured before/after block for the completion note (#520).

    Renders the verdict the engine wrote into the OPTIMIZE output: the per-metric numbers via
    the shared ``benchmark_gate.format_metric_rows`` (so the note and ``events.jsonl`` cannot
    disagree), the noise band the verdict used, and whether the stage's commit survived.
    An OPTIMIZE output with no verdict block at all (a run recorded before #520) renders
    nothing rather than implying a check that never ran.

    The heading comes from the verdict's ACTUAL ``reverted`` flag, not from its status: a
    not-kept pass whose revert the engine could not confirm says so, because "REVERTED" over a
    commit that is still on the branch is the one sentence a human must not be told."""
    if not isinstance(benchmark, dict) or not benchmark.get("status"):
        return []
    status = str(benchmark.get("status"))
    reason = str(benchmark.get("reason") or "").strip()
    heading = _BENCHMARK_HEADINGS.get(status, f"### Speed pass ({status})")
    if status == "verified" and reason in ("improved", "win"):  # "win": pre-redesign runs
        heading = _BENCHMARK_IMPROVED_HEADING
    elif reason in _BENCHMARK_REASON_HEADINGS:
        heading = _BENCHMARK_REASON_HEADINGS[reason]
    elif status == "skipped" and benchmark.get("impact") == "none":
        heading = _BENCHMARK_SKIPPED_NO_IMPACT_HEADING
    elif status in _BENCHMARK_NOT_KEPT and not benchmark.get("reverted"):
        heading = _BENCHMARK_UNREVERTED_HEADING
    lines = ["", heading]
    rows = [r for r in (benchmark.get("metrics") or []) if isinstance(r, dict)]
    lines += [f"- {line}" for line in format_metric_rows(rows)]
    rerun = benchmark.get("rerun")
    if isinstance(rerun, dict):
        again = [r for r in (rerun.get("metrics") or []) if isinstance(r, dict)]
        lines += [f"- re-run: {line}" for line in format_metric_rows(again)]
    tolerance = benchmark.get("tolerance")
    if isinstance(tolerance, (int, float)) and not isinstance(tolerance, bool):
        pct = f"{float(tolerance) * 100:.1f}%"
        lines.append(
            f"- required improvement: more than {pct}" if status in _BENCHMARK_LEGACY
            else f"- reverts only if a metric gets more than {pct} worse"
        )
    detail = str(benchmark.get("detail") or "").strip()
    if status != "verified" and (detail or reason):
        lines.append(f"- reason: {detail or reason}")
    if benchmark.get("reverted"):
        lines += _reverted_file_lines(benchmark)
    if benchmark.get("head_unconfirmed"):
        lines.append(
            "- WARNING: the engine could not confirm the kept commit is still checked out "
            f"({benchmark['head_unconfirmed']})"
        )
    if benchmark.get("revert_error"):
        # A revert the engine could not perform must not read as one it did.
        lines.append(f"- WARNING: the revert itself failed: {benchmark['revert_error']}")
    if benchmark.get("revert_unconfirmed"):
        lines.append(
            "- WARNING: the engine could not confirm the commit was removed "
            f"({benchmark['revert_unconfirmed']}); treat this change as unverified and "
            "not intended to ship"
        )
    for notice in benchmark.get("notices") or []:
        if isinstance(notice, dict) and notice.get("detail"):
            lines.append(f"- note: {notice['detail']}")
    return lines


def unfiled_findings(
    review: dict | None,
    followups: list[dict] | None = None,
    fixups: list[ReviewFixup] | None = None,
    carried: list[CarriedReviewFiling] | None = None,
    cut_filed: Collection[str] = (),
) -> list[dict]:
    """The review's non-blocking findings the engine did NOT file, as structured data (#357).

    ``fix_now``/``drop``/``fixup`` findings, findings with an absent/unrecognized
    disposition, and ``file`` findings past the per-task cap (#188) are deliberately not
    filed as issues, so the completion note is their ONLY channel to a human — and
    publishing that note is a best-effort external call. Returning the drop-list as data
    lets the engine put the payload in ``completion_note_failed`` and in the ``status``
    audit, so a note that never reached anyone is a delivery problem with a recoverable
    payload rather than data loss.

    Pure (the fold/state-machine convention): computes and returns what was dropped; the
    engine call site is what emits events. ``render_completion_note`` consumes this same
    helper, so the Markdown section and the machine-readable list can never disagree.

    Each item is ``{"title", "disposition", "reason"}``; ``followups`` is the engine's
    ``[{"title", "ref"}]`` list of findings it DID file (those are excluded). ``fixups`` is
    the task's durable ``review_fixups`` — the ONLY evidence that a ``fixup`` finding was
    actually applied; without it such a finding is reported as requested-not-applied, which
    fails toward honesty (#414). ``carried`` is the task's ``carried_review_filings`` (#546):
    a ``file`` finding from a review a fix cycle replaced that was neither filed nor restated
    by the final review can only have missed the cap, and is listed as such. ``cut_filed`` holds
    the fingerprints of filed cut work (#604): a ``file`` finding among them has an issue."""
    from .review_workflow import issue_fingerprint  # local: review_workflow imports render

    filed_titles = {str(f.get("title") or "").strip() for f in (followups or [])}
    applied_titles = {f.title for f in (fixups or []) if f.applied}
    out: list[dict] = []
    seen: set[str] = set()
    for finding in (review or {}).get("non_blocking") or []:
        if not isinstance(finding, dict):
            continue
        title = str(finding.get("title") or "").strip()  # coerce: a model may emit non-strings
        if not title or title in filed_titles:
            continue
        seen.add(title)
        disposition = str(finding.get("disposition") or "").strip().casefold()
        if title[:_FIXUP_TITLE_CAP] in applied_titles:
            # Evidence first (#414): a durable record that the re-implement pass landed
            # outranks whatever the final review restated this finding as.
            reason = _FIXUP_APPLIED_REASON
        elif disposition == "file":
            reason = (
                _FILED_AS_CUT_WORK if issue_fingerprint(title) in cut_filed
                else "over per-task cap"
            )
        elif disposition == "fixup":
            reason = _FIXUP_UNAPPLIED_REASON
        elif disposition in _UNFILED_REASON:
            reason = _UNFILED_REASON[disposition]
        elif disposition:
            reason = "unrecognized disposition — not filed"
        else:
            reason = "no disposition given — not filed"
        out.append({"title": title, "disposition": disposition, "reason": reason})
    # A scheduled fixup's request lived in the REVIEW record the fix cycle reset, so the
    # approving review usually no longer restates it (#414 — the same reason #227 gave the
    # improvement fixup a durable record). Report it from that record instead, or its
    # application would be invisible in the note that is supposed to prove it happened.
    for fixup in fixups or []:
        if fixup.source != "finding" or fixup.title in seen or fixup.title in filed_titles:
            continue
        out.append({
            "title": fixup.title,
            "disposition": "fixup",
            "reason": _FIXUP_APPLIED_REASON if fixup.applied else _FIXUP_UNAPPLIED_REASON,
        })
    carried_findings = [c for c in carried or [] if c.kind == "finding"]
    if carried_findings:
        entries = [f for f in (review or {}).get("non_blocking") or [] if isinstance(f, dict)]
        if isinstance((review or {}).get("improvement"), dict):
            entries.append((review or {})["improvement"])
        titles = (str(e.get("title") or "").strip() for e in entries)
        restated = {issue_fingerprint(t) for t in titles if t}
        for c in carried_findings:
            if c.fingerprint in restated or c.title in filed_titles:
                continue
            restated.add(c.fingerprint)
            out.append({
                "title": c.title,
                "disposition": "file",
                "reason": (
                    _FILED_AS_CUT_WORK if c.fingerprint in cut_filed
                    else f"over per-task cap (raised by review pass {c.review_cycle + 1})"
                ),
            })
    return out


def filed_cut_work(filings: Mapping[str, Mapping[str, str | None]]) -> set[str]:
    """Fingerprints of the cut work that has an issue (#604)."""
    return {fingerprint for fingerprint, filing in filings.items() if filing["ref"]}


def unfiled_cut_work(
    task: Task, filings: Mapping[str, Mapping[str, str | None]]
) -> list[dict]:
    """The task's cut work that has no issue, shaped like ``unfiled_findings`` items plus the
    ``detail`` that only the completion note now carries (#604). ``filings`` is what
    ``Engine._file_cut_work`` returned; an item it never reached is unfiled too."""
    out: list[dict] = []
    for item in task.cut_work:
        filing = filings.get(item.fingerprint) or {}
        if not filing.get("ref"):
            out.append({
                "title": item.title, "disposition": item.kind,
                "reason": filing.get("reason") or "not filed", "detail": item.why,
            })
    return out


def _cut_work_lines(
    task: Task, filings: Mapping[str, Mapping[str, str | None]]
) -> list[str]:
    """The note's section on work the task left undone, human steps first (#604). An item with
    no issue prints its whole text, because the note is the only place it exists."""
    unfiled = {u["title"]: u for u in unfiled_cut_work(task, filings)}
    lines: list[str] = []
    for kind, heading in (
        ("human_step", "### Steps a person must do"),
        ("deferred", "### Work this task left out"),
    ):
        items = [c for c in task.cut_work if c.kind == kind]
        if not items:
            continue
        lines += ["", heading]
        for item in items:
            missing = unfiled.get(item.title)
            if missing is None:
                lines.append(f"- {item.title} → {filings[item.fingerprint]['ref']}")
                continue
            lines.append(f"- {item.title} — no issue filed ({missing['reason']})")
            if item.why:
                lines += ["", *(f"  {line}".rstrip() for line in item.why.splitlines()), ""]
    return lines


def _tokens_cell(value: int | None) -> str:
    """Token-count cell for the completion note's stage table (#524): compact (``12.3k``,
    ``1.2M``) because the table is read in an email as well as on the PR. ``—`` when the
    stage recorded no count (not run, the ENGINE lane, or a pre-token task doc)."""
    if not isinstance(value, int) or value <= 0:
        return "—"
    if value >= 1_000_000:
        return f"{value / 1_000_000:.1f}M"
    if value >= 1_000:
        return f"{value / 1_000:.1f}k"
    return str(value)


def _total_cost_line(task: Task, cost_total: dict | None) -> str:
    """The note's one-line task total (#524), under the stage table.

    Prefers ``cost_total`` — the ledger roll-up (``notification_facts.cost_rollup``) the
    engine also puts in the notification payload — because the ledger sees EVERY attempt,
    while a ``StageRecord`` keeps only its latest; the note and the alert therefore quote the
    same figure. Without it (a hand-built task, a failed ledger read) the per-stage records
    are summed instead. Either way an unmetered (#319) or estimated (#616) call makes the
    figure a floor and says so, never a confident total."""
    if isinstance(cost_total, dict) and isinstance(cost_total.get("usd"), (int, float)):
        calls = int(cost_total.get("invocations") or 0)
        unmetered = int(cost_total.get("unmetered_calls") or 0)
        estimated = int(cost_total.get("estimated_calls") or 0)
        line = f"**Total:** {aggregate_cost_cell(cost_total['usd'], unmetered, calls, estimated)}"
        line += f" over {calls} model call(s)"
        if unmetered:
            line += f"; {unmetered} call(s) unmetered, so the total is a floor"
        if estimated:
            line += f"; {estimated} call(s) estimated from a cut-off stream, also a floor"
        return line
    total, measured, unmetered_stages, estimated = 0.0, 0, 0, 0
    for rec in task.stages.values():
        if rec.lane is None:
            continue
        if rec.lane is ExecutionMode.INTERACTIVE or not rec.metered:
            unmetered_stages += 1
        elif isinstance(rec.cost_usd, (int, float)):
            total += rec.cost_usd
            measured += 1
            estimated += rec.metered == ESTIMATED
    if not measured and not unmetered_stages:
        return "**Total:** —"
    cell = aggregate_cost_cell(total, unmetered_stages, measured + unmetered_stages, estimated)
    line = f"**Total:** {cell}"
    if unmetered_stages:
        line += f"; {unmetered_stages} stage(s) unmetered, so the total is a floor"
    if estimated:
        line += f"; {estimated} stage(s) estimated from a cut-off stream, also a floor"
    return line


def render_completion_note(
    task: Task,
    followups: list[dict] | None = None,
    improvement_ref: str | None = None,
    optimize_refs: list[dict] | None = None,
    cost_total: dict | None = None,
    *,
    carried_improvements: list[dict] | None = None,
    unmet_pr_ask: str | None = None,
    cut_filings: Mapping[str, Mapping[str, str | None]] | None = None,
) -> str:
    """Render a run's completion evidence as Markdown — the note the engine publishes
    back to the task source (PR/issue comment) so the pipeline's reasoning outlives the
    run logs. Derived purely from the task's recorded stages + the follow-ups the engine
    filed; ``followups`` items are ``{"title", "ref"}`` (ref = the new issue URL/id, or
    None if filing failed). ``improvement_ref`` is the URL of the enhancement issue the
    engine filed from the review's improvement idea (None if unfiled or suppressed).
    ``optimize_refs`` is what the engine decided about each architectural suggestion an
    OPTIMIZE pass returned (#519): ``{"title", "ref"}`` for a filing, ``{"title", "deduped"}``
    for one suppressed as a duplicate of something already filed. ``cost_total`` is the
    task's ledger cost roll-up (#524) for the Total line under the stage table; see
    ``_total_cost_line``. ``carried_improvements`` is ``[{"title", "ref"}]`` for each
    improvement idea an earlier review pass marked ``file`` before a fix cycle replaced
    that review (#546), rendered in the self-improvement section. ``unmet_pr_ask`` is the line
    of the task text that asks the PR to state something when the implementer wrote no PR notes
    (#661); it is put at the top because it has to be checked before the merge.
    ``cut_filings`` is what the engine did with each item of ``task.cut_work`` (#604).

    This note is the single source for the review verdict, per-stage model/effort/tokens/
    cost, and findings: the ``task_completed`` alert embeds it verbatim rather than
    re-rendering those facts, so the PR comment and the mail cannot drift (#524).

    Nothing silently dropped (#188/#223):

    * Non-blocking findings the engine did NOT file (absent/unrecognized dispositions,
      ``fixup``/``fix_now``/``drop``, or ``file`` findings past the per-task cap) appear
      in a "Noted, not filed" section with a short reason — and a ``fixup`` one reports
      whether it actually landed, from the durable record rather than the disposition.
    * An improvement idea without an explicit ``file`` disposition is surfaced with its
      reason instead of an issue link, keeping the idea durable in the note even though
      no enhancement issue was opened.
    * An OPTIMIZE suggestion the engine did not file (#519) gets the same treatment, for the
      same reason: the stage deliberately did not APPLY it either, so the note is all that is
      left of it. A suggestion SUPPRESSED as a duplicate says so, rather than reading as cap
      overflow — that wording would send a human to file it a second time.
    * A ``fixup`` — whether it came from the improvement idea or from a non-blocking
      finding (#414) — is called applied only from ``task.review_fixups`` after its
      subsequent IMPLEMENT→…→REVIEW pass approved; disposition text alone is never treated
      as evidence that code changed."""
    review = (task.stages[Stage.REVIEW].output or {}) if Stage.REVIEW in task.stages else {}
    approved = review.get("approved")
    verdict = "✅ approved" if approved else ("❌ changes requested" if approved is False else "—")
    lines = [
        f"## Orchestration run complete — {task.task_id}",
        "",
        f"- **Task:** {task.title or '(no title)'}",
        f"- **PR:** {task.pr_url or '(none)'}",
        f"- **Review:** {verdict}",
        *([
            "- **⚠️ Check the PR description before merging:** the task asks the PR to state "
            f"something, and the implementer wrote no PR notes. The task says: “{unmet_pr_ask}”"
        ] if unmet_pr_ask else []),
        "",
        "| # | Stage | Status | Model | Effort | In | Out | Cost |",
        "|---:|---|---|---|---|---:|---:|---:|",
    ]
    for seq, stage in enumerate(STAGE_ORDER, start=1):
        rec = task.stages[stage]
        model = f"`{rec.model}`" if rec.model else "—"
        lines.append(
            f"| {seq:02d} | {stage.value} | {rec.status.value} | {model} | "
            f"{_effort_cell(rec)} | {_tokens_cell(rec.input_tokens)} | "
            f"{_tokens_cell(rec.output_tokens)} | {_cost_cell(rec)} |"
        )
    lines += ["", _total_cost_line(task, cost_total)]
    lines += _cut_work_lines(task, cut_filings or {})

    blocking = [format_review_issue(i) for i in (review.get("issues") or [])]
    blocking = [i for i in blocking if i]
    if blocking:
        lines += ["", "### Outstanding review issues"]
        lines += [f"- {i}" for i in blocking]

    if followups:
        lines += ["", "### Follow-ups filed (non-blocking findings)"]
        for f in followups:
            ref = f.get("ref")
            suffix = f" → {ref}" if ref else " → (filing failed)"
            lines.append(f"- {f.get('title', '(untitled)')}{suffix}")

    # #188: the "noted, moving on" destination. A non-blocking finding the engine did NOT
    # file — absent/unrecognized, dispositioned `fix_now`/`fixup`/`drop`, or an explicit
    # `file` finding past the per-task cap — is surfaced here so the drop bucket is durable
    # in the PR/issue note. Computed by `unfiled_findings` (#357), the same helper the
    # engine reads for the failure event and the status audit, so note and data cannot
    # disagree. A `fixup` finding reports applied/not-applied from the durable
    # `review_fixups` records rather than from its disposition (#414) — the disposition
    # says what was ASKED for, only the record says what LANDED.
    noted = unfiled_findings(
        review, followups, task.review_fixups, task.carried_review_filings,
        filed_cut_work(cut_filings or {}),
    )
    if noted:
        lines += ["", "### Noted, not filed"]
        lines += [f"- {n['title']} — {n['reason']}" for n in noted]

    # #519: what the OPTIMIZE pass measured, and the architectural changes it deliberately
    # did NOT make. The un-filed ones matter more than the filed ones here: the stage neither
    # applied nor ticketed them, so this section is the only place they exist.
    optimize = (task.stages[Stage.OPTIMIZE].output or {}) if Stage.OPTIMIZE in task.stages else {}
    # #520: the engine's OWN before/after run of the project's declared benchmark is the
    # measurement of record, and it says whether the stage's commit survived — so it leads,
    # and a reverted pass says so in the heading rather than leaving a reader to read its
    # `files_changed` as landed work.
    lines += _benchmark_lines(optimize.get("benchmark"))
    # The engine skipped the pass without a model call because the task changed only
    # non-code files — said outright, so a missing speed section never reads as forgotten.
    if (
        Stage.OPTIMIZE in task.stages
        and task.stages[Stage.OPTIMIZE].status is StageStatus.SKIPPED
        and optimize.get("skipped_reason") == "non_code"
    ):
        count = optimize.get("changed_files_count")
        lines += ["", _OPTIMIZE_SKIPPED_NON_CODE_HEADING]
        if isinstance(count, int) and not isinstance(count, bool):
            # #564: a fix-cycle skip judged only that cycle's diff, not the whole task's.
            scope = (
                f" since the reviewed commit {str(optimize.get('diff_from'))[:12]} "
                "(this review fix cycle)"
                if optimize.get("diff_range") == "review_fix_cycle" else ""
            )
            lines.append(
                f"- {count} changed file(s){scope}, all matching the project's non-code "
                "globs; no model was called"
            )
    # The reasoning pass's own account: each fix with its one-line why, under the impact
    # class it judged the change to have (absent on outputs recorded before the redesign).
    changes = [c for c in (optimize.get("changes") or []) if isinstance(c, dict)]
    if changes:
        impact = optimize.get("impact")
        lines += ["", "### Speed changes (stage-reported"
                      + (f", impact: {impact})" if isinstance(impact, str) else ")")]
        for c in changes:
            why = str(c.get("rationale") or "").strip()
            lines.append(f"- {c.get('description', '(undescribed)')}"
                         + (f" — {why}" if why else ""))
    measurements = [m for m in (optimize.get("measurements") or []) if isinstance(m, dict)]
    if measurements:
        lines += ["", "### What the pass profiled (stage-reported)"]
        for m in measurements:
            unit = f" {m['unit']}" if str(m.get("unit") or "").strip() else ""
            lines.append(
                f"- {m.get('name', '(unnamed)')}: {m.get('before', '?')}{unit} → "
                f"{m.get('after', '?')}{unit}"
            )
    unfiled_opt = unfiled_suggestions(optimize, optimize_refs)
    if optimize_refs or unfiled_opt:
        lines += ["", "### Architectural suggestions (not applied here)"]
        for decided in optimize_refs or []:
            ref = decided.get("ref")
            if decided.get("deduped"):
                # The same idea as a review finding or cut work, already filed above — saying
                # "over per-task cap" here would invite a human to file it a second time.
                suffix = " — already filed above (same title)"
            else:
                suffix = f" → {ref}" if ref else " → (filing failed)"
            lines.append(f"- {decided.get('title', '(untitled)')}{suffix}")
        lines += [f"- {n['title']} — {n['reason']}" for n in unfiled_opt]

    # Self-improvement loop: the run's own forward-looking idea + a
    # process lesson, so a completed run improves the project/process, not just ships a fix.
    improvement = review.get("improvement") if isinstance(review.get("improvement"), dict) else None
    # Improvement-sourced only (#414): a fixup that came from a non-blocking FINDING is
    # already reported in "Noted, not filed" above, and rendering it here would both
    # duplicate it and label a trivial nit an "Improvement idea".
    applied_fixups = [
        fixup for fixup in task.review_fixups
        if fixup.applied and fixup.source == "improvement"
    ]
    improvement_title = str((improvement or {}).get("title", "")).strip()
    improvement_disp = str((improvement or {}).get("disposition", "")).strip().casefold()
    # Normally the final approving review has no fixup (the request lived in the prior
    # review record that was reset).  Defensively avoid rendering it twice if a hand-built
    # task carries both the old output and the durable applied record.
    show_improvement = bool(improvement_title) and not (
        improvement_disp == "fixup"
        and any(fixup.title == improvement_title for fixup in applied_fixups)
    )
    if improvement and show_improvement:
        # #223/#228 — nothing silently dropped: an improvement not explicitly filed has
        # no enhancement issue, so surface WHY it wasn't filed instead of a link.
        _improvement_reason = {
            "fixup": "requested in-place fixup — not applied",
            "fix_now": "noted for in-place handling, not filed",
            "drop": "noted, not tracked",
        }
        if improvement_ref:
            suffix = f" → {improvement_ref}"
        elif improvement_disp in _improvement_reason:
            suffix = f" — {_improvement_reason[improvement_disp]}"
        elif not improvement_disp:
            suffix = " — no disposition given — not filed"
        elif improvement_disp != "file":
            suffix = " — unrecognized disposition — not filed"
        else:
            suffix = ""
        head = f"💡 **Improvement idea:** {improvement['title']}{suffix}"
        lines += ["", "### Self-improvement", head]
        if str(improvement.get("detail", "")).strip():
            lines.append(str(improvement["detail"]).strip())
    if applied_fixups:
        if not show_improvement:
            lines += ["", "### Self-improvement"]
        for fixup in applied_fixups:
            lines.append(
                f"💡 **Improvement fixup:** {fixup.title} — applied in place, not filed"
            )
            if fixup.detail:
                lines.append(fixup.detail)
    if carried_improvements:
        if not show_improvement and not applied_fixups:
            lines += ["", "### Self-improvement"]
        for c in carried_improvements:
            ref = c.get("ref")
            suffix = f" → {ref}" if ref else " → (filing failed)"
            lines.append(
                f"💡 **Improvement idea (earlier review pass):** {c.get('title', '(untitled)')}"
                f"{suffix}"
            )
    retro = review.get("retrospective") if isinstance(review.get("retrospective"), dict) else None
    if retro and str(retro.get("title", "")).strip():
        if not show_improvement and not applied_fixups and not carried_improvements:
            lines += ["", "### Self-improvement"]
        lines += ["", f"🔍 **Process retrospective:** {retro['title']}"]
        if str(retro.get("detail", "")).strip():
            lines.append(str(retro["detail"]).strip())

    lines += ["", "_Produced by the orchestration harness — nothing dropped: findings that "
              "clear the filing bar are tracked as follow-up issues, the rest are noted "
              "above; the improvement idea is filed as an enhancement._", ""]
    return "\n".join(lines)


_STAGE_GLYPH = {
    StageStatus.COMPLETED: "✅",
    StageStatus.RUNNING: "▶️",
    StageStatus.FAILED: "❌",
    StageStatus.PENDING: "…",
    StageStatus.SKIPPED: "⏭️",
}


def render_progress(task: Task, *, now: str | None = None) -> str:
    """Render a compact MID-RUN progress body (#64) — the living status the engine upserts
    onto the driving issue/PR while a long run is in flight (distinct from
    ``render_completion_note``, which is the once-at-finalize evidence).

    Derived purely from the task's recorded stages, so it is reconstructible on replay:
    a stage table over the task's own pipeline (done ✅ / running ▶️ / next … / failed ❌),
    per-stage attempt counts, the review-cycle / salvage / infra-reset budgets when non-zero,
    elapsed wall time, and metered cost-to-date summed across the recorded stages. A stage
    whose usage was never recoverable (#319) is excluded from that sum and counted
    separately, so "Cost to date" reads as a floor rather than a false total when the
    run's costliest attempt happens to be the one that failed. An estimated stage (#616) IS in
    the sum, and the line says so. ``now`` (ISO) overrides the
    elapsed clock for deterministic tests."""
    state = task.state.value.replace("_", " ")
    lines = [
        f"## Run progress — {task.task_id}",
        "",
        f"- **Task:** {task.title or '(no title)'}",
        f"- **State:** {state}",
    ]
    if task.pr_url:
        lines.append(f"- **PR:** {task.pr_url}")

    # Metered cost-to-date: sum ONLY the per-stage costs that are real measurements, and
    # count the rest rather than absorbing them as zero. Two ways a stage lands unmetered:
    # the interactive lane cannot meter per-stage cost in-session (#54), and any lane can
    # lose a stage's usage report when it dies before printing one (#319) — a failed
    # headless attempt that may have spent real money. Adding either to the total would
    # understate spend while LOOKING precise, so they are reported alongside it, not in it.
    # The interactive test stays as its own clause: it keeps the pre-#319 reading for task
    # docs written before ``metered`` existed (they load with the True default).
    total = 0.0
    metered = False
    unmetered_stages = 0
    estimated_stages = 0
    for stage in task.pipeline:
        rec = task.stages[stage]
        if rec.status is StageStatus.COMPLETED and rec.lane is ExecutionMode.INTERACTIVE:
            unmetered_stages += 1
        elif rec.lane is not None and not rec.metered:
            # A stage that actually ran (lane stamped) whose usage was unrecoverable.
            unmetered_stages += 1
        elif isinstance(rec.cost_usd, (int, float)):
            total += rec.cost_usd
            metered = True
            estimated_stages += rec.metered == ESTIMATED
    if metered and unmetered_stages:
        cost_str = (f"${total:.4f} metered (+{unmetered_stages} unmetered stage(s) of "
                    f"UNKNOWN cost — the true total is higher)")
    elif metered:
        cost_str = f"${total:.4f}"
    elif unmetered_stages:
        cost_str = f"n/a — {unmetered_stages} unmetered stage(s), cost unknown (not $0)"
    else:
        cost_str = "—"
    if estimated_stages:
        cost_str += f" (includes {estimated_stages} stage(s) estimated from a cut-off stream — a floor)"
    lines.append(f"- **Cost to date:** {cost_str}")

    elapsed = _elapsed_min(task.created_at, now)
    if elapsed is not None:
        lines.append(f"- **Elapsed:** {elapsed:.1f} min")

    notes = []
    if task.review_cycles:
        notes.append(f"{task.review_cycles} review cycle(s)")
    if task.test_fix_cycles:
        notes.append(f"{task.test_fix_cycles} test or policy-gate fix cycle(s)")
    if task.retries:
        notes.append(f"{task.retries} retry(s) after the task failed")
    if task.salvage_count:
        notes.append(f"{task.salvage_count} salvage-keep(s)")
    if task.infra_resets:
        notes.append(f"{task.infra_resets} infra-reset(s)")
    if task.rate_limit_waits:
        notes.append(f"{task.rate_limit_waits} blind rate-limit wait(s)")
    if notes:
        lines.append(f"- **Recovery:** {', '.join(notes)}")

    lines += [
        "",
        "| Stage | Status | Attempts | Effort | Cost |",
        "|---|---|---:|---|---:|",
    ]
    next_marked = False
    for stage in task.pipeline:
        rec = task.stages[stage]
        glyph = _STAGE_GLYPH.get(rec.status, "")
        label = f"{glyph} {rec.status.value}".strip()
        # Flag the first not-yet-started stage as the upcoming one.
        if rec.status is StageStatus.PENDING and not next_marked:
            label += " (next)"
            next_marked = True
        lines.append(
            f"| {stage.value} | {label} | {rec.attempt} | {_effort_cell(rec)} | {_cost_cell(rec)} |"
        )
    lines += ["", "_Live progress from the orchestration harness; updated as stages land._", ""]
    return "\n".join(lines)


def _elapsed_min(created_at: str, now: str | None) -> float | None:
    from datetime import UTC, datetime

    try:
        start = datetime.fromisoformat(created_at)
        end = datetime.fromisoformat(now) if now else datetime.now(UTC)
        if start.tzinfo is None:
            start = start.replace(tzinfo=UTC)
        if end.tzinfo is None:
            end = end.replace(tzinfo=UTC)
        return max(0.0, (end - start).total_seconds()) / 60.0
    except ValueError:
        return None


# Cap on IMPLEMENT's summary where a no-change finding is published (#682): the issue
# comment, the alert payload and the retrospective all carry it.
_NO_CHANGE_SUMMARY_CAP = 4000


def no_change_summary(task: Task) -> str | None:
    """IMPLEMENT's own account of why no change was needed (#682), bounded with the cut
    stated, or None when it gave none."""
    rec = task.stages.get(Stage.IMPLEMENT)
    summary = str(((rec.output if rec else None) or {}).get("summary") or "").strip()
    if len(summary) > _NO_CHANGE_SUMMARY_CAP:
        cut = summary[:_NO_CHANGE_SUMMARY_CAP].rstrip()
        return f"{cut} … [truncated at {_NO_CHANGE_SUMMARY_CAP} chars; full text in the run log]"
    return summary or None


def render_no_change_note(
    task: Task, cut_filings: Mapping[str, Mapping[str, str | None]] | None = None
) -> str:
    """Render the issue comment for a task IMPLEMENT ended with no change (#682).

    It states that nothing checked the claim: no REVIEW runs for such a task, so the human
    reading the issue is the only check before it is closed."""
    return "\n".join([
        f"## Orchestration run: no change needed — {task.task_id}",
        "",
        f"- **Task:** {task.title or '(no title)'}",
        "- **Outcome:** the implementer reported that this work is already done on the base "
        "branch. No code was changed and no PR was opened.",
        "",
        "### What the implementer found",
        "",
        no_change_summary(task) or "(the implementer gave no summary; see the run log)",
        *_cut_work_lines(task, cut_filings or {}),
        "",
        "_No review confirmed this finding. The issue stays open: check it, then close the "
        "issue or re-run it with more detail._",
        "",
    ])


def render_rejection_note(
    task: Task, reason: str, *, rejected_by: str | None = None
) -> str:
    """Render the note the engine publishes back to the task source when a human closes a
    held task as infeasible (Engine.reject → CLOSED_INFEASIBLE, #53). A deliberate close,
    NOT an execution failure — the note says so, and carries the reason so the decision
    outlives the run logs."""
    by = f" by **{rejected_by}**" if rejected_by else ""
    return "\n".join([
        f"## Orchestration run closed — {task.task_id} (infeasible)",
        "",
        f"- **Task:** {task.title or '(no title)'}",
        f"- **Outcome:** ❌ closed as infeasible{by}",
        f"- **Reason:** {reason or '(none given)'}",
        "",
        "_A human reviewed this task at the approval gate and confirmed it should not be "
        "done. This is a deliberate close, not an execution failure._",
        "",
    ])
