"""Per-stage specs + prompt rendering (target.md §6.1).

The engine owns the *generic* stage scaffolding (what each collapsed stage is for,
its model role, its output schema key, its agent sub-role). Project-specific values
(test commands, agent names, taxonomy) come from the project-config adapter — so the
prompts stay repo-agnostic and the same engine drives any project.
"""

from __future__ import annotations

import shlex
import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

from .fix_cycle import FixCycle
from .model_table import Role
from .mutation_check import DEFAULT_BASELINE_LIMIT_S
from .pr_notes import render_notes_section
from .schemas.enums import STAGE_ORDER, Effort, Stage
from .schemas.status import CutWork
from .schemas.work import FinderSpec, ReviewPlan, ToolPolicy
from .state_machine import unclaimed_mutants

# DELIVER's default instruction for an issue-sourced task. Named because a task that keeps
# its issue open (#613) gets ``_deliver_keep_open_sentence`` in its place.
_DELIVER_CLOSES_SENTENCE = (
    "If the task is a GitHub issue (#N), include 'Closes #N' "
    "in the PR description so the merge closes the issue. "
)


# DELIVER's base-branch instruction when the engine could not resolve the branch's name;
# otherwise ``_deliver_base_sentence`` takes its place (#667).
_DELIVER_BASE_SENTENCE = (
    "Open it against the repository's default branch, never another task's branch. "
)


def _deliver_base_sentence(base: str) -> str:
    """DELIVER's instruction naming the branch the PR must target (#667)."""
    return (
        f"Open it with `gh pr create --base {base}`, even when this branch was built on "
        "another task's branch: the engine reads the PR's base back and fails this stage if "
        "it is anything else. "
    )


def _deliver_keep_open_sentence(issue: int) -> str:
    """DELIVER's instruction when merging this PR must not close issue ``issue`` (#613)."""
    return (
        f"Merging this PR does not finish issue #{issue}, which stays open: write "
        f"'Part of #{issue}' in the PR description, and never put a GitHub closing keyword "
        f"(a form of close, fix or resolve) in front of #{issue} anywhere in it, including "
        "in text quoted from the issue. The engine reads the PR's closing references back "
        "and fails this stage if they name the issue. "
    )


@dataclass(frozen=True)
class StageSpec:
    stage: Stage
    model_role: str  # resolved to a model id by the model_table
    schema_ref: str  # output-schema key the runner enforces
    agent_role: str | None  # sub-role for ProjectConfig.agent_for()
    template: str  # the stage instruction (goal + return spec); render_prompt frames it
    # Wall-clock ceiling (seconds) the engine threads into the WorkItem so a hung
    # CLI fails as a classifiable TIMEOUT instead of hanging the scheduler forever.
    # Sized by the stage's expected work: cheap shell < reasoning < implement/test.
    timeout_s: int = 900
    # Git-affecting stage (design pass §3): success ends in a tagged commit and a
    # retry/crash-resume resets the worktree to the last-good tag. Vocabulary
    # metadata — the transport wrapper does the git I/O, the engine only names tags.
    checkpoint: bool = False
    # Deterministic stage: produced by an in-process shell/engine runner on the
    # non-model ENGINE lane — NEVER a model call (don't ask an LLM to run
    # `git worktree add`). Routes to (ExecutionMode.ENGINE, Provider.NONE); $0.
    deterministic: bool = False
    # Default reasoning effort for a model-lane dispatch of this stage (#96): hard
    # reasoning stages (scope/implement) run high, judgment stages (test/review) medium,
    # mechanical prose (deliver) low. None = provider default (and always None on a
    # deterministic stage — the ENGINE lane has no model to throttle). A per-task
    # effort pin overrides this, mirroring how model_pin overrides model_role.
    effort: Effort | None = None
    # Tool posture a model-lane dispatch of this stage runs under (#272), stated in the
    # engine's provider-neutral vocabulary and translated per execution adapter (exactly
    # like ``effort``). None = the historical everything-allowed posture, which every
    # non-REVIEW stage keeps: ``implement`` legitimately edits files, ``test`` fixes
    # regressions. Only REVIEW declares one, because only REVIEW's contract is
    # read-and-report. IMPLEMENT's denied suite command (#626) is added at dispatch, because
    # the command comes from the project adapter, not the stage.
    tool_policy: ToolPolicy | None = None


# #590: what a committing stage reports, which ``Engine._stage_claim_gate`` checks with git.
# "This pass" because a fix cycle that repeats the whole task's list claims work it did not do.
_COMMITS_FIELD = "commits (SHAs of the commits this pass made, [] if none)"
_THIS_PASS_ONLY = (
    "files_changed and commits cover THIS pass only ([] when it had nothing to add); the "
    "engine checks them against git and fails a stage whose reported work is not on the branch."
)

