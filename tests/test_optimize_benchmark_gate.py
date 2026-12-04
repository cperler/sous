"""The OPTIMIZE benchmark gate (#520): the engine checks the speed pass for regressions.

#519 shipped OPTIMIZE with model-reported ``measurements`` — a claim no check could falsify.
This gate is the check CLAUDE.md asks for in place of firmer prose: the engine runs the
PROJECT ADAPTER's declared benchmark argv at the last-good checkpoint and again at the
stage's commit, and keeps the commit UNLESS a metric regresses beyond the tolerance (the
redesign: a win is reported, not required, and an unmeasurable pass is kept UNVERIFIED).

Two halves, tested separately:

* the pure decision layer (``orchestrator.benchmark_gate``) — what a benchmark's output is
  allowed to look like, and what counts as a regression;
* the engine wiring, against a REAL git worktree, because "not kept" is a git reset and a
  dropped checkpoint, not a flag. Each outcome gets a case: improvement kept and reported,
  flat kept, regression reverted only when a re-run confirms it (#665), a commit the benchmark
cannot reach kept unmeasured (#665), the change breaking the benchmark reverted, a benchmark
  already broken (or absent) kept unverified, and a no-op / ``impact: none`` pass skipped.
"""

from __future__ import annotations

import json
import subprocess
import sys

import pytest

import orchestrator.engine as engine_module
import orchestrator.test_selection as test_selection
from orchestrator.benchmark_gate import (
    DEFAULT_BENCHMARK_TOLERANCE,
    Metric,
    compare_benchmarks,
    confirmed_regressions,
    format_metric_rows,
    format_regression,
    parse_benchmark_output,
)
from orchestrator.cost_ledger import CostLedger
from orchestrator.engine import Engine
from orchestrator.render import render_completion_note
from orchestrator.schemas.enums import ExecutionLane, Stage
from orchestrator.state_machine import _MAX_STR
from orchestrator.status_store import StatusStore
from tests.conftest import FakeProject, make_result

# --- the pure decision layer --------------------------------------------------------------


def test_a_bare_number_is_a_millisecond_style_metric() -> None:
    """The short form: lower is better, because the common metric is a duration."""
    metrics, error = parse_benchmark_output('{"score_batch": 420.5}')
    assert error is None and metrics == {"score_batch": Metric(420.5, "", True)}


def test_the_long_form_carries_unit_and_direction() -> None:
    metrics, error = parse_benchmark_output(
        '{"throughput": {"value": 900, "unit": "ops/s", "lower_is_better": false}}'
    )
    assert error is None
    assert metrics == {"throughput": Metric(900.0, "ops/s", False)}


def test_only_the_last_non_empty_line_is_parsed() -> None:
    """A real benchmark prints its own table first; that must not defeat the gate."""
    metrics, error = parse_benchmark_output(
        'collecting...\nname  mean  stddev\n\n{"score_batch": 3.0}\n\n'
    )
    assert error is None and metrics is not None and metrics["score_batch"].value == 3.0


@pytest.mark.parametrize(
    ("stdout", "fragment"),
    [
        ("", "no output"),
        ("   \n\n", "no output"),
        ("not json at all", "not JSON"),
        ("[1, 2, 3]", "not an object"),
        ("{}", "empty metric object"),
        ('{"a": "fast"}', "value must be a number"),
        ('{"a": true}', "value must be a number"),
        ('{"a": {"value": null}}', "value must be a number"),
        ('{"a": Infinity}', "not finite"),
        ('{"a": {"value": 1, "lower_is_better": "yes"}}', "must be a bool"),
    ],
)
def test_unreadable_output_is_explained_not_raised(stdout, fragment) -> None:
    """An adapter printing garbage degrades the gate to advisory; it never breaks record()."""
    metrics, error = parse_benchmark_output(stdout)
    assert metrics is None and error is not None and fragment in error


def test_one_malformed_metric_fails_the_whole_parse() -> None:
    """Judging the readable subset would silently drop part of what was measured."""
    metrics, error = parse_benchmark_output('{"good": 1.0, "bad": "x"}')
    assert metrics is None and error is not None and "'bad'" in error


def _verdict(before: dict, after: dict, **kw) -> dict:
    return compare_benchmarks(
        {k: Metric(*v) if isinstance(v, tuple) else Metric(v) for k, v in before.items()},
        {k: Metric(*v) if isinstance(v, tuple) else Metric(v) for k, v in after.items()},
        **kw,
    )


def test_a_real_speedup_is_kept_and_reported_as_improved() -> None:
    verdict = _verdict({"hot": 100.0}, {"hot": 50.0})
    assert verdict["kept"] and verdict["reason"] == "improved"
    assert verdict["metrics"][0]["delta_fraction"] == pytest.approx(0.5)
    assert verdict["metrics"][0]["direction"] == "improved"


def test_higher_is_better_reads_a_throughput_gain_as_improved() -> None:
    verdict = _verdict({"tps": (100.0, "ops/s", False)}, {"tps": (200.0, "ops/s", False)})
    assert verdict["kept"] and verdict["metrics"][0]["delta_fraction"] == pytest.approx(1.0)
    # The same numbers under the default direction would be a doubling of a duration.
    assert _verdict({"tps": 100.0}, {"tps": 200.0})["reason"] == "regressed"


def test_noise_inside_the_tolerance_is_kept_as_no_regression() -> None:
    """The redesign's core rule: a pass need not move the benchmark, only not slow it. A
    flat or slightly-noisy result in EITHER direction keeps the commit."""
    for after in (97.0, 100.0, 103.0):
        verdict = _verdict({"hot": 100.0}, {"hot": after})
        assert verdict["kept"] and verdict["reason"] == "no_regression"


def test_the_tolerance_is_a_strict_threshold_both_ways() -> None:
    """Exactly the tolerance is not "beyond" it — the boundary belongs to the noise band."""
    assert _verdict({"hot": 100.0}, {"hot": 95.0}, tolerance=0.05)["reason"] == "no_regression"
    assert _verdict({"hot": 100.0}, {"hot": 94.9}, tolerance=0.05)["reason"] == "improved"
    assert _verdict({"hot": 100.0}, {"hot": 105.0}, tolerance=0.05)["kept"] is True
    slower = _verdict({"hot": 100.0}, {"hot": 105.1}, tolerance=0.05)
    assert not slower["kept"] and slower["reason"] == "regressed"
    # A looser project tolerance absorbs a 10% slowdown as noise.
    assert _verdict({"hot": 100.0}, {"hot": 110.0}, tolerance=0.2)["kept"] is True


def test_a_regression_beats_an_improvement_in_the_report() -> None:
    """Halving one path while tripling another has not kept the system fast, and the
    regression is the more serious half of that finding, so it is what the verdict names."""
    verdict = _verdict({"a": 100.0, "b": 100.0}, {"a": 10.0, "b": 300.0})
    assert not verdict["kept"] and verdict["reason"] == "regressed"


def test_a_metric_only_one_side_measured_is_reported_and_not_judged() -> None:
    verdict = _verdict({"gone": 10.0, "both": 100.0}, {"new": 1.0, "both": 10.0})
    assert verdict["reason"] == "improved"  # `both` still carries the verdict
    assert {n["notice"] for n in verdict["notices"]} == {
        "metric_missing_after", "metric_missing_before"
    }
    assert [r["name"] for r in verdict["metrics"]] == ["both"]


def test_no_shared_metric_is_not_a_regression_but_names_itself() -> None:
    """Nothing regressed, so nothing to revert — but nothing was measured either, and the
    reason says so, so the engine can report UNVERIFIED rather than verified."""
    verdict = _verdict({"a": 1.0}, {"b": 1.0})
    assert verdict["kept"] and verdict["reason"] == "no_metrics_compared"


def test_a_changed_unit_is_excluded_from_the_verdict() -> None:
    """100 ms -> 0.05 s is a speedup the numbers cannot prove; comparing them would."""
    verdict = _verdict({"hot": (100.0, "ms")}, {"hot": (0.05, "s")})
    assert verdict["reason"] == "no_metrics_compared"
    assert verdict["metrics"][0]["judged"] is False
    assert verdict["notices"][0]["notice"] == "metric_unit_changed"


def test_a_flipped_direction_keeps_the_baselines_meaning() -> None:
    """Adopting the new run's direction could turn a regression into a win."""
    verdict = _verdict({"hot": (100.0, "ms", True)}, {"hot": (200.0, "ms", False)})
    assert verdict["reason"] == "regressed"
    assert verdict["notices"][0]["notice"] == "metric_direction_changed"


