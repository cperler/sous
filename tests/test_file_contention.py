"""Serialize tasks whose approved SCOPE names the same load-bearing file (#377).

`batch-plan`/`dispatchable` fanned tasks out on DAG readiness alone, so two tasks that
both rewrite a schema module were dispatched in parallel and only met at merge — where
git either conflicts noisily or auto-merges into a runtime break (#370's `ff-v1-b3b`:
five branches each claiming "the next" SCHEMA_VERSION, a 2-tuple→3-tuple return change
auto-merging cleanly against new 2-value call sites, a CLI subcommand registered twice).

These tests pin both halves: the PURE normalization/planning rules (no clock, no I/O),
and the engine gate that holds a waiter out of the dispatchable set, releases it when the
blocker goes terminal — completed OR failed — and stays quiet across ticks.
"""

from __future__ import annotations

import threading
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta

import pytest

from adapters.project.selfhost.config import SelfHostConfig
from orchestrator.alerting import NOTIFY_TASK_STALE
from orchestrator.cost_ledger import CostLedger
from orchestrator.driver_log import DriverLog
from orchestrator.engine import Engine, _healthy_file_waits
from orchestrator.file_contention import (
    MAX_CLAIMS,
    MAX_PATH_LEN,
    ClaimEntry,
    infer_claims_from_text,
    normalize_claims,
    normalize_parallel_safe_globs,
    plan_deferrals,
    relax_claims,
    summarize_contention,
)
from orchestrator.scheduler import Scheduler
from orchestrator.schemas.enums import ExecutionLane, ResultStatus, Stage, TaskState
from orchestrator.status_store import StatusStore
from tests.conftest import make_result


def _engine(tmp_path, project) -> Engine:
    return Engine(StatusStore(tmp_path), CostLedger(tmp_path / "c.jsonl"), project)


def _drive_to_scope(
    eng: Engine, run: str, task: str, files: list[str | dict[str, str]] | None
) -> None:
    """Run INTAKE + SCOPE for a task, declaring ``files`` (None = no declaration).

    An entry may be a bare path (a REWRITE) or ``{"path": ..., "mode": ...}`` (#426),
    exactly as a real SCOPE result may return it."""
    for stage in (Stage.INTAKE, Stage.SCOPE):
        work = eng.next_work(run, task)
        assert work is not None and work.stage is stage
        output = None
        if stage is Stage.SCOPE:
            output = {"feasible": True, "plan": ["do it"]}
            if files is not None:
                output["files"] = files
        eng.record(run, make_result(work, structured_output=output))


# --- pure: normalization ------------------------------------------------------


def test_claims_are_repo_relative_deduped_and_order_preserving() -> None:
    claims, modes, notices = normalize_claims(
        ["orchestrator/engine.py", "./orchestrator/engine.py", "a/../b.py", " c.py "]
    )
    assert claims == ("orchestrator/engine.py", "b.py", "c.py")
    # A bare string is a REWRITE, so nothing non-default is stored (#426).
    assert modes == {}
    assert notices == []


def test_unusable_paths_are_dropped_with_a_notice_never_silently() -> None:
    # A path the engine cannot use must not read as "this task touches nothing" — that
    # reading is what lets the task fan out into the collision the gate exists to prevent.
    claims, modes, notices = normalize_claims(
        ["/etc/passwd", "../outside.py", "", 7, ".", "ok.py"]
    )
    assert claims == ("ok.py",)
    assert modes == {}
    assert [n["reason"] for n in notices] == [
        "absolute_path", "escapes_repo_root", "empty", "not_a_string", "escapes_repo_root",
    ]


def test_a_malformed_declaration_yields_no_claims_and_one_notice() -> None:
    # Total, never an exception into record(): a model can return anything here.
    for raw in ("engine.py", {"a": 1}, 5):
        claims, modes, notices = normalize_claims(raw)
        assert claims == ()
        assert modes == {}
        assert [n["reason"] for n in notices] == ["not_a_list"]
    assert normalize_claims(None) == ((), {}, [])


def test_an_over_long_path_is_dropped_not_truncated() -> None:
    # Truncating would produce a DIFFERENT path that silently matches its own prefix.
    long_path = "a/" + "b" * MAX_PATH_LEN
    claims, _modes, notices = normalize_claims([long_path, "fine.py"])
    assert claims == ("fine.py",)
    assert notices[0]["reason"] == "too_long"


def test_claim_count_is_capped_and_says_how_much_it_dropped() -> None:
    claims, _modes, notices = normalize_claims([f"f{i}.py" for i in range(MAX_CLAIMS + 3)])
    assert len(claims) == MAX_CLAIMS
    assert notices[0]["reason"] == "claim_cap"
    assert notices[0]["dropped"] == 3


# --- pure: normalization of the declared edit MODE (#426) ---------------------


def test_an_object_entry_declares_the_edit_mode() -> None:
    claims, modes, notices = normalize_claims([
        {"path": "tests/test_x.py", "mode": "append"},
        {"path": "./schema.py", "mode": "rewrite"},
        "cli.py",
    ])
    assert claims == ("tests/test_x.py", "schema.py", "cli.py")
    # ONLY the non-default entry is stored: an absent key means rewrite everywhere
    # downstream, so a pre-#426 doc gates exactly as it did before.
    assert modes == {"tests/test_x.py": "append"}
    assert notices == []


def test_an_unknown_mode_keeps_the_path_at_rewrite_and_notices_it() -> None:
    # A bad path is dropped (there is nothing to serialize on), but a bad MODE sits on a
    # perfectly good path — dropping the claim would UN-serialize a real edit surface,
    # the one direction this gate must never fail in.
    claims, modes, notices = normalize_claims([{"path": "schema.py", "mode": "yolo"}])
    assert claims == ("schema.py",)
    assert modes == {}
    assert [n["reason"] for n in notices] == ["unknown_mode"]


def test_a_malformed_object_entry_is_dropped_with_a_notice() -> None:
    claims, modes, notices = normalize_claims([{"mode": "append"}, {"path": "/etc/passwd"}])
    assert claims == ()
    assert modes == {}
    assert [n["reason"] for n in notices] == ["not_a_string", "absolute_path"]


def test_the_stricter_mode_wins_when_one_path_is_declared_twice() -> None:
    # A task that both appends to and rewrites a file is a task that REWRITES it.
    claims, modes, _ = normalize_claims([
        {"path": "shared.py", "mode": "append"},
        {"path": "shared.py", "mode": "rewrite"},
    ])
    assert claims == ("shared.py",)
    assert modes == {}
    # ... and in the other order, so the result does not depend on declaration order.
    _, modes_reversed, _ = normalize_claims([
        {"path": "shared.py", "mode": "rewrite"},
        {"path": "shared.py", "mode": "append"},
    ])
    assert modes_reversed == {}


def test_a_mode_is_not_kept_for_a_path_the_cap_dropped() -> None:
    over = [{"path": f"f{i}.py", "mode": "append"} for i in range(MAX_CLAIMS + 2)]
    claims, modes, _ = normalize_claims(over)
    assert len(claims) == MAX_CLAIMS
    assert set(modes) == set(claims)


# --- pure: the deferral plan --------------------------------------------------