# The collapsed stages. Templates are deliberately terse, goal-plus-constraints
# (newer models do better with that than enumerated micro-steps — design-doc §2).
STAGE_SPECS: dict[Stage, StageSpec] = {
    Stage.INTAKE: StageSpec(
        stage=Stage.INTAKE,
        model_role=Role.CHEAP_SHELL,
        schema_ref="intake",
        agent_role=None,
        timeout_s=1800,  # worktree prep + a REAL baseline test run (bounded at 900s itself)
        checkpoint=True,  # the baseline anchor: implement's first retry resets here
        deterministic=True,  # run by the engine's shell runner, not a model
        template=(
            "Prepare an isolated worktree/branch for this task and capture a test "
            "baseline using the project's test commands. Do not implement anything.\n"
            "Return: branch, worktree, baseline_captured."
        ),
    ),
    Stage.SCOPE: StageSpec(
        stage=Stage.SCOPE,
        model_role=Role.DEEP_REASON,
        schema_ref="scope",
        agent_role="scope",
        timeout_s=600,  # deep reasoning, no file edits
        effort=Effort.HIGH,  # feasibility + planning is a hard-reasoning stage (#96)
        # #303: SCOPE's contract is identical in kind to REVIEW's — read the repo, return a
        # plan — so it gets the same posture. "Do not implement anything" was a prompt
        # convention; a stray scope-time edit is invisible in the implement diff and lands in
        # a tree the implementer then builds on. Command execution is RETAINED for the same
        # reason REVIEW keeps it: scoping means reading the code, grepping it, and checking
        # what the suite does today. On codex this means `--sandbox read-only`, which fails a
        # scope-time command that writes (a dep install, a cache warm) — the deliberate price
        # of real enforcement on that lane, identical to REVIEW's.
        tool_policy=ToolPolicy(allow_file_writes=False),
        template=(
            "Understand the change, decide feasibility, and produce a minimal task "
            "plan. If genuinely blocked, say so. For a task too large to survive as one "
            "all-or-nothing change, also emit a child-task DAG; do not decompose routine "
            "work. Child ids are local to this plan and dependencies must be acyclic.\n"
            "Also declare `files`: the repo-relative paths you expect the implementation "
            "to MODIFY (not the ones you merely read). The engine serializes tasks whose "
            "declared files collide instead of fanning them out into a merge conflict "
            "(#377), so name the real edit surface — a file you omit is a file another "
            "task may rewrite underneath you.\n"
            "A path may instead be given as {\"path\": \"...\", \"mode\": "
            "\"append\"|\"rewrite\"} to say what KIND of edit it is. Use `append` when "
            "your edit purely ADDS a self-contained block and touches no existing line, "
            "shared constant, signature or import in that file. Adding a section, entry or "
            "row to an existing doc is the standard case: declare it `append`. A new test "
            "case qualifies too. Use `rewrite` for an edit that changes existing lines; it "
            "is also the default and what a bare string means. Two tasks that both declare "
            "`append` on a file run in parallel; any `rewrite` on a path serializes "
            "everything else on it. On a code file, when in doubt say `rewrite`: "
            "over-serializing costs some parallelism, while a wrong `append` costs a broken "
            "merge. A doc edit that only adds content needs no such caution, because the "
            "worst case is a textual conflict that surfaces at merge. The engine also treats "
            "paths the project marks parallel-safe as `append`, whatever you declare here.\n"
            "List in `cut_work` what this task will not do, and the engine files each item "
            "as an issue when the task finishes. A step on live data or systems the harness "
            "may not touch is a `human_step`, with the steps in `why`: never plan it into "
            "IMPLEMENT. Anything the task asks for that the plan leaves out, including a "
            "requirement added in an issue comment, is `deferred`. No stage files issues, so "
            "the plan must not say that one will.\n"
            "Design with speed in mind, and say how in `performance`: a short note on "
            "whether the work touches a latency-sensitive path and, if it does, the choices "
            "that decide its speed — waits and polling, blocking calls, round trips, how "
            "components hand data to each other, what can run in parallel — and what to "
            "avoid. Keep it to a line when the work is off the hot path (\"not on a "
            "latency-sensitive path\" is a complete note).\n"
            "If the task is large but should still ship as one change, set "
            "`implementation_budget` to `long` to give IMPLEMENT 60 minutes instead of 30 "
            "(#615); omit it otherwise.\n"
            "Return: feasible, blocked_reason, plan (list of prose subtasks), files (list "
            "of repo-relative paths, or {path, mode} objects), performance (string), "
            "optional cut_work (list of {title, why, kind: deferred|human_step}), "
            "optional implementation_budget (standard|long), and optional subtasks (list "
            "of {id, description, agent, quality_tier: full|light|none, "
            "implementation_budget: standard|short|long, depends_on: [local ids]})."
        ),
    ),
    Stage.IMPLEMENT: StageSpec(
        stage=Stage.IMPLEMENT,
        model_role=Role.DEEP_REASON,
        schema_ref="implement",
        agent_role="implement",
        timeout_s=1800,  # the heavy stage: multi-file edits + commits
        checkpoint=True,
        effort=Effort.HIGH,  # the heavy reasoning stage (#96)
        # #382: IMPLEMENT owns design-rationale docstrings (the "why" of a choice). DELIVER's
        # docstring pass owns API description. There is deliberately NO "front-load the why"
        # clause here: IMPLEMENT already writes 99.7% of rationale docstrings unprompted, and
        # rationale density measured no effect on review time or cost. Data in
        # docs/reviews/2026-10-10-design-rationale-docstrings-review-speed.md.
        template=(
            "Implement the change and commit it. Follow the scope plan in the context "
            "above if present; if none (lite/micro), implement the task spec directly "
            "as a single change. If the context carries a `performance` note, build to it.\n"
            "Boy-scout, bounded: fix TRIVIAL issues WITHIN the blast radius of your own "
            "change in place — a docstring your edit made stale, a guard or type on a "
            "line you are already touching — and do NOT file them as follow-ups. But stay "
            "bounded: if a fix would grow the diff into a new subsystem or add real risk, "
            "it is NOT a boy-scout fix — leave it for the reviewer to record as a "
            "legitimate follow-up.\n"
            "If the work is ALREADY done on the base and nothing is left to change, commit "
            "nothing, return committed=false, and name in `summary` the commit or code that "
            "already does it: that ends the task, and the summary is posted on the issue. "
            "If the task CANNOT be done as specified, do not force a bad change: set "
            "`blocked_reason` to what blocks it and what a human must decide, which parks "
            "the task for a human. Without a blocked_reason, committed=false means already "
            "done, never unfinished or blocked.\n"
            "If the task spec or a review issue asks the PR to state something, write that text "
            "in `pr_notes`, which DELIVER puts in the PR description. Nothing in `summary` or a "
            "commit message reaches it.\n"
            "If you leave out something the task asks for, list it in `cut_work`: `deferred` for "
            "code work, or `human_step`, with the steps in `why`, for an operation on live data "
            "or systems you may not touch. The engine files each item as an issue; a mention in "
            "`summary` or a commit message files nothing. Ideas the task did not ask for are not "
            "cut work: leave those to the reviewer.\n"
            f"Return: files_changed, {_COMMITS_FIELD}, summary, committed, blocked_reason only "
            "when blocked, pr_notes only when the PR must state something, and cut_work (list of "
            "{title, why, kind: deferred|human_step}) only when you left something out. "
            f"{_THIS_PASS_ONLY}"
        ),
    ),
    Stage.SIMPLIFY: StageSpec(
        stage=Stage.SIMPLIFY,
        model_role=Role.CHEAP_SHELL,
        schema_ref="simplify",
        agent_role="simplify",
        timeout_s=900,
        checkpoint=True,
        effort=Effort.MEDIUM,
        template=(
            "Make one bounded simplification pass over the implementation already in the "
            "working tree. Remove needless indirection, duplication, and accidental "
            "complexity without changing behavior or expanding scope. Run focused checks "
            "when useful and commit any simplification; a clean no-op is valid.\n"
            f"Return: files_changed, {_COMMITS_FIELD}, summary, committed. {_THIS_PASS_ONLY}"
        ),
    ),
    Stage.OPTIMIZE: StageSpec(
        stage=Stage.OPTIMIZE,
        model_role=Role.DEEP_REASON,
        schema_ref="optimize",
        agent_role="optimize",
        # The roster role (#519) is also the OPT-IN: a project whose ``agent_for`` returns
        # nothing for "optimize" never gets the stage in a pipeline at all, so this spec is
        # inert there rather than conditionally defined.
        # A REASONING pass, not a measure-edit-measure loop: classify impact, read the change
        # for where time goes, make the clear local fixes. Measuring is optional, so the old
        # 1800s (sized for repeated profiling runs) is more than the work needs; 1200 matches
        # TEST's bound for a pass that edits, runs focused checks, and commits, while still
        # leaving room for a cheap timing run. An ``impact: none`` pass exits in a minute or two.
        timeout_s=1200,
        checkpoint=True,
        # Judging where time goes across a call path (an O(N) scan in a loop, a blocking call
        # where batching fits) is the same reasoning class as IMPLEMENT, so it gets
        # IMPLEMENT's role and effort rather than SIMPLIFY's.
        effort=Effort.HIGH,
        template=(
            "Make a speed pass over the change already in the working tree, for a project "
            "where speed is part of the product. Your job is to keep the whole system from "
            "getting slower, not to chase a benchmark number.\n"
            "First classify the change's `impact`: `hot_path` (it changes a latency-sensitive "
            "path), `local` (it sits near one, or is code where speed still matters), or "
            "`none` (offline tools, docs, tests only, one-off scripts). Use the scope "
            "`performance` note in the context above if present. If `none`, commit nothing "
            "and return right away.\n"
            "Otherwise reason about where time goes in the changed code: algorithmic "
            "complexity (an O(N) lookup that could be O(1)), repeated work, needless "
            "waits/sleeps/polling, I/O inside loops, blocking calls where async or batching "
            "fits, needless copies. Fix the clear local wins directly and commit them, each "
            "with a one-line rationale in `changes`. Measure when it is cheap and helps you "
            "decide; it is not required to keep a change. A clean no-op is valid. Preserve "
            "behavior: a faster wrong answer is a regression.\n"
            "Fix locally; for anything cross-cutting, suggest. Do NOT restructure across "
            "subsystems here — a process-pool restructure, a shared-memory layout, a "
            "different lock strategy — however clearly it is the right answer. Return each "
            "one as a suggestion instead, with the disposition you would defend: `file` to "
            "open an enhancement issue the engine files for you, `drop` if you would not "
            "spend a maintainer's time on it. Choose `file` deliberately — a suggestion a "
            "maintainer would not independently prioritize is a `drop`.\n"
            "The engine CHECKS this stage for regressions: it runs the project's declared "
            "benchmark before and after your commit and reverts the commit only if a metric "
            "gets slower beyond the project's tolerance twice in a row (or the change breaks "
            "the benchmark). A commit the project says its benchmark cannot reach is kept "
            "unmeasured. "
            "Commit everything you mean to keep: the engine discards uncommitted leftovers.\n"
            f"Return: impact (none|local|hot_path), files_changed, {_COMMITS_FIELD}, summary, "
            "committed, "
            "changes (list of {description, rationale}), optional measurements "
            "(name/before/after/unit per thing you actually timed — never an estimate), and "
            "suggestions (list of {description, rationale, disposition}). "
            f"{_THIS_PASS_ONLY}"
        ),
    ),
    Stage.TEST: StageSpec(
        stage=Stage.TEST,
        model_role=Role.CHEAP_SHELL,
        schema_ref="test",
        agent_role="test",
        timeout_s=1200,  # test/fix iterate-until-green loop
        checkpoint=True,
        effort=Effort.MEDIUM,  # diagnosing a regression, otherwise mechanical loops (#96)
        template=(
            "Run the project's tests for the changed files, fix regressions you "
            "introduced, and re-run until green or no progress. Tests listed under "
            "baseline_failures in the context above were ALREADY failing at base — "
            "inherited, not yours: do not fix them and do not count them against this "
            "change. Tests under baseline_flaky failed at base but passed on a re-run: "
            "they are unreliable, so re-run one that fails before treating it as caused.\n"
            "Return: passed, failures (list of failing test ids), validation_notes (what "
            "ran and what failed). If you fixed anything, commit it and also return "
            f"files_changed and {_COMMITS_FIELD}; omit both when you only ran tests. "
            f"{_THIS_PASS_ONLY}"
        ),
    ),
    Stage.DELIVER: StageSpec(
        stage=Stage.DELIVER,
        model_role=Role.REVIEW,
        schema_ref="deliver",
        # Generic docstring agent (fix D13, no phpdoc-writer). It owns API description and
        # stale-doc refresh, not design rationale, which IMPLEMENT owns (#382).
        agent_role="docstring",
        timeout_s=600,  # docstrings + open a PR
        checkpoint=True,
        effort=Effort.LOW,  # mechanical prose + `gh pr create` — the cheap stage (#96)
        template=(
            "Add/refresh docstrings for changed source, then open a pull request for "
            f"the task branch. {_DELIVER_BASE_SENTENCE}{_DELIVER_CLOSES_SENTENCE}If the context above "
            "already shows a pr_url for this task (a review fix cycle), treat it only "
            "as a selector: run `gh pr view <url> --json state,headRefName,baseRefName` "
            "and reuse it only when it is OPEN and its head is the task branch. If it "
            "is CLOSED/MERGED or names another head, look for another OPEN PR for the "
            "task branch; otherwise open a replacement against the same base named "
            "above. Before this stage the engine merges the current base into the task "
            "branch and re-runs its tests (#585), so do not merge or rebase here. "
            "Never open a duplicate.\n"
            "Return: pr_number, pr_url."
        ),
    ),
    Stage.REVIEW: StageSpec(
        stage=Stage.REVIEW,
        model_role=Role.DEEP_REASON,
        schema_ref="review",
        agent_role="review",
        timeout_s=600,  # read the PR + judge
        effort=Effort.MEDIUM,  # careful judgment over a bounded diff (#96)
        # #272: the first stage with a declared tool posture (SCOPE joined it in #303). A
        # reviewer must not be able to mutate the LIVE tree it is judging — otherwise the
        # verdict is about a tree the reviewer changed, and that write is invisible in the
        # implement-stage commit produced. Command execution is RETAINED deliberately (the
        # issue's explicit trade-off): an adversarial verifier refutes a finding by running
        # the suite. #301 additionally runs every in-process reviewer in its own disposable
        # copy/port block, so Bash writes and test artifacts are discarded. Inherited by every
        # finder and verifier sub-call via ``review_panel._sub_item``.
        tool_policy=ToolPolicy(allow_file_writes=False),
        template=(
            "Review the PR (see pr_url in the context above) against the task goal and "
            "code quality. Assess the goal criterion-by-criterion and check for "
            "regressions; approve only if it achieves the goal without regressions. "
            "INDEPENDENTLY verify the change's tests: would they fail if it regressed, or are "
            "they vacuous/tautological/always-green? You are a different agent from the one "
            "that wrote them, which is the point; see Reporting tests_meaningful below. "
            "Separately, record any NON-BLOCKING findings (nits, edge cases, polish, "
            "follow-on ideas) that must not hold up this PR, and CLASSIFY each with a "
            "`disposition` against the filing bar — would a maintainer put this on the "
            "backlog if they'd noticed it independently, without staring at this exact "
            "diff? `file` only if it clears that bar: out-of-scope (different subsystem / "
            "needs its own design) OR non-trivial (real work/risk). NEVER `file` these — "
            "they are `drop` (or `fixup` if trivial-in-blast-radius): cosmetic "
            "consistency ('move X to match Y', rename for symmetry), speculative "
            "tunability (expose knobs nobody asked for), premature instrumentation "
            "(dashboards/metrics for a feature not yet exercised), redundant convenience "
            "(a wrapper for already-exposed capability). `fixup` for a "
            "trivial nit inside the change's blast radius (a docstring its edit made "
            "stale, a guard/type on a touched line) — do NOT inflate these into tickets; "
            "the engine APPLIES them by re-opening implement→…→review ONCE for all of "
            "them, so use it whenever you want the nit actually fixed. `fix_now` is noted "
            "in the completion note and NOT applied — prefer `fixup`. `drop` for a "
            "real-but-untracked observation. The engine files only `file` findings (up to "
            "a small per-task cap); omitting `disposition` means noted, not filed. Filing "
            "requires an explicit `file`. The engine surfaces the rest in the completion "
            "note, so nothing is silently dropped without ballooning the backlog. Do NOT "
            "restate one idea as both a non_blocking finding and the `improvement` below "
            "— pick one.\n"
            "Finally — the self-improvement loop — step back from THIS PR and propose: "
            "(a) improvement — the single highest-value forward-looking enhancement this "
            "task suggests for the PROJECT/roadmap. Emit one ONLY if a maintainer would "
            "independently prioritize it (a concrete trigger / demonstrated need); do NOT "
            "emit speculative tunability, premature instrumentation, or convenience "
            "wrappers for already-exposed capability. Classify it with a `disposition`: "
            "an explicit `file` files it as an enhancement issue; omitting disposition "
            "means noted, not filed; `fixup` means apply it as a trivial in-place change "
            "in THIS PR (do not file); `fix_now`/`drop` are "
            "surfaced in the completion note, not filed. Omit the improvement entirely if "
            "none clears the bar. And (b) retrospective — one lesson this task teaches "
            "about the ORCHESTRATION PROCESS itself (prompts, stages, tooling, lanes). "
            "A lesson may be SUBTRACTIVE, and those are the easy ones to miss: a rule, "
            "directive, or prompt clause that never fired on this task, fired but changed "
            "nothing, contradicts another, or is one the agent kept violating — the last "
            "of which wants structural enforcement (a check the harness runs) or removal, "
            "never a louder restatement of the same rule. Harness prose accretes a clause "
            "per incident and nothing removes them, so propose the deletion when you see "
            "one. When the lesson names a concrete harness artifact, include target "
            "{kind: stage-template|agent|skill|stage-schema|kit, ref: artifact name}; "
            "Omit either if nothing genuine stands out — do not pad.\n"
            "Return: approved, issues (blocking; empty when approved — each an object "
            "{severity: critical|important|suggestion, file, line, description, "
            "suggested_fix}; a rejection re-runs implement→…→review with your issues as "
            "learnings, so make them concrete and actionable; suggestion-only rejections "
            "auto-approve), tests_meaningful (bool or null), mutation_checks (list of "
            "{mutation, failed_tests, tests_run, blocking?, blocking_reason?}), "
            "tests_not_checked_reason "
            "(string, when no mutation settled it), non_blocking (list of {title, detail, "
            "disposition: "
            "file|fixup|fix_now|drop}; empty if none), improvement ({title, detail, "
            "disposition: file|fixup|fix_now|drop} or omitted), retrospective ({title, "
            "detail, target?} or omitted)."
        ),
    ),
}