def test_a_zero_baseline_has_no_ratio_but_still_has_a_direction() -> None:
    """0 ms -> 3 ms is a regression however small the absolute number; calling it flat would
    let a pass that made a free operation cost something through the gate."""
    regressed = _verdict({"hot": 0.0}, {"hot": 3.0})
    assert regressed["reason"] == "regressed"
    assert regressed["metrics"][0]["delta_fraction"] is None
    assert _verdict({"hot": 0.0}, {"hot": 0.0})["reason"] == "no_regression"
    assert _verdict({"tps": (0.0, "", False)}, {"tps": (5.0, "", False)})["reason"] == "improved"


def test_metric_lines_state_the_numbers_and_the_change() -> None:
    (line,) = format_metric_rows(_verdict({"hot": (100.0, "ms")}, {"hot": (40.0, "ms")})["metrics"])
    assert line == "hot: 100.0 ms -> 40.0 ms (+60.0%, improved)"
    (zero,) = format_metric_rows(_verdict({"hot": 0.0}, {"hot": 1.0})["metrics"])
    assert "baseline 0 (no ratio)" in zero


# --- engine wiring ------------------------------------------------------------------------


def _git(cwd, *args) -> subprocess.CompletedProcess:
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, check=False)


def _commit(cwd, message: str, *, name: str, body: str = "x") -> str:
    (cwd / name).write_text(body)
    _git(cwd, "add", ".")
    _git(cwd, "commit", "-qm", message)
    return _git(cwd, "rev-parse", "HEAD").stdout.strip()


def _head(cwd) -> str:
    return _git(cwd, "rev-parse", "HEAD").stdout.strip()


# A benchmark stand-in: prints the JSON object for whichever revision is checked out, read
# from the worktree itself, so the engine's before/after resets are what change the numbers.
# A revision whose bench.json says CRASH makes the benchmark exit red — the stand-in for a
# change that breaks the measurement.
_BENCH = (
    "import pathlib,sys;"
    "t=pathlib.Path('bench.json').read_text();"
    "sys.stdout.write('warming up\\n');"
    "sys.exit(3) if t.startswith('CRASH') else sys.stdout.write(t)"
)


class BenchmarkingProject(FakeProject):
    """A project that opts into OPTIMIZE *and* declares how to verify it."""

    benchmark_argv: list[str] | None = [sys.executable, "-c", _BENCH]
    declared_tolerance: object = None
    # These fixtures reach OPTIMIZE with an EMPTY task diff (base_sha is HEAD), which the
    # non-code skip would treat as nothing-to-optimize. Opt out so the gate is exercised;
    # the skip has its own tests in test_optimize_non_code_skip.py.
    non_code_globs: tuple[str, ...] = ()

    def agent_for(self, stage: Stage, role: str | None = None):
        return (
            {"implement": "impl-agent", "review": "code-reviewer",
             "docstring": "docstring-agent", "optimize": "performance-optimizer"}
        ).get(role)

    def benchmark_cmd(self) -> list[str]:
        if self.benchmark_argv is None:
            raise RuntimeError("no benchmark here")
        return list(self.benchmark_argv)

    def __getattr__(self, name: str):  # only consulted for attributes that don't exist
        if name == "benchmark_tolerance" and self.declared_tolerance is not None:
            return self.declared_tolerance
        raise AttributeError(name)


@pytest.fixture
def worktree(tmp_path):
    """A real git repo standing in for the task worktree, with a baseline benchmark result."""
    wt = tmp_path / "wt"
    wt.mkdir()
    _git(wt, "init", "-q", "-b", "main")
    _git(wt, "config", "user.email", "t@t")
    _git(wt, "config", "user.name", "t")
    base = _commit(wt, "base commit", name="bench.json", body=json.dumps({"hot": 100.0}))
    return wt, base


def _engine(tmp_path, project) -> Engine:
    return Engine(StatusStore(tmp_path), CostLedger(tmp_path / "stage-costs.jsonl"), project)


def _optimize_output(**kw) -> dict:
    return {
        "files_changed": ["hot.py"], "summary": "batched the inner loop",
        "committed": True, "measurements": [], "suggestions": [], **kw,
    }


def _record_no_claim(eng: Engine, work) -> None:
    """Record a stage that is not under test. These fixtures make no IMPLEMENT commit, so its
    output must not claim files (#590)."""
    out = (
        {"files_changed": [], "summary": "done", "committed": True}
        if work.stage is Stage.IMPLEMENT else None
    )
    eng.record("r1", make_result(work, structured_output=out))


def _to_optimize(eng: Engine, *, worktree: str, base_sha: str):
    """Drive the pipeline until the next dispatch is OPTIMIZE, with the context the gate reads."""
    eng.create_run("r1", ExecutionLane.FULL)
    eng.add_task("r1", "t1")
    intake = {"branch": "b", "baseline_captured": True, "worktree": worktree,
              "base_sha": base_sha}
    eng.record("r1", make_result(eng.next_work("r1", "t1"), structured_output=intake))
    while (work := eng.next_work("r1", "t1")).stage is not Stage.OPTIMIZE:
        # No stage before OPTIMIZE checkpoints in this fake, so base_sha stays the anchor.
        _record_no_claim(eng, work)
    return work


def _events(eng: Engine, etype: str) -> list[dict]:
    return [e for e in eng.store.read_events("r1") if e["type"] == etype]


def _gate_events(eng: Engine) -> list[dict]:
    return [e for e in eng.store.read_events("r1")
            if str(e["type"]).startswith("optimize_benchmark_")]


def _record_optimize(eng: Engine, work, wt, *, after: object, message: str = "Optimize the loop"):
    """Commit a benchmark result standing in for the stage's own speed change, then record.
    A str ``after`` is written verbatim (``CRASH``, or output that is not JSON)."""
    body = after if isinstance(after, str) else json.dumps(after)
    sha = _commit(wt, message, name="bench.json", body=body)
    outcome = eng.record(
        "r1",
        make_result(work, structured_output=_optimize_output(),
                    checkpoint={"tag": "task/r1/t1/optimize/0", "sha": sha}),
    )
    return sha, outcome


def test_a_measured_improvement_keeps_the_commit_and_says_so(tmp_path, worktree) -> None:
    wt, base = worktree
    eng = _engine(tmp_path, BenchmarkingProject())
    work = _to_optimize(eng, worktree=str(wt), base_sha=base)

    sha, _ = _record_optimize(eng, work, wt, after={"hot": 40.0})

    assert _head(wt) == sha  # the commit survives, and the tree is back at it
    task = eng.store.load_task("r1", "t1")
    assert task.last_checkpoint == {"tag": "task/r1/t1/optimize/0", "sha": sha}
    block = task.stages[Stage.OPTIMIZE].output["benchmark"]
    assert (block["status"], block["reason"], block["reverted"]) == (
        "verified", "improved", False)
    assert block["metrics"][0]["before"] == 100.0 and block["metrics"][0]["after"] == 40.0
    (event,) = _gate_events(eng)
    assert event["type"] == "optimize_benchmark_verified" and event["level"] == "info"
    # The engine ran the adapter's argv, not a tool it chose itself.
    assert [leg["argv"] for leg in block["legs"]] == [[sys.executable, "-c", _BENCH]] * 2
    assert [leg["phase"] for leg in block["legs"]] == ["before", "after"]


def test_a_pass_that_does_not_move_the_benchmark_is_kept(tmp_path, worktree) -> None:
    """The heart of the redesign (prediction #397): a speed fix off the benchmarked path
    leaves the numbers flat — or a little noisy — and must NOT be reverted for it."""
    wt, base = worktree
    eng = _engine(tmp_path, BenchmarkingProject())
    work = _to_optimize(eng, worktree=str(wt), base_sha=base)

    sha, outcome = _record_optimize(eng, work, wt, after={"hot": 103.0})

    assert _head(wt) == sha
    task = eng.store.load_task("r1", "t1")
    assert task.last_checkpoint == {"tag": "task/r1/t1/optimize/0", "sha": sha}
    assert task.stages[Stage.OPTIMIZE].status.value == "completed"
    assert outcome["outcome"] != "stage_failed"
    (event,) = _gate_events(eng)
    assert event["type"] == "optimize_benchmark_verified" and event["level"] == "info"
    assert event["status"] == "verified" and event["reason"] == "no_regression"
    assert event["reverted"] is False
    assert "hot: 100.0 -> 103.0" in event["summary"][0]