def test_a_waiter_defers_to_a_holder_and_names_the_contended_paths() -> None:
    plan = plan_deferrals([
        ClaimEntry("t1", ("schema.py", "other.py"), holding=True),
        ClaimEntry("t2", ("schema.py", "mine.py"), holding=False),
    ])
    assert plan.admitted == ()
    assert plan.deferrals["t2"].blocked_by == ("t1",)
    assert plan.deferrals["t2"].paths == ("schema.py",)


def test_disjoint_claims_all_dispatch_together() -> None:
    plan = plan_deferrals([
        ClaimEntry("t1", ("a.py",), holding=False),
        ClaimEntry("t2", ("b.py",), holding=False),
    ])
    assert plan.admitted == ("t1", "t2")
    assert plan.deferrals == {}


def test_simultaneous_waiters_break_the_tie_by_run_order() -> None:
    # Exactly one waiter per contended path is admitted per pass, and the SAME one on
    # every tick — a coin flip here would keep re-picking a different winner and stall.
    entries = [
        ClaimEntry("t1", ("shared.py",), holding=False),
        ClaimEntry("t2", ("shared.py",), holding=False),
        ClaimEntry("t3", ("shared.py",), holding=False),
    ]
    for _ in range(3):
        plan = plan_deferrals(entries)
        assert plan.admitted == ("t1",)
        assert set(plan.deferrals) == {"t2", "t3"}
        assert plan.deferrals["t2"].blocked_by == ("t1",)


def test_a_pass_can_never_defer_everybody() -> None:
    # The no-deadlock property: with no holder, the first waiter in the order always wins,
    # so the wait graph can never close into a cycle.
    entries = [
        ClaimEntry("t1", ("a.py", "b.py"), holding=False),
        ClaimEntry("t2", ("b.py", "c.py"), holding=False),
        ClaimEntry("t3", ("c.py", "a.py"), holding=False),
    ]
    plan = plan_deferrals(entries)
    assert plan.admitted == ("t1",)
    assert set(plan.deferrals) == {"t2", "t3"}


def test_a_blocker_left_out_of_the_entries_releases_its_paths() -> None:
    # Release is by omission: the engine passes only LIVE tasks, so a terminal blocker —
    # completed or failed — stops holding anything and the waiter is admitted.
    plan = plan_deferrals([ClaimEntry("t2", ("schema.py",), holding=False)])
    assert plan.admitted == ("t2",)
    assert plan.deferrals == {}


def test_a_task_that_declared_nothing_neither_defers_nor_blocks() -> None:
    plan = plan_deferrals([
        ClaimEntry("t1", (), holding=True),
        ClaimEntry("t2", (), holding=False),
    ])
    assert plan.admitted == ()
    assert plan.deferrals == {}


# --- pure: the deferral plan under the APPEND/REWRITE rule (#426) -------------


def _appender(task_id: str, *paths: str, holding: bool = False) -> ClaimEntry:
    return ClaimEntry(task_id, paths, holding=holding, append_paths=frozenset(paths))


def test_two_appenders_on_one_path_both_run() -> None:
    # The #426 rule: neither can change a shared constant, a signature or an existing
    # line, so the worst case is a loud textual conflict — not #370's silent auto-merge.
    plan = plan_deferrals([
        _appender("t1", "tests/test_x.py", holding=True),
        _appender("t2", "tests/test_x.py"),
    ])
    assert plan.admitted == ("t2",)
    assert plan.deferrals == {}


def test_two_appenders_racing_from_scratch_both_win_the_same_pass() -> None:
    plan = plan_deferrals([_appender("t1", "docs.md"), _appender("t2", "docs.md")])
    assert plan.admitted == ("t1", "t2")
    assert plan.deferrals == {}


def test_an_appender_is_still_held_by_a_rewriter() -> None:
    plan = plan_deferrals([
        ClaimEntry("t1", ("schema.py",), holding=True),
        _appender("t2", "schema.py"),
    ])
    assert plan.admitted == ()
    assert plan.deferrals["t2"].blocked_by == ("t1",)


def test_a_rewriter_is_still_held_by_an_appender() -> None:
    # The rule is asymmetric but symmetric in DIRECTION: a rewrite serializes against an
    # append-only holder too, because the rewrite is the half that can break the appender.
    plan = plan_deferrals([
        _appender("t1", "schema.py", holding=True),
        ClaimEntry("t2", ("schema.py",), holding=False),
    ])
    assert plan.admitted == ()
    assert plan.deferrals["t2"].blocked_by == ("t1",)


def test_a_rewriter_names_every_appender_holding_the_path() -> None:
    plan = plan_deferrals([
        _appender("t1", "docs.md", holding=True),
        _appender("t2", "docs.md", holding=True),
        ClaimEntry("t3", ("docs.md",), holding=False),
    ])
    assert plan.deferrals["t3"].blocked_by == ("t1", "t2")


def test_rewrite_against_rewrite_is_still_serialized() -> None:
    # The #370 case the gate exists for is untouched by the mode rule.
    plan = plan_deferrals([
        ClaimEntry("t1", ("schema.py",), holding=True),
        ClaimEntry("t2", ("schema.py",), holding=False),
    ])
    assert plan.admitted == ()
    assert set(plan.deferrals) == {"t2"}


def test_an_append_declaration_does_not_relax_the_task_s_other_paths() -> None:
    # Mixed declaration: append on the docs file, rewrite on the engine module.
    holder = ClaimEntry(
        "t1", ("ARCHITECTURE.md", "engine.py"), holding=True,
        append_paths=frozenset({"ARCHITECTURE.md"}),
    )
    waiter = ClaimEntry(
        "t2", ("ARCHITECTURE.md", "engine.py"), holding=False,
        append_paths=frozenset({"ARCHITECTURE.md"}),
    )
    plan = plan_deferrals([holder, waiter])
    # Only the rewritten path contends; the shared docs append does not.
    assert plan.deferrals["t2"].paths == ("engine.py",)


def test_an_all_append_pass_can_never_defer_everybody() -> None:
    # The no-deadlock invariant survives the mode rule, which only ever REMOVES conflicts.
    plan = plan_deferrals([
        _appender("t1", "a.py", "b.py"),
        _appender("t2", "b.py", "c.py"),
        _appender("t3", "c.py", "a.py"),
    ])
    assert plan.admitted == ("t1", "t2", "t3")
    assert plan.deferrals == {}


# --- pure: the deferral-rate readout (#426) -----------------------------------


def test_summarize_contention_counts_the_gate_s_cost() -> None:
    summary = summarize_contention([
        {"type": "file_claim_acquired", "task_id": "t1", "files": ["a.py"]},
        {"type": "stage_dispatched", "task_id": "t1"},
        {"type": "dispatch_deferred_file_contention", "task_id": "t2",
         "files": ["a.py", "docs.md"], "modes": {"a.py": "rewrite", "docs.md": "rewrite"}},
        {"type": "dispatch_deferred_file_contention", "task_id": "t3",
         "files": ["a.py"], "modes": {"a.py": "append"}},
        {"type": "dispatch_deferred_file_contention", "task_id": "t3",
         "files": ["a.py"], "modes": {"a.py": "append"}},
    ])
    assert summary["deferrals"] == 3
    assert summary["tasks_deferred"] == 2  # t3 deferred twice
    assert summary["claims"] == 1
    assert summary["paths"] == {"a.py": 3, "docs.md": 1}  # most-contended first
    assert list(summary["paths"]) == ["a.py", "docs.md"]
    # The deferrals the mode rule deliberately KEEPS: an appender held by a rewriter.
    assert summary["append_waiter_deferrals"] == 2
    assert summary["mode_unknown_deferrals"] == 0