# Frontend-file signals for the design-review lens (#62). Any changed path with one of
# these suffixes, or living under a ``frontend/`` segment, marks the change as user-facing.
# Framework-neutral so the lens fires for React/Vue/Svelte/plain-CSS projects alike.
_FRONTEND_SUFFIXES: tuple[str, ...] = (
    ".tsx", ".jsx", ".vue", ".svelte", ".css", ".scss", ".sass", ".less",
)


def _has_frontend_change(files_changed: object) -> bool:
    """True if any changed file looks user-facing (a design surface). Deterministic and
    engine-template-side: a pure function of ``files_changed``, so the same context always
    yields the same lens. Unlike the #41 docs-only tag this need not be ENGINE-lane-trusted
    — the lens only ADDS review scrutiny, so a model over- or under-reporting files can't
    exploit it to skip work (the safe direction)."""
    if not isinstance(files_changed, list):
        return False
    for f in files_changed:
        p = str(f).lower()
        if p.endswith(_FRONTEND_SUFFIXES) or "frontend/" in p:
            return True
    return False


# The design-craft criteria themselves (#62), factored out so the single-reviewer lens below
# and the #73 ``find:design`` finder body share ONE list — they must not drift. Project-
# agnostic: a project's own design-system tokens (visual language, component library,
# theme rules) stay in the adapter's design agent; this block is the reusable craft lens only.
_DESIGN_CRITERIA = (
    "- Visual hierarchy: size/weight/spacing guide attention; the primary element reads first.\n"
    "- Spacing & alignment: a consistent scale (e.g. an 8pt grid), no arbitrary one-off values.\n"
    "- Consistency & reuse: reuse existing components/patterns/tokens over reinventing them.\n"
    "- Accessibility: sufficient contrast, keyboard operability, visible focus, labels/roles, "
    "adequate tap targets; never rely on color alone.\n"
    "- Responsive behavior: works across viewport sizes and larger text; no fixed heights on "
    "text containers; graceful with more/less content.\n"
)

# Project-agnostic design-review criteria injected into the REVIEW prompt when the change
# touches frontend files (#62).
_DESIGN_REVIEW_LENS = (
    "\n\n## Frontend change: apply the design-review lens\n"
    "This change touches user-facing files (per files_changed above). Beyond correctness, "
    "review the design craft:\n"
    + _DESIGN_CRITERIA
    + "Treat these as review criteria — blocking only when a change materially harms usability "
    "or accessibility; otherwise record them as non-blocking polish."
)


def _impacted_tests_directive(files: Sequence[str]) -> str:
    """The #558 TEST-stage block naming the adapter-mapped impacted test files."""
    listed = "\n".join(f"- {f}" for f in files)
    return (
        "\n\n## Impacted tests\n"
        "The project adapter maps this change's files to these tests. Run them as the "
        "tests for the changed files; widen to the full suite if the change reaches "
        "beyond them.\n"
        f"{listed}"
    )


# The model-lane TEST stage's verdict comes from the engine's own run of the declared test
# commands (``adapters/execution/test_verdict.py``). Saying so removes the model's reason to
# run the whole suite itself, which is how a serial run of a parallel-declared suite timed a
# green task out twice on prediction run batch-s-420-233-421-422-423.
_TEST_VERDICT_VERIFIED_DIRECTIVE = (
    "\n\n## Who decides pass/fail\n"
    "When this stage returns, the engine runs the project's declared test commands (listed "
    "under Project commands) over this worktree, and that run decides whether TEST passes. "
    "Do not run the whole suite yourself: run the specific tests you need to find and fix "
    "regressions, then commit and return. If you do need a wide run, use the declared command "
    "exactly as written."
)


def _recorded_pr_notes_directive(notes: str) -> str:
    """The IMPLEMENT block showing a fix cycle the notes an earlier pass recorded (#661).

    A fix cycle starts a fresh session, so without this it could not extend or correct them."""
    return (
        "\n\n## PR notes already recorded\n"
        "An earlier pass recorded the text below for the PR description, and DELIVER keeps it "
        "there if you leave `pr_notes` out. If it is now wrong or incomplete, return the whole "
        f"corrected text in `pr_notes`, which replaces it.\n\n{notes}"
    )


def _deliver_pr_notes_directive(notes: str) -> str:
    """The DELIVER block carrying IMPLEMENT's notes into the PR description (#661)."""
    return (
        "\n\n## Notes for the PR description\n"
        "Include the block below in the PR description as written, with its marker comments. "
        "If you are reusing an open PR, update its description with `gh pr edit`: replace the "
        "block between the same markers, or append this one if there is none, and leave the "
        "rest as it is. Change the text only where an instruction above forbids a closing "
        f"keyword.\n\n{render_notes_section(notes)}"
    )


_CUT_WORK_WHY_CHARS = 500  # per item in a prompt; the filed issue carries the whole text


def _cut_work_list(items: Sequence[CutWork]) -> str:
    lines = []
    for item in items:
        why = " ".join(item.why.split())
        if len(why) > _CUT_WORK_WHY_CHARS:
            why = why[:_CUT_WORK_WHY_CHARS] + " … [truncated]"
        lines.append(f"- [{item.kind}] {item.title}" + (f" — {why}" if why else ""))
    return "\n".join(lines)


def _recorded_cut_work_directive(items: Sequence[CutWork] | None) -> str:
    """The IMPLEMENT block showing what is already recorded as cut (#604), or ``""``."""
    if not items:
        return ""
    return (
        "\n\n## Cut work already recorded\n"
        "The engine will file an issue for each item below. Do not do them and do not list them "
        "again. If a review issue makes you do one after all, put its exact title in "
        f"`cut_work_done`, so that no issue is filed for it.\n\n{_cut_work_list(items)}"
    )


def _review_cut_work_directive(items: Sequence[CutWork] | None) -> str:
    """The REVIEW block naming the cuts the engine files (#604), or ``""``.

    The list is the implementer's own, so it must not read as permission to leave work out."""
    if not items:
        return ""
    return (
        "\n\n## Work this task reports leaving out\n"
        "The engine files an issue for each item below when the task finishes, so do not raise "
        "the same thing as a non-blocking finding or an `improvement`. If you must, use the "
        "item's exact title, which is how the engine avoids a second issue. Being listed does "
        "not make a cut acceptable: if the change does not achieve the task goal without an "
        f"item, report that as a blocking issue.\n\n{_cut_work_list(items)}"
    )


def _unit_suite_denied_directive(command: str) -> str:
    """The #626 IMPLEMENT block explaining the whole-suite denial.

    The CLI's refusal is its own fixed text ("Permission to use Bash ... has been denied") and
    cannot carry a reason, so the reason is stated here. It is also the only statement of the
    rule on a lane that cannot enforce it."""
    return (
        "\n\n## Full test suite\n"
        f"Do not run `{command}` in this stage: TEST runs the full suite next. Run only the "
        "tests for what you changed, by naming them, and report those results. A permission "
        "refusal of that command comes from this rule, not a broken tool, so do not reword "
        "the command to get past it."
    )


# The #41 docs-only directive, verbatim. Hoisted to a constant so the single-reviewer
# prompt (``render_prompt``) and a workflow finder prompt (``render_review_plan``) say the
# SAME thing about a deterministically-classified docs-only change — one source of truth,
# and the hoist keeps ``render_prompt``'s output byte-identical.
_DOCS_ONLY_DIRECTIVE = (
    "\n\n## Change classification: DOCS-ONLY\n"
    "This change was deterministically classified as documentation-only (every "
    "changed file is docs). It has no behavioral surface, so DO NOT apply "
    "test-coverage criteria: answer tests_meaningful null with no mutation_checks, and do "
    "not reject or hold this change for lacking new/updated tests. Judge it on documentation "
    "correctness and clarity instead."
)


# #542 (d)/#672: the mutation check AND the test-runner origin check as ONE command. Both used to
# be techniques the prompt described, and each hand-rolled version failed in a way that read as a
# result (an unsplit zsh `pytest $T`, a `__file__` print swallowed by xdist). Named by the
# absolute path of the engine's own console script, because a review workspace of another project
# has no `orchestrator` on its PATH.
def _orchestrator_cli() -> str:
    script = Path(sys.executable).with_name("orchestrator")
    return str(script) if script.is_file() else "orchestrator"


_MUTATION_CHECK_HEADING = "## The mutation-check command"


def _mutation_check_directive(project_ref: str | None) -> str:
    """The one place a prompt says how to run the command; every other block names it. REVIEW gets
    it, and an IMPLEMENT that is asked to mutate its own change (#631).

    ``project_ref`` is the run's persisted adapter. Without one the flag is omitted and the
    command uses the workspace's own ``.orchestration``."""
    project = f" --project {shlex.quote(project_ref)}" if project_ref else ""
    return (
        f"\n\n{_MUTATION_CHECK_HEADING}\n"
        f"`{shlex.quote(_orchestrator_cli())} mutation-check -C <workspace>{project} "
        "--test <test file> --mutate 'FILE:LINE:REPLACEMENT'`\n"
        "It runs the project's own test command on the `--test` files, unmutated first and then "
        "once per `--mutate` (repeat the flag for several; keep one call within your shell's time "
        "limit), and restores the file each time. "
        "Pass the narrowest test file that covers the mutated line: an unmutated run over "
        f"{DEFAULT_BASELINE_LIMIT_S:g} s is refused. Each result is `killed`, `survived`, or "
        "`not_checked` with the reason; `not_checked` is not a surviving mutation. "
        "`--origin MODULE`, with or without `--mutate`, reports where the test runner imports "
        "MODULE from and refuses when that is outside the workspace. To run another test "
        "command, put it after `--`."
    )


# #631: IMPLEMENT runs a few mutations on its own new code, so REVIEW does not spend a fix cycle
# finding them. The directive alone would be prose nobody checks: the engine records what came back
# and events a pass that added product code and ran none (``implement_self_mutation_skipped``).
_SELF_MUTATION_HEADING = "## Mutate your own new code before handing off"


def _self_mutation_directive(project_ref: str | None) -> str:
    """The #631 IMPLEMENT block, with the command it uses."""
    return (
        f"\n\n{_SELF_MUTATION_HEADING}\n"
        "Commit your change first. Then use the `mutation-check` command below, with `-C` set to "
        "this worktree, on at most FIVE of the riskiest guards, branches or connections between "
        "components that this pass added, not on every line. If a review named surviving "
        "mutations, include those. One or two calls are enough. When a mutation on required "
        "behaviour survives, add or sharpen a test and run that mutation again.\n"
        "The command edits this worktree and restores it. Check that `git status` shows no "
        "leftover mutation before your last commit. Copy each result's `mutation`, "
        "`failed_tests` and `tests_run` into `mutation_checks`, so REVIEW aims at other lines. "
        "Report only mutations you ran. Leave `mutation_checks` out if this pass added no "
        "product code, or if the command cannot read this project's test runner."
        + _mutation_check_directive(project_ref)
    )