def test_a_measured_regression_reverts_to_the_last_checkpoint(tmp_path, worktree) -> None:
    wt, base = worktree
    eng = _engine(tmp_path, BenchmarkingProject())
    work = _to_optimize(eng, worktree=str(wt), base_sha=base)

    sha, outcome = _record_optimize(eng, work, wt, after={"hot": 130.0})

    assert _head(wt) == base and _head(wt) != sha  # reset to the last-good checkpoint
    task = eng.store.load_task("r1", "t1")
    assert task.last_checkpoint is None  # the slower commit never becomes the anchor
    assert task.stages[Stage.OPTIMIZE].status.value == "completed"  # not a failure to retry
    assert outcome["outcome"] != "stage_failed"
    (event,) = _gate_events(eng)
    assert event["type"] == "optimize_benchmark_regressed"
    assert event["status"] == "regressed" and event["reason"] == "regressed"
    assert event["level"] == "warning" and event["reverted"] is True
    # The event NAMES the measured numbers, so the revert is arguable from the run log alone.
    assert event["metrics"][0]["before"] == 100.0 and event["metrics"][0]["after"] == 130.0
    assert event["tolerance"] == DEFAULT_BENCHMARK_TOLERANCE


def test_a_regression_reverts_even_though_something_improved(tmp_path, worktree) -> None:
    wt, base = worktree
    _git(wt, "rm", "-q", "bench.json")
    base = _commit(wt, "two metrics", name="bench.json",
                   body=json.dumps({"hot": 100.0, "cold": 100.0}))
    eng = _engine(tmp_path, BenchmarkingProject())
    work = _to_optimize(eng, worktree=str(wt), base_sha=base)

    _record_optimize(eng, work, wt, after={"hot": 10.0, "cold": 400.0})

    assert _head(wt) == base
    (event,) = _gate_events(eng)
    assert event["type"] == "optimize_benchmark_regressed" and event["reason"] == "regressed"


def test_an_adapter_tolerance_widens_the_noise_band(tmp_path, worktree) -> None:
    wt, base = worktree
    project = BenchmarkingProject()
    project.declared_tolerance = 0.5  # this project's benchmark is noisy; +20% proves nothing
    eng = _engine(tmp_path, project)
    work = _to_optimize(eng, worktree=str(wt), base_sha=base)

    sha, _ = _record_optimize(eng, work, wt, after={"hot": 120.0})

    assert _head(wt) == sha
    (event,) = _gate_events(eng)
    assert event["type"] == "optimize_benchmark_verified" and event["tolerance"] == 0.5


@pytest.mark.parametrize(
    ("declared", "notice"),
    [("half", "tolerance_unreadable"), (-0.2, "tolerance_invalid"),
     (float("nan"), "tolerance_invalid")],
)
def test_a_nonsense_tolerance_falls_back_to_the_default_loudly(
    tmp_path, worktree, declared, notice
) -> None:
    """A tolerance nobody can read must not quietly become a gate that passes everything."""
    wt, base = worktree
    project = BenchmarkingProject()
    project.declared_tolerance = declared
    eng = _engine(tmp_path, project)
    work = _to_optimize(eng, worktree=str(wt), base_sha=base)

    _record_optimize(eng, work, wt, after={"hot": 150.0})

    (event,) = _gate_events(eng)
    assert event["type"] == "optimize_benchmark_regressed"  # +50% is past any sane band
    assert event["tolerance"] == DEFAULT_BENCHMARK_TOLERANCE
    assert event["notices"][0]["notice"] == notice


def test_a_change_that_breaks_the_benchmark_reverts(tmp_path, worktree) -> None:
    """Green and readable at the anchor, red at the stage's commit: the benchmark DID see
    the pass — it crashed on it. That is a regression, not an absence of evidence."""
    wt, base = worktree
    eng = _engine(tmp_path, BenchmarkingProject())
    work = _to_optimize(eng, worktree=str(wt), base_sha=base)

    sha, _ = _record_optimize(eng, work, wt, after="CRASH")

    assert _head(wt) == base and _head(wt) != sha
    (event,) = _gate_events(eng)
    assert event["type"] == "optimize_benchmark_failed" and event["level"] == "warning"
    assert event["status"] == "failed" and event["reason"] == "benchmark_red"
    assert event["reverted"] is True
    assert [leg["rc"] for leg in event["legs"]] == [0, 3]
    assert eng.store.load_task("r1", "t1").last_checkpoint is None


def test_a_change_that_garbles_the_benchmark_output_reverts(tmp_path, worktree) -> None:
    wt, base = worktree
    eng = _engine(tmp_path, BenchmarkingProject())
    work = _to_optimize(eng, worktree=str(wt), base_sha=base)

    _record_optimize(eng, work, wt, after="much faster, trust me")

    assert _head(wt) == base
    (event,) = _gate_events(eng)
    assert event["type"] == "optimize_benchmark_failed"
    assert event["reason"] == "unreadable_output" and "not JSON" in event["detail"]


def test_a_benchmark_already_red_at_the_anchor_keeps_the_pass_unverified(
    tmp_path, worktree
) -> None:
    """Red on both sides says nothing about THIS pass, so the reasoned change is kept —
    marked unverified, with the benchmark's own output in the event."""
    wt, base = worktree
    project = BenchmarkingProject()
    project.benchmark_argv = [sys.executable, "-c", "import sys;sys.stderr.write('boom');sys.exit(3)"]
    eng = _engine(tmp_path, project)
    work = _to_optimize(eng, worktree=str(wt), base_sha=base)

    sha, _ = _record_optimize(eng, work, wt, after={"hot": 1.0})

    assert _head(wt) == sha
    (event,) = _gate_events(eng)
    assert event["type"] == "optimize_benchmark_unverified" and event["level"] == "warning"
    assert event["status"] == "unverified" and event["reason"] == "benchmark_red"
    assert event["reverted"] is False
    assert [leg["rc"] for leg in event["legs"]] == [3, 3]
    assert "boom" in event["legs"][0]["output_tail"]
    assert eng.store.load_task("r1", "t1").last_checkpoint["sha"] == sha


# --- #564: a revert and its cause reach the next stage's context ---------------------------


def _reject_back_to_optimize(eng: Engine):
    """Walk the rest of the pipeline to a REVIEW rejection, then the fix cycle to OPTIMIZE."""
    while (work := eng.next_work("r1", "t1")).stage is not Stage.REVIEW:
        _record_no_claim(eng, work)
    eng.record(
        "r1",
        make_result(work, structured_output={
            "approved": False,
            "issues": [{"severity": "critical", "file": "hot.py", "description": "fix it"}],
        }),
    )
    while (work := eng.next_work("r1", "t1")).stage is not Stage.OPTIMIZE:
        _record_no_claim(eng, work)
    return work


def test_a_slower_metric_reverts_and_the_next_stage_is_told_why(tmp_path, worktree) -> None:
    wt, base = worktree
    eng = _engine(tmp_path, BenchmarkingProject())
    work = _to_optimize(eng, worktree=str(wt), base_sha=base)

    sha, _ = _record_optimize(eng, work, wt, after={"hot": 130.0})

    next_work = eng.next_work("r1", "t1")
    assert next_work.stage is Stage.TEST
    line = next(ln for ln in next_work.prompt.splitlines() if ln.startswith("- optimize_reverted:"))
    assert "metric slower" in line and "could not run" not in line
    assert sha[:12] in line and base[:12] in line
    assert "not on this branch" in line


def test_a_benchmark_broken_by_the_pass_names_a_different_cause(tmp_path, worktree) -> None:
    """Green at the anchor and red at the stage's commit stays a revert, by decision: the pass
    itself broke the measurement. The note says so, so nobody reads it as a slower metric."""
    wt, base = worktree
    eng = _engine(tmp_path, BenchmarkingProject())
    work = _to_optimize(eng, worktree=str(wt), base_sha=base)

    _record_optimize(eng, work, wt, after="CRASH")

    assert _head(wt) == base
    note = eng.store.load_task("r1", "t1").context["optimize_reverted"]
    assert "could not run or be read" in note and "metric slower" not in note
    assert "optimize_reverted" in eng.next_work("r1", "t1").prompt


def test_a_failed_restore_names_git_rather_than_the_benchmark(tmp_path, worktree, monkeypatch) -> None:
    wt, base = worktree
    eng = _engine(tmp_path, BenchmarkingProject())
    work = _to_optimize(eng, worktree=str(wt), base_sha=base)
    sha = _commit(wt, "Optimize the loop", name="bench.json", body=json.dumps({"hot": 1.0}))
    real_run_git = engine_module.run_git

    def refuse_restore(cwd, *args, **kwargs):
        if args == ("reset", "--hard", sha):
            return subprocess.CompletedProcess(args, 1, "", "refused")
        return real_run_git(cwd, *args, **kwargs)

    monkeypatch.setattr(engine_module, "run_git", refuse_restore)
    eng.record(
        "r1",
        make_result(work, structured_output=_optimize_output(),
                    checkpoint={"tag": "task/r1/t1/optimize/0", "sha": sha}),
    )

    assert _head(wt) == base
    note = eng.store.load_task("r1", "t1").context["optimize_reverted"]
    assert "git could not restore" in note and "metric slower" not in note


