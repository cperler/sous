"""The pure half of the OPTIMIZE benchmark gate (#520): read a benchmark's numbers and
decide whether the stage's commit may stay.

#519 shipped the OPTIMIZE stage with MODEL-REPORTED ``measurements``, which is a speed
claim nobody checked — exactly the shape CLAUDE.md says wants a check the harness runs
rather than firmer prose. This module is that check's decision layer: the engine runs the
project adapter's declared benchmark argv before and after the stage's commit, hands the two
stdout blobs here, and keeps the commit unless this module says something got slower.

Everything here is pure (no wall-clock, no subprocess, no event sink), per the fold
convention: it RETURNS what it could not judge and why, and ``Engine`` emits the events.

The output contract a benchmark command must satisfy: its LAST non-empty stdout line is a
JSON object mapping a metric name to either a bare number or
``{"value": <number>, "unit": "ms", "lower_is_better": true}``. ``lower_is_better``
defaults to true because the common metric is a duration; a throughput metric (ops/s) must
say ``false`` or a speedup reads as a regression. Anything else is unreadable and the gate
degrades to advisory — an unparseable benchmark must never read as green.

The keep rule (``compare_benchmarks``): the commit stays UNLESS a comparable metric
regresses by more than the tolerance. It does NOT have to prove a win. OPTIMIZE is a
reasoning pass over the whole change (an O(N) scan made O(1), a needless sleep removed), and
much of what it fixes sits off whatever path the project's one benchmark exercises — a
win-required rule reverted exactly those changes on noise from a benchmark that never ran
their code (prediction #397). So the benchmark does the job it can actually do: catch a pass
that made the measured path slower. An improvement beyond the tolerance is still reported
(``improved``); it is just no longer the price of keeping the commit.
"""

from __future__ import annotations

import json
import math
from dataclasses import dataclass

# The noise band, as a relative change: a metric must move by MORE than this to count as
# regressed (which reverts the commit) or improved (which is reported). 5% is the documented
# default: below it a single benchmark run on a shared machine cannot tell a real change from
# load noise, so reverting on a 1% "regression" would throw away reasoned work on a coin
# flip. A project whose benchmark is quieter (or noisier) overrides it with
# ``benchmark_tolerance``.
DEFAULT_BENCHMARK_TOLERANCE = 0.05


@dataclass(frozen=True)
class Metric:
    """One measured number, with the direction that makes it better."""

    value: float
    unit: str = ""
    lower_is_better: bool = True


def parse_benchmark_output(stdout: str) -> tuple[dict[str, Metric] | None, str | None]:
    """Read a benchmark command's stdout into metrics, or explain why it could not be read.

    Returns ``(metrics, None)`` on success and ``(None, reason)`` otherwise — never raises,
    because an adapter's benchmark printing garbage must degrade the gate to advisory rather
    than break ``record()``. Only the last non-empty line is parsed, so a command is free to
    print progress noise (a pytest-benchmark table, a build log) above its result line.
    """
    lines = [line for line in (stdout or "").splitlines() if line.strip()]
    if not lines:
        return None, "benchmark printed no output"
    try:
        payload = json.loads(lines[-1])
    except (ValueError, TypeError) as exc:
        return None, f"last output line is not JSON ({exc})"
    if not isinstance(payload, dict):
        return None, f"top-level JSON is {type(payload).__name__}, not an object of metrics"
    if not payload:
        return None, "benchmark reported an empty metric object"

    metrics: dict[str, Metric] = {}
    for name, raw in payload.items():
        metric, reason = _coerce_metric(raw)
        if metric is None:
            return None, f"metric {name!r}: {reason}"
        metrics[str(name)] = metric
    return metrics, None


def _coerce_metric(raw: object) -> tuple[Metric | None, str | None]:
    """One metric value in either accepted shape. A malformed metric fails the whole parse:
    a partially-read benchmark would silently judge a subset of what was measured."""
    if isinstance(raw, dict):
        value: object = raw.get("value")
        unit = str(raw.get("unit") or "")
        lower = raw.get("lower_is_better", True)
        if not isinstance(lower, bool):
            return None, f"lower_is_better must be a bool, got {type(lower).__name__}"
    else:
        value, unit, lower = raw, "", True
    # bool is an int in Python; a True/False "measurement" is a category error, not a number.
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None, f"value must be a number, got {type(value).__name__}"
    if not math.isfinite(float(value)):
        return None, f"value is not finite ({value})"
    return Metric(value=float(value), unit=unit, lower_is_better=lower), None


