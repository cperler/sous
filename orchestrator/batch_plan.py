"""Batch plan (#57): auto-analysis producer over an ALREADY-FILED batch of issues.

The other producer of the DAG the scheduler consumes. The spec front door (#18,
``spec_intake``) covers batches that ORIGINATE from an idea — it authors the issues and
their edges together. This module covers the opposite case: a pile of issues that were
filed independently (no shared author, no encoded edges) that a human wants to run as one
batch. The dependency analysis — which issue depends on which, which lane fits each — is
model work (it reads prose issue bodies), so it lives in the ``batch-plan`` skill; this
module is the deterministic half around it: it loads and schema-validates the model's
proposed plan, validates the dependency DAG (dups, unknown refs, self-edges, cycles),
topologically orders it, and applies it to a run by calling ``Engine.add_task`` per entry.

It also gives the planner part of its input: ``merged_commits`` lists the commits already on
the default branch that name a candidate (#677).

Project-agnostic, and it calls no model. The DAG checks REUSE ``spec_intake`` (cycle
detection, topological order) rather than forking a second graph validator. The new rules
are about where an edge may point (``resolve_edges``, #678):

* a task in the plan, or one already in the target run: a real edge, kept;
* a CLOSED issue outside both: no scheduling constraint, so it is left out of the graph
  (the engine's ``Dag`` requires every edge to resolve to a task in the run) and reported;
* anything else: an error naming the id, unless the caller opts into dropping it.
"""

from __future__ import annotations

import functools
import json
import re
import subprocess
from collections.abc import Iterable, Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, NamedTuple

from jsonschema import Draft202012Validator

from . import spec_intake
from .base_sync import fetch_base, project_base_branch
from .errors import OrchestratorError, StatusNotFoundError
from .gitcmd import run_git
from .model_table import provider_for_model, resolve_model_alias
from .schemas.enums import (
    DEPENDENCY_SATISFIED_STATES,
    TERMINAL_TASK_STATES,
    ExecutionLane,
    Provider,
    Stage,
    resolve_effort,
)
from .schemas.status import Run
from .spec_conformance import _describe as describe_issue_state

_SCHEMA_PATH = Path(__file__).parent / "schemas" / "batch_plan.json"


# Newest commits listed per candidate; the total is reported beside them.
_MERGED_COMMITS_CAP = 10


class BatchPlanError(OrchestratorError):
    """A batch plan failed schema validation or DAG validation."""


class MergedCommits(NamedTuple):
    """Default-branch commits that name each candidate (#677).

    ``by_task`` maps a task id to ``{"total", "commits": [{sha, date, subject}]}``, newest
    first. ``ref`` is the ref that was read, and None when none could be: every ``total`` is
    then None, so "not checked" never reads as "nothing merged". ``note`` says what went
    wrong, or that the answer may be old."""

    by_task: dict[str, dict]
    ref: str | None
    note: str | None