# #390: the trust posture for a mutation check the REVIEWER runs itself. Six retrospectives
# across four runs report one failure mode: a review workspace whose environment was provisioned
# by COPY resolves the package to a SIBLING worktree's absolute path (a copied venv's launcher
# shebang, a stale editable-install .pth), so a check there can falsely PASS (the mutated file was
# never the one imported) or falsely FAIL, and identical invocations can disagree run-to-run —
# ff-v1-b24 #145 traced that last one to pytest's rootdir deciding which install answers the
# import. The structural half is already fixed for adapters declaring the #381/#391 hooks (a
# disposable REVIEW checkout discards declared artifacts, installs fresh, and origin probes fail
# closed); what the prompt still owed is the epistemics. Shared with the panel's `find:tests`
# lens so the single-reviewer and finder wordings cannot drift.
_MUTATION_CHECK_TRUST = (
    "The engine's own run of the declared test commands decided pass/fail at TEST, in the one "
    "worktree whose install is guaranteed to match its source. A review workspace can resolve "
    "the package to a SIBLING worktree, which fabricates a survived mutation and a spurious "
    "failure alike. A `killed` result proves the runner imports THIS workspace's source; when "
    "nothing was killed, run `mutation-check --origin` before trusting a survivor. If that "
    "cannot confirm it, the command cannot read this project's test runner, or identical "
    "invocations disagree, the check is INCONCLUSIVE: say so in `tests_not_checked_reason`, "
    "fall back to reading the tests, and do not answer `tests_meaningful: false` or raise a "
    "blocking issue on its strength alone."
)


# #614: the stopping rule for a mutation the tests MISS. Without one, every survivor was a
# blocking finding, each review sampled different mutations, and correct code went through a
# full implement→…→review cycle per round (pred-1141-1291 #1254/#1310; pred-1396-1382 #1378,
# where by the third pass the survivors were wording on refusal lines). The rule is stated
# here but DECIDED by the engine from `mutation_checks[].blocking` + `blocking_reason`
# (`state_machine.surviving_mutant_disposition`): a survivor never belongs in `issues`.
_SURVIVOR_STOPPING_RULE = (
    "A mutation that SURVIVED (no test failed) is not by itself a blocking issue: do NOT "
    "restate it in `issues`. Record it in `mutation_checks` and set `blocking: true` with a "
    "`blocking_reason` ONLY when it falls on behaviour the task spec requires or on a guard "
    "the project marks money-path / safety (a removed guard, a changed money, halt or refusal "
    "outcome); the reason must name which. Leave `blocking` false for every other survivor "
    "(wording, labels, tags, a path the spec does not require): the engine reports it once as "
    "a noted gap and no fix cycle opens. The engine, not you, opens a cycle from that field, "
    "and it demotes a `blocking: true` that carries no reason.\n"
)

# #614: a fix cycle that a blocking survivor opened tells the re-review which mutations to
# re-apply, so it checks that those closed instead of sampling a fresh set and finding more.
# Conditional, so a first review's prompt is byte-identical.
_NAMED_SURVIVORS_HEADING = "## Named survivors to re-check"


def _named_survivors_directive(open_mutants: Sequence[str] | None) -> str:
    """The #614 re-check block, or ``""`` when no fix cycle named a survivor."""
    named = [str(m).strip() for m in (open_mutants or []) if str(m).strip()]
    if not named:
        return ""
    listed = "\n".join(f"- {m}" for m in named)
    return (
        f"\n\n{_NAMED_SURVIVORS_HEADING}\n"
        "The previous review opened this fix cycle because these mutations survived the "
        "tests. Re-apply each one FIRST and record it in `mutation_checks` with its `mutation` "
        "string copied VERBATIM from this list and the tests that now fail on it. Judge "
        "`tests_meaningful` on these before sampling anything new, and apply the same stopping "
        "rule to any fresh survivor: `blocking: true` with a reason only on spec-required "
        "behaviour or a money-path / safety guard.\n"
        f"{listed}"
    )


# #631: what the implementer says it already closed, so REVIEW samples other mutations. The failing
# test ids are left out on purpose: an entry that carried them could be copied as REVIEW's proof.
_CLOSED_MUTANTS_HEADING = "## Mutations the implementer already closed"


def _closed_mutants_directive(
    closed_mutants: Sequence[str] | None, open_mutants: Sequence[str] | None
) -> str:
    """The #631 block, or ``""`` when the implementer closed none besides the named survivors."""
    closed = unclaimed_mutants(closed_mutants or (), open_mutants or ())
    if not closed:
        return ""
    listed = "\n".join(f"- {m}" for m in closed)
    return (
        f"\n\n{_CLOSED_MUTANTS_HEADING}\n"
        "The implementer reports that the tests fail on each mutation below. Aim yours at OTHER "
        "behaviour this change adds. The list is the implementer's own claim, not proof: an "
        "approval still needs a mutation you ran in this review. Re-apply one only if the test "
        "for it looks vacuous. Any survivors named for re-checking above are not in this list and "
        "must still be re-applied.\n"
        f"{listed}"
    )


# #624: a REVIEW retried after a timeout is handed what the timed-out attempt had already run.
# Conditional, so a review that never timed out has a byte-identical prompt.
_REVIEW_PROGRESS_HEADING = "## Progress from the timed-out review"


def _review_progress_directive(progress: str | None) -> str:
    """The #624 carry-over block, or ``""`` when no REVIEW attempt timed out."""
    if not (progress and progress.strip()):
        return ""
    return (
        f"\n\n{_REVIEW_PROGRESS_HEADING}\n"
        "An earlier REVIEW attempt of this change ran out of time before returning a verdict. "
        "Below is what it had already run, with the results. Continue from it: do not re-read "
        "files or re-run checks whose results are listed unless you must confirm one, and "
        "keep enough time to return the verdict. Findings it reached still count; re-check "
        "them briefly rather than rediscovering them.\n"
        f"{progress.strip()}"
    )


# #541: the check itself, moved here from the TEST stage, which kept restating the
# implementer's coverage claims instead of running one. Stated once for the single reviewer
# and the panel's `find:tests` lens. The aim-it-past-the-summary and single-window clauses are
# the lessons of #392 and #1028; what makes it stick is not this prose but the required
# `mutation_checks` field and `state_machine.review_proof_gate`.
_MUTATION_PROOF_RECIPE = (
    "Prove the verdict: run the `mutation-check` command below on lines of this change's "
    "source, in the foreground, and copy each result's `mutation`, `failed_tests` and "
    "`tests_run` into `mutation_checks`. The engine already ran the declared suite, and this "
    "stage has a time limit, so never run the whole suite or poll a background run.\n"
    "Derive what to mutate from the diff and the task spec, NOT from the implementer's "
    "`summary`: the hazards it names are ones the implementer already checked. Aim at "
    "behavior the diff changes that the summary does not mention. Where the plan states an "
    "exclusion rule, check that what the task targets does not fall into it. For a tool that "
    "works on one window (a night, a session), probe with input cut to that single window, "
    "not only a multi-day fixture.\n"
    "`tests_meaningful: true` needs a recorded mutation that failed a test. If no mutation "
    "can settle it, say why in `tests_not_checked_reason`: that passes, but is recorded as "
    "unproven. An approval with neither is sent back by the engine and this review re-runs.\n"
    + _SURVIVOR_STOPPING_RULE
)


# #541: interactive REVIEW runs outside the in-process disposable copy (the same lanes that
# cannot enforce its write-denying posture), so a mutation there would edit the tree being
# judged. Conditional, so every other lane's prompt omits it.
_NO_DISPOSABLE_WORKSPACE_DIRECTIVE = (
    "\n\n## No disposable workspace on this lane\n"
    "This lane runs REVIEW in the task's live worktree, so do NOT apply a mutation here: a "
    "leftover edit would land in the tree you are judging. Judge `tests_meaningful` by reading "
    "the tests, leave `mutation_checks` empty, and set `tests_not_checked_reason` to say the "
    "lane has no disposable workspace."
)


# The #13/#168/#261/#541 tests_meaningful directive for the single-reviewer REVIEW prompt.
# Hoisted next to _DOCS_ONLY_DIRECTIVE for the same reason: one wording, one place.
#
# #261: the no-verdict carve-out is scoped EXPLICITLY to a genuinely absent test surface. An
# older, broader wording let a reviewer on a lite-lane task with 7 new tests skip the judgment
# while the deterministic TEST runner deferred to REVIEW. The `false`-is-a-rejection warning
# stays (it is what #144/#168 exist for) — it just does not double as an excuse to skip it.
_TESTS_MEANINGFUL_DIRECTIVE = (
    "\n\n## Reporting tests_meaningful\n"
    "JUDGE `tests_meaningful` whenever this change has tests you can read — including tests "
    "it adds, changes, or should have added. No other stage judges this: TEST only runs them. "
    "Answer null ONLY when there is genuinely NO test surface: a docs/config-only change, or "
    "nothing behavioral that any test could exercise, and say so in "
    "`tests_not_checked_reason`.\n"
    + _MUTATION_PROOF_RECIPE
    + "Do not answer `false` merely because a change has no tests to judge: a literal `false` "
    "reads as a rejection for having vacuous tests and drives a fix cycle. `false` means "
    "\"there ARE tests and they would NOT fail if this change regressed\".\n"
    + _MUTATION_CHECK_TRUST
)


# #390: the engine already knows at dispatch whether REVIEW's workspace will be
# origin-verified — it events `worktree_origin_verification_skipped` when the project
# declares neither #391 hook — but that fact reached only events.jsonl, never the reviewer
# who is about to run commands in the unverified workspace. Conditional, so a verified
# review's prompt stays byte-identical (the #302 ``tool_posture_unenforced`` precedent), and
# it only ADDS caution, so a wrong flag cannot buy a thinner review.
#
# #411 rewrote it from a CAVEAT into an ORDERING. The #390 wording put the origin check in a
# trailing conditional clause ("where you cannot ground it that way…"), and 20+ retrospectives
# across ten runs show what a reactive framing buys: reviewers ran it only once a result
# already looked wrong. ff-batch-20260903-1724 #232 is the clean statement of it — the probe
# caught a sibling-worktree mismatch, but only because that reviewer happened to run it, and
# its own lesson was that a check framed as a fallback "is easy to skip on a run where nothing
# seems anomalous". So the check now leads, with an explicit "before any command you rely on",
# and the two remedies live runs actually proved (module invocation past the console-script
# shim, ff-v1-b32 #258 / ff-v1-b21 #100; corroborating in the tree the runner really reads
# when it is clean and at the same commit, ff-batch-20260903-2004 #249) replace the single
# "prefer reading the diff" exit. The reported `workspace_origin` is the structural half: a
# skipped check becomes a warning-grade event instead of an invisible omission, because #390
# proved that prose alone does not hold.
_WORKTREE_ORIGIN_UNVERIFIED_DIRECTIVE = (
    "\n\n## This workspace's toolchain origin was NOT verified\n"
    "This project declares no worktree-origin hooks, so nothing has proven that the test "
    "runner and the imported source in this workspace come from THIS checkout rather than "
    "another worktree's copied environment.\n"
    "**Do this FIRST, before any test, lint, or mutation command whose result you will rely "
    "on — not after one looks suspicious:** run `mutation-check --origin` on a module this "
    "change touches. A `killed` mutation is the same proof.\n"
    "If it reports a path OUTSIDE this workspace, every command result here is about "
    "somebody else's code, and the mismatch is structural rather than a fluke of this task. "
    "Two remedies have worked: invoke the runner as a MODULE through the interpreter "
    "(`-- python -m <runner>`) instead of its console-script shim, whose baked shebang is "
    "usually what points at the other worktree; or, when the tree the runner actually reads "
    "is clean and at the identical commit — check that, do not assume it — re-run the check "
    "there and say that is what you did. Where you can do neither, prefer reading the diff "
    "and the tests over a sandbox result you cannot attribute.\n"
    "Report the outcome as `workspace_origin`: `confirmed` (the runner resolved into this "
    "workspace), `mismatched` (it resolved elsewhere), or `not_checked`. An omission is "
    "recorded as not checked and evented — it does not read as confirmed."
)