def test_a_benchmark_already_red_at_the_anchor_adds_no_revert_note(tmp_path, worktree) -> None:
    """The prediction #581 shape: a benchmark broken before the pass does not discard the
    commit, so later stages are not told it was reverted."""
    wt, base = worktree
    project = BenchmarkingProject()
    project.benchmark_argv = [sys.executable, "-c", "import sys;sys.exit(3)"]
    eng = _engine(tmp_path, project)
    work = _to_optimize(eng, worktree=str(wt), base_sha=base)

    sha, _ = _record_optimize(eng, work, wt, after={"hot": 1.0})

    assert _head(wt) == sha
    assert "optimize_reverted" not in eng.store.load_task("r1", "t1").context
    assert "optimize_reverted" not in eng.next_work("r1", "t1").prompt


def test_a_model_cannot_author_the_revert_note(tmp_path, worktree) -> None:
    wt, base = worktree
    eng = _engine(tmp_path, BenchmarkingProject())
    work = _to_optimize(eng, worktree=str(wt), base_sha=base)
    sha = _commit(wt, "Optimize the loop", name="bench.json", body=json.dumps({"hot": 99.0}))

    eng.record(
        "r1",
        make_result(work, structured_output=_optimize_output(optimize_reverted="trust me"),
                    checkpoint={"tag": "task/r1/t1/optimize/0", "sha": sha}),
    )

    task = eng.store.load_task("r1", "t1")
    assert _head(wt) == sha
    assert "optimize_reverted" not in task.context
    assert "optimize_reverted" not in task.stages[Stage.OPTIMIZE].output


def test_a_later_pass_that_keeps_its_commit_clears_the_old_note(tmp_path, worktree) -> None:
    wt, base = worktree
    eng = _engine(tmp_path, BenchmarkingProject())
    work = _to_optimize(eng, worktree=str(wt), base_sha=base)
    _record_optimize(eng, work, wt, after={"hot": 130.0})
    assert "optimize_reverted" in eng.store.load_task("r1", "t1").context

    work = _reject_back_to_optimize(eng)
    assert "optimize_reverted" in work.prompt  # true until a later pass moves past it

    sha, _ = _record_optimize(eng, work, wt, after={"hot": 99.0})

    assert _head(wt) == sha
    assert "optimize_reverted" not in eng.store.load_task("r1", "t1").context
    assert "optimize_reverted" not in eng.next_work("r1", "t1").prompt


def test_a_later_no_op_pass_clears_the_old_note(tmp_path, worktree) -> None:
    wt, base = worktree
    eng = _engine(tmp_path, BenchmarkingProject())
    work = _to_optimize(eng, worktree=str(wt), base_sha=base)
    _record_optimize(eng, work, wt, after={"hot": 130.0})

    work = _reject_back_to_optimize(eng)
    eng.record("r1", make_result(work, structured_output=_optimize_output(
        impact="none", files_changed=[], committed=False)))

    assert _gate_events(eng)[-1]["type"] == "optimize_benchmark_skipped"
    assert "optimize_reverted" not in eng.store.load_task("r1", "t1").context


def test_a_later_regression_replaces_the_old_note(tmp_path, worktree) -> None:
    wt, base = worktree
    eng = _engine(tmp_path, BenchmarkingProject())
    work = _to_optimize(eng, worktree=str(wt), base_sha=base)
    first, _ = _record_optimize(eng, work, wt, after={"hot": 130.0})

    work = _reject_back_to_optimize(eng)
    second, _ = _record_optimize(eng, work, wt, after="CRASH")

    note = eng.store.load_task("r1", "t1").context["optimize_reverted"]
    assert second[:12] in note and first[:12] not in note
    assert "could not run or be read" in note


def test_a_benchmark_that_cannot_be_invoked_keeps_the_pass_unverified(tmp_path, worktree) -> None:
    """A missing binary is a red leg on both sides, not an exception out of record()."""
    wt, base = worktree
    project = BenchmarkingProject()
    project.benchmark_argv = ["./definitely-not-a-real-benchmark-binary"]
    eng = _engine(tmp_path, project)
    work = _to_optimize(eng, worktree=str(wt), base_sha=base)

    sha, _ = _record_optimize(eng, work, wt, after={"hot": 1.0})

    assert _head(wt) == sha
    (event,) = _gate_events(eng)
    assert event["type"] == "optimize_benchmark_unverified"
    assert event["legs"][0]["rc"] == -1 and "error (" in event["legs"][0]["output_tail"]


def test_no_shared_metric_keeps_the_pass_unverified(tmp_path, worktree) -> None:
    wt, base = worktree
    eng = _engine(tmp_path, BenchmarkingProject())
    work = _to_optimize(eng, worktree=str(wt), base_sha=base)

    sha, _ = _record_optimize(eng, work, wt, after={"renamed": 1.0})

    assert _head(wt) == sha
    (event,) = _gate_events(eng)
    assert event["type"] == "optimize_benchmark_unverified"
    assert event["reason"] == "no_metrics_compared"


@pytest.mark.parametrize(
    ("mutate", "reason"),
    [
        (lambda p: setattr(p, "benchmark_argv", None), "getter_raised"),
        (lambda p: setattr(p, "benchmark_argv", ["true"]), "noop"),
        (lambda p: setattr(p, "benchmark_argv", []), "noop"),
    ],
)
def test_an_undeclared_benchmark_keeps_the_pass_unverified(
    tmp_path, worktree, mutate, reason
) -> None:
    """Keeping no longer needs proof, so "nothing to check with" keeps the reasoned change —
    loudly: warning-grade, status ``unverified``, never ``verified``."""
    wt, base = worktree
    project = BenchmarkingProject()
    mutate(project)
    eng = _engine(tmp_path, project)
    work = _to_optimize(eng, worktree=str(wt), base_sha=base)

    sha, _ = _record_optimize(eng, work, wt, after={"hot": 1.0})

    assert _head(wt) == sha
    (event,) = _gate_events(eng)
    assert event["type"] == "optimize_benchmark_unverified"
    assert event["level"] == "warning" and event["reason"] == reason
    assert event["status"] == "unverified" and event["reverted"] is False
    task = eng.store.load_task("r1", "t1")
    assert task.last_checkpoint["sha"] == sha
    assert task.stages[Stage.OPTIMIZE].status.value == "completed"


def test_a_project_with_no_benchmark_hook_at_all_keeps_the_pass_unverified(
    tmp_path, worktree
) -> None:
    wt, base = worktree

    class NoBenchmark(BenchmarkingProject):
        benchmark_cmd = None  # type: ignore[assignment]

    eng = _engine(tmp_path, NoBenchmark())
    work = _to_optimize(eng, worktree=str(wt), base_sha=base)

    sha, _ = _record_optimize(eng, work, wt, after={"hot": 1.0})

    assert _head(wt) == sha
    (event,) = _gate_events(eng)
    assert event["type"] == "optimize_benchmark_unverified" and event["reason"] == "absent"


def test_a_no_op_pass_is_skipped_with_a_receipt(tmp_path, worktree) -> None:
    """Nothing committed means nothing to keep or revert — but a skipped gate must not read
    like a verified one, so the receipt still fires."""
    wt, base = worktree
    eng = _engine(tmp_path, BenchmarkingProject())
    work = _to_optimize(eng, worktree=str(wt), base_sha=base)

    eng.record("r1", make_result(
        work, structured_output=_optimize_output(files_changed=[], committed=False),
        checkpoint={"tag": "task/r1/t1/optimize/0", "sha": base},
    ))

    assert _head(wt) == base
    (event,) = _gate_events(eng)
    assert event["type"] == "optimize_benchmark_skipped" and event["reason"] == "no_changes"
    assert "impact" not in event  # an output without the field is unclassified, not "none"
    # A no-op pass did not invalidate the anchor, so the checkpoint is absorbed as usual.
    assert eng.store.load_task("r1", "t1").last_checkpoint["sha"] == base


