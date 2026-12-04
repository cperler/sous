"""Project-config adapter PORT (target.md §5) — engine-owned, adapter-implemented.

What a repo plugs in so the same engine drives any project. The self-host adapter
(``adapters/project/selfhost``) is the reference implementation. The engine depends
only on these Protocols, never on a concrete repo.

This module lives INSIDE ``orchestrator/`` on purpose (#273): the dependency arrow
points inward, so an adapter imports the engine's contract and the engine imports no
adapter. ``adapters/project/base.py`` remains as a re-export shim for adapters
scaffolded before the move — new code should import from here.
"""

from __future__ import annotations

from typing import Protocol, runtime_checkable

from pydantic import BaseModel, Field

from orchestrator.failure_classifier import FailureClassifier
from orchestrator.schemas.enums import Stage

# The version of the ProjectConfig contract below. An adapter owned by an external
# project repo declares the version it was generated against (module-level
# ``CONTRACT_VERSION`` in its ``__init__.py``); the loader refuses a mismatch loudly
# instead of failing mid-run. Bump on any incompatible change to this surface.
ADAPTER_CONTRACT_VERSION = 1


class TaskSpec(BaseModel):
    """A task resolved from a task source (e.g. a GitHub issue)."""

    task_id: str
    title: str = ""
    body: str = ""
    issue_number: int | None = None
    depends_on: list[str] = Field(default_factory=list)
    labels: list[str] = Field(default_factory=list)
    provider_tag: str | None = None  # e.g. "codex" — per-task provider routing tag
    # When the SOURCE last changed this task, as the source reports it (#271). Recorded
    # alongside the snapshot the engine takes at add_task so a later refresh/staleness check
    # can say WHEN the upstream diverged, not just THAT it did. Optional and purely
    # informational — the engine's staleness verdict compares content fingerprints, never
    # this string, so a source that cannot report it (leaving None) is fully supported and
    # needs no ADAPTER_CONTRACT_VERSION bump.
    updated_at: str | None = None