# #385: a REUSED worktree can inherit UNCOMMITTED work from a previous, dead run — the
# engine reports it (intake's `inherited_changes`) but deliberately neither resets nor adopts
# it, because it cannot tell a finished implementation from a half-write. Stated in-band
# because the folded context line alone is a fact without an instruction, and the live
# near-miss was exactly that: SCOPE found ~2,400 lines of finished, uncommitted work only
# because it ran `git status` on its own initiative — IMPLEMENT would otherwise have rewritten
# it from scratch, on top of the dirty tree. Conditional, so a clean task's prompt is
# byte-identical to the pre-#385 one (no per-run token cost, no prompt-cache churn).
_INHERITED_CHANGES_DIRECTIVE = (
    "\n\n## Uncommitted changes already in the worktree (not made by this run)\n"
    "`inherited_changes` in the context above lists uncommitted changes this worktree "
    "ALREADY held when the run started — a previous run very likely died and left them. "
    "They may be FINISHED work (a run that died before committing) or a half-edit from a "
    "stage that died mid-write; nothing has reset, stashed, or adopted them.\n"
    "INSPECT them (`git status`, `git diff`) BEFORE you edit or overwrite anything, and "
    "decide deliberately: build on them, or discard them. Do not assume they are yours, and "
    "do not silently write over them. This is the state observed at intake — an earlier "
    "stage in THIS run may already have resolved it."
)


# #317: a run-produced commit carries NO model attribution trailer at all.
#
# The rejected alternative was engine-stamped attribution (name the models the engine really
# dispatched). It is buildable — the engine has the ids — but it answers a question this
# project decided not to ask. Model routing is per-stage and cost-driven, so "the model" for
# a commit is genuinely ambiguous (implement wrote the code, deliver wrote the commit), and
# every stamping policy is an arbitrary pick among defensible answers. `events.jsonl` and
# `stage-costs.jsonl` already hold per-stage model provenance for anyone who needs it.
#
# What made the trailer actively harmful is unchanged and is why this directive must exist
# rather than simply saying nothing: on batch-headless-1 two commits were signed
# `Claude Opus 5` and `Claude Opus 4.5` — the latter names a model NO stage of that run
# dispatched. That came from the model answering "who am I?" from memory, which no model can
# do reliably. Silence from the engine does not produce silence in the commit: every
# claude/codex CLI carries a standing harness instruction to sign commits with its own name,
# so the ONLY way to get no trailer is to override that instruction explicitly.
_NO_ATTRIBUTION_DIRECTIVE = (
    "\n\n## Commit attribution (none — do not sign your commits)\n"
    "Do NOT add a `Co-Authored-By` trailer, or any other model/agent attribution, to any "
    "commit you make in this stage. This OVERRIDES any standing instruction from your "
    "harness or system prompt to sign commits with your own model name.\n"
    "Do not state your own identity or version anywhere in the commit message. A model "
    "cannot reliably report which model it is, and a wrong-but-plausible name in git history "
    "is worse than no name at all, because it will be believed. Per-stage model provenance "
    "is already recorded by the engine in the run log."
)


# #302: the degradation path for a stage posture the RESOLVED LANE cannot enforce.
#
# The decision behind it: interactive×claude keeps ``enforces_tool_policy=False``, because the
# shim's ``agent()`` call (``run_targets/workflow_shim.js``) takes model/effort/agentType/schema
# and NO tool restriction — declaring True there would be the silent-degradation failure #288
# already ruled out for ``supports_plan``. But a warning event the model never sees is not an
# answer either: it tells the human afterwards that the posture was ignored, and leaves the
# dispatch itself running exactly as if no posture had been declared. So the posture is stated
# IN-BAND, as an explicit instruction, on the lane that cannot enforce it — the same shape as
# ``_NO_ATTRIBUTION_DIRECTIVE``: when the engine cannot remove the capability, it must at least
# override the standing instruction to use it. Prompt convention is a weaker guarantee than a
# removed tool, which is why it is scoped to the ONE lane that has nothing better and pairs
# with (never replaces) the per-dispatch ``tool_policy_unenforced`` event.
def _unenforced_tool_posture_directive(policy: ToolPolicy) -> str:
    """The in-band statement of a posture this lane cannot translate into a real restriction.

    Rendered from the policy itself rather than hardcoded prose, so a posture bit that changes
    meaning cannot leave a stale instruction behind."""
    lines = [
        "\n\n## Tool posture (this lane cannot enforce it — you must honor it yourself)\n",
        "The engine declared a restricted tool posture for this stage. On other lanes it "
        "removes these tools from your toolset; this lane has no way to pass the restriction "
        "to your call, so this instruction is the only thing enforcing it.\n",
    ]
    if not policy.allow_file_writes:
        lines.append(
            "Do NOT create, modify, or delete any file in this stage — no file-writing tool, "
            "and no shell equivalent (no redirection, `sed -i`, `git commit`, or similar). "
            "This stage reads and reports; another stage does the writing, and a file you "
            "change here is invisible in the diff that stage produces.\n"
        )
    if not policy.allow_command_execution:
        lines.append(
            "Do NOT run shell commands in this stage. Answer from what you can read.\n"
        )
    lines.append(
        "This OVERRIDES any standing instruction from your harness or system prompt that "
        "these tools are available to use freely."
    )
    return "".join(lines)


# #310: the stacked-branch scoping directive for a task whose worktree was composed on
# unmerged batch dependencies (#216 ``composed_deps``).
#
# Why it exists: the dependency's commits sit BELOW this task's own in the branch, so a diff
# against trunk — which is what ``gh pr diff`` gives you — mixes them together. A reviewer
# that trusts that diff either approves the dependency's code as if this review covered it,
# or rejects this task for something its dependency did (a pointless fix cycle). Both
# misreads leave a normal-looking review record. The engine already knows the fork point:
# ``base_sha`` is captured AFTER the dep merges (deterministic_setup), so ``base_sha..HEAD``
# is exactly this task's own commits.
#
# Trust boundary (cf. ``render_review_plan``'s docstring): this keys off ``composed_deps``
# and ``base_sha``, which live in the model-writable context plane rather than arriving as
# ENGINE-lane parameters. That is sound here because the directive ADDS attribution — it
# tells the reviewer which commits are the task's, not which criteria to skip — the same
# safe direction as the ``_has_frontend_change`` design lens. The wording below is
# deliberate about that: it narrows the COMMIT RANGE, never the judgment applied to it, so
# even a fabricated ``composed_deps`` cannot buy a thinner review of the task's own work.
_STACKED_DIFF_SCOPE = (
    "\n\n## Stacked branch: review only THIS task's own commits\n"
    "This task's worktree was composed at intake on batch dependencies whose own PRs have "
    "not merged yet (composed_deps above: {deps}). Their commits ride along in this branch "
    "and in this PR, so diffing against the trunk — `gh pr diff <n>` included — shows their "
    "changes mixed in with this task's.\n"
    "{scope}"
    "Judge this task's own commits ONLY: do not reject this task for a change its dependency "
    "made, and do not treat the dependency's code as reviewed here (it is under review on "
    "its own PR). This narrows WHICH COMMITS are yours — it does not narrow what you must "
    "judge within them: every criterion above still applies in full to that range."
)

# The scope sentence when the fork point is known — the normal case.
_STACKED_DIFF_RANGE = (
    "Scope your reading to `{base_sha}..HEAD` in the task's worktree (`git diff "
    "{base_sha}..HEAD`, or `git log {base_sha}..HEAD` and `git show` per commit). "
    "Everything at or below `{base_sha}` belongs to the dependencies.\n"
)

# The degraded sentence when intake recorded no usable base SHA: still tell the reviewer the
# PR diff is not the task's change, and how to work out the boundary without one.
_STACKED_DIFF_NO_BASE = (
    "Intake recorded no usable base SHA for this task, so work the boundary out yourself "
    "before reviewing: `git log --oneline` in the task's worktree and exclude the commits "
    "belonging to the dependency branches named above (`git log <dependency-branch>` shows "
    "them). Do not take the raw PR diff for this task's change.\n"
)


# #665: a reverted OPTIMIZE commit may have carried a correctness fix along with its speed work
# (#586), and nothing after the revert would look for it. Conditional, and it only ADDS something
# to check, so reading it from the context is the safe direction (see the stacked block above).
_OPTIMIZE_REVERTED_DIRECTIVE = (
    "\n\n## The engine reverted an OPTIMIZE commit\n"
    "`optimize_reverted` in the context above names a commit the engine took off this branch, "
    "why, and the files it changed. Read its diff with the `git diff` command given there. Look "
    "for changes that were not about speed: a correctness fix, a guard, a test. If this task "
    "needs one of them and the branch does not have it, report that as an issue. Do not ask for "
    "the speed change itself back. If git no longer has the commit, say so in your review "
    "rather than assuming it held only speed work."
)


def _optimize_reverted_directive(context: dict | None) -> str:
    """The #665 block for REVIEW, or ``""`` when no OPTIMIZE commit was reverted."""
    note = (context or {}).get("optimize_reverted")
    return _OPTIMIZE_REVERTED_DIRECTIVE if isinstance(note, str) and note.strip() else ""


def _inherited_changes_present(context: dict | None) -> bool:
    """True when intake reported uncommitted work the worktree inherited (#385).

    Pure and tolerant of the shapes the context plane can hold (the value is folded from a
    stage output, so it is not typed): a bare string, a non-sequence, blank entries. False
    for clean / ``n/a`` / unreadable trees, so those prompts stay byte-identical.
    """
    raw = (context or {}).get("inherited_changes") or []
    if isinstance(raw, str):
        raw = [raw]
    if not isinstance(raw, (list, tuple)):
        return False
    return any(str(entry).strip() for entry in raw)


def _composed_deps(context: dict | None) -> list[str]:
    """The unmerged dependency branches this task was composed on, from the folded context."""
    raw = (context or {}).get("composed_deps") or []
    if isinstance(raw, str):
        raw = [raw]
    if not isinstance(raw, (list, tuple)):
        return []
    return [str(d).strip() for d in raw if str(d).strip()]


def _stacked_diff_directive(context: dict | None) -> str:
    """The #310 stacked-branch scoping block, or ``""`` for an unstacked task.

    Pure and deterministic: a function of the folded ``composed_deps``/``base_sha`` only, so
    an unstacked task's prompt is byte-identical to what it was before #310. Tolerates the
    shapes the context plane can actually hold — a bare string dep, a non-sequence, blank
    entries — because ``composed_deps`` is folded from a stage output rather than typed.
    """
    deps = _composed_deps(context)
    if not deps:
        return ""
    base_sha = str((context or {}).get("base_sha") or "").strip()
    scope = (
        _STACKED_DIFF_RANGE.format(base_sha=base_sha) if base_sha else _STACKED_DIFF_NO_BASE
    )
    return _STACKED_DIFF_SCOPE.format(
        deps=", ".join(f"`{d}`" for d in deps),
        scope=scope,
    )


# #655: a re-review whose fix changed only tests, only docs or nothing reads that fix, not the
# whole branch again. ENGINE-trusted: the range and the files come from the engine's own git
# read. It takes the place of the stacked-branch block (#310), whose wider range contradicts it.
_FIX_CYCLE_HEADING = "## Re-review: read the fix, not the whole PR"
_FIX_CYCLE_FILES_SHOWN = 20
_FIX_CYCLE_CHANGED = {
    "tests-only": "only test files (and possibly docs)",
    "docs-only": "only documentation",
    "empty": "no file at all",
}