def test_a_pre_426_deferral_counts_as_unknown_not_as_a_rewrite() -> None:
    # Absence is not the same fact as an explicit value: an old log must read as "no data",
    # never as a confident zero (the dispatch-continuity discipline).
    summary = summarize_contention([
        {"type": "dispatch_deferred_file_contention", "task_id": "t2", "files": ["a.py"]},
    ])
    assert summary["deferrals"] == 1
    assert summary["append_waiter_deferrals"] == 0
    assert summary["mode_unknown_deferrals"] == 1


def test_summarize_contention_is_total_over_a_malformed_event() -> None:
    # It folds production logs; a truncated or hand-edited line must not raise.
    summary = summarize_contention([
        {"type": "dispatch_deferred_file_contention"},
        {"type": "dispatch_deferred_file_contention", "task_id": "t2", "files": "a.py",
         "modes": "nope"},
    ])
    assert summary["deferrals"] == 2
    assert summary["paths"] == {}  # a bare string is not a path list
    assert summary["mode_unknown_deferrals"] == 2  # neither event can answer the question


def test_a_quiet_run_summarizes_to_zeroes() -> None:
    assert summarize_contention([]) == {
        "deferrals": 0, "tasks_deferred": 0, "claims": 0, "paths": {},
        "append_waiter_deferrals": 0, "mode_unknown_deferrals": 0,
        "relaxed_claims": 0, "relaxed_paths": {},
    }


# --- the fold: SCOPE's declaration lands on the task doc ----------------------


def test_scope_files_fold_onto_the_task_document(tmp_path, project) -> None:
    eng = _engine(tmp_path, project)
    eng.create_run("r1", ExecutionLane.FULL)
    eng.add_task("r1", "t1")
    _drive_to_scope(eng, "r1", "t1", ["orchestrator/engine.py", "./orchestrator/engine.py"])

    task = eng.store.load_task("r1", "t1")
    assert task.scope_files == ["orchestrator/engine.py"]
    # NOT the context plane: a context key can be evicted by the whole-context ceiling,
    # and an evicted claim would silently un-serialize the run.
    assert "files" not in task.context


def test_a_dropped_claim_is_evented_rather_than_silently_ignored(tmp_path, project) -> None:
    eng = _engine(tmp_path, project)
    eng.create_run("r1", ExecutionLane.FULL)
    eng.add_task("r1", "t1")
    _drive_to_scope(eng, "r1", "t1", ["/etc/passwd", "kept.py"])

    assert eng.store.load_task("r1", "t1").scope_files == ["kept.py"]
    dropped = [e for e in eng.store.read_events("r1") if e["type"] == "scope_file_claim_dropped"]
    assert len(dropped) == 1
    assert dropped[0]["reason"] == "absolute_path"
    assert dropped[0]["stage"] == "scope"


def test_a_scope_without_files_leaves_the_claim_empty(tmp_path, project) -> None:
    # Pre-#377 runs and lanes whose SCOPE declares nothing must keep fanning out.
    eng = _engine(tmp_path, project)
    eng.create_run("r1", ExecutionLane.FULL)
    eng.add_task("r1", "t1")
    _drive_to_scope(eng, "r1", "t1", None)
    assert eng.store.load_task("r1", "t1").scope_files == []


# --- the gate inside dispatchable --------------------------------------------


def _two_scoped_tasks(tmp_path, project, files_a, files_b, **run_kwargs) -> Engine:
    eng = _engine(tmp_path, project)
    eng.create_run("r1", ExecutionLane.FULL, **run_kwargs)
    eng.add_task("r1", "t1")
    eng.add_task("r1", "t2")
    _drive_to_scope(eng, "r1", "t1", files_a)
    _drive_to_scope(eng, "r1", "t2", files_b)
    return eng


def test_colliding_tasks_are_serialized_not_fanned_out(tmp_path, project) -> None:
    eng = _two_scoped_tasks(tmp_path, project, ["schema.py"], ["schema.py", "cli.py"])

    assert eng.dispatchable("r1") == ["t1"]  # t2 waits rather than racing t1 to the file
    # ... and stays waiting while t1 is in flight on its own stage.
    eng.next_work("r1", "t1")
    assert eng.dispatchable("r1") == []
    assert eng.store.load_task("r1", "t2").file_contention_deferred_on == ["t1"]
    assert eng.store.load_task("r1", "t1").file_claim_acquired_at is not None


def test_disjoint_declarations_still_run_in_parallel(tmp_path, project) -> None:
    eng = _two_scoped_tasks(tmp_path, project, ["a.py"], ["b.py"])
    assert eng.dispatchable("r1") == ["t1", "t2"]


def test_two_append_declaring_tasks_fan_out_through_the_real_gate(tmp_path, project) -> None:
    # End to end (#426): SCOPE declares the mode, the fold persists it, and the gate lets
    # both run. This is the batch-0829 case — two tasks each adding a section to
    # ARCHITECTURE.md — that #377 serialized for nothing.
    eng = _two_scoped_tasks(
        tmp_path, project,
        [{"path": "ARCHITECTURE.md", "mode": "append"}],
        [{"path": "ARCHITECTURE.md", "mode": "append"}],
    )
    assert eng.store.load_task("r1", "t1").scope_file_modes == {"ARCHITECTURE.md": "append"}
    assert eng.dispatchable("r1") == ["t1", "t2"]
    assert eng.store.load_task("r1", "t2").file_contention_deferred_on == []
    # Both hold the path, and the receipt records the mode that let them.
    acquired = [e for e in eng.store.read_events("r1") if e["type"] == "file_claim_acquired"]
    assert {e["task_id"] for e in acquired} == {"t1", "t2"}
    assert acquired[0]["modes"] == {"ARCHITECTURE.md": "append"}


def test_an_append_declarer_is_still_serialized_behind_a_rewriter(tmp_path, project) -> None:
    eng = _two_scoped_tasks(
        tmp_path, project,
        ["ARCHITECTURE.md"],  # a bare string is a REWRITE
        [{"path": "ARCHITECTURE.md", "mode": "append"}],
    )
    assert eng.dispatchable("r1") == ["t1"]
    deferred = [
        e for e in eng.store.read_events("r1")
        if e["type"] == "dispatch_deferred_file_contention"
    ]
    # The waiter's own mode rides on the event, so the audit can tell this deferral (kept
    # on purpose) apart from an append-vs-append one (which no longer happens at all).
    assert deferred[0]["modes"] == {"ARCHITECTURE.md": "append"}
    assert eng.status("r1")["events_audit"]["contention"]["append_waiter_deferrals"] == 1