def merged_commits(
    project: object, task_ids: Iterable[str], repo: str | None = None
) -> MergedCommits:
    """Find the commits already merged under each candidate, by the ids in their messages.

    Reads the base a new task would start from: the fetched remote default branch, or the
    checkout's ``HEAD`` when there is none. ``#14`` does not match ``#1483``, nor another
    repository's ``owner/other#14``; ``repo`` is the slug whose qualified refs do count.
    Best-effort: a missing checkout or a git error comes back as a ``note``, never raised."""
    ids = list(task_ids)
    cwd = str(getattr(project, "repo_root", None) or ".")

    def unread(why: str) -> MergedCommits:
        return MergedCommits(
            {tid: {"total": None, "commits": []} for tid in ids}, None,
            f"merged commits not checked in {cwd}: {why}",
        )

    try:
        top = run_git(cwd, "rev-parse", "--show-toplevel")
        if top.returncode != 0:
            return unread(top.stderr.strip())
        base = fetch_base(cwd, project_base_branch(project))
        ref = base.ref or "HEAD"
        log = run_git(cwd, "log", "-z", "--format=%h%x1f%cs%x1f%s%x1f%B", ref, "--")
    # ValueError: a commit message git could not hand back as valid text.
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        return unread(str(exc))
    if log.returncode != 0:
        return unread(log.stderr.strip())

    notes = [base.problem] if base.problem else []
    if base.ref is None:
        notes.append("no remote default branch, so the checkout's HEAD was read")
    elif base.problem:
        notes.append(f"{ref} is as last fetched and may be old")
    commits = [record.split("\x1f", 3) for record in log.stdout.split("\0") if record]
    qualified = f"(?:{re.escape(repo)})?" if repo else ""
    by_task: dict[str, dict] = {}
    for tid in ids:
        names_task = re.compile(rf"(?<!\w){qualified}{re.escape(tid)}(?!\w)")
        found = [
            {"sha": sha, "date": date, "subject": subject}
            for sha, date, subject, message in commits if names_task.search(message)
        ]
        by_task[tid] = {"total": len(found), "commits": found[:_MERGED_COMMITS_CAP]}
    return MergedCommits(by_task, ref, "; ".join(notes) or None)


@functools.cache
def _schema() -> dict:
    return json.loads(_SCHEMA_PATH.read_text(encoding="utf-8"))


def _format_schema_errors(plan: Any) -> list[str]:
    validator = Draft202012Validator(_schema())
    msgs = []
    for err in sorted(validator.iter_errors(plan), key=lambda e: list(e.path)):
        loc = "/".join(str(p) for p in err.path) or "<root>"
        msgs.append(f"{loc}: {err.message}")
    return msgs


def validate_schema(plan: Any) -> None:
    """Raise ``BatchPlanError`` (listing every violation) unless ``plan`` matches
    batch_plan.json."""
    errors = _format_schema_errors(plan)
    if errors:
        raise BatchPlanError(
            "batch plan failed schema validation:\n  - " + "\n  - ".join(errors)
        )


def _internal_spec(plan: dict, plan_ids: set[str]) -> dict:
    """A ``spec_intake``-shaped view of the plan for cycle detection / topo order: each
    task's ``id`` is its ``task_id`` and its ``depends_on`` keeps ONLY plan-internal edges
    (edges to external known ids don't gate scheduling and must not enter the graph). This
    is how the DAG checks are reused instead of forked."""
    return {
        "tasks": [
            {
                "id": t["task_id"],
                "depends_on": [d for d in t.get("depends_on", []) if d in plan_ids],
            }
            for t in plan["tasks"]
        ]
    }


def _validate_pins(plan: dict) -> None:
    """Check the per-task dispatch pins (``model`` #84, ``effort`` #96) with the SAME
    resolvers ``Engine.add_task`` uses, so a bad pin fails at ``batch-plan validate`` rather
    than at apply/dispatch time.

    The provider check only fires when the plan entry declares ``provider_tag`` — that is the
    only case where the plan itself determines the task's provider. With ``provider_tag``
    omitted the tag comes from the task source (``add_task`` reads ``spec.provider_tag``),
    which this offline check cannot see; ``add_task``'s own check still catches a mismatch
    there, one step later."""
    for t in plan["tasks"]:
        tid = t["task_id"]
        model = t.get("model")
        if model is not None:
            try:
                model_pin = resolve_model_alias(model)
            except ValueError as exc:
                raise BatchPlanError(f"task {tid!r}: {exc}") from exc
            tag = t.get("provider_tag")
            if tag is not None:
                pin_provider = provider_for_model(model_pin)
                task_provider = Provider.CODEX if tag == "codex" else Provider.CLAUDE
                if pin_provider is not task_provider:
                    raise BatchPlanError(
                        f"task {tid!r}: model pin {model_pin!r} is a "
                        f"{pin_provider.value} model but the task is "
                        f"{task_provider.value}-provider (provider_tag={tag!r}) — pin a "
                        f"{task_provider.value} model instead"
                    )
        effort = t.get("effort")
        if effort is not None:
            try:
                resolve_effort(effort)
            except ValueError as exc:
                raise BatchPlanError(f"task {tid!r}: {exc}") from exc