def _fix_cycle_review_directive(
    cycle: FixCycle | None, context: dict | None, *, proof: bool
) -> str:
    """The #655 range block, or ``""`` for a review that reads the whole change. ``proof`` adds
    the mutation-proof paragraph, for a prompt that asks for one."""
    if cycle is None:
        return ""
    files = cycle.changed_files
    listed = ", ".join(f"`{f}`" for f in files[:_FIX_CYCLE_FILES_SHOWN])
    if len(files) > _FIX_CYCLE_FILES_SHOWN:
        listed += f" and {len(files) - _FIX_CYCLE_FILES_SHOWN} more"
    text = (
        f"\n\n{_FIX_CYCLE_HEADING}\n"
        f"This task was already reviewed up to `{cycle.diff_from}`, and that review asked for "
        f"fixes. The engine checked what changed since: {_FIX_CYCLE_CHANGED[cycle.kind]}"
        f"{f' ({listed})' if listed else ''}.\n"
        f"Review that range: `git diff {cycle.diff_from}..{cycle.diff_to}` in the task's "
        "worktree, plus the product code the changed files exercise or describe. Do not "
        "re-read the rest of the PR. The findings this fix answers are `issues` in the context "
        "above and the review entries under Prior attempts below. Check each one. A finding "
        "that needed a product-code change cannot have been fixed by this range, so it is "
        "still open unless the code shows otherwise. Still report a real problem you notice "
        "outside the range.\n"
    )
    if proof:
        text += (
            "The proof requirement above is unchanged: an approval needs a mutation that "
            "failed a test, or a stated `tests_not_checked_reason`. The line to mutate is "
            "normally PRODUCT code outside this range, covered by "
            + ("the changed tests. " if cycle.kind == "tests-only"
               else "the tests this task already has. ")
            + "If survivors are named above, re-apply those first.\n"
        )
    if deps := _composed_deps(context):
        text += (
            "Commits from this task's dependency branches ("
            + ", ".join(f"`{d}`" for d in deps)
            + ") are not this task's change: do not reject it for them.\n"
        )
    return text.rstrip("\n")


def _render_value(v: object) -> str:
    """One folded context value → a compact one-line-ish string for the prompt."""
    if isinstance(v, list):
        return "; ".join(str(x) for x in v) if v else "(none)"
    if v is None:
        # A folded null is an explicit ABSTENTION, not the string "None" (#261). Render it as
        # such so a downstream prompt reads it correctly.
        return "(not reported)"
    return str(v)


def _render_context(context: dict) -> str:
    """Render the folded task context in FIXED canonical (pipeline) order so the block is
    a pure function of the values — byte-identical on replay, cache-stable across a run."""
    # Imported here (not module-scope) to keep the stage-metadata module free of an
    # import-time dependency on the state machine; the map is the single fold source.
    from .state_machine import CONTEXT_KEYS

    lines = [
        f"- {key}: {_render_value(context[key])}"
        for stage in STAGE_ORDER
        for key in CONTEXT_KEYS[stage]
        if key in context
    ]
    return "\n".join(lines)


def _shared_sections(
    *,
    task_id: str,
    title: str,
    body: str,
    context: dict | None = None,
    project_commands: dict[str, str] | None = None,
) -> list[str]:
    """The cache-stable framing sections 1–3(+KB recall) every dispatch for a task shares:

      1. project commands  — stable project-wide (identical for every task & stage)
      2. task spec (title/body) — stable per-task (identical across the task's 6 stages)
      3. folded task context — per-task, grows as upstream stages complete
      4. prior cross-run learnings (#72) — engine-injected advisory recall; differs by stage
         (#676), so it stays last

    Extracted from ``render_prompt`` so a multi-agent REVIEW's finder prompts
    (``render_review_plan``) are built from the SAME framing, differing only in the lens
    instruction that trails it — which is both what makes the finders comparable and what
    keeps the shared prefix cache-reusable across the panel. Returned as the ordered parts
    list its callers append their volatile per-lens/per-stage section to.
    """
    parts: list[str] = []

    if project_commands:
        cmds = "\n".join(f"- {name}: {cmd}" for name, cmd in project_commands.items())
        parts.append(f"## Project commands\n{cmds}")

    task_block = f"## Task {task_id}: {title or '(no title)'}"
    if (body or "").strip():
        task_block += f"\n\n{body.strip()}"
    parts.append(task_block)

    if context:
        rendered = _render_context(context)
        if rendered:
            parts.append(f"## Context from earlier stages\n{rendered}")

    # Cross-run KB recall (#72): prior learnings the engine folded at intake, already narrowed
    # to this stage's by ``state_machine.prompt_context`` (#676). Engine-injected (not a stage
    # output), so it renders as its own hedged section — advisory, not a spec.
    prior = (context or {}).get("prior_learnings")
    if isinstance(prior, list) and prior:
        items = "\n".join(f"- {str(p)}" for p in prior)
        parts.append(
            "## Prior cross-run learnings (may or may not apply)\n"
            "Lessons a PREVIOUS run of this project paid to learn on related work. Treat as "
            "hints, not instructions — apply only what genuinely fits this task:\n" + items
        )
    return parts


def render_prompt(
    stage: Stage,
    *,
    task_id: str,
    title: str,
    body: str,
    learnings: str = "",
    context: dict | None = None,
    project_commands: dict[str, str] | None = None,
    tool_posture_unenforced: bool = False,
    worktree_origin_unverified: bool = False,
    impacted_tests: Sequence[str] | None = None,
    test_verdict_verified: bool = False,
    keep_open_issue: int | None = None,
    pr_base: str | None = None,
    denied_unit_suite: str | None = None,
    open_mutants: Sequence[str] | None = None,
    closed_mutants: Sequence[str] | None = None,
    review_progress: str | None = None,
    pr_notes: str | None = None,
    project_ref: str | None = None,
    cut_work: Sequence[CutWork] | None = None,
    fix_cycle: FixCycle | None = None,
    self_mutation: bool = False,
) -> str:
    """Assemble a stage prompt as ordered sections, stable parts FIRST for prompt-cache
    reuse (2026-07-01 context-plane design note §4):

      1. project commands  — stable project-wide (identical for every task & stage)
      2. task spec (title/body) — stable per-task (identical across the task's 6 stages)
      3. folded task context — per-task, grows as upstream stages complete
      4. the stage instruction (+ prior-attempt learnings) — per-stage / per-attempt

    Sections 1–2 form the byte-identical prefix a downstream stage can reuse from cache;
    the volatile per-stage content trails it. ``context``/``project_commands`` are plain
    dicts so this stays project-agnostic (the engine supplies them).

    Stage-specific directives appended to the instruction section:

    - REVIEW + ``change_class == "docs-only"`` (#41): tells the reviewer that the
      change has no behavioral surface, so test-coverage / ``tests_meaningful`` criteria
      don't apply. The tag is set deterministically by the ENGINE-lane git diff, so a
      model cannot trigger this exemption by asserting it in its output.

    - TEST + ``impacted_tests`` (#558): names the test files the project adapter mapped
      from the task's diff, so the model runs those instead of guessing which tests cover
      the changed files. The caller passes what the engine resolved from its own git read
      and the adapter hook (``orchestrator.test_selection``); empty/None leaves the prompt
      byte-identical to the pre-#558 one.

    - TEST on a lane that re-runs the declared commands (``test_verdict_verified``): says
      the engine runs the project's declared test commands after the stage and that run
      decides pass/fail, so the model runs only targeted tests and never the whole suite
      itself. The caller passes the RESOLVED lane's ``verifies_test_verdict`` capability;
      default False keeps every other prompt byte-identical.

    - REVIEW (all tasks, #168/#261/#541): tells the reviewer to JUDGE ``tests_meaningful``
      whenever there are tests to read, to prove it with a recorded mutation, and to answer
      null — rather than ``false`` — ONLY when the change has genuinely no test surface (a
      literal ``false`` there spuriously triggers the #13 independent-test-validate reject,
      the #144 misfire). States the ``mutation-check`` command once, with the run's adapter
      (``project_ref``, #672) as its ``--project``. On a lane with no disposable workspace (``tool_posture_unenforced``)
      it also says not to mutate, and to state that as the reason.

    - REVIEW + stacked branch (#310): when the task was composed on unmerged batch
      dependencies (``composed_deps`` non-empty), names them and scopes the review to
      ``base_sha..HEAD`` — this task's own commits — because the PR's trunk-relative diff
      carries the dependencies' commits too.

    - REVIEW + a reverted OPTIMIZE commit (#665, ``optimize_reverted`` in context): tells the
      reviewer to read that commit's diff for changes that were not about speed, so a fix
      bundled into it is missed before merge rather than after.

    - REVIEW + ``fix_cycle`` (#655): the fix since the last review changed no product code, so
      the reviewer is given that range and told to check the findings it answers. Takes the
      place of the stacked-branch block. The proof requirement stays. Default None, so every
      other review's prompt is byte-identical.

    - REVIEW + frontend change (#62): appends the design-review lens when folded context
      signals a frontend file was changed.

    - REVIEW on an unverified workspace (#390, ``worktree_origin_unverified``): tells the
      reviewer that nothing proved this workspace's runner/imported source belong to it, so
      a command run there is corroboration rather than proof. The caller passes what the
      engine already resolved at dispatch (the project declares neither #391 origin hook) —
      the same condition behind the ``worktree_origin_verification_skipped`` event; this
      function knows nothing about lanes or adapters. Default False, so a verified review's
      prompt is byte-identical to the pre-#390 one.

    - any stage + inherited uncommitted work (#385): when intake reported that the worktree
      already held uncommitted changes this run did not make, tells the stage to inspect them
      before editing or overwriting. Not stage-specific — any stage that touches the tree can
      be misled by it.

    - any posture-bearing stage on a lane that cannot enforce it (#302,
      ``tool_posture_unenforced``): states the stage's ``tool_policy`` in-band, because on
      that lane the prompt is the only place it can be stated at all. The caller passes the
      RESOLVED lane's capability (the engine reads it off the descriptor) rather than this
      function guessing — ``stages.py`` knows nothing about lanes. Default False, so every
      enforcing-lane prompt is byte-identical to the pre-#302 one.

    - DELIVER + ``keep_open_issue`` (#613): the issue number of a task that keeps its issue
      open. Swaps the template's ``Closes #N`` sentence for one naming this issue and
      ``Part of``, so the stage gets the right keyword rather than a rule to remember.
      Default None, so every other task's prompt is byte-identical.

    - DELIVER + ``pr_base`` (#667): the branch the PR must target, as the engine resolved it.
      Swaps the template's generic sentence for one with the exact ``--base`` argument.
      Default None keeps the generic sentence.

    - IMPLEMENT + ``denied_unit_suite`` (#626): names the project's whole-suite command, which
      this dispatch's ``tool_policy`` denies, and says TEST runs it next. Default None, so a
      project with no declared unit command gets a byte-identical prompt.

    - IMPLEMENT + ``self_mutation`` (#631): asks for a few mutations of the pass's own new code,
      and states the ``mutation-check`` command. Default False adds nothing.

    - REVIEW + ``closed_mutants`` (#631): the mutations IMPLEMENT reports killed, so the reviewer
      aims at others. Left out where REVIEW must not mutate and on a docs-only change. Empty adds
      nothing.

    - IMPLEMENT and DELIVER + ``pr_notes`` (#661): what IMPLEMENT recorded for the PR
      description. DELIVER is told to put it there, also in a PR that is already open. A
      fix-cycle IMPLEMENT is shown it, so it can correct it. Default None adds nothing.

    - IMPLEMENT and REVIEW + ``cut_work`` (#604): the items the engine will file as issues, so
      IMPLEMENT does not do or repeat them and REVIEW does not raise them a second time.
      Empty or None adds nothing.

    The frontend and inherited-changes blocks read model-influenced context rather than
    ENGINE-lane parameters (unlike ``change_class``) because both ADD scrutiny or attribution — never a relaxation; see
    ``render_review_plan`` for the same boundary stated over the finder set.
    """
    spec = STAGE_SPECS[stage]
    parts = _shared_sections(
        task_id=task_id,
        title=title,
        body=body,
        context=context,
        project_commands=project_commands,
    )

    template = spec.template
    if stage is Stage.DELIVER and keep_open_issue is not None:
        template = template.replace(
            _DELIVER_CLOSES_SENTENCE, _deliver_keep_open_sentence(keep_open_issue)
        )
    if stage is Stage.DELIVER and pr_base:
        template = template.replace(_DELIVER_BASE_SENTENCE, _deliver_base_sentence(pr_base))
    instruction = f"## {stage.value.upper()}\n{template}"
    if stage is Stage.IMPLEMENT and denied_unit_suite:
        instruction += _unit_suite_denied_directive(denied_unit_suite)
    if stage is Stage.IMPLEMENT and self_mutation:
        instruction += _self_mutation_directive(project_ref)
    if stage is Stage.IMPLEMENT and pr_notes:
        instruction += _recorded_pr_notes_directive(pr_notes)
    if stage is Stage.IMPLEMENT:
        instruction += _recorded_cut_work_directive(cut_work)
    if stage is Stage.DELIVER and pr_notes:
        instruction += _deliver_pr_notes_directive(pr_notes)
    # #41: a deterministically-tagged docs-only change has no behavioral surface. Tell REVIEW
    # to skip test-coverage / tests_meaningful criteria for it, so the
    # reviewer doesn't demand (or reject over) unreachable coverage. The tag is set only by
    # the ENGINE-lane git diff, so this directive can't be triggered by a model's own claim.
    if stage is Stage.REVIEW and (context or {}).get("change_class") == "docs-only":
        instruction += _DOCS_ONLY_DIRECTIVE
    # #558: the engine already knows which tests the adapter maps from this diff — say so,
    # rather than leave "the tests for the changed files" to the model's guess.
    if stage is Stage.TEST and impacted_tests:
        instruction += _impacted_tests_directive(impacted_tests)
    if stage is Stage.TEST and test_verdict_verified:
        instruction += _TEST_VERDICT_VERIFIED_DIRECTIVE
    # #168/#541: tell the reviewer to judge `tests_meaningful`, prove it, and answer null
    # (rather than `false`) when there is no test surface. A literal `false` on a
    # no-test-surface change is what spuriously kicked #144 into a fix cycle.
    if stage is Stage.REVIEW:
        instruction += _TESTS_MEANINGFUL_DIRECTIVE + _mutation_check_directive(project_ref)
        # #541: where the posture is unenforced REVIEW has no disposable copy to mutate in.
        if tool_posture_unenforced:
            instruction += _NO_DISPOSABLE_WORKSPACE_DIRECTIVE
        # #614: a re-review after a survivor-driven fix cycle re-checks the named survivors.
        instruction += _named_survivors_directive(open_mutants)
        # #631: only a reviewer that will mutate is told which mutations to aim past.
        if not tool_posture_unenforced and (context or {}).get("change_class") != "docs-only":
            instruction += _closed_mutants_directive(closed_mutants, open_mutants)
        # #624: a retry after a timeout continues from what the timed-out attempt ran.
        instruction += _review_progress_directive(review_progress)
        instruction += _review_cut_work_directive(cut_work)
        # #310: a task stacked on unmerged batch dependencies (#216) is told which commits
        # are its own, so the reviewer doesn't judge the PR's trunk-relative diff — which
        # carries the dependencies' commits too — as if it were this task's change. Empty
        # for an unstacked task, so its prompt is byte-identical to the pre-#310 one.
        # #655: a fix cycle with no product code in it names its own, smaller range instead.
        instruction += _fix_cycle_review_directive(
            fix_cycle, context, proof=(context or {}).get("change_class") != "docs-only"
        ) or _stacked_diff_directive(context)
        # #665: look at what went with a reverted OPTIMIZE commit. Empty when none was.
        instruction += _optimize_reverted_directive(context)
    # #62: a frontend change (deterministic signal on files_changed folded from IMPLEMENT)
    # gets the design-review criteria block appended to the REVIEW prompt. Project-agnostic
    # wording; a project's own design tokens live in its adapter's design agent.
    if stage is Stage.REVIEW and _has_frontend_change((context or {}).get("files_changed")):
        instruction += _DESIGN_REVIEW_LENS
    # #390: say in-band that this workspace's toolchain origin went unverified, so the
    # reviewer weights its own command results accordingly instead of trusting a sandbox that
    # may execute a sibling worktree's install. REVIEW-only: it is the stage that runs
    # commands in a workspace the engine hands it without an origin proof.
    if stage is Stage.REVIEW and worktree_origin_unverified:
        instruction += _WORKTREE_ORIGIN_UNVERIFIED_DIRECTIVE
    # #385: every prompt-reading stage is told when the worktree arrived carrying someone
    # else's uncommitted work — no stage list to hand-maintain, because any stage that reads
    # or writes the tree can be misled by it, and the block is empty unless it happened.
    if _inherited_changes_present(context):
        instruction += _INHERITED_CHANGES_DIRECTIVE
    # #317: every stage whose success ends in a commit (implement, test, deliver) is told NOT
    # to sign it. Keyed off the stage spec's own ``checkpoint`` flag rather than a second
    # hand-maintained stage list, so a future committing stage inherits it. Globally-
    # deterministic stages (intake) are excluded: they run on the ENGINE lane and never read a
    # prompt. A per-task deterministic TEST/DELIVER (#33) still renders the block and simply
    # ignores it, for the same reason.
    if spec.checkpoint and not spec.deterministic:
        instruction += _NO_ATTRIBUTION_DIRECTIVE
    # #302: the posture is declared on every lane but only ENFORCED on some. Where it is not,
    # say so to the model instead of only to the event stream — the deliberate degradation
    # path for interactive×claude, whose `agent()` call takes no tool restriction.
    if tool_posture_unenforced and spec.tool_policy is not None:
        instruction += _unenforced_tool_posture_directive(spec.tool_policy)
    if learnings:
        instruction += f"\n\n## Prior attempts (learn from these)\n{learnings}"
    parts.append(instruction)

    return "\n\n".join(parts)