def test_a_mixed_declaration_serializes_only_the_rewritten_path(tmp_path, project) -> None:
    eng = _two_scoped_tasks(
        tmp_path, project,
        ["engine.py", {"path": "ARCHITECTURE.md", "mode": "append"}],
        ["engine.py", {"path": "ARCHITECTURE.md", "mode": "append"}],
    )
    assert eng.dispatchable("r1") == ["t1"]
    deferred = [
        e for e in eng.store.read_events("r1")
        if e["type"] == "dispatch_deferred_file_contention"
    ]
    assert deferred[0]["files"] == ["engine.py"]  # the docs append did not contend


def test_a_bad_mode_falls_back_to_rewrite_rather_than_un_serializing(tmp_path, project) -> None:
    # The failure direction that matters: a mode the engine cannot parse must gate MORE,
    # not less — and must say so rather than sliding through silently.
    eng = _two_scoped_tasks(
        tmp_path, project,
        [{"path": "schema.py", "mode": "append-ish"}],
        [{"path": "schema.py", "mode": "append"}],
    )
    assert eng.store.load_task("r1", "t1").scope_file_modes == {}
    assert eng.dispatchable("r1") == ["t1"]
    dropped = [e for e in eng.store.read_events("r1") if e["type"] == "scope_file_claim_dropped"]
    assert [e["reason"] for e in dropped] == ["unknown_mode"]


def test_the_contention_readout_answers_what_the_gate_cost(tmp_path, project) -> None:
    # #377 left "how much parallelism is this costing?" to be hand-grepped out of
    # events.jsonl; this is the standing readout that makes it re-judgeable per run.
    eng = _two_scoped_tasks(tmp_path, project, ["schema.py"], ["schema.py"])
    eng.dispatchable("r1")

    contention = eng.status("r1")["events_audit"]["contention"]
    assert contention["deferrals"] == 1
    assert contention["tasks_deferred"] == 1
    assert contention["claims"] == 1
    assert contention["paths"] == {"schema.py": 1}
    assert contention["append_waiter_deferrals"] == 0
    assert contention["mode_unknown_deferrals"] == 0


def test_an_undeclared_task_is_never_gated(tmp_path, project) -> None:
    eng = _two_scoped_tasks(tmp_path, project, ["schema.py"], None)
    assert eng.dispatchable("r1") == ["t1", "t2"]


def test_the_claim_releases_when_the_blocker_completes(tmp_path, project) -> None:
    eng = _two_scoped_tasks(tmp_path, project, ["schema.py"], ["schema.py"])
    assert eng.dispatchable("r1") == ["t1"]

    while (work := eng.next_work("r1", "t1")) is not None:
        eng.record("r1", make_result(work))
    assert eng.store.load_task("r1", "t1").state is TaskState.COMPLETED

    assert eng.dispatchable("r1") == ["t2"]
    assert eng.store.load_task("r1", "t2").file_contention_deferred_on == []


def test_a_failed_blocker_does_not_starve_its_waiter(tmp_path, project) -> None:
    # Release is by TERMINAL state, not by success — otherwise a task that will never
    # finish holds its files for the rest of the run.
    eng = _two_scoped_tasks(tmp_path, project, ["schema.py"], ["schema.py"])
    assert eng.dispatchable("r1") == ["t1"]

    for _ in range(5):
        work = eng.next_work("r1", "t1")
        if work is None:
            break
        eng.record("r1", make_result(work, status=ResultStatus.FAILURE, error="boom"))
    assert eng.store.load_task("r1", "t1").state is TaskState.FAILED

    assert eng.dispatchable("r1") == ["t2"]


def test_a_holder_parked_at_a_human_gate_still_owns_its_files(tmp_path, project) -> None:
    # A parked task is non-terminal and its worktree still holds the edits; letting a
    # waiter past it would be the exact collision the gate exists to prevent.
    eng = _two_scoped_tasks(tmp_path, project, ["schema.py"], ["schema.py"])
    assert eng.dispatchable("r1") == ["t1"]  # t1 acquires
    eng.hold_for_approval("r1", "t1", what="live PR to the product repo")

    assert eng.store.load_task("r1", "t1").state is TaskState.BLOCKED_ON_HUMAN
    assert eng.dispatchable("r1") == []


def test_the_run_setting_off_restores_full_fan_out(tmp_path, project) -> None:
    eng = _two_scoped_tasks(
        tmp_path, project, ["schema.py"], ["schema.py"], serialize_file_contention=False
    )
    assert eng.dispatchable("r1") == ["t1", "t2"]
    # No claim is taken either, so flipping the setting on later starts from a clean slate.
    assert eng.store.load_task("r1", "t1").file_claim_acquired_at is None


def test_the_wait_is_evented_once_not_once_per_tick(tmp_path, project) -> None:
    # dispatchable() runs every scheduler tick; an unconditional emit would write a line
    # per waiting task per tick and bury the timeline the event exists to explain.
    eng = _two_scoped_tasks(tmp_path, project, ["schema.py"], ["schema.py"])
    for _ in range(4):
        eng.dispatchable("r1")

    events = eng.store.read_events("r1")
    deferred = [e for e in events if e["type"] == "dispatch_deferred_file_contention"]
    acquired = [e for e in events if e["type"] == "file_claim_acquired"]
    assert len(deferred) == 1
    assert deferred[0]["task_id"] == "t2"
    assert deferred[0]["blocked_by"] == ["t1"]
    assert deferred[0]["files"] == ["schema.py"]
    assert len(acquired) == 1
    assert acquired[0]["task_id"] == "t1"


def test_status_explains_why_a_waiting_task_is_sitting_still(tmp_path, project) -> None:
    eng = _two_scoped_tasks(tmp_path, project, ["schema.py"], ["schema.py"])
    eng.dispatchable("r1")

    tasks = eng.status("r1")["tasks"]
    assert tasks["t2"]["file_contention"] == {
        "blocked_by": ["t1"], "files": ["schema.py"], "modes": {"schema.py": "rewrite"},
    }
    assert tasks["t1"]["file_claim"]["files"] == ["schema.py"]


# --- the same gate at next_work, for direct per-task callers ------------------
#
# `orchestrator next --task <id>` (and the per-task interactive supervisor over it) never
# calls dispatchable(), so a gate enforced only in the eligibility predicate would be
# silently absent from a real, supported lane. next_work is self-safe for the same reason
# its terminal and BLOCKED_ON_HUMAN guards are.


def test_next_work_defers_a_collision_it_was_asked_for_directly(tmp_path, project) -> None:
    eng = _two_scoped_tasks(tmp_path, project, ["schema.py"], ["schema.py", "cli.py"])

    # Deliberately NOT routed through dispatchable() — this is the direct CLI path.
    first = eng.next_work("r1", "t1")
    assert first is not None and first.stage is Stage.IMPLEMENT
    assert eng.next_work("r1", "t2") is None  # would have raced t1 to schema.py

    t2 = eng.store.load_task("r1", "t2")
    assert t2.file_claim_acquired_at is None  # refused, so it took no claim
    assert t2.state is not TaskState.BLOCKED_ON_HUMAN  # a wait, not a human gate
    deferred = [
        e for e in eng.store.read_events("r1")
        if e["type"] == "dispatch_deferred_file_contention"
    ]
    assert len(deferred) == 1  # quiet to the caller, never silent in the timeline
    assert deferred[0]["task_id"] == "t2"
    assert deferred[0]["blocked_by"] == ["t1"]
    assert deferred[0]["files"] == ["schema.py"]  # only the CONTENDED path