def validate_plan(plan: dict, known_ids: Iterable[str] | None = None) -> None:
    """Validate the plan's DAG. Raises ``BatchPlanError`` on a duplicate ``task_id``, a
    self-edge, a cycle, an edge that resolves to neither a task in the plan nor a
    ``known_ids`` member, or an unusable per-task ``model``/``effort`` pin (#287 — see
    ``_validate_pins``).

    ``known_ids`` is the set of real, existing task ids an edge may reference outside the
    plan (open or closed). It says nothing about whether such an edge can be honored: that
    depends on the target run, and ``check_against_run`` decides it. Pass ``None`` to skip external-ref verification entirely — an
    offline ``validate`` with no task source can only vouch for a self-contained plan, so
    it permits (unverified) external edges while still enforcing every internal check.

    The dup/self/cycle checks are ``spec_intake``'s, run over an internal-edges-only view
    of the plan (see ``_internal_spec``); only the external-ref and pin rules are new here."""
    validate_schema(plan)
    _validate_pins(plan)
    tasks = plan["tasks"]
    plan_ids = {t["task_id"] for t in tasks}

    if known_ids is not None:
        valid_targets = plan_ids | set(known_ids)
        for t in tasks:
            for dep in t.get("depends_on", []):
                if dep == t["task_id"]:
                    continue  # a self-edge is spec_intake's error to report, below
                if dep not in valid_targets:
                    raise BatchPlanError(
                        f"task {t['task_id']!r} depends on {dep!r}, which is neither a "
                        "task in the plan nor a known issue id"
                    )

    # Reuse spec_intake's dup + self-edge + cycle detection over the internal view.
    try:
        spec_intake.validate_dag(_internal_spec(plan, plan_ids))
    except spec_intake.SpecError as exc:
        raise BatchPlanError(str(exc)) from exc