# ---------------------------------------------------------------------------
# #73 multi-agent REVIEW: the finder-lens catalog + deterministic plan resolution
# ---------------------------------------------------------------------------
#
# A plan-bearing REVIEW dispatch fans out BELOW the seam (design §1/§2): the engine
# renders one prompt per lens here, the runner executes them blind to each other, and
# the engine folds the results back into canonical review.json. Everything in this
# section is pure and deterministic — same inputs, same plan, byte-for-byte.

# Schema refs the panel's sub-calls validate against (design §1 "Schemas").
_FINDINGS_SCHEMA_REF = "review_findings"
_VERDICT_SCHEMA_REF = "review_verdict"
# Names the shared normalization both lanes dedupe findings with, so an interactive and a
# headless panel collapse the same duplicates (engine re-dedupes authoritatively at fold).
_DEDUPE_RULE = "fingerprint-v1"

# Every finder returns the same object shape (review_findings.json), stated once.
_FINDER_RETURN = (
    "Return: findings (list of {severity: critical|important|suggestion, file, line, "
    "description, suggested_fix} — empty when you find nothing, which is a valid and "
    "useful answer), improvement ({title, detail} or omitted), retrospective "
    "({title, detail, target?} or omitted). For a retrospective about a concrete harness "
    "artifact, target is {kind: stage-template|agent|skill|stage-schema|kit, ref: name}."
)
# The blindness contract, stated to every finder identically.
_FINDER_PREAMBLE = (
    "You are ONE independent finder on a review panel for the change described above. "
    "You cannot see the other finders' output and must not speculate about it — do not "
    "hedge, defer, or assume another lens covers something. Report ONLY findings inside "
    "YOUR lens, and only ones you can evidence from the working tree: every finding needs "
    "a file (and a line where you can give one) and a description concrete enough for a "
    "different agent to verify or refute from the code alone. Do NOT emit a verdict — "
    "approval is decided by the engine from what survives verification, not by you.\n"
)


@dataclass(frozen=True)
class _Lens:
    """One finder lens: its name, the ProjectConfig sub-role its persona resolves through,
    and the instruction body appended after the shared context sections."""

    name: str
    agent_role: str
    body: str


_LENS_CODE = _Lens(
    name="find:code",
    agent_role="review",  # the base code-reviewer persona
    body=(
        "## FIND: CODE — correctness and regressions\n"
        + _FINDER_PREAMBLE
        + "Your lens is CORRECTNESS. Read the change and hunt for: logic errors, "
        "off-by-one/boundary mistakes, unhandled inputs and error paths, regressions to "
        "existing behavior or public interfaces, transaction/partial-failure hazards, "
        "concurrency and ordering bugs, resource leaks, and violations of invariants the "
        "project states about itself. Judge the CODE, not the process.\n"
        "NOT your lens (other finders own these; stay off them): whether the change matches "
        "what was asked, whether the tests are meaningful, and visual/design craft.\n"
        + _FINDER_RETURN
    ),
)

_LENS_SPEC = _Lens(
    name="find:spec",
    # Reaches the latent `review:spec` roster key (#62 shipped it; nothing dispatched it
    # until now). A project without that key resolves None -> the base reviewer persona.
    agent_role="spec",
    body=(
        "## FIND: SPEC — built-vs-asked conformance\n"
        + _FINDER_PREAMBLE
        + "Your lens is CONFORMANCE: does what was BUILT match what was ASKED? Work "
        "criterion-by-criterion through the task spec above (and the scope plan in the "
        "context, if any) and report: acceptance criteria not met, requirements silently "
        "dropped or reinterpreted, shipped behavior nobody asked for (scope the task did "
        "not authorize), and stated constraints violated. Quote the criterion you are "
        "judging against in each finding.\n"
        "NOT your lens: implementation-quality bugs that are on-spec, test meaningfulness, "
        "and visual/design craft.\n"
        + _FINDER_RETURN
    ),
)

_LENS_TESTS = _Lens(
    name="find:tests",
    # Deliberately `tests` (not the `test` implementer role): an INDEPENDENT judge of test
    # meaningfulness, so a project must opt a persona in explicitly rather than inherit the
    # agent that writes the code. Unset -> None -> the base reviewer persona.
    agent_role="tests",
    body=(
        "## FIND: TESTS — do the tests actually hold this change down?\n"
        + _FINDER_PREAMBLE
        + "Your lens is TEST MEANINGFULNESS — the independent test-validation dispatch: you "
        "are a different agent from the one that wrote these tests, which is the point. Read "
        "the change's tests and judge whether they would FAIL if this change regressed. "
        "Report as findings: assertions that are vacuous, tautological, or always-green; "
        "tests that exercise mocks instead of the change; coverage gaps on the change's real "
        "behavior and error paths; and tests that pin implementation detail rather than "
        "behavior.\n"
        "NOT your lens: correctness of the production code itself, spec conformance, and "
        "visual/design craft.\n"
        "Also return tests_meaningful (bool) — your verdict on whether the tests genuinely "
        "cover this change. JUDGE it whenever there are tests to read (including ones this "
        "change adds or should have added); answer null ONLY when the change has genuinely no "
        "test surface (docs/config-only, nothing behavioral), and say so in "
        "tests_not_checked_reason. Do not answer false merely because tests are absent: false "
        "means 'there ARE tests and they would NOT fail if this change regressed', and it "
        "reads as a rejection.\n"
        + _MUTATION_PROOF_RECIPE
        # #390: the same mutation-check trust posture the single-reviewer prompt states, from
        # ONE constant — a finder that runs the command in its own disposable copy faces
        # the identical sibling-worktree aliasing.
        + _MUTATION_CHECK_TRUST
        + "\n"
        + _FINDER_RETURN
    ),
)