@runtime_checkable
class TaskSource(Protocol):
    """Pluggable task provider (build-fresh D8; GitHub-Issues is the reference impl)."""

    def resolve(self, task_id: str) -> TaskSpec: ...

    def mark_complete(self, task_id: str, pr_url: str | None = None) -> None: ...

    # Optional, duck-typed (NOT part of the versioned contract — the batch-plan
    # ``candidates`` fetch calls it via ``getattr``, so a source without it simply can't
    # feed batch planning):
    #   list_tasks(label=None, limit=50) -> list[TaskSpec]
    #       List candidate tasks (e.g. OPEN issues) for the batch-plan producer (#57) — the
    #       model's input for auto-analysis over an already-filed batch. Should pre-populate
    #       each TaskSpec's ``depends_on`` from whatever edge encoding the source carries
    #       (GitHubIssuesSource reads ``Depends-on: #N`` lines the spec front door wrote), so
    #       edges already recorded aren't re-derived. ``body`` should be the text ``resolve``
    #       would give the task, comments included (#641), so the planner and the task read the
    #       same thing. The shared GitHubIssuesSource implements it.
    #   describe_issue(ref) -> {"ref", "state", "body", "pr"}
    #       Look up a filed issue's state (open/closed) and any discoverable PR url for the
    #       spec-conformance gate (#18 bullet 2 — ``spec_conformance.conformance_report``).
    #       Unlike ``resolve`` it does NOT refuse a closed issue (conformance is about the
    #       closed ones). Best-effort: PR discovery from the issue thread. Both the shared
    #       GitHubIssuesSource and LocalFileTaskSource implement it. Batch planning also reads
    #       ``state`` (#678): an edge to an issue outside the plan and the run is only free
    #       when that issue is closed, so a source without the hook cannot vouch for one.
    #   describe_pr(pr_url) -> {"number", "url", "state", "head_ref", "head_sha",
    #                              "base_ref"}
    #       Validate completion delivery evidence (#378). ``state`` is OPEN/CLOSED/MERGED;
    #       ``head_sha`` lets a MERGED PR prove that it contains this run's delivered head,
    #       rather than merely sharing a stale recorded URL. ``base_ref`` is also read right
    #       after DELIVER (#667): a PR against any branch but the project's base fails the
    #       stage, and a missing hook reads as unverified. The GitHub source implements
    #       it; sources without PR lifecycle semantics may omit it.
    #   closing_issue_numbers(pr_url) -> list[int]
    #       The issue numbers, in this source's own tracker, that the PR closes on merge as
    #       the tracker itself reports them (#613). The engine reads it for a task that keeps
    #       its issue open, after DELIVER and again at completion. A missing or raising hook
    #       reads as unverified (warning event), never as clean. The GitHub source implements
    #       it; sources without PR lifecycle semantics may omit it.

    # Optional evidence-out hooks (NOT part of the versioned contract — the engine calls
    # them only via ``getattr`` at task finalize, so an older external adapter that omits
    # them keeps running unchanged; that's why adding them needs no CONTRACT_VERSION bump):
    #   publish_note(task_id, body, *, pr_url=None) -> None
    #       publish a run's completion evidence (a PR/issue comment, a log line, …).
    #   publish_progress(task_id, body, *, marker, pr_url=None) -> None
    #       upsert MID-RUN progress (#64) — the living status the engine refreshes at each
    #       stage boundary (opt-in per run, throttled, best-effort) so a human can follow a
    #       long run from GitHub. UPSERT semantics (one living comment/section per task, never
    #       spam): the source finds its previous progress by the opaque ``marker`` token
    #       (which it wraps in a hidden HTML comment) and EDITS it, else creates it. Routes on
    #       ``pr_url``: a PR-body ``## Run progress`` section when a PR is known, else an issue
    #       comment — one method, one seam. Same duck-typed best-effort contract as
    #       publish_note: getattr-called at stage boundaries, a raising/missing hook is
    #       swallowed + evented (``progress_publish_failed``) and NEVER breaks record().
    #   file_followup(title, body, labels=None) -> str | None
    #       open a follow-up (e.g. a review's non-blocking finding); return its ref/URL.
    #   file_followup_keyed(title, body, labels=None, *, idempotency_key) -> str | None
    #       optional create-or-look-up variant for crash-safe external side effects, used for
    #       the batch gate's issue and for cut work (#604). Kept
    #       distinct so adding keyed recovery does not break existing duck-typed adapters.
    #   issue_url(task_id) -> str | None
    #       Web address of the task's source issue (#409), for the human-gate alert to link
    #       to. Called from inside an alerting path, so it must be OFFLINE and fast —
    #       derive it from the id (GitHubIssuesSource builds it from its repo slug), never
    #       fetch it. Return None when the task has no web address; the alert simply omits
    #       the link. Same duck-typed best-effort contract as the hooks above.
    #   comment_on_ref(ref, body) -> None
    #       APPEND to an already-filed issue identified by the ref ``file_followup``
    #       returned (#406). Distinct from ``publish_note``, which is keyed to a TASK id:
    #       here the engine holds only a tracker ref for an issue it opened itself, and
    #       needs to keep an accumulating cluster's issue current instead of going quiet
    #       after the first filing. Append semantics, NOT the one-living-comment upsert of
    #       ``publish_progress`` — each new batch of evidence is its own dated comment,
    #       because the point is the history. Same duck-typed best-effort contract as the
    #       hooks above: a missing or raising hook is evented, never fatal.
    # The shared GitHubIssuesSource and LocalFileTaskSource implement all five.
    #
    # Optional PROJECT-CONFIG hook (same duck-typed pattern, on the ProjectConfig
    # itself rather than the task source):
    #   review_findings(*, worktree: str | None, changed_files=None) -> list[dict]
    #       Deterministic review policy gates (#65 — the seam for the old e2e-policy
    #       gate / API-contract trigger / TSC gate family). Called by the engine once
    #       the code is ready (after TEST, or after IMPLEMENT without one, #688), where a
    #       blocking finding re-opens IMPLEMENT before any review is dispatched. Called again
    #       when REVIEW completes, unless the worktree is still exactly the commit that
    #       passed. Each finding is {description, severity?, file?, line?, suggested_fix?,
    #       blocking?=True}. At REVIEW, blocking findings merge into the review's `issues` and force approved=false (the model cannot skip a policy
    #       gate); non-blocking ones join `non_blocking` and are filed as follow-ups,
    #       unless they carry `disposition` (`drop` is noted, not filed). Must be
    #       best-effort and fast — it runs inline in record(). The exception is a red
    #       benchmark, re-run once, so it can take two bench timeouts inline (#591).
    #       Two optional additions (#591, helpers in orchestrator/policy_gate.py):
    #       `gate_leg` + `gate_output` on a red lint/type finding make the engine compare
    #       the output against Task.baseline_lint, so only what the change added blocks;
    #       and a `{gate_record: {...}}` entry is not a finding but a `policy_gate_result`
    #       event, which is how a green benchmark's load and timing reach the run log.
    #       #634: a hook whose signature accepts `changed_files` (or **kwargs) is also
    #       passed `changed_files: list[str] | None`, the task's own changed files
    #       (`base_sha`..worktree: committed, uncommitted and untracked), or None when they
    #       could not be read. Pass it with the adapter's `bench_paths` to
    #       `run_bench_gate`, which then skips a benchmark the change cannot reach.
    #
    #   notify(kind: str, payload: dict) -> None
    #       Alerting sink (#55 — the seam the old bash monitor's email + desktop-notify
    #       plugged into). The engine calls it via ``Engine.emit_notification`` at the
    #       events it matters for: a task COMPLETED (#359) or terminally failed, a task
    #       parked BLOCKED_ON_HUMAN autonomously, the batch circuit breaker paused the run,
    #       the run finalized, and (poll-driven, from the scheduler loop / the ``watch``
    #       CLI) a task went stale. ``kind`` is one of alerting.NOTIFY_* ; ``payload``
    #       carries {run_id, task_id?, kind, summary, and specifics like stage/reason}.
    #       Same duck-typed, best-effort contract as the hooks above: getattr-called, so a
    #       raising hook is swallowed + evented (``notify_failed``) and NEVER breaks a
    #       run, and adding it needs no CONTRACT_VERSION bump. Every notification is ALSO
    #       appended to events.jsonl (type ``notification``) so the audit trail shows
    #       what was signalled even when no hook is installed. SelfHostConfig.notify is the
    #       reference sink (stderr line + optional email).
    #
    #       The two PER-TASK terminal kinds (``task_completed``/``task_failed``) additionally
    #       carry the shared enrichment block from ``Engine._notification_facts`` (#359), so
    #       a sink can render an ACTIONABLE alert without the recipient re-opening `status`:
    #         task_id, title, issue_number, pr_url, pr_number, task_state, attempt,
    #         review_cycles, review_approved, run_dir (pointer to the retained runs/<run>/),
    #         stages ([{stage, status, attempt, model, error}] for every stage that RAN),
    #         cost ({usd, invocations, unmetered_calls, estimated_calls} — the counts travel
    #         WITH the figure (#319, #616), so a sink never renders a confident $0 for unknown
    #         usage, nor an estimate as a measurement).
    #       ``task_blocked`` carries the same enrichment block PLUS what a human needs to
    #       release the park without opening a terminal (#409): ``stage`` (where it
    #       stopped), ``hold_before`` (the checkpoint stage, when the park is a hold),
    #       ``gate`` (the gate identity) and ``reason``, ``issue_url`` (from the optional
    #       source hook above, may be None), and ``actions`` — a list of
    #       ``{label, command}`` giving the exact approve / reject / abandon CLI lines. It
    #       fires ONCE per park episode (deduped on the task doc, cleared by ``approve``),
    #       so a re-invoked driver re-reading a parked run does not re-alert.
    #       ``task_completed`` also carries ``note_md`` (the render_completion_note markdown
    #       already published to the PR, bounded — reused rather than re-authored, since the
    #       engine never calls a model), plus followups ([{title, ref}]), followups_filed,
    #       improvement_ref and optimize_suggestion_refs. The note is the SINGLE source for
    #       the review verdict, stage table and total: a sink should embed it rather than
    #       re-render those facts, so the PR comment and the mail cannot drift (#524).
    #       A task that ended ``no_change_needed`` (#682) uses this kind too, with that
    #       ``task_state``, no PR, and ``no_change_summary`` (IMPLEMENT's finding, bounded,
    #       may be None). Its ``note_md`` is the render_no_change_note posted on the issue.
    #       #524 widened the shared block every per-task kind carries: ``issue_url``,
    #       ``labels`` and ``issue_excerpt``/``issue_acceptance`` (bounded, from the task
    #       doc's snapshot — no tracker call), ``review`` ({approved, cycles, blocking,
    #       non_blocking, *_omitted}), and per-stage effort/lane/tokens/cost_usd/metered
    #       (true, false or "estimated")/duration_s on each ``stages`` entry. ``task_completed`` additionally carries a
    #       bounded ``pr`` block ({title, state, draft, additions, deletions, changed_files,
    #       files, commits, review_decision, checks, …}) built from the ``describe_pr`` read
    #       the completion path already makes for #378; the failure and park paths stay
    #       offline and never read the PR. ``describe_pr`` may therefore return those summary
    #       keys alongside its delivery evidence (GitHubIssuesSource does, from the same
    #       ``gh pr view`` call); a source that omits them just yields a thinner mail.
    #       The engine stamps ``pr.delivery_problem`` (None when the PR validated) so a
    #       sink never tells the reader to merge a PR #378 rejected (closed, wrong head).
    #       ``run_finalized`` carries a per-task ``tasks`` roster ({task_id, state, title,
    #       pr_url, issue_number, issue_url, cost}, plus ``pr_state``/``delivery_verified``
    #       when the task has a #378 receipt) plus ``counts`` (tasks per state and total),
    #       ``duration_s`` and the run's ``cost``, so a batch digest is renderable.
    #       The derived blocks are best-effort: a payload missing ``stages``/``cost``/
    #       ``review``/``pr``/the issue excerpt is evented (``notification_facts_degraded``,
    #       with the ``part``) rather than silently thinned, so a sink should treat every
    #       derived key as optional.