def load_plan(path: str | Path) -> dict:
    """Read, parse, and schema-validate a batch plan file. Raises ``BatchPlanError`` with
    a clear message on a missing file, malformed JSON, or a schema violation. (DAG
    validation needs the known-id set, so it's a separate ``validate_plan`` call.)"""
    p = Path(path)
    if not p.exists():
        raise BatchPlanError(f"batch plan file not found: {p}")
    try:
        plan = json.loads(p.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise BatchPlanError(f"batch plan file is not valid JSON ({p}): {exc}") from exc
    validate_schema(plan)
    return plan


def topological_order(plan: dict) -> list[str]:
    """The plan's ``task_id``s in dependency-respecting order (internal edges only, stable
    by input order). Assumes the plan already validated — call ``validate_plan`` first."""
    plan_ids = {t["task_id"] for t in plan["tasks"]}
    return spec_intake.topological_order(_internal_spec(plan, plan_ids))


class ResolvedEdges(NamedTuple):
    """Where each plan edge went, as ``{task_id: [dependency ids]}`` (#678).

    ``kept`` has an entry for every plan task; the other two only for tasks they affect."""

    kept: dict[str, list[str]]
    terminal: dict[str, list[str]]
    dropped: dict[str, list[str]]


def external_ids(plan: dict, inside: Iterable[str] = ()) -> list[str]:
    """Edge targets that are neither plan tasks nor in ``inside``, once each, in plan order."""
    known = {t["task_id"] for t in plan["tasks"]} | set(inside)
    return list(dict.fromkeys(
        d for t in plan["tasks"] for d in t.get("depends_on", []) if d not in known
    ))


def resolve_edges(
    plan: dict,
    run: Run,
    external_states: Mapping[str, str],
    *,
    drop_external_deps: bool = False,
) -> ResolvedEdges:
    """Sort every plan edge against the plan AND ``run``, then check the combined graph.

    ``external_states`` maps an id outside both to ``open``/``closed``/``unknown``. Only a
    closed one is free of a scheduling constraint; any other raises ``BatchPlanError`` unless
    ``drop_external_deps``. An edge to an in-run task that ended without completing always
    raises: its failure cascade has already run, so the new task could never start. An edge
    to a COMPLETED (or NO_CHANGE_NEEDED) in-run task is kept, because INTAKE composes that
    task's branch. Every problem is reported at once. Pure."""
    plan_ids = {t["task_id"] for t in plan["tasks"]}
    run_states = {ref.task_id: ref.state for ref in run.task_refs}
    kept: dict[str, list[str]] = {}
    terminal: dict[str, list[str]] = {}
    dropped: dict[str, list[str]] = {}
    dead: list[str] = []
    unresolved: list[str] = []
    for t in plan["tasks"]:
        tid = t["task_id"]
        kept[tid] = []
        for dep in t.get("depends_on", []):
            if dep in plan_ids:
                kept[tid].append(dep)
            elif dep in run_states:
                state = run_states[dep]
                if state in TERMINAL_TASK_STATES and state not in DEPENDENCY_SATISFIED_STATES:
                    dead.append(
                        f"task {tid!r} depends on {dep!r}, which already ended "
                        f"{state.value} in run {run.run_id!r}, so {tid!r} could never start"
                    )
                kept[tid].append(dep)
            elif external_states.get(dep) == "closed":
                terminal.setdefault(tid, []).append(dep)
            elif drop_external_deps:
                dropped.setdefault(tid, []).append(dep)
            else:
                why = (
                    "is still open" if external_states.get(dep) == "open"
                    else "could not be confirmed closed"
                )
                unresolved.append(
                    f"task {tid!r} depends on {dep!r}, which is in neither the plan nor run "
                    f"{run.run_id!r} and {why}"
                )
    if dead or unresolved:
        hint = (
            "\nadd the missing task to the plan, or pass --drop-external-deps to add the "
            "dependent without that edge" if unresolved else ""
        )
        raise BatchPlanError("; ".join([*dead, *unresolved]) + hint)

    # The run's own edges to an id nobody has registered are not this plan's to report, so
    # they are filtered; every edge this plan adds is in the combined graph.
    graph = {**run.dependency_graph, **kept}
    combined = {
        "tasks": [
            {"id": tid, "depends_on": [d for d in deps if d in graph or tid in plan_ids]}
            for tid, deps in graph.items()
        ]
    }
    try:
        spec_intake.validate_dag(combined)
    except spec_intake.SpecError as exc:
        raise BatchPlanError(f"with the tasks already in run {run.run_id!r}: {exc}") from exc
    return ResolvedEdges(kept, terminal, dropped)


def check_against_run(
    engine: Any, run_id: str, plan: dict, *, drop_external_deps: bool = False
) -> ResolvedEdges:
    """Everything ``apply_plan`` checks before it adds a task, without writing anything, so
    ``batch-plan validate --run`` and ``apply`` cannot disagree. Raises ``BatchPlanError``.

    The task source is asked only about ids in neither the plan nor the run."""
    validate_plan(plan)
    try:
        run = engine.store.load_run(run_id)
    except StatusNotFoundError as exc:
        raise BatchPlanError(f"run {run_id!r} does not exist (init-run first): {exc}") from exc
    registered = engine.registered_task_ids(run_id)
    already = [t["task_id"] for t in plan["tasks"] if t["task_id"] in registered]
    if already:
        raise BatchPlanError(
            f"already in run {run_id!r}: {', '.join(already)}; remove them from the plan "
            "(`add-dependency` adds an edge to a task that has not started)"
        )
    source = engine.project.task_source
    states = {
        ref: describe_issue_state(source, ref)["state"]
        for ref in external_ids(plan, [r.task_id for r in run.task_refs])
    }
    return resolve_edges(plan, run, states, drop_external_deps=drop_external_deps)


def _lane(pipeline: str | None) -> ExecutionLane | None:
    """Translate a plan ``pipeline`` hint (full/lite/micro or null) into the run lane whose
    preset ``add_task`` resolves. A lane IS a named pipeline (design pass §1), so this is the
    natural encoding — null leaves ``add_task`` to inherit the run's default lane."""
    return ExecutionLane(pipeline) if pipeline else None


def apply_plan(
    engine: Any,
    run_id: str,
    plan: dict,
    *,
    drop_external_deps: bool = False,
    dry_run: bool = False,
) -> dict:
    """Add each plan task to ``run_id`` via ``engine.add_task``, in topological order.

    Validates first (``check_against_run``), so a bad edge adds nothing. For each task, in
    dependency order: pass its ``depends_on`` edges to tasks in the plan or already in the
    run (see ``resolve_edges`` for the rest), its lane preset (from the ``pipeline`` hint), its ``provider_tag``,
    ``deterministic_stages``, and its ``model``/``effort`` pins (#287 — omitted pins pass
    ``None``, which is exactly today's role-default behavior), its ``keep_issue_open``
    choice (#613 — omitted passes ``None``, which follows the project's keep-open labels),
    and its ``implementation_budget`` (#615 — omitted passes ``None``: the project's
    IMPLEMENT default, which SCOPE may still raise to ``long``), and its ``review_budget``
    (#624 — omitted passes ``None``: the REVIEW default, scaled up for a large diff).
    Emits ONE ``batch_planned`` event summarizing what was added.

    ``dry_run`` adds nothing and emits no event — it returns exactly what WOULD be added so
    the caller (and the human) can inspect the plan before committing to it. Returns
    ``{run_id, order, added[...], terminal_external_deps{...}, dropped_external_deps{...},
    dry_run}``: edges to closed issues, and edges ``drop_external_deps`` gave up."""
    edges = check_against_run(engine, run_id, plan, drop_external_deps=drop_external_deps)
    by_id = {t["task_id"]: t for t in plan["tasks"]}
    order = topological_order(plan)

    added: list[dict] = []
    for tid in order:
        t = by_id[tid]
        # None takes the preset's default; [] is an explicit choice of model stages (#541).
        raw_det = t.get("deterministic_stages")
        det = None if raw_det is None else [Stage(s) for s in raw_det]
        entry = {
            "task_id": tid,
            "depends_on": edges.kept[tid],
            "pipeline": t.get("pipeline"),
            "provider_tag": t.get("provider_tag"),
            "deterministic_stages": None if det is None else [s.value for s in det],
            "model": t.get("model"),
            "effort": t.get("effort"),
            "keep_issue_open": t.get("keep_issue_open"),
            "implementation_budget": t.get("implementation_budget"),
            "review_budget": t.get("review_budget"),
            "rationale": t.get("rationale", ""),
        }
        if not dry_run:
            engine.add_task(
                run_id,
                tid,
                lane=_lane(t.get("pipeline")),
                depends_on=edges.kept[tid],
                provider_tag=t.get("provider_tag"),
                deterministic_stages=det,
                model=t.get("model"),
                effort=t.get("effort"),
                keep_issue_open=t.get("keep_issue_open"),
                implementation_budget=t.get("implementation_budget"),
                review_budget=t.get("review_budget"),
            )
        added.append(entry)

    if not dry_run:
        engine.store.append_event(
            run_id,
            {
                "ts": datetime.now(UTC).isoformat(),
                "type": "batch_planned",
                "run_id": run_id,
                "count": len(added),
                "order": order,
                "tasks": added,
                "terminal_external_deps": edges.terminal,
                "dropped_external_deps": edges.dropped,
            },
        )

    return {
        "run_id": run_id,
        "order": order,
        "added": added,
        "terminal_external_deps": edges.terminal,
        "dropped_external_deps": edges.dropped,
        "dry_run": dry_run,
    }