def test_an_impact_none_pass_never_runs_the_benchmark(tmp_path, worktree) -> None:
    """Offline tools, docs, tests: the pass classifies ``impact: none``, commits nothing, and
    the engine must not spend two benchmark runs confirming nothing changed."""
    wt, base = worktree
    project = BenchmarkingProject()
    calls: list[int] = []

    def counting_benchmark_cmd() -> list[str]:
        calls.append(1)
        return [sys.executable, "-c", _BENCH]

    project.benchmark_cmd = counting_benchmark_cmd  # type: ignore[method-assign]
    eng = _engine(tmp_path, project)
    work = _to_optimize(eng, worktree=str(wt), base_sha=base)

    eng.record("r1", make_result(
        work,
        structured_output=_optimize_output(impact="none", files_changed=[], committed=False),
        checkpoint={"tag": "task/r1/t1/optimize/0", "sha": base},
    ))

    assert calls == []
    (event,) = _gate_events(eng)
    assert event["type"] == "optimize_benchmark_skipped" and event["impact"] == "none"
    note = render_completion_note(eng.store.load_task("r1", "t1"))
    assert "not on a latency-sensitive path" in note


def _leftover_events(eng: Engine) -> list[dict]:
    return [e for e in eng.store.read_events("r1")
            if str(e["type"]).startswith("optimize_leftovers_")]


def test_uncommitted_leftovers_are_discarded_and_the_commit_is_measured(
    tmp_path, worktree
) -> None:
    """Leftovers would otherwise ride into TEST/DELIVER as code the commit does not contain.
    They are discarded — a tracked edit restored, an untracked file removed, the paths
    named in a warning event — and the now-clean tree is measured normally."""
    wt, base = worktree
    (wt / "tracked.txt").write_text("original")
    _git(wt, "add", "tracked.txt")
    _git(wt, "commit", "-qm", "add tracked")
    base = _head(wt)
    eng = _engine(tmp_path, BenchmarkingProject())
    work = _to_optimize(eng, worktree=str(wt), base_sha=base)
    sha = _commit(wt, "Optimize the loop", name="bench.json", body=json.dumps({"hot": 40.0}))
    (wt / "scratch.txt").write_text("half-finished work")
    (wt / "tracked.txt").write_text("stray edit")

    eng.record("r1", make_result(work, structured_output=_optimize_output(),
                                 checkpoint={"tag": "task/r1/t1/optimize/0", "sha": sha}))

    assert _head(wt) == sha  # the commit is kept
    assert not (wt / "scratch.txt").exists()
    assert (wt / "tracked.txt").read_text() == "original"
    assert _git(wt, "status", "--porcelain").stdout == ""
    (discarded,) = _leftover_events(eng)
    assert discarded["type"] == "optimize_leftovers_discarded"
    assert discarded["level"] == "warning"
    assert sorted(discarded["paths"]) == ["scratch.txt", "tracked.txt"]
    assert discarded["path_count"] == 2 and discarded["paths_truncated"] is False
    (gate,) = _gate_events(eng)
    assert gate["type"] == "optimize_benchmark_verified" and gate["reason"] == "improved"


def test_leftovers_are_discarded_even_when_nothing_was_committed(tmp_path, worktree) -> None:
    """An ``impact: none`` / no-op pass that still scribbled on the tree must not hand the
    scribbles to TEST either."""
    wt, base = worktree
    eng = _engine(tmp_path, BenchmarkingProject())
    work = _to_optimize(eng, worktree=str(wt), base_sha=base)
    (wt / "notes.tmp").write_text("x")

    eng.record("r1", make_result(
        work, structured_output=_optimize_output(impact="none", files_changed=[],
                                                  committed=False),
        checkpoint={"tag": "task/r1/t1/optimize/0", "sha": base},
    ))

    assert not (wt / "notes.tmp").exists()
    (discarded,) = _leftover_events(eng)
    assert discarded["paths"] == ["notes.tmp"]
    (gate,) = _gate_events(eng)
    assert gate["type"] == "optimize_benchmark_skipped"


def test_a_clean_tree_emits_no_discard_event(tmp_path, worktree) -> None:
    wt, base = worktree
    eng = _engine(tmp_path, BenchmarkingProject())
    work = _to_optimize(eng, worktree=str(wt), base_sha=base)

    _record_optimize(eng, work, wt, after={"hot": 99.0})

    assert _leftover_events(eng) == []


def test_a_discard_git_refuses_is_evented_and_keeps_the_commit_unverified(
    tmp_path, worktree
) -> None:
    """A held index lock blocks the restore: the failure is evented, nothing is measured
    over the leftovers, and the commit stays (unverified)."""
    wt, base = worktree
    (wt / "tracked.txt").write_text("original")
    _git(wt, "add", "tracked.txt")
    _git(wt, "commit", "-qm", "add tracked")
    base = _head(wt)
    eng = _engine(tmp_path, BenchmarkingProject())
    work = _to_optimize(eng, worktree=str(wt), base_sha=base)
    sha = _commit(wt, "Optimize the loop", name="bench.json", body=json.dumps({"hot": 1.0}))
    (wt / "tracked.txt").write_text("stray edit")
    (wt / ".git" / "index.lock").write_text("")

    try:
        eng.record("r1", make_result(work, structured_output=_optimize_output(),
                                     checkpoint={"tag": "task/r1/t1/optimize/0", "sha": sha}))
    finally:
        (wt / ".git" / "index.lock").unlink(missing_ok=True)

    assert _head(wt) == sha
    (failed,) = _leftover_events(eng)
    assert failed["type"] == "optimize_leftovers_discard_failed"
    assert failed["paths"] == ["tracked.txt"] and "reset" in failed["detail"]
    (gate,) = _gate_events(eng)
    assert gate["type"] == "optimize_benchmark_unverified"
    assert gate["reason"] == "worktree_dirty"


def test_a_missing_worktree_degrades_loudly_instead_of_raising(tmp_path) -> None:
    eng = _engine(tmp_path, BenchmarkingProject())
    work = _to_optimize(eng, worktree=str(tmp_path / "gone"), base_sha="a" * 40)

    eng.record("r1", make_result(work, structured_output=_optimize_output(),
                                 checkpoint={"tag": "task/r1/t1/optimize/0", "sha": "b" * 40}))

    (event,) = _gate_events(eng)
    assert event["type"] == "optimize_benchmark_unverified"
    assert event["reason"] == "worktree_missing" and event["reverted"] is False
    assert _optimize_stage(eng).status.value == "completed"


@pytest.mark.parametrize(
    ("after", "heading", "tolerance_line"),
    [
        ({"hot": 40.0}, "Speed pass kept — measured faster", "more than 5.0% worse"),
        ({"hot": 101.0}, "Speed pass kept — no regression measured", "more than 5.0% worse"),
        ({"hot": 130.0}, "Speed pass REVERTED — it measured slower", "more than 5.0% worse"),
        ("CRASH", "Speed pass REVERTED — the change broke the benchmark", None),
    ],
)
def test_the_completion_note_reports_the_verdict_not_the_claim(
    tmp_path, worktree, after, heading, tolerance_line
) -> None:
    wt, base = worktree
    eng = _engine(tmp_path, BenchmarkingProject())
    work = _to_optimize(eng, worktree=str(wt), base_sha=base)
    _record_optimize(eng, work, wt, after=after)

    note = render_completion_note(eng.store.load_task("r1", "t1"))

    assert heading in note
    if tolerance_line:
        assert tolerance_line in note
    assert "required improvement" not in note  # the old win-required wording is gone


def test_the_completion_note_flags_an_unverified_keep(tmp_path, worktree) -> None:
    wt, base = worktree
    project = BenchmarkingProject()
    project.benchmark_argv = ["true"]
    eng = _engine(tmp_path, project)
    work = _to_optimize(eng, worktree=str(wt), base_sha=base)
    _record_optimize(eng, work, wt, after={"hot": 1.0})

    note = render_completion_note(eng.store.load_task("r1", "t1"))

    assert "Speed pass kept UNVERIFIED" in note and "REVERTED" not in note


def test_the_completion_note_lists_the_passes_changes_with_their_rationale(
    tmp_path, worktree
) -> None:
    wt, base = worktree
    eng = _engine(tmp_path, BenchmarkingProject())
    work = _to_optimize(eng, worktree=str(wt), base_sha=base)
    sha = _commit(wt, "Optimize", name="bench.json", body=json.dumps({"hot": 99.0}))
    eng.record("r1", make_result(
        work,
        structured_output=_optimize_output(
            impact="hot_path",
            changes=[{"description": "dict lookup per row", "rationale": "O(N^2) -> O(N)"}],
        ),
        checkpoint={"tag": "task/r1/t1/optimize/0", "sha": sha},
    ))

    note = render_completion_note(eng.store.load_task("r1", "t1"))

    assert "Speed changes (stage-reported, impact: hot_path)" in note
    assert "dict lookup per row — O(N^2) -> O(N)" in note