@runtime_checkable
class ProjectConfig(Protocol):
    """The full per-repo adapter surface."""

    name: str

    # Optional (duck-typed, no CONTRACT_VERSION bump): filesystem path to the product
    # repo checkout the deterministic INTAKE runner creates worktrees in. When absent,
    # intake discovers the repo from process CWD (#42). Expose it (a ``str`` path or a
    # property) to decouple intake from the orchestrator's working directory.
    #   repo_root: str

    # Optional (duck-typed, no CONTRACT_VERSION bump), same pattern as repo_root: extra
    # lockfile names to fold into the intake install-cache hash (#63). Intake already
    # detects the common ones generically (uv.lock, package-lock.json, pnpm-lock.yaml,
    # yarn.lock, poetry.lock, Cargo.lock, composer.lock, Gemfile.lock, go.sum — see
    # adapters/execution/install_cache.DEFAULT_LOCKFILES); expose this ONLY when the repo
    # pins deps in a file that list misses. A ``list[str]`` or a zero-arg callable → list.
    #   lockfiles: list[str]

    # Optional (duck-typed, no CONTRACT_VERSION bump), same pattern as repo_root/lockfiles:
    # per-task PORT injection (#5). Parallel tasks run in isolated worktrees but collide on
    # fixed dev/test-server ports; the engine allocates each task a contiguous port BLOCK
    # (orchestrator.port_registry) and exports it into every stage subprocess. Opt IN either
    # way:
    #   port_env(base: int, count: int) -> dict[str, str]
    #       Translate the block into THIS project's server env vars (e.g. a web app maps
    #       base → REACT_PORT + APP_URL). Merged OVER the generic vars the engine always
    #       exports (ORCHESTRATOR_PORT_BASE / ORCHESTRATOR_PORT_COUNT / PORT). Its mere
    #       presence is the opt-in.
    #   needs_ports: bool
    #       A truthy attribute opts in WITHOUT a translation hook — the task then sees only
    #       the generic ORCHESTRATOR_PORT_* / PORT vars.
    # Absent both, port allocation is a clean no-op for that project (no registry file, no
    # events, no env). Further optional knobs, if the defaults (range 42000-42999, block 10,
    # host-shared temp file) don't fit: ``port_range: tuple[int, int]``,
    # ``port_block_size: int``, ``port_registry_path: str``. Same-host scope only.

    # Optional (duck-typed via ``getattr``, NOT part of the versioned contract / not in
    # _REQUIRED_MEMBERS, no CONTRACT_VERSION bump — same duck-typed pattern as port_env/
    # notify, and deliberately NOT a Protocol-body method so a pre-#243 adapter still
    # satisfies ``isinstance(cfg, ProjectConfig)``):
    #   types_cmd() -> list[str]
    #       A STATIC-TYPING command DISTINCT from ``typecheck_cmd``, for a project whose CI
    #       runs a type checker AND a separate linter (this repo: mypy alongside ruff; #243).
    #       The post-merge ``Engine.trunk_gate`` runs it as an extra verification leg with the
    #       same ``['true']``/empty no-op handling the other commands get, so an adapter that
    #       omits it (or returns the sentinel) degrades to skipping it — observably (the gate
    #       records it under ``skipped``), never a crash. Return the no-op sentinel when the
    #       project has no type checker distinct from ``typecheck_cmd`` (e.g. a TS project whose
    #       ``typecheck_cmd`` IS ``tsc --noEmit``).
    #
    # Optional model TEST opt-in (#541; duck-typed via ``getattr``, NOT part of the versioned
    # contract): ``model_test_stage = True`` drops TEST from a task's preset- or cost-derived
    # deterministic stages, so this project's tasks run TEST on a model lane instead of the
    # ENGINE lane. A task's own explicit stages still win. The declared test commands still
    # decide that stage's verdict, and tests-meaningful stays REVIEW's either way.
    # Optional keep-open labels (#613; duck-typed via ``getattr``, NOT part of the versioned
    # contract): ``keep_open_labels = ("experiment",)`` makes a task sourced from an issue with
    # one of these labels (compared ignoring case) keep that issue open, as if it had been
    # planned with ``keep_issue_open``. A task's own explicit choice still wins.
    # Optional PR-text pattern (#661; duck-typed via ``getattr``, NOT part of the versioned
    # contract): ``pr_notes_pattern = r"\bin the (PR|pull request)\b"`` is the regex, matched
    # ignoring case, that says a task's title or body asks the PR to state something. When it
    # matches and IMPLEMENT wrote no ``pr_notes``, DELIVER emits ``pr_notes_missing`` and the
    # completion note says so. Absent means the words "in the PR"; a blank string turns the
    # check off. A value that is not a valid regex is evented as ``pr_notes_pattern_rejected``
    # and the default is used.
    # Optional IMPLEMENT default (#615; duck-typed via ``getattr``, NOT part of the versioned
    # contract): ``implement_timeout_s = 2700`` replaces the 30-minute IMPLEMENT limit for this
    # project's tasks. A task budget still applies on top: ``short`` is 15 minutes and ``long``
    # is 60 minutes or this value, whichever is longer. Anything but a positive int is ignored
    # and evented as ``implement_timeout_rejected``.
    # Optional REVIEW default (#624; duck-typed via ``getattr``, NOT part of the versioned
    # contract): ``review_timeout_s = 1200`` replaces the 10-minute REVIEW limit. ``long`` (a
    # task pin, a diff of 1500+ changed lines, or the retry after a REVIEW timeout) is 30
    # minutes or this value, whichever is longer. Anything but a positive int is ignored and
    # evented as ``review_timeout_rejected``.
    # Optional test timeout (#642; duck-typed via ``getattr``, NOT part of the versioned
    # contract): ``test_timeout_s`` is a positive int attribute or zero-arg callable giving
    # the seconds each declared test command may run in the ENGINE-lane TEST stage and in
    # INTAKE's baseline capture. Absent means 900. An unusable value (raises, not a positive
    # int) also means 900 and is evented as a ``test_timeout_invalid`` notice. A scaffolded
    # adapter sets it from profile.toml's ``[test] timeout_s``. A command that times out is
    # reported as an ``infra`` failure, which the engine re-runs without spending an attempt.
    # Optional test-suite limit (#593; duck-typed via ``getattr``, NOT part of the versioned
    # contract): ``max_concurrent_test_suites`` is a positive int attribute or zero-arg callable
    # giving how many full test suites may run at once on one MACHINE, counting every run and
    # driver on it. Absent means 1. An unusable value also means 1 and is evented as a
    # ``test_suite_limit_invalid`` notice. A scaffolded adapter sets it from profile.toml's
    # ``[test] max_concurrent_suites``. See ``orchestrator/host_slots.py``.
    # Optional parallel-safe paths (#628; duck-typed via ``getattr``, NOT part of the versioned
    # contract, no CONTRACT_VERSION bump — same pattern as ``types_cmd``):
    #   parallel_safe_paths() -> list[str]
    #       Globs for files whose worst case under two concurrent edits is a textual conflict,
    #       such as a project's docs. The file-contention gate treats a declared or inferred
    #       claim on a matching path as ``append`` whatever SCOPE wrote, so two such tasks run
    #       in parallel, and each move is evented as ``file_claim_mode_relaxed``. ``*`` and
    #       ``?`` stop at ``/``, ``**/`` matches zero or more directories, a trailing ``**``
    #       matches everything below, and a glob with no ``/`` matches the file name at any
    #       depth. Matching is case-sensitive. Absent means no path is relaxed. A hook that
    #       raises or returns a non-list relaxes nothing and emits
    #       ``parallel_safe_paths_rejected``. Never list code: only a rewrite can cause the
    #       silent merge breakage the gate exists to prevent, and this removes the rewrite.
    # Optional impacted-test selection hooks (#558; duck-typed via ``getattr``, NOT part of
    # the versioned contract, no CONTRACT_VERSION bump — same pattern as ``types_cmd``):
    #   impacted_tests(changed: list[str], *, cwd: str | None = None) -> list[str] | None
    #       Map the task's CHANGED files (repo-relative, from ``git diff <base_sha>`` plus
    #       untracked files) to the TEST files worth running; the TEST stage then shells
    #       ``test_unit_cmd(files)`` instead of the whole suite (e2e/shell still run whole).
    #       ``cwd`` is the task worktree, passed only when the hook declares the keyword, so
    #       a mapping can check which test files exist there. Return ``None`` for "can't
    #       tell — run everything"; the engine also runs the full suite when the hook is
    #       absent, raises, returns a non-list or an empty list, or when the diff touches a
    #       ``test_global_paths`` entry (``orchestrator.test_selection``). The scope that ran
    #       is recorded on the TEST result (``test_scope``: impacted|full), so a green on a
    #       subset never reads as a full green. Distinct from
    #       ``FailureClassifier.impacted_tests``: that older classifier method has never been
    #       called by the engine and its scaffolded form (``"test" in f``) is not a safe
    #       selection, so the engine deliberately does not read it.
    #   test_global_paths: Sequence[str]
    #       Globs whose change can affect ANY test (``conftest.py``, ``pyproject.toml``, a
    #       lockfile, CI config), as a list attribute or a zero-arg callable. A pattern
    #       without ``/`` matches a file name at any depth; one with ``/`` matches the whole
    #       repo-relative path (``*`` crosses directories). Touching one forces the full suite.
    #   test_file_globs: Sequence[str]
    #       Globs naming the project's TEST files, as a list attribute or a zero-arg callable
    #       (#655). When a review fix cycle changed only these and docs since the commit the
    #       review saw, SIMPLIFY is skipped, TEST runs only the touched tests, and REVIEW reads
    #       only the fix's commits (``orchestrator.fix_cycle``). The value REPLACES
    #       ``fix_cycle.DEFAULT_TEST_FILE_GLOBS`` (``tests/``, ``test/`` and ``__tests__/``
    #       directories at any depth). An empty list makes tests count as product code, so a
    #       cycle that touches one is never narrowed. Same glob semantics as
    #       ``test_global_paths``. Never match product code: those files would skip the full
    #       suite. An unusable value falls back to the defaults and is reported as
    #       ``test_file_globs_invalid``. TEST is narrowed only when ``impacted_tests`` maps a
    #       touched test file (usually to itself) AND ``test_unit_cmd`` honours ``files``.
    #       Otherwise it runs the full suite, as for any other change.
    #
    # Optional OPTIMIZE benchmark hooks (#520; duck-typed via ``getattr``, NOT part of the
    # versioned contract, no CONTRACT_VERSION bump — same pattern as ``types_cmd``):
    #   benchmark_cmd() -> list[str]
    #       The project's own speed benchmark, as argv. The ENGINE runs it (twice: at the
    #       last-good checkpoint and at the OPTIMIZE stage's commit) and keeps that commit
    #       UNLESS a metric regresses beyond the tolerance below (or the change breaks the
    #       benchmark). A regressed pair is measured once more, and only a metric that is
    #       slower both times reverts the commit (#665) — so "the pass did not slow anything down" is checked by the harness
    #       rather than reported by the model. A win is reported but not required. The engine
    #       never picks a profiler: no argv means no check, and the stage's changes are then
    #       kept but marked UNVERIFIED (a warning event, never green). Output contract: the LAST
    #       non-empty stdout line is a JSON object mapping a metric name to a bare number or
    #       to ``{"value": <number>, "unit": "ms", "lower_is_better": true}``; anything above
    #       that line is ignored, so a benchmark may print its usual table first.
    #       ``lower_is_better`` defaults to true (a duration) — a throughput metric must say
    #       false. Same ``['true']``/empty no-op sentinel handling as the other command
    #       getters, and the benchmark should be deterministic enough that noise stays inside
    #       the tolerance on one run: the gate measures once per side, plus the one re-run.
    #   bench_paths: Sequence[str]
    #       The repo paths the benchmark imports (directories, files or globs), as a list or
    #       tuple ATTRIBUTE. When the OPTIMIZE commit changes none of them the benchmark is not
    #       run and the commit is kept (``optimize_benchmark_skipped``, #665). A generated
    #       ``review_findings`` applies the same declaration to the whole task (#634). Absent or
    #       malformed means always measure.
    #   benchmark_tolerance: float
    #       The noise band: a metric must get worse by MORE than this fraction to revert the
    #       commit (and better by more than it to be reported as improved), (0.05 = 5%), as
    #       a float attribute or a zero-arg callable. Default
    #       ``benchmark_gate.DEFAULT_BENCHMARK_TOLERANCE`` (0.05). A non-finite or negative
    #       value is replaced by the default and reported as a notice on the verdict.
    #   non_code_globs: Sequence[str]
    #       Globs naming files that are NOT code, as a list attribute or a zero-arg callable.
    #       When EVERY file a task changed (``base_sha``..worktree, the task's own change)
    #       matches one, the engine records OPTIMIZE as skipped with no model call
    #       (``optimize_skipped_non_code``). The value REPLACES the defaults
    #       (``orchestrator.non_code.DEFAULT_NON_CODE_GLOBS`` — Markdown/reST/AsciiDoc,
    #       ``docs/**``, LICENSE/CHANGELOG-style files); to EXTEND them, return
    #       ``[*DEFAULT_NON_CODE_GLOBS, "experiments/**"]``. An empty list means nothing is
    #       non-code, so OPTIMIZE always runs. Same glob semantics as ``test_global_paths``.
    #       Keep it to files whose change cannot alter runtime behaviour — config and data
    #       formats are deliberately not in the defaults. A hook that raises or returns a
    #       non-list falls back to the defaults with a warning-grade ``non_code_globs_invalid``.
    #
    # Optional engine-tracker source (duck-typed, no contract-version bump):
    #   engine_task_source: TaskSource
    #       Dedicated task source for engine-owned meta-authoring proposals. Composition roots
    #       normally inject this independently through ``load_engine_task_source``; the Engine
    #       also accepts this config hook for direct self-hosted embedding. It MUST NOT alias an
    #       external product's ordinary ``task_source``.

    # Optional worktree-provenance hooks (#381; duck-typed, no contract-version bump):
    #   fresh_install_paths() -> list[str]
    #       Relative dependency artifacts that must not be copied to a disposable REVIEW
    #       checkout and must be removed before reinstall (for example `.venv`).
    #   worktree_origin_probes() -> list[tuple[str, list[str], str]]
    #       Named argv commands whose final non-empty stdout line is an absolute runner or
    #       source path. The kind is "launcher" (the final symlink may target a shared
    #       interpreter), "runner-source" (imported code resolved THROUGH the project's test
    #       runner) or "source" (the same containment rule, resolved by any other means).
    #       Both source kinds require the fully resolved path to remain in the worktree.
    #       PREFER "runner-source" (#502): a bare `python -c "import pkg; print(pkg.__file__)"`
    #       puts the workspace's own cwd first on `sys.path`, so it reports the local source
    #       even when the test runner imports another worktree's install — a probe that
    #       passes while the tests that follow it read somebody else's code.
    #       `adapters.project.origin_probes.runner_source_probe` builds the strong form from
    #       the project's own `test_unit_cmd`. Legacy two-value declarations default
    #       conservatively to "source". The execution adapter verifies every path before
    #       accepting baseline, TEST, or REVIEW results.
    #       Omission emits an explicit warning-grade skipped-verification notice.
    #       ``orchestrator-scaffold`` generates BOTH for a python profile from profile.toml's
    #       ``[worktree]`` table (#391), so a scaffolded project inherits the defense rather
    #       than the skip notice nobody reads.

    # --- commands (shelled by runners / test-support, never by the engine itself) ---
    def install_cmd(self) -> list[str]: ...
    def test_unit_cmd(self, files: list[str] | None = None) -> list[str]: ...
    def test_e2e_cmd(self, files: list[str] | None = None) -> list[str]: ...
    def test_shell_cmd(self, files: list[str] | None = None) -> list[str]: ...
    def typecheck_cmd(self) -> list[str]: ...
    def infra_reset(self) -> list[str]: ...

    # --- pluggable behavior ---
    @property
    def classifier(self) -> FailureClassifier: ...

    @property
    def task_source(self) -> TaskSource: ...

    def agent_for(self, stage: Stage, role: str | None = None) -> str | None:
        """Map a (stage, optional sub-role) to an agent name. Returns None for default.

        Includes a generic docstring agent for the deliver stage (fix-forward D13:
        no phantom ``phpdoc-writer``).
        """
        ...

    def schema_for(self, ref: str) -> dict | None:
        """JSON Schema for a stage's structured output (drives codex full-validation).

        Optional — duck-typed via ``getattr`` by the CLI. Delegate to
        ``orchestrator.schemas.stage_schemas.resolve_stage_schema`` to inherit the
        engine's canonical stage contracts (with an optional project-local override).
        """
        ...