def test_next_work_acquires_the_claim_when_the_files_are_free(tmp_path, project) -> None:
    # The other half of the backstop: a direct caller must also TAKE the claim, or a
    # later dispatchable() pass would hand the same file to a second task.
    eng = _two_scoped_tasks(tmp_path, project, ["schema.py"], ["schema.py"])

    assert eng.next_work("r1", "t1") is not None
    assert eng.store.load_task("r1", "t1").file_claim_acquired_at is not None
    assert eng.dispatchable("r1") == []  # t2 is held by the claim next_work took


def test_next_work_releases_a_waiter_once_the_blocker_is_terminal(tmp_path, project) -> None:
    eng = _two_scoped_tasks(tmp_path, project, ["schema.py"], ["schema.py"])
    # With no holder yet the FIRST caller to ask wins the file, so t1 must take it before
    # t2 can be a waiter at all.
    first = eng.next_work("r1", "t1")
    assert first is not None
    assert eng.next_work("r1", "t2") is None

    eng.record("r1", make_result(first))
    while (work := eng.next_work("r1", "t1")) is not None:
        eng.record("r1", make_result(work))
    assert eng.store.load_task("r1", "t1").state is TaskState.COMPLETED

    freed = eng.next_work("r1", "t2")
    assert freed is not None and freed.stage is Stage.IMPLEMENT
    assert eng.store.load_task("r1", "t2").file_claim_acquired_at is not None


def test_a_holder_keeps_dispatching_its_own_later_stages(tmp_path, project) -> None:
    # The claim must not gate the task that owns it — otherwise a holder would deadlock
    # against itself at the stage after the one that acquired it.
    eng = _two_scoped_tasks(tmp_path, project, ["schema.py"], ["schema.py"])
    work = eng.next_work("r1", "t1")
    assert work is not None
    eng.record("r1", make_result(work))

    nxt = eng.next_work("r1", "t1")
    assert nxt is not None and nxt.stage is not Stage.IMPLEMENT


def test_next_work_leaves_undeclared_and_disjoint_tasks_alone(tmp_path, project) -> None:
    eng = _two_scoped_tasks(tmp_path, project, ["schema.py"], None)
    assert eng.next_work("r1", "t1") is not None
    assert eng.next_work("r1", "t2") is not None  # declared nothing: never gated

    other = _two_scoped_tasks(tmp_path / "b", project, ["a.py"], ["b.py"])
    assert other.next_work("r1", "t1") is not None
    assert other.next_work("r1", "t2") is not None


def test_next_work_ignores_contention_when_the_run_setting_is_off(tmp_path, project) -> None:
    eng = _two_scoped_tasks(
        tmp_path, project, ["schema.py"], ["schema.py"], serialize_file_contention=False
    )
    assert eng.next_work("r1", "t1") is not None
    assert eng.next_work("r1", "t2") is not None
    assert eng.store.load_task("r1", "t2").file_claim_acquired_at is None


# --- the gate under genuine concurrency ---------------------------------------
# `next_work`'s single-candidate reduction cannot see a rival waiter that has not stamped
# yet, so — unlike `dispatchable`, which decides over the full symmetric set — locking
# only the stamp would let two direct CLI dispatches each self-select as the sole winner.
# The whole read-decide-stamp sequence therefore runs under the run's dispatch lock.


class _BarrierStore(StatusStore):
    """A store whose FIRST dispatch-lock acquisition per instance waits for its rival.

    This pins the interleaving the gate has to survive: both racers are poised at the
    contention decision, having completed every preflight check, before EITHER can take
    the lock. If the live-claim read happened outside the critical section, both reads
    would already have returned "nobody holds this file" by the time the barrier trips.
    """

    def __init__(self, root, barrier: threading.Barrier) -> None:
        super().__init__(root)
        self._barrier = barrier
        self._tripped = False

    @contextmanager
    def with_dispatch_lock(self, run_id: str):
        if not self._tripped:
            self._tripped = True
            self._barrier.wait(timeout=20)
        with super().with_dispatch_lock(run_id):
            yield


def test_two_concurrent_direct_dispatches_cannot_both_claim_the_file(
    tmp_path, project
) -> None:
    _two_scoped_tasks(tmp_path, project, ["schema.py"], ["schema.py"])
    # Separate Engine instances over the same store dir: the `orchestrator next --task t1`
    # / `--task t2` shape, which shares nothing but the files on disk.
    barrier = threading.Barrier(2)
    engines = {
        task_id: Engine(
            _BarrierStore(tmp_path, barrier), CostLedger(tmp_path / "c.jsonl"), project
        )
        for task_id in ("t1", "t2")
    }
    results: dict[str, object] = {}

    def _dispatch(task_id: str) -> None:
        results[task_id] = engines[task_id].next_work("r1", task_id)

    threads = [
        threading.Thread(target=_dispatch, args=(task_id,)) for task_id in ("t1", "t2")
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)
        assert not thread.is_alive()  # the gate must not deadlock on its own lock

    store = StatusStore(tmp_path)
    dispatched = sorted(t for t, work in results.items() if work is not None)
    holders = sorted(
        t for t in ("t1", "t2") if store.load_task("r1", t).file_claim_acquired_at
    )
    assert len(holders) == 1  # only one racer may believe it owns schema.py
    assert dispatched == holders  # ...and whoever dispatched is exactly who holds it


# --- SCOPE-less pipelines declare a guess from the issue text (#428) -----------
#
# The gate reads claims from an approved SCOPE, so a micro/lite task (or a decomposition
# child) used to declare nothing: never deferred, never blocking. These pin the
# deterministic, model-free guess that closes that hole, and that it stays out of the way
# of a pipeline that has a real SCOPE.


def test_inference_finds_backticked_bare_and_root_paths() -> None:
    claims, modes, notices = infer_claims_from_text(
        "Fix `orchestrator/engine.py`",
        "Touch README.md, tests/test_x.py::test_a and orchestrator/engine.py:1210. "
        "Also `.github/workflows/ci.yml` and ./docs/notes.md.",
    )
    assert claims == (
        "orchestrator/engine.py", "README.md", "tests/test_x.py",
        ".github/workflows/ci.yml", "docs/notes.md",
    )
    # Prose cannot say an edit is append-only, so every guess is a REWRITE.
    assert modes == {}
    assert notices == []


def test_inference_skips_text_that_is_not_a_repo_path() -> None:
    claims, _modes, notices = infer_claims_from_text(
        "Follow-up to #377",
        "See https://github.com/cperler/sous/blob/main/x.py and github.com/a/b.py. "
        "Read spec.body and self.store, e.g. v1.2 or 0.5.0; not *.py, ../up.py, "
        "/abs/y.py, or the tests/ directory.",
    )
    assert claims == ()
    assert notices == []