_LENS_DESIGN = _Lens(
    name="find:design",
    agent_role="design",
    body=(
        "## FIND: DESIGN — frontend craft\n"
        + _FINDER_PREAMBLE
        + "Your lens is DESIGN CRAFT. This change touches user-facing files (per "
        "files_changed above). Review the craft:\n"
        # _DESIGN_REVIEW_LENS reframed as a finder: the SAME project-agnostic criteria the
        # single-reviewer path appends (#62, shared via _DESIGN_CRITERIA), minus its "treat
        # these as review criteria" verdict framing — a finder reports, the engine decides.
        + _DESIGN_CRITERIA
        + "Severity guidance: `critical`/`important` only when a change materially harms "
        "usability or accessibility; otherwise `suggestion`.\n"
        "NOT your lens: backend correctness, spec conformance, and test meaningfulness.\n"
        + _FINDER_RETURN
    ),
)

# The UNRELAXED base panel, in fixed order. `find:design` is appended separately because it
# is an ADDITION keyed off model-influenced context (safe direction), not part of the base.
_BASE_LENSES: tuple[_Lens, ...] = (_LENS_CODE, _LENS_SPEC, _LENS_TESTS)

# Adversarial verification (design §2). Engine-AUTHORED with mechanical slots the runner
# fills per finding — the same `_corrective_prompt` precedent: runners substitute, never
# author. `{finding}` is the deduped finding (fingerprint + severity + file/line +
# description); `{diff_hint}` receives the engine-rendered changed-files context carried by
# ``ReviewPlan.diff_hint``.
_VERIFY_TEMPLATE = (
    "## VERIFY: try to refute this finding\n"
    "You are the ADVERSARY on a review panel. Another agent reported the finding below "
    "against this change. Your job is to KILL it: read the working tree and try to prove it "
    "wrong — the code path is unreachable, the case is already handled elsewhere, the cited "
    "file/line does not say what the finding claims, or the behavior is intended and "
    "specified. Confirm it ONLY if you cannot refute it with evidence you actually read; "
    "do not confirm on plausibility, and do not soften or re-scope the finding — verdict "
    "on it exactly as written.\n\n"
    "### Finding\n{finding}\n\n"
    "### Where to look\n{diff_hint}\n\n"
    "Return: fingerprint (echo the finding's fingerprint EXACTLY, unmodified), verdict "
    "(confirmed|refuted), reasoning (the evidence you read, cited by file and line)."
)


@dataclass(frozen=True)
class DiffStat:
    """Deterministic size of the change under review — ``files`` touched and ``lines``
    added+deleted, read by the ENGINE lane from ``git diff --numstat`` (never from a model's
    self-report). ``changed_files`` retains that same read's paths for the verifier hint.
    This is the ONLY size signal the finder-set relaxation ladder is allowed to key off; see
    ``render_review_plan`` for why."""

    files: int
    lines: int
    changed_files: tuple[str, ...] = ()


# Relaxation thresholds (both must hold to call a diff trivial). Sized so a one-line typo
# fix or a small single-file tweak doesn't buy a 3-agent panel, while anything that could
# plausibly hide a spec deviation or a vacuous test still gets the full base set. Named
# constants, not magic numbers, so re-tuning them with evidence is a one-line change.
_TRIVIAL_DIFF_MAX_FILES = 2
_TRIVIAL_DIFF_MAX_LINES = 20
_DIFF_HINT_MAX_FILES = 50


def _is_trivial_diff(diff_stat: DiffStat | None) -> bool:
    """True only for a diff DETERMINISTICALLY measured as tiny. A missing/undeterminable
    ``diff_stat`` is NOT trivial — an unmeasurable change gets the full panel, so the
    failure direction is always toward MORE scrutiny."""
    if diff_stat is None:
        return False
    return (
        diff_stat.files <= _TRIVIAL_DIFF_MAX_FILES and diff_stat.lines <= _TRIVIAL_DIFF_MAX_LINES
    )


def _review_diff_hint(diff_stat: DiffStat | None, files_changed: object) -> str:
    """Render bounded change context for verifiers from signals already available here.

    Prefer paths measured by the engine's own ``git diff --numstat`` read. If that read was
    unavailable, the implementation stage's folded ``files_changed`` is still more useful
    than making every verifier rediscover the change. Unlike the relaxation ladder, this
    hint cannot reduce scrutiny; it only points the verifier at likely starting locations.
    """
    measured = diff_stat.changed_files if diff_stat is not None else ()
    if measured:
        heading = "Engine-measured changed files (`git diff --numstat`):"
        paths = measured
    elif isinstance(files_changed, list):
        heading = "Changed files reported by the implementation stage:"
        paths = tuple(
            item.strip() for item in files_changed
            if isinstance(item, str) and item.strip()
        )
    else:
        paths = ()

    if not paths:
        return "the change under review in this working tree (no changed-files list available)"

    shown = paths[:_DIFF_HINT_MAX_FILES]
    lines = [heading, *(f"- {path}" for path in shown)]
    omitted = len(paths) - len(shown)
    if omitted:
        lines.append(f"- ... and {omitted} more changed file(s)")
    return "\n".join(lines)


def render_review_plan(
    *,
    task_id: str,
    title: str,
    body: str,
    learnings: str = "",
    context: dict | None = None,
    project_commands: dict[str, str] | None = None,
    agent_for: Callable[[Stage, str | None], str | None] | None = None,
    change_class: str | None = None,
    diff_stat: DiffStat | None = None,
    no_disposable_workspace: bool = False,
    open_mutants: Sequence[str] | None = None,
    closed_mutants: Sequence[str] | None = None,
    review_progress: str | None = None,
    project_ref: str | None = None,
    cut_work: Sequence[CutWork] | None = None,
    fix_cycle: FixCycle | None = None,
) -> ReviewPlan:
    """Resolve the multi-agent REVIEW plan deterministically at ``next_work`` (design §1).

    Each finder prompt is ``_shared_sections`` (project commands → task spec → folded
    context → prior learnings) plus ONLY its own lens instruction, so the finders are blind
    to each other by construction and share a cache-stable prefix. ``learnings`` (prior
    attempts / a review fix cycle) trails every finder's lens, exactly as it trails the
    stage instruction in ``render_prompt``.

    **The trust boundary, which is the load-bearing constraint here.** Per
    ``DETERMINISTIC_ONLY_KEYS``:

    - *Adding* a lens may key off model-influenced context — ``find:design`` fires on
      ``_has_frontend_change(context["files_changed"])`` — because more scrutiny is always
      the safe direction: an implementer over-reporting its files only buys itself a
      stricter panel.
    - *Dropping* a lens is a RELAXATION and may key ONLY off engine-lane deterministic
      signals: the explicit ``change_class`` (ENGINE-lane git-diff tag) and ``diff_stat``
      (``git diff --numstat``) parameters. They are read from the parameters and are
      deliberately NEVER pulled out of ``context`` inside this function, because ``context``
      is a channel a model writes to — otherwise an implementer that under-reported its diff
      size or claimed "docs-only" could talk itself into a thinner review.

    The ladder, in order:

    1. Deterministically-trivial diff ⇒ ``find:code`` and ``find:tests`` (a typo fix should
       not pay for a dedicated spec reviewer, but ``find:tests`` is the only lens that may
       report ``tests_meaningful``, and REVIEW is the only stage that judges it, #541).
    2. Otherwise the unrelaxed base panel: ``find:code``, ``find:spec``, ``find:tests``.
    3. ``change_class == "docs-only"`` ⇒ drop ``find:tests`` (the same relaxation, on the
       same trusted tag, the single-reviewer path already makes).
    4. Independently, a frontend change appends ``find:design`` — so a large frontend diff
       resolves to the 4-lens full panel.

    Independently of the ladder, a task stacked on unmerged batch dependencies (#310,
    ``composed_deps`` non-empty in context) gets the stacked-scope block on EVERY surviving
    finder — the same block the single-reviewer path appends. It reads model-writable
    context for the same reason ``find:design`` may: it tells a finder which commits are the
    task's own, and explicitly does not narrow the criteria applied to them, so it cannot be
    used to talk the panel into judging less. A task whose OPTIMIZE commit the engine reverted
    gets the same kind of block on every finder (#665), for the same reason.

    ``fix_cycle`` (#655) puts the fix-range block on every finder in place of that one, with the
    proof paragraph only on ``find:tests``. It does not change which finders run.

    ``agent_for`` is the project's roster resolver; a lens whose sub-role the roster does not
    define resolves to None, which the runner reads as "the base reviewer persona".
    """
    shared = _shared_sections(
        task_id=task_id,
        title=title,
        body=body,
        context=context,
        project_commands=project_commands,
    )

    docs_only = change_class == "docs-only"
    base = (_LENS_CODE, _LENS_TESTS) if _is_trivial_diff(diff_stat) else _BASE_LENSES
    lenses: list[_Lens] = [lens for lens in base if not (docs_only and lens is _LENS_TESTS)]
    if _has_frontend_change((context or {}).get("files_changed")):
        lenses.append(_LENS_DESIGN)

    finders: list[FinderSpec] = []
    for lens in lenses:
        instruction = lens.body
        if lens is _LENS_TESTS:
            instruction += _mutation_check_directive(project_ref)
        if lens is _LENS_TESTS and no_disposable_workspace:
            instruction += _NO_DISPOSABLE_WORKSPACE_DIRECTIVE
        # #614: only the lens that mutates is told which survivors to re-apply.
        if lens is _LENS_TESTS:
            instruction += _named_survivors_directive(open_mutants)
        # #631: ``find:tests`` is not on a docs-only panel, so only the lane can rule this out.
        if lens is _LENS_TESTS and not no_disposable_workspace:
            instruction += _closed_mutants_directive(closed_mutants, open_mutants)
        # #624: every finder sees what a timed-out attempt had already run.
        instruction += _review_progress_directive(review_progress)
        instruction += _review_cut_work_directive(cut_work)
        # The docs-only directive is ENGINE-trusted (parameter, not context) and rides every
        # surviving lens so a finder doesn't demand unreachable test coverage.
        if docs_only:
            instruction += _DOCS_ONLY_DIRECTIVE
        # #310: every finder reads the same working tree, so every finder needs the same
        # stacked-branch scoping the single reviewer gets — otherwise a panel finder files
        # findings against the dependency's commits. #655: or the fix cycle's smaller range.
        instruction += _fix_cycle_review_directive(
            fix_cycle, context, proof=lens is _LENS_TESTS
        ) or _stacked_diff_directive(context)
        instruction += _optimize_reverted_directive(context)  # #665
        if learnings:
            instruction += f"\n\n## Prior attempts (learn from these)\n{learnings}"
        finders.append(
            FinderSpec(
                lens=lens.name,
                prompt="\n\n".join([*shared, instruction]),
                agent=agent_for(Stage.REVIEW, lens.agent_role) if agent_for else None,
                schema_ref=_FINDINGS_SCHEMA_REF,
            )
        )
    return ReviewPlan(
        finders=tuple(finders),
        verify_template=_VERIFY_TEMPLATE,
        diff_hint=_review_diff_hint(diff_stat, (context or {}).get("files_changed")),
        verify_schema_ref=_VERDICT_SCHEMA_REF,
        dedupe_rule=_DEDUPE_RULE,
    )