def compare_benchmarks(
    before: dict[str, Metric],
    after: dict[str, Metric],
    *,
    tolerance: float = DEFAULT_BENCHMARK_TOLERANCE,
) -> dict:
    """Judge a before/after pair against ``tolerance``.

    Returns ``{kept, reason, tolerance, metrics, notices}``. Each row in ``metrics`` carries
    ``name/before/after/unit/lower_is_better/delta_fraction/direction/judged``, where
    ``delta_fraction`` is signed so that POSITIVE always means better regardless of the
    metric's direction, and ``judged`` says whether the row counted toward the verdict.

    ``kept`` is False ONLY for ``regressed``. Reasons:

    * ``regressed`` — a judged metric got worse beyond the tolerance. Reported even when
      another metric improved: a pass that halves one hot path while doubling another has
      not kept the system fast.
    * ``improved`` — nothing regressed and at least one metric got better beyond the
      tolerance.
    * ``no_regression`` — every judged metric sits inside the noise band. Kept: the pass is
      not required to move this benchmark, only not to slow it.
    * ``no_metrics_compared`` — the two runs share no judgeable metric. Nothing regressed,
      so ``kept`` is True, but nothing was measured either; the engine reports the commit
      as UNVERIFIED rather than verified.

    A metric is EXCLUDED from the verdict when its unit changed between runs: comparing
    milliseconds to seconds is not a comparison. It is still reported, with a notice.
    """
    notices: list[dict[str, str]] = []
    for name in sorted(set(before) - set(after)):
        notices.append({
            "notice": "metric_missing_after",
            "detail": f"{name} was measured before the pass and not after",
        })
    for name in sorted(set(after) - set(before)):
        notices.append({
            "notice": "metric_missing_before",
            "detail": f"{name} was measured after the pass and not before",
        })

    rows: list[dict] = []
    for name in sorted(set(before) & set(after)):
        b, a = before[name], after[name]
        # The BASELINE defines what the metric means; a direction that flips mid-pass is a
        # benchmark bug, and silently adopting the new one could turn a regression into a win.
        lower_is_better = b.lower_is_better
        if a.lower_is_better != b.lower_is_better:
            notices.append({
                "notice": "metric_direction_changed",
                "detail": f"{name}: lower_is_better flipped between runs; "
                          f"using the baseline's ({lower_is_better})",
            })
        judged = True
        if a.unit != b.unit:
            judged = False
            notices.append({
                "notice": "metric_unit_changed",
                "detail": f"{name}: unit changed {b.unit or '(none)'} -> {a.unit or '(none)'}; "
                          "not comparable, excluded from the verdict",
            })
        delta = _delta_fraction(b.value, a.value, lower_is_better=lower_is_better)
        rows.append({
            "name": name,
            "before": b.value,
            "after": a.value,
            "unit": b.unit if a.unit == b.unit else f"{b.unit or '?'}->{a.unit or '?'}",
            "lower_is_better": lower_is_better,
            "delta_fraction": delta,
            "direction": _direction(
                delta, tolerance,
                before=b.value, after=a.value, lower_is_better=lower_is_better,
            ),
            "judged": judged,
        })

    judged_rows = [r for r in rows if r["judged"]]
    if not judged_rows:
        reason = "no_metrics_compared"
    elif any(r["direction"] == "regressed" for r in judged_rows):
        reason = "regressed"
    elif any(r["direction"] == "improved" for r in judged_rows):
        reason = "improved"
    else:
        reason = "no_regression"
    return {
        "kept": reason != "regressed",
        "reason": reason,
        "tolerance": tolerance,
        "metrics": rows,
        "notices": notices,
    }


def _delta_fraction(before: float, after: float, *, lower_is_better: bool) -> float | None:
    """Relative change, signed so positive is better. ``None`` when the baseline is zero and
    the fraction is therefore undefined (the caller treats any move off zero as unbounded)."""
    if before == 0:
        return None
    raw = (before - after) / abs(before)
    return raw if lower_is_better else -raw


def _direction(
    delta: float | None, tolerance: float, *,
    before: float, after: float, lower_is_better: bool,
) -> str:
    """``improved``/``regressed``/``flat`` for one row.

    A ``None`` delta is a zero baseline: there is no ratio to compare against the tolerance,
    so any move off zero counts as an unbounded change in its own direction (0 ms -> 3 ms is
    a regression however small the absolute number), and an unchanged zero is flat. Calling
    it flat instead would let a pass that made a free operation cost something through.
    """
    if delta is None:
        if after == before:
            return "flat"
        return "improved" if (after < before) == lower_is_better else "regressed"
    if delta > tolerance:
        return "improved"
    if delta < -tolerance:
        return "regressed"
    return "flat"