def test_inference_dedupes_and_respects_the_claim_cap() -> None:
    body = " ".join(f"pkg/f{i}.py" for i in range(MAX_CLAIMS + 2)) + " pkg/f0.py"
    claims, _modes, notices = infer_claims_from_text("t", body)
    assert len(claims) == MAX_CLAIMS
    assert claims[0] == "pkg/f0.py"
    assert [n["reason"] for n in notices] == ["claim_cap"]


def _scopeless(eng: Engine, project, task: str, body: str, lane: ExecutionLane) -> None:
    project.task_source.spec_overrides[task] = {"body": body}
    eng.add_task("r1", task, lane)


def test_a_micro_task_registers_claims_from_its_issue_text(tmp_path, project) -> None:
    eng = _engine(tmp_path, project)
    eng.create_run("r1", ExecutionLane.FULL)
    _scopeless(eng, project, "t1", "Edit `orchestrator/schema.py`.", ExecutionLane.MICRO)

    doc = eng.store.load_task("r1", "t1")
    assert doc.scope_files == ["orchestrator/schema.py"]
    assert doc.scope_files_inferred is True
    inferred = [e for e in eng.store.read_events("r1") if e["type"] == "file_claims_inferred"]
    assert [(e["task_id"], e["files"], e["modes"]) for e in inferred] == [
        ("t1", ["orchestrator/schema.py"], {"orchestrator/schema.py": "rewrite"}),
    ]


def test_two_scopeless_tasks_naming_one_file_are_serialized(tmp_path, project) -> None:
    eng = _engine(tmp_path, project)
    eng.create_run("r1", ExecutionLane.FULL)
    _scopeless(eng, project, "t1", "Fix schema.py's version bump.", ExecutionLane.MICRO)
    _scopeless(eng, project, "t2", "Also touches schema.py and cli.py.", ExecutionLane.LITE)

    assert eng.dispatchable("r1") == ["t1"]
    assert eng.store.load_task("r1", "t2").file_contention_deferred_on == ["t1"]
    assert eng.status("r1")["tasks"]["t2"]["file_contention"]["inferred"] is True


def test_a_micro_task_waits_behind_a_scoped_task_s_claim(tmp_path, project) -> None:
    eng = _engine(tmp_path, project)
    eng.create_run("r1", ExecutionLane.FULL)
    eng.add_task("r1", "t1")
    _scopeless(eng, project, "t2", "Small fix in `schema.py`.", ExecutionLane.MICRO)
    _drive_to_scope(eng, "r1", "t1", ["schema.py"])

    assert eng.next_work("r1", "t1") is not None  # t1 takes the claim at IMPLEMENT
    assert eng.dispatchable("r1") == []
    assert eng.store.load_task("r1", "t2").file_contention_deferred_on == ["t1"]


def test_a_scoped_task_waits_behind_a_micro_task_s_claim(tmp_path, project) -> None:
    eng = _engine(tmp_path, project)
    eng.create_run("r1", ExecutionLane.FULL)
    _scopeless(eng, project, "t1", "Small fix in `schema.py`.", ExecutionLane.MICRO)
    eng.add_task("r1", "t2")

    assert eng.next_work("r1", "t1") is not None  # the micro task claims schema.py
    _drive_to_scope(eng, "r1", "t2", ["schema.py"])
    assert eng.next_work("r1", "t2") is None  # IMPLEMENT would race t1 to the file
    assert eng.store.load_task("r1", "t2").file_contention_deferred_on == ["t1"]


def test_a_scopeless_task_naming_no_file_still_dispatches(tmp_path, project) -> None:
    eng = _engine(tmp_path, project)
    eng.create_run("r1", ExecutionLane.FULL)
    _scopeless(eng, project, "t1", "Tidy the wording.", ExecutionLane.MICRO)
    _scopeless(eng, project, "t2", "Tidy other wording.", ExecutionLane.MICRO)

    assert eng.dispatchable("r1") == ["t1", "t2"]
    # Looked and found nothing is a receipt, not an absence.
    inferred = [e for e in eng.store.read_events("r1") if e["type"] == "file_claims_inferred"]
    assert [(e["task_id"], e["files"]) for e in inferred] == [("t1", []), ("t2", [])]


def test_a_pipeline_with_scope_gets_no_inferred_claims(tmp_path, project) -> None:
    eng = _engine(tmp_path, project)
    eng.create_run("r1", ExecutionLane.FULL)
    project.task_source.spec_overrides["t1"] = {"body": "Edit `schema.py`."}
    eng.add_task("r1", "t1")

    doc = eng.store.load_task("r1", "t1")
    assert doc.scope_files == []
    assert doc.scope_files_inferred is False
    assert not [e for e in eng.store.read_events("r1") if e["type"] == "file_claims_inferred"]


def test_refresh_spec_re_infers_only_until_the_claim_is_held(tmp_path, project) -> None:
    eng = _engine(tmp_path, project)
    eng.create_run("r1", ExecutionLane.FULL)
    _scopeless(eng, project, "t1", "Edit `a.py`.", ExecutionLane.MICRO)

    project.task_source.spec_overrides["t1"] = {"body": "Actually edit `b.py`."}
    eng.refresh_spec("r1", "t1")
    assert eng.store.load_task("r1", "t1").scope_files == ["b.py"]

    work = eng.next_work("r1", "t1")  # admitted: the claim on b.py is now held
    assert work is not None
    eng.record("r1", make_result(work))
    project.task_source.spec_overrides["t1"] = {"body": "Now edit `c.py`."}
    eng.refresh_spec("r1", "t1")
    assert eng.store.load_task("r1", "t1").scope_files == ["b.py"]
    inferred = [e for e in eng.store.read_events("r1") if e["type"] == "file_claims_inferred"]
    assert [e["files"] for e in inferred] == [["a.py"], ["b.py"]]


# --- adapter-declared parallel-safe paths (#628) ------------------------------


def _relaxed_paths(claim: str, globs: list[str]) -> list[object]:
    return [n["path"] for n in relax_claims([claim], {}, globs).relaxed]


@pytest.mark.parametrize(
    ("glob", "path", "matches"),
    [
        # No slash: the file name at any depth, which is what selfhost's `*.md` relies on.
        ("*.md", "ARCHITECTURE.md", True),
        ("*.md", "docs/reviews/note.md", True),
        ("*.md", "orchestrator/engine.py", False),
        ("*.md", "notes.md/engine.py", False),
        ("*.md", "README.MD", False),  # case-sensitive
        ("AGENTS.md", "AGENTS.md", True),
        # `**/` is zero or more directories. fnmatch would miss docs/DEPLOY.md here.
        ("docs/**/*.md", "docs/DEPLOY.md", True),
        ("docs/**/*.md", "docs/a/b/DEPLOY.md", True),
        ("docs/**/*.md", "src/docs/DEPLOY.md", False),
        ("experiments/**/*.md", "experiments/trial/REPORT.md", True),
        # With a slash, `*` stays inside one directory and the whole path must match.
        ("docs/*.md", "docs/DEPLOY.md", True),
        ("docs/*.md", "docs/a/DEPLOY.md", False),
        ("docs/**", "docs/a/b.txt", True),
        ("docs/**", "docsy/b.txt", False),
        ("docs/?.md", "docs/a.md", True),
        ("docs/?.md", "docs/ab.md", False),
        # Regex metacharacters in a glob are literal.
        ("a+b.md", "a+b.md", True),
        ("a+b.md", "aab.md", False),
    ],
)
def test_parallel_safe_glob_matching(glob: str, path: str, matches: bool) -> None:
    assert _relaxed_paths(path, [glob]) == ([path] if matches else [])