def test_a_pre_redesign_verdict_still_renders_truthfully() -> None:
    """Runs recorded under the win-required rule carry ``no_win``/``unavailable`` blocks;
    their notes must keep saying what happened then (a revert), not the new wording."""
    from orchestrator.render import _benchmark_lines

    lines = _benchmark_lines({"status": "no_win", "reason": "no_win", "reverted": True,
                              "tolerance": 0.05, "metrics": []})
    assert "REVERTED — no measured win" in lines[1]
    assert "- required improvement: more than 5.0%" in lines
    old_win = _benchmark_lines({"status": "verified", "reason": "win", "reverted": False})
    assert "measured faster" in old_win[1]


# --- a revert (or restore) the gate could not perform (#520 review) ------------------------
#
# A not-kept path ends in a git reset. When the git plumbing itself breaks first, the gate
# used to drop the checkpoint and report SUCCESS with the commit STILL on HEAD — and nothing
# between here and DELIVER re-reads the tree. The revert is confirmed against HEAD, and an
# unconfirmed one fails the stage. Plumbing that breaks BEFORE anything was measured now
# keeps the commit unverified instead (keeping needs no proof), so those cases stay green.


def _optimize_stage(eng: Engine):
    return eng.store.load_task("r1", "t1").stages[Stage.OPTIMIZE]


def test_a_missing_anchor_keeps_the_pass_unverified(tmp_path, worktree) -> None:
    """No base_sha and no prior checkpoint: nothing to measure against, so nothing to judge
    a regression by — the commit stays, marked unverified, and the stage completes."""
    wt, base = worktree
    eng = _engine(tmp_path, BenchmarkingProject())
    work = _to_optimize(eng, worktree=str(wt), base_sha="")

    sha, outcome = _record_optimize(eng, work, wt, after={"hot": 10.0})

    assert _head(wt) == sha
    (event,) = _gate_events(eng)
    assert event["type"] == "optimize_benchmark_unverified" and event["reason"] == "no_anchor"
    assert _optimize_stage(eng).status.value == "completed"
    assert eng.store.load_task("r1", "t1").last_checkpoint["sha"] == sha


def test_an_unresolvable_anchor_keeps_the_pass_unverified(tmp_path, worktree) -> None:
    wt, _ = worktree
    eng = _engine(tmp_path, BenchmarkingProject())
    work = _to_optimize(eng, worktree=str(wt), base_sha="a" * 40)

    sha, _ = _record_optimize(eng, work, wt, after={"hot": 10.0})

    assert _head(wt) == sha
    (event,) = _gate_events(eng)
    assert event["reason"] == "range_unreadable" and event["status"] == "unverified"
    assert _optimize_stage(eng).status.value == "completed"


def test_an_unreadable_head_is_reported_unverified(tmp_path) -> None:
    wt = tmp_path / "not-a-repo"
    wt.mkdir()
    eng = _engine(tmp_path, BenchmarkingProject())
    work = _to_optimize(eng, worktree=str(wt), base_sha="b" * 40)

    eng.record("r1", make_result(work, structured_output=_optimize_output(),
                                 checkpoint={"tag": "task/r1/t1/optimize/0", "sha": ""}))

    (event,) = _gate_events(eng)
    assert event["reason"] == "head_unresolved" and event["status"] == "unverified"


def test_a_regression_whose_revert_git_refuses_fails_the_stage(tmp_path, worktree) -> None:
    """The not-kept path's safety net, unchanged by the redesign: a regressed commit the
    engine cannot take off HEAD must not ride forward as a green pass."""
    wt, base = worktree
    eng = _engine(tmp_path, BenchmarkingProject())
    work = _to_optimize(eng, worktree=str(wt), base_sha=base)
    sha = _commit(wt, "Optimize the loop", name="bench.json", body=json.dumps({"hot": 500.0}))

    real_reset = Engine._optimize_gate_result

    def lock_then_apply(self, *args, **kwargs):
        # Measurement is done; hold the index just before the gate's REVERT reset.
        if kwargs.get("revert"):
            (wt / ".git" / "index.lock").write_text("")
        return real_reset(self, *args, **kwargs)

    Engine._optimize_gate_result = lock_then_apply  # type: ignore[method-assign]
    try:
        eng.record("r1", make_result(work, structured_output=_optimize_output(),
                                     checkpoint={"tag": "task/r1/t1/optimize/0", "sha": sha}))
    finally:
        Engine._optimize_gate_result = real_reset  # type: ignore[method-assign]
        (wt / ".git" / "index.lock").unlink(missing_ok=True)

    assert _head(wt) == sha
    (event,) = _gate_events(eng)
    assert event["type"] == "optimize_benchmark_regressed" and event["reverted"] is False
    assert f"HEAD is still {sha[:12]}" in event["revert_unconfirmed"]
    stage = _optimize_stage(eng)
    assert stage.status.value == "failed"
    assert "could not be removed from the worktree" in (stage.error or "")

    note = render_completion_note(eng.store.load_task("r1", "t1"))
    assert "NOT KEPT and NOT REVERTED" in note
    assert "REVERTED — it measured slower" not in note
    assert "could not confirm the commit was removed" in note


def test_a_measurement_reset_git_refuses_keeps_the_pass_when_head_is_intact(
    tmp_path, worktree
) -> None:
    """git declined to move the tree to the anchor (a held index lock), so nothing was
    measured — and the commit is confirmed still checked out, so it is kept unverified."""
    wt, base = worktree
    eng = _engine(tmp_path, BenchmarkingProject())
    work = _to_optimize(eng, worktree=str(wt), base_sha=base)
    sha = _commit(wt, "Optimize the loop", name="bench.json", body=json.dumps({"hot": 1.0}))
    (wt / ".git" / "index.lock").write_text("")  # another git process holds the index

    eng.record("r1", make_result(work, structured_output=_optimize_output(),
                                 checkpoint={"tag": "task/r1/t1/optimize/0", "sha": sha}))

    assert _head(wt) == sha
    (event,) = _gate_events(eng)
    assert event["reason"] == "anchor_checkout_failed" and event["status"] == "unverified"
    assert "head_unconfirmed" not in event
    assert _optimize_stage(eng).status.value == "completed"


def test_a_failed_measurement_reset_that_moved_head_fails_the_stage(
    tmp_path, worktree, monkeypatch
) -> None:
    """The keep-side twin of the unconfirmed revert: if the tree is NOT at the stage's
    commit after a failed reset and cannot be put back, "kept" would be a false verdict."""
    import orchestrator.engine as engine_mod

    wt, base = worktree
    eng = _engine(tmp_path, BenchmarkingProject())
    work = _to_optimize(eng, worktree=str(wt), base_sha=base)
    sha = _commit(wt, "Optimize the loop", name="bench.json", body=json.dumps({"hot": 1.0}))
    real_run_git = engine_mod.run_git

    def broken_reset(cwd, *args, **kwargs):
        if args[:2] == ("reset", "--hard"):
            # Move HEAD off the commit, then report failure — a reset that half-happened.
            real_run_git(cwd, "reset", "--hard", base)
            return subprocess.CompletedProcess(args, 1, "", "simulated failure")
        return real_run_git(cwd, *args, **kwargs)

    monkeypatch.setattr(engine_mod, "run_git", broken_reset)
    eng.record("r1", make_result(work, structured_output=_optimize_output(),
                                 checkpoint={"tag": "task/r1/t1/optimize/0", "sha": sha}))

    (event,) = _gate_events(eng)
    assert event["reason"] == "anchor_checkout_failed"
    assert "stage commit" in event["head_unconfirmed"]
    stage = _optimize_stage(eng)
    assert stage.status.value == "failed"
    assert "could not be restored" in (stage.error or "")


# --- #665: a benchmark that cannot reach the commit is not run -----------------------------


class SequencedProject(BenchmarkingProject):
    """A benchmark whose Nth run prints the Nth scripted output, whatever is checked out, so a
    test can make two measurements of the same commit disagree. ``runs()`` counts the runs."""

    def __init__(self, tmp_path, outputs: list[object], *, bench_paths: object = None) -> None:
        super().__init__()
        self._log = tmp_path / "bench-runs.log"
        script = tmp_path / "bench-outputs.json"
        script.write_text(json.dumps(
            [o if isinstance(o, str) else json.dumps(o) for o in outputs]))
        self.benchmark_argv = [sys.executable, "-c", (
            "import json,pathlib,sys;"
            f"log=pathlib.Path({str(self._log)!r});"
            "n=len(log.read_text()) if log.exists() else 0;"
            "log.write_text('x'*(n+1));"
            f"out=json.loads(pathlib.Path({str(script)!r}).read_text())[n];"
            "sys.exit(3) if out=='CRASH' else print(out)"
        )]
        if bench_paths is not None:
            self.bench_paths = bench_paths

    def runs(self) -> int:
        return len(self._log.read_text()) if self._log.exists() else 0