def _regressed_rows(verdict: dict) -> dict[str, dict]:
    """The metric rows that made a ``compare_benchmarks`` verdict ``regressed``, by name."""
    return {
        row["name"]: row for row in verdict["metrics"]
        if row["judged"] and row["direction"] == "regressed"
    }


def _ratio(before: float, after: float) -> float | None:
    """``after / before``, or None for a zero or negative baseline, where it means nothing."""
    if before <= 0:
        return None
    ratio = after / before
    return ratio if math.isfinite(ratio) else None


def confirmed_regressions(first: dict, second: dict) -> list[dict]:
    """The metrics that regressed past the tolerance in BOTH verdicts (#665).

    The same metric has to be slower twice. A different one tripping in each run is what noise
    looks like on a benchmark with many metrics, so it confirms nothing. Each row carries both
    readings: ``name/unit/lower_is_better/tolerance``, ``before/after/ratio`` from the first
    pair and ``rerun_before/rerun_after/rerun_ratio`` from the second. A ratio is
    ``after / before``, None when the baseline has none."""
    again = _regressed_rows(second)
    return [
        {
            "name": name, "unit": row["unit"], "lower_is_better": row["lower_is_better"],
            "tolerance": first["tolerance"],
            "before": row["before"], "after": row["after"],
            "ratio": _ratio(row["before"], row["after"]),
            "rerun_before": again[name]["before"], "rerun_after": again[name]["after"],
            "rerun_ratio": _ratio(again[name]["before"], again[name]["after"]),
        }
        for name, row in _regressed_rows(first).items() if name in again
    ]


def _reading(before: float, after: float, unit: str) -> str:
    return f"{before:.6g} -> {after:.6g}{f' {unit}' if unit.strip() else ''}"


def _ratio_text(ratio: float | None) -> str:
    return "no ratio from this baseline" if ratio is None else f"{ratio:.4g}x"


def format_regression(row: dict) -> str:
    """One ``confirmed_regressions`` row as a line naming the metric, both readings and the
    limit it passed, e.g. ``feed_books 9.1 -> 11.8 us (1.297x, tolerance 1.25x; ...)``."""
    lower = row["lower_is_better"]
    limit = 1 + row["tolerance"] if lower else 1 - row["tolerance"]
    return (
        f"`{row['name']}` {_reading(row['before'], row['after'], row['unit'])} "
        f"({_ratio_text(row['ratio'])}, tolerance {limit:.4g}x"
        f"{'' if lower else ', higher is better'}; re-run "
        f"{_reading(row['rerun_before'], row['rerun_after'], row['unit'])}, "
        f"{_ratio_text(row['rerun_ratio'])})"
    )


def unconfirmed_detail(first: dict, second: dict | None, problem: str = "") -> str:
    """Why a slower first reading did not revert the commit: which metric, and what the re-run
    said. ``second`` is None when the re-run gave no numbers, and ``problem`` says why."""
    names = ", ".join(f"`{name}`" for name in _regressed_rows(first))
    if second is None:
        outcome = f"the re-run could not be compared ({problem})"
    elif second["reason"] == "no_metrics_compared":
        outcome = "the re-run shares no comparable metric"
    elif others := _regressed_rows(second):
        outcome = ("the re-run was slower on a different metric ("
                   + ", ".join(f"`{name}`" for name in others) + ")")
    else:
        outcome = "the re-run did not measure it slower"
    return f"{names} measured slower once and {outcome}, so the regression is not confirmed"


def format_metric_rows(rows: list[dict]) -> list[str]:
    """One human line per metric row, shared by the engine's events and the completion note
    so the numbers a human reads on GitHub cannot disagree with the numbers in the run log."""
    lines: list[str] = []
    for row in rows:
        unit = f" {row['unit']}" if str(row.get("unit") or "").strip() else ""
        delta = row.get("delta_fraction")
        change = "baseline 0 (no ratio)" if delta is None else f"{float(delta) * 100:+.1f}%"
        suffix = "" if row.get("judged", True) else " [not comparable]"
        lines.append(
            f"{row.get('name', '(unnamed)')}: {row.get('before', '?')}{unit} -> "
            f"{row.get('after', '?')}{unit} ({change}, {row.get('direction', '?')}){suffix}"
        )
    return lines