def test_relaxing_keeps_the_declared_append_map_and_names_the_matching_glob() -> None:
    relaxation = relax_claims(
        ["a.md", "b.md", "c.py"], {"b.md": "append"}, ["*.txt", "a.*", "*.md"],
    )
    assert relaxation.modes == {"a.md": "append", "b.md": "append"}
    # b.md was already append, so it is not a relaxation and earns no notice.
    assert relaxation.relaxed == [{"path": "a.md", "glob": "a.*", "declared_mode": "rewrite"}]


def test_a_bad_parallel_safe_value_relaxes_nothing_and_says_why() -> None:
    for raw in ("*.md", None, 5, {"*.md": True}):
        globs, rejected = normalize_parallel_safe_globs(raw)
        assert globs == ()
        assert [r["reason"] for r in rejected] == ["not_a_list"]
    globs, rejected = normalize_parallel_safe_globs(["*.md", 7, "  ", " *.txt ", "*.md"])
    assert globs == ("*.md", "*.txt")
    assert [r["reason"] for r in rejected] == ["not_a_string", "empty"]


def test_summary_reports_relaxed_paths_most_frequent_first() -> None:
    summary = summarize_contention([
        {"type": "file_claim_mode_relaxed", "path": "b.md"},
        {"type": "file_claim_mode_relaxed", "path": "a.md"},
        {"type": "file_claim_mode_relaxed", "path": "a.md"},
        {"type": "file_claim_mode_relaxed", "path": None},
    ])
    assert summary["relaxed_claims"] == 3
    assert list(summary["relaxed_paths"].items()) == [("a.md", 2), ("b.md", 1)]


def _relaxed_events(eng: Engine) -> list[dict]:
    return [e for e in eng.store.read_events("r1") if e["type"] == "file_claim_mode_relaxed"]


def _rejected_events(eng: Engine) -> list[dict]:
    return [e for e in eng.store.read_events("r1") if e["type"] == "parallel_safe_paths_rejected"]


def test_a_rewrite_on_a_parallel_safe_path_runs_alongside_a_holder(tmp_path, project) -> None:
    project.parallel_safe_paths = lambda: ["*.md"]
    eng = _two_scoped_tasks(tmp_path, project, ["ARCHITECTURE.md"], ["ARCHITECTURE.md"])

    assert eng.store.load_task("r1", "t1").scope_file_modes == {"ARCHITECTURE.md": "append"}
    assert eng.dispatchable("r1") == ["t1", "t2"]
    # t2 must also pass while t1 is already holding and in flight on the path.
    eng.next_work("r1", "t1")
    assert "t2" in eng.dispatchable("r1")
    assert eng.store.load_task("r1", "t2").file_contention_deferred_on == []

    events = _relaxed_events(eng)
    assert [(e["task_id"], e["path"], e["glob"], e["declared_mode"], e["source"], e["stage"])
            for e in events] == [
        ("t1", "ARCHITECTURE.md", "*.md", "rewrite", "scope", "scope"),
        ("t2", "ARCHITECTURE.md", "*.md", "rewrite", "scope", "scope"),
    ]
    contention = eng.status("r1")["events_audit"]["contention"]
    assert contention["relaxed_claims"] == 2
    assert contention["relaxed_paths"] == {"ARCHITECTURE.md": 2}
    assert contention["deferrals"] == 0


def test_a_non_matching_rewrite_still_defers(tmp_path, project) -> None:
    project.parallel_safe_paths = lambda: ["*.md"]
    eng = _two_scoped_tasks(
        tmp_path, project, ["schema.py", "ARCHITECTURE.md"], ["schema.py", "ARCHITECTURE.md"],
    )
    assert eng.dispatchable("r1") == ["t1"]
    deferred = [
        e for e in eng.store.read_events("r1")
        if e["type"] == "dispatch_deferred_file_contention"
    ]
    # The doc is relaxed, so only the code path is named as the reason to wait.
    assert deferred[0]["files"] == ["schema.py"]


def test_an_already_declared_append_is_not_reported_as_relaxed(tmp_path, project) -> None:
    project.parallel_safe_paths = lambda: ["*.md"]
    declared = [{"path": "ARCHITECTURE.md", "mode": "append"}]
    eng = _two_scoped_tasks(tmp_path, project, declared, declared)
    assert eng.dispatchable("r1") == ["t1", "t2"]
    assert _relaxed_events(eng) == []


def test_an_adapter_with_no_hook_serializes_as_before(tmp_path, project) -> None:
    eng = _two_scoped_tasks(tmp_path, project, ["ARCHITECTURE.md"], ["ARCHITECTURE.md"])
    assert eng.dispatchable("r1") == ["t1"]
    assert _relaxed_events(eng) == []
    assert _rejected_events(eng) == []


def test_a_hook_that_raises_keeps_the_rewrite_and_warns(tmp_path, project) -> None:
    def boom() -> list[str]:
        raise RuntimeError("adapter bug")

    project.parallel_safe_paths = boom
    eng = _two_scoped_tasks(tmp_path, project, ["ARCHITECTURE.md"], ["ARCHITECTURE.md"])

    assert eng.dispatchable("r1") == ["t1"]
    rejected = _rejected_events(eng)
    assert [(e["task_id"], e["reason"], e["level"]) for e in rejected] == [
        ("t1", "hook_raised", "warning"), ("t2", "hook_raised", "warning"),
    ]
    assert "adapter bug" in rejected[0]["value"]


def test_a_hook_returning_junk_keeps_the_rewrite_and_warns(tmp_path, project) -> None:
    project.parallel_safe_paths = lambda: "*.md"  # a bare string, not a list
    eng = _two_scoped_tasks(tmp_path, project, ["ARCHITECTURE.md"], ["ARCHITECTURE.md"])

    assert eng.dispatchable("r1") == ["t1"]
    assert {e["reason"] for e in _rejected_events(eng)} == {"not_a_list"}


def test_inferred_claims_are_relaxed_at_registration(tmp_path, project) -> None:
    # Without this, a micro task whose issue merely names a doc holds a rewrite on it and
    # blocks every task the same glob lets run in parallel.
    project.parallel_safe_paths = lambda: ["*.md"]
    eng = _engine(tmp_path, project)
    eng.create_run("r1", ExecutionLane.FULL)
    _scopeless(eng, project, "t1", "Update ARCHITECTURE.md and cli.py.", ExecutionLane.MICRO)
    _scopeless(eng, project, "t2", "Also add to ARCHITECTURE.md.", ExecutionLane.MICRO)

    assert eng.store.load_task("r1", "t1").scope_file_modes == {"ARCHITECTURE.md": "append"}
    assert eng.dispatchable("r1") == ["t1", "t2"]
    inferred = [e for e in eng.store.read_events("r1") if e["type"] == "file_claims_inferred"]
    # The receipt reports the real mode rather than assuming every guess is a rewrite.
    assert inferred[0]["modes"] == {"ARCHITECTURE.md": "append", "cli.py": "rewrite"}
    assert [(e["task_id"], e["path"], e["source"], e["stage"])
            for e in _relaxed_events(eng)] == [
        ("t1", "ARCHITECTURE.md", "issue_text", None),
        ("t2", "ARCHITECTURE.md", "issue_text", None),
    ]