_SLOWER = [{"hot": 100.0}, {"hot": 130.0}]  # one before/after pair


def _commit_files(wt, names: list[str], message: str = "Optimize the loop") -> str:
    for name in names:
        (wt / name).parent.mkdir(parents=True, exist_ok=True)
        (wt / name).write_text("x")
    _git(wt, "add", ".")
    _git(wt, "commit", "-qm", message)
    return _head(wt)


def _record_commit(eng: Engine, work, sha: str) -> None:
    eng.record("r1", make_result(work, structured_output=_optimize_output(),
                                 checkpoint={"tag": "task/r1/t1/optimize/0", "sha": sha}))


def _run_gate(tmp_path, worktree, project, names: list[str]):
    """Drive one OPTIMIZE commit touching ``names`` through the gate."""
    wt, base = worktree
    eng = _engine(tmp_path, project)
    work = _to_optimize(eng, worktree=str(wt), base_sha=base)
    sha = _commit_files(wt, names)
    _record_commit(eng, work, sha)
    (event,) = _gate_events(eng)
    return eng, sha, event


def test_a_commit_the_benchmark_cannot_reach_is_kept_unmeasured(tmp_path, worktree) -> None:
    wt, base = worktree
    project = SequencedProject(tmp_path, _SLOWER * 2, bench_paths=("src/taker",))

    eng, sha, event = _run_gate(tmp_path, worktree, project, ["tools/report.py"])

    assert project.runs() == 0  # it would have measured slower, and it was never started
    assert _head(wt) == sha
    assert event["type"] == "optimize_benchmark_skipped" and event["level"] == "info"
    assert (event["status"], event["reason"]) == ("skipped", "bench_unreachable")
    assert "src/taker" in event["detail"] and event["bench_paths"] == ["src/taker"]
    assert event["changed_files"] == ["tools/report.py"] and event["changed_files_count"] == 1
    assert event["reverted"] is False and (event["anchor"], event["head"]) == (base, sha)
    task = eng.store.load_task("r1", "t1")
    assert task.last_checkpoint["sha"] == sha and "optimize_reverted" not in task.context
    note = render_completion_note(task)
    assert "Speed pass kept, not measured" in note and "committed nothing" not in note


def test_only_the_optimize_commits_own_files_decide_reachability(tmp_path, worktree) -> None:
    """The task's earlier commits touched the benchmarked path; this pass did not."""
    wt, base = worktree
    project = SequencedProject(tmp_path, _SLOWER * 2, bench_paths=("src/taker",))
    eng = _engine(tmp_path, project)
    work = _to_optimize(eng, worktree=str(wt), base_sha=base)
    implemented = _commit_files(wt, ["src/taker/book.py"], "Implement")
    eng.store.update_task("r1", "t1", lambda t: setattr(
        t, "last_checkpoint", {"tag": "task/r1/t1/implement/0", "sha": implemented}))
    sha = _commit_files(wt, ["tools/report.py"])

    _record_commit(eng, work, sha)

    (event,) = _gate_events(eng)
    assert event["reason"] == "bench_unreachable" and project.runs() == 0


class _RaisingPaths(SequencedProject):
    @property
    def bench_paths(self):
        raise RuntimeError("broken declaration")


@pytest.mark.parametrize(
    "declared", [None, "src/taker", [], ["src/taker", ""], ["src/taker", 3]],
)
def test_an_undeclared_or_malformed_bench_paths_still_measures(
    tmp_path, worktree, declared
) -> None:
    project = SequencedProject(tmp_path, _SLOWER * 2, bench_paths=declared)
    _, _, event = _run_gate(tmp_path, worktree, project, ["tools/report.py"])
    assert event["type"] == "optimize_benchmark_regressed" and project.runs() == 4


def test_a_bench_paths_property_that_raises_still_measures(tmp_path, worktree) -> None:
    project = _RaisingPaths(tmp_path, _SLOWER * 2)
    _, _, event = _run_gate(tmp_path, worktree, project, ["tools/report.py"])
    assert event["type"] == "optimize_benchmark_regressed" and project.runs() == 4


def test_an_unreadable_file_list_still_measures_and_says_so(
    tmp_path, worktree, monkeypatch
) -> None:
    monkeypatch.setattr(engine_module, "committed_files", lambda *a: None)
    project = SequencedProject(tmp_path, _SLOWER * 2, bench_paths=("src/taker",))

    eng, _, event = _run_gate(tmp_path, worktree, project, ["tools/report.py"])

    assert event["type"] == "optimize_benchmark_regressed" and event["reverted"] is True
    assert "reverted_files" not in event and "could not list" in event["reverted_files_error"]
    task = eng.store.load_task("r1", "t1")
    assert "could not be read" in task.context["optimize_reverted"]
    assert "reverted files: unknown" in render_completion_note(task)


def test_committed_files_is_none_when_git_cannot_answer(worktree, monkeypatch) -> None:
    wt, base = worktree
    assert test_selection.committed_files(str(wt), base, "f" * 40) is None
    for error in (OSError("gone"), subprocess.TimeoutExpired("git", 1),
                  UnicodeDecodeError("utf-8", b"x", 0, 1, "bad")):
        def broken(*args, error=error):
            raise error
        monkeypatch.setattr(test_selection, "run_git", broken)
        assert test_selection.committed_files(str(wt), base, base) is None


def test_a_module_moved_out_of_the_benchmarked_path_is_measured(tmp_path, worktree) -> None:
    """Rename detection would list only ``tools/book.py`` and wrongly skip."""
    wt, _ = worktree
    (wt / "src/taker").mkdir(parents=True)
    (wt / "tools").mkdir()
    base = _commit(wt, "a module", name="src/taker/book.py", body="line\n" * 50)
    project = SequencedProject(tmp_path, [{"hot": 1.0}] * 2, bench_paths=("src/taker",))
    eng = _engine(tmp_path, project)
    work = _to_optimize(eng, worktree=str(wt), base_sha=base)
    _git(wt, "mv", "src/taker/book.py", "tools/book.py")
    _git(wt, "commit", "-qm", "move it")

    _record_commit(eng, work, _head(wt))

    (event,) = _gate_events(eng)
    assert event["type"] == "optimize_benchmark_verified" and project.runs() == 2


def test_a_non_ascii_path_under_the_benchmarked_path_is_measured(tmp_path, worktree) -> None:
    """Git quotes such a name without ``-z``, and the quoted form matches no declared path."""
    project = SequencedProject(tmp_path, [{"hot": 1.0}] * 2, bench_paths=("src/taker",))
    _, _, event = _run_gate(tmp_path, worktree, project, ["src/taker/caf\u00e9.py"])
    assert event["type"] == "optimize_benchmark_verified" and project.runs() == 2


# --- #665: a slower reading is measured again before it reverts anything --------------------


def test_a_regression_confirmed_by_the_re_run_reverts_and_names_the_metric(
    tmp_path, worktree
) -> None:
    wt, base = worktree

    class Tolerant(SequencedProject):
        benchmark_tolerance = 0.25

    def reading(feed: float) -> dict:
        return {"feed_books": {"value": feed, "unit": "us"}, "steady": 5.0}

    project = Tolerant(
        tmp_path, [reading(9.1), reading(11.8), reading(9.0), reading(12.0)],
        bench_paths=("src/taker",))

    eng, sha, event = _run_gate(
        tmp_path, worktree, project, ["src/taker/feed.py", "src/taker/guard.py"])

    assert project.runs() == 4 and _head(wt) == base
    assert event["type"] == "optimize_benchmark_regressed" and event["reverted"] is True
    (metric,) = event["regressed_metrics"]
    assert metric["name"] == "feed_books" and metric["tolerance"] == 0.25
    assert (metric["before"], metric["after"]) == (9.1, 11.8)
    assert metric["ratio"] == pytest.approx(11.8 / 9.1)
    assert (metric["rerun_before"], metric["rerun_after"]) == (9.0, 12.0)
    # Both measurements are in the one event.
    assert event["metrics"][0]["after"] == 11.8
    assert event["rerun"]["reason"] == "regressed"
    assert event["rerun"]["metrics"][0]["after"] == 12.0
    assert len(event["legs"]) == len(event["rerun"]["legs"]) == 2
    assert event["reverted_files"] == ["src/taker/feed.py", "src/taker/guard.py"]
    assert event["reverted_files_count"] == 2 and event["reverted_files_truncated"] is False

    task = eng.store.load_task("r1", "t1")
    note = task.context["optimize_reverted"]
    assert ("metric slower: `feed_books` 9.1 -> 11.8 us (1.297x, tolerance 1.25x; "
            "re-run 9 -> 12 us, 1.333x)") in note
    assert "steady" not in note
    assert "2 file(s): src/taker/feed.py, src/taker/guard.py" in note
    assert f"git diff {base[:12]} {sha[:12]}" in note
    completion = render_completion_note(task)
    assert "re-run: feed_books: 9.0 us -> 12.0 us" in completion
    assert "reverted files: `src/taker/feed.py`, `src/taker/guard.py`" in completion


@pytest.mark.parametrize(
    ("second_pair", "rerun_reason", "said"),
    [
        ([{"hot": 100.0, "b": 1.0}, {"hot": 101.0, "b": 1.0}], "no_regression",
         "did not measure it slower"),
        # A different metric tripping each time is noise, not a confirmation.
        ([{"hot": 100.0, "b": 1.0}, {"hot": 100.0, "b": 2.0}], "regressed",
         "slower on a different metric (`b`)"),
        ([{"x": 1.0}, {"y": 1.0}], "no_metrics_compared", "no comparable metric"),
        ([{"hot": 100.0}, "CRASH"], "benchmark_red", "non-zero on the after run"),
        ([{"hot": 100.0}, "not json"], "unreadable_output", "not JSON"),
    ],
)
def test_a_regression_the_re_run_does_not_confirm_keeps_the_commit_unverified(
    tmp_path, worktree, second_pair, rerun_reason, said
) -> None:
    wt, _ = worktree
    first_pair = [{"hot": 100.0, "b": 1.0}, {"hot": 130.0, "b": 1.0}]
    project = SequencedProject(tmp_path, first_pair + second_pair)

    eng, sha, event = _run_gate(tmp_path, worktree, project, ["hot.py"])

    assert project.runs() == 4 and _head(wt) == sha
    assert event["type"] == "optimize_benchmark_unverified" and event["level"] == "warning"
    assert (event["status"], event["reason"]) == ("unverified", "regression_not_confirmed")
    assert event["reverted"] is False and "reverted_files" not in event
    assert "`hot` measured slower once" in event["detail"] and said in event["detail"]
    assert event["metrics"][1]["after"] == 130.0  # the first pair (rows are sorted by name)
    assert event["rerun"]["reason"] == rerun_reason and len(event["rerun"]["legs"]) == 2
    task = eng.store.load_task("r1", "t1")
    assert task.last_checkpoint["sha"] == sha and "optimize_reverted" not in task.context
    note = render_completion_note(task)
    assert "kept UNVERIFIED — it measured slower once" in note and "REVERTED" not in note


def test_only_a_regression_pays_for_a_second_measurement(tmp_path, worktree) -> None:
    project = SequencedProject(tmp_path, [{"hot": 100.0}, "CRASH"])
    _, _, event = _run_gate(tmp_path, worktree, project, ["hot.py"])
    assert event["type"] == "optimize_benchmark_failed" and project.runs() == 2
    assert "rerun" not in event and event["reverted_files"] == ["hot.py"]


def _refuse_second_reset(monkeypatch, target: str) -> None:
    """Fail the second ``git reset --hard <target>``, i.e. the one the re-run makes."""
    real_run_git = engine_module.run_git
    seen: list[int] = []

    def run(cwd, *args, **kwargs):
        if args == ("reset", "--hard", target):
            seen.append(1)
            if len(seen) == 2:
                return subprocess.CompletedProcess(args, 1, "", "refused")
        return real_run_git(cwd, *args, **kwargs)

    monkeypatch.setattr(engine_module, "run_git", run)


def test_a_re_run_that_cannot_reach_the_anchor_keeps_the_commit(
    tmp_path, worktree, monkeypatch
) -> None:
    wt, base = worktree
    _refuse_second_reset(monkeypatch, base)
    project = SequencedProject(tmp_path, _SLOWER * 2)

    eng, sha, event = _run_gate(tmp_path, worktree, project, ["hot.py"])

    assert project.runs() == 2 and _head(wt) == sha
    assert event["reason"] == "regression_not_confirmed"
    assert event["rerun"]["reason"] == "anchor_checkout_failed"
    assert "refused" in event["detail"] and "head_unconfirmed" not in event
    assert eng.store.load_task("r1", "t1").last_checkpoint["sha"] == sha


def test_a_re_run_that_cannot_restore_the_commit_reports_it_gone(
    tmp_path, worktree, monkeypatch
) -> None:
    wt, base = worktree
    eng = _engine(tmp_path, SequencedProject(tmp_path, _SLOWER * 2))
    work = _to_optimize(eng, worktree=str(wt), base_sha=base)
    sha = _commit_files(wt, ["hot.py"])
    _refuse_second_reset(monkeypatch, sha)

    _record_commit(eng, work, sha)

    (event,) = _gate_events(eng)
    assert _head(wt) == base
    assert event["type"] == "optimize_benchmark_failed"
    assert event["reason"] == "head_restore_failed" and event["reverted"] is True
    assert event["reverted_files"] == ["hot.py"]
    assert event["metrics"][0]["after"] == 130.0  # the first reading is still on record
    task = eng.store.load_task("r1", "t1")
    assert task.last_checkpoint is None
    assert "git could not restore" in task.context["optimize_reverted"]


def test_a_long_revert_note_counts_what_it_leaves_out(tmp_path, worktree) -> None:
    """The fold cuts a string at ``_MAX_STR`` mid-sentence, so the note has to bound itself."""
    names = [f"src/{'d' * 60}/module_{i:03}.py" for i in range(130)]
    slow = {f"metric_{i:02}_{'m' * 300}": 130.0 for i in range(20)}
    fast = dict.fromkeys(slow, 100.0)
    project = SequencedProject(tmp_path, [fast, slow, fast, slow])

    eng, _, event = _run_gate(tmp_path, worktree, project, names)

    assert len(event["reverted_files"]) == 100 and event["reverted_files_count"] == 130
    assert event["reverted_files_truncated"] is True
    note = eng.store.load_task("r1", "t1").context["optimize_reverted"]
    assert len(note) < _MAX_STR and "[truncated]" not in note
    shown = note.count("module_")
    assert 0 < shown < 130 and f"and {130 - shown} more" in note
    assert "git diff" in note and "not on this branch" in note


def test_a_confirmed_regression_must_be_the_same_judged_metric() -> None:
    slow_a = _verdict({"a": 100.0, "b": 100.0}, {"a": 130.0, "b": 100.0})
    slow_b = _verdict({"a": 100.0, "b": 100.0}, {"a": 100.0, "b": 130.0})
    both = _verdict({"a": 100.0, "b": 100.0}, {"a": 140.0, "b": 130.0})
    assert confirmed_regressions(slow_a, slow_b) == []
    assert [r["name"] for r in confirmed_regressions(slow_a, both)] == ["a"]
    unjudged = _verdict({"a": (100.0, "ms")}, {"a": (130.0, "s")})
    assert confirmed_regressions(slow_a, unjudged) == []


def test_a_regression_line_states_the_limit_in_the_metrics_own_direction() -> None:
    tps = _verdict({"tps": (100.0, "ops/s", False)}, {"tps": (50.0, "ops/s", False)})
    (row,) = confirmed_regressions(tps, tps)
    assert format_regression(row) == (
        "`tps` 100 -> 50 ops/s (0.5x, tolerance 0.95x, higher is better; "
        "re-run 100 -> 50 ops/s, 0.5x)")


@pytest.mark.parametrize("before", [0.0, -2.0])
def test_a_baseline_without_a_ratio_says_so(before) -> None:
    verdict = _verdict({"hot": before}, {"hot": 3.0})
    (row,) = confirmed_regressions(verdict, verdict)
    assert row["ratio"] is None and row["rerun_ratio"] is None
    assert "no ratio from this baseline" in format_regression(row)


# --- #665 / #586: REVIEW looks at what went with the reverted commit ------------------------


def test_review_is_told_to_read_the_reverted_commit(tmp_path, worktree) -> None:
    wt, base = worktree
    eng = _engine(tmp_path, BenchmarkingProject())
    work = _to_optimize(eng, worktree=str(wt), base_sha=base)
    sha, _ = _record_optimize(eng, work, wt, after={"hot": 130.0})

    heading = "## The engine reverted an OPTIMIZE commit"
    while (work := eng.next_work("r1", "t1")).stage is not Stage.REVIEW:
        assert heading not in work.prompt
        _record_no_claim(eng, work)

    assert heading in work.prompt and f"git diff {base[:12]} {sha[:12]}" in work.prompt