def test_inferred_claims_are_relaxed_again_on_refresh(tmp_path, project) -> None:
    project.parallel_safe_paths = lambda: ["*.md"]
    eng = _engine(tmp_path, project)
    eng.create_run("r1", ExecutionLane.FULL)
    _scopeless(eng, project, "t1", "Edit cli.py.", ExecutionLane.MICRO)
    assert eng.store.load_task("r1", "t1").scope_file_modes == {}

    project.task_source.spec_overrides["t1"] = {"body": "Edit CHANGES.md and cli.py."}
    eng.refresh_spec("r1", "t1")

    doc = eng.store.load_task("r1", "t1")
    assert doc.scope_files == ["CHANGES.md", "cli.py"]
    assert doc.scope_file_modes == {"CHANGES.md": "append"}
    assert [e["path"] for e in _relaxed_events(eng)] == ["CHANGES.md"]


def test_a_refresh_leaves_a_held_inferred_claim_and_emits_nothing(tmp_path, project) -> None:
    project.parallel_safe_paths = lambda: ["*.md"]
    eng = _engine(tmp_path, project)
    eng.create_run("r1", ExecutionLane.FULL)
    _scopeless(eng, project, "t1", "Edit cli.py.", ExecutionLane.MICRO)
    assert eng.dispatchable("r1") == ["t1"]  # admits t1, so it now holds its claim

    project.task_source.spec_overrides["t1"] = {"body": "Edit CHANGES.md."}
    eng.refresh_spec("r1", "t1")

    assert eng.store.load_task("r1", "t1").scope_files == ["cli.py"]
    assert _relaxed_events(eng) == []


def test_selfhost_runs_two_tasks_overlapping_only_on_architecture_md(tmp_path, project) -> None:
    # The Done-when case: batch-613-618 held #613 for 6 minutes on ARCHITECTURE.md alone.
    selfhost = SelfHostConfig(tasks_path=str(tmp_path / "tasks.json"))
    project.parallel_safe_paths = selfhost.parallel_safe_paths
    eng = _two_scoped_tasks(
        tmp_path, project, ["ARCHITECTURE.md", "a.py"], ["ARCHITECTURE.md", "b.py"],
    )
    assert eng.dispatchable("r1") == ["t1", "t2"]
    eng.next_work("r1", "t1")  # t1 is now in flight, and t2 may still start beside it
    assert "t2" in eng.dispatchable("r1")
    assert eng.status("r1")["events_audit"]["contention"]["relaxed_paths"] == {
        "ARCHITECTURE.md": 2,
    }


# --- a wait at the gate is not a stall (#696) ---------------------------------


def _age(eng: Engine, task: str, seconds: int) -> None:
    # save_task, not update_task: the latter re-stamps updated_at.
    doc = eng.store.load_task("r1", task)
    doc.updated_at = (datetime.now(UTC) - timedelta(seconds=seconds)).isoformat()
    eng.store.save_task(doc)


def _old_wait(tmp_path, project) -> Engine:
    """t1 in flight on schema.py; t2 waiting on it, its own doc an hour old."""
    eng = _two_scoped_tasks(tmp_path, project, ["schema.py"], ["schema.py"])
    assert eng.dispatchable("r1") == ["t1"]
    eng.next_work("r1", "t1")
    _age(eng, "t2", 3600)
    return eng


def _stale(eng: Engine) -> list[str]:
    return [tid for tid, ts in eng.status("r1")["tasks"].items() if ts["stale"]]


def _alerted(eng: Engine, project) -> list[str]:
    calls: list[tuple[str, dict]] = []
    project.notify = lambda kind, payload: calls.append((kind, payload))
    Scheduler(eng)._alert_stale("r1", set(), 1800)
    return [payload["task_id"] for kind, payload in calls if kind == NOTIFY_TASK_STALE]


@pytest.mark.parametrize("claimed", [False, True])
def test_a_long_wait_on_a_moving_blocker_is_not_stale(tmp_path, project, claimed) -> None:
    eng = _old_wait(tmp_path, project)
    if claimed:
        eng.claim_run_driver("r1")
    assert _stale(eng) == []
    assert _alerted(eng, project) == []


def test_a_wait_on_a_stale_blocker_is_stale(tmp_path, project) -> None:
    eng = _old_wait(tmp_path, project)
    _age(eng, "t1", 3600)
    assert _stale(eng) == ["t1", "t2"]
    assert _alerted(eng, project) == ["t1", "t2"]


def test_a_wait_under_a_dead_driver_is_stale(tmp_path, project) -> None:
    eng = _old_wait(tmp_path, project)
    eng.claim_run_driver("r1")
    log = DriverLog(tmp_path, "r1")
    log.start(settings={})
    assert _stale(eng) == []
    log.exit("signal:SIGTERM")
    assert _stale(eng) == ["t2"]  # t1 is still fresh; only the wait lost its driver
    assert _alerted(eng, project) == ["t2"]


def test_a_wait_outliving_its_finished_blocker_is_stale(tmp_path, project) -> None:
    # The next dispatch pass should release t2. A blocker that finished just now is inside
    # that window; one that finished an hour ago means no pass is running.
    eng = _old_wait(tmp_path, project)
    eng.abandon("r1", "t1", reason="dead dispatch")
    _age(eng, "t2", 3600)
    assert _stale(eng) == []
    _age(eng, "t1", 3600)
    assert _stale(eng) == ["t2"]


def test_a_leased_task_with_a_leftover_wait_is_still_stale(tmp_path, project) -> None:
    eng = _old_wait(tmp_path, project)
    doc = eng.store.load_task("r1", "t2")
    doc.pending_work_item_id = "wi-hung"
    eng.store.save_task(doc)
    _age(eng, "t2", 3600)
    assert _stale(eng) == ["t2"]


def test_a_chain_of_waits_is_judged_by_the_task_at_its_end() -> None:
    def block(stale: bool) -> dict:
        return {"state": "running", "stale": stale, "seconds_since_update": 3600.0}

    chain = {"b": ["a"], "c": ["b"]}
    tasks = {"a": block(False), "b": block(True), "c": block(True)}
    assert _healthy_file_waits(chain, tasks, stale_after_s=1800) == {"b", "c"}
    tasks["a"] = block(True)
    assert _healthy_file_waits(chain, tasks, stale_after_s=1800) == set()
    # Nothing in a cycle can release the rest, and a blocker missing from the run never will.
    assert _healthy_file_waits({"b": ["c"], "c": ["b"]}, tasks, stale_after_s=1800) == set()
    assert _healthy_file_waits({"b": ["gone"]}, tasks, stale_after_s=1800) == set()
    # One stale blocker is enough, however fresh the others are.
    tasks = {"a": block(False), "b": block(True), "c": block(True)}
    assert _healthy_file_waits({"c": ["a", "b"]}, tasks, stale_after_s=1800) == set()
