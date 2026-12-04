# Architecture — a contributor's map

A one-page map of where things live and how they fit. It grounds every claim in the
code (paths are real — grep them). For the *why* and the historical record see `docs/`
(the frozen build record — design notes, the phased plan, and the design-pass reviews).

## The load-bearing idea: engine / adapter split

**The engine never calls a model.** It emits a `WorkItem`, a supervisor dispatches it on
some execution lane, and the engine ingests the returned `StageResult`. That contract seam
(`orchestrator/schemas/work.py`) is what makes execution lanes interchangeable, runs
resumable after a kill, and every model call structurally attributable (no ledger row can
be skipped).

**The dependency arrow points inward** (#273): `adapters/` imports `orchestrator/`, and no
module under `orchestrator/` imports `adapters` at all. The engine OWNS both adapter
contracts as *ports* — `orchestrator/ports/execution.py` (`Runner`/`CapabilityDescriptor`/
`Registry`/`default_registry`) and `orchestrator/ports/project.py` (`ProjectConfig`/
`TaskSource`/`TaskSpec`/`ADAPTER_CONTRACT_VERSION`) — and an adapter implements them.
Concrete adapters are reached by NAME, never by import, at the composition root:
`orchestrator/lane_loader.py` resolves the execution-lane bundle through the
`orchestrator.execution_lanes` entry point (this repo registers `adapters.execution.runners`
there), and `orchestrator/project_loader.py` resolves a project adapter by path, dotted
module, or `orchestrator.project_adapters` entry point. `adapters/execution/base.py` and
`adapters/project/base.py` survive as re-export shims so adapters scaffolded before the move
keep importing; they re-export the *same* objects, never redefinitions. The rule is enforced,
not just documented: `tests/test_dependency_direction.py` walks the AST of every engine
module (catching lazy imports and `importlib.import_module("adapters…")` too) with an empty
allowlist, and ruff's `TID251` ban fails the lint gate at the line where such an import is
written.

```
                 orchestrator/  (the engine — deterministic, project-agnostic, no model call)
                 emits WorkItem ──▶            ◀── ingests StageResult
                 orchestrator/ports/  ← the contracts; imports NOTHING outward
                   execution.py  Runner / CapabilityDescriptor / Registry
                   project.py    ProjectConfig / TaskSource / TaskSpec
                        ▲                                  ▲
        ┌───────────────┴──────────────┐                   │
        │        implement the ports   │                   │  dispatch on a lane
  adapters/execution/            adapters/project/          │
  HOW/WHERE a call runs:         WHAT a repo plugs in:      │
   interactive (Workflow shim)    selfhost/                  │
   headless_claude (claude -p)    github_issues.py          │
   codex (codex exec)             external repos plug in    │
   deterministic_* (ENGINE lane,    via <repo>/.orchestration/
     no model — setup/test/         (path-load) or an entry point
     deliver)                                               │
   runners.py = the lane BUNDLE, resolved by name           │
     (orchestrator.execution_lanes entry point)             │
        │                                                   │
        └──▶ model conversations live in .claude/skills/ ───┘
             (front-door + supervisor skills; run_targets/ holds the
              Workflow shim JS + the adapter-bootstrap skill;
              templates/project-default/ is the scaffold kit seeded into a
              new project's .claude/ — its skill copies are byte-identical
              to .claude/skills/, pinned by a test;
              templates/project-skeleton/ is a DIFFERENT thing — the phase-0
              repo skeleton init-project writes for a project that does not
              exist yet, before any adapter exists to seed a kit into)
```

- **Two orthogonal axes:** `execution_mode × provider`. `ExecutionMode ∈ {interactive,
  headless, engine}`, `Provider ∈ {claude, codex, none}` (`orchestrator/schemas/enums.py`).
  Billing is a derived property of the (mode, provider) cell, not a hardcoded branch. `codex`
  is always headless; `codex×interactive` is an intentional empty cell; the `engine×none`
  cell is the deterministic, no-model lane.
- **Two adapter families, one contract home.** Both contracts live inward under
  `orchestrator/ports/` (#273); `adapters/` holds only implementations.
  `adapters/execution/` = how/where a call runs (the interactive `interactive.py` shim,
  `headless_claude.py`, `codex.py`, and the deterministic `deterministic_setup.py` /
  `deterministic_test.py` / `deterministic_deliver.py`; bundled by `runners.py`, dispatched
  through `transport.py`, with `review_panel.py` fanning a plan-bearing REVIEW out into
  finder/verifier sub-calls below the seam). `adapters/project/` = what a repo supplies
  (commands, test taxonomy, agent roster, task source): `selfhost/` is the in-repo
  reference adapter (this repo self-hosting), `github_issues.py` a shared task source. A new external
  project's adapter lives in **its own repo** under
  `<repo>/.orchestration/` (loaded by path, contract-version-checked) or ships as a package
  registering an `orchestrator.project_adapters` entry point.
- **Per-stage tool posture, translated per lane** (#272, widened/decided by #327).
  `StageSpec.tool_policy` declares what a stage's dispatch may *do* in the engine's own
  provider-neutral words (`allow_file_writes`, `allow_command_execution`) — never a claude tool
  name — and each transport translates it: claude `--disallowedTools Write,Edit,NotebookEdit`,
  codex `--sandbox read-only` (on the resume call too, so continuity can't revert the posture)
  unless REVIEW is already inside the disposable workspace described below.
  **SCOPE and REVIEW** declare one (#303): both read the repo and return a document, so both get
  writes denied with **command execution deliberately retained** — a scoper reads and greps, an
  adversarial verifier refutes a finding by running the suite. Panel finders/verifiers inherit
  it. `--disallowedTools` is genuinely enforced (the tool is absent from the toolset, not merely
  prompted), independent of the permission gate below.
  **IMPLEMENT** carries `ToolPolicy.denied_commands` naming the project's declared unit-suite
  command (#626), because TEST runs it next and waiting on it here caused IMPLEMENT timeouts.
  Claude translates it to `Bash(<command>)`, which refuses the bare, piped and wrapped forms and
  leaves targeted runs alone. Codex has no per-command flag, so there the rule is prompt-only and
  `tool_policy_unenforced` says so (`CapabilityDescriptor.enforces_command_denials`).
- **REVIEW execution isolation** (#301). Every in-process headless REVIEW transport call runs
  in an independent throwaway local clone seeded with the live worktree payload (including
  ignored dependencies and dirty state, excluding its linked `.git`). The clone has its own
  object database and no `origin`, so shell writes, caches, Codex persona materialization, and
  accidental Git writes cannot alter the judged tree. A plan's finder/verifier calls each get
  a fresh clone rather than inheriting a prior panel member's artifacts. Projects that opt into
  ports also allocate one temporary block per call; the panel holds all of them until it ends,
  so sequential sub-calls cannot reuse a block, then releases them on every exit path. Setup or
  port exhaustion fails the call instead of falling back to the task worktree/block. Within
  that disposable checkout Codex uses `workspace-write`, allowing pytest/build caches despite
  its coarse sandbox; Claude keeps its finer write-tool deny-list. Interactive REVIEW remains
  outside this in-process runner boundary and retains #302's explicit unenforced posture.
  Isolation alone does not prove the workspace's toolchain is its OWN: a copied venv or a stale
  editable-install path can execute a sibling worktree's package, which is why a project
  declaring the #381/#391 hooks gets its declared artifacts rebuilt and probed fail-closed. The
  source probe runs THROUGH the project's test command (#502, `kind="runner-source"`), because a
  bare `python -c` import puts the workspace's cwd first on `sys.path` and so passes while the
  runner imports a sibling worktree — the false green observed live. When
  it declares neither, the skip is now stated to the reviewer in-band (#390) alongside a standing
  posture that a mutation check the reviewer runs there is only evidence once the runner is shown
  to import this checkout — an unattributable sandbox result is inconclusive (recorded in
  `tests_not_checked_reason`), not a `tests_meaningful: false`. #411 made that in-band block an ORDERING rather than a
  caveat: `mutation-check --origin` runs FIRST, before any command whose result the review relies on,
  because twenty-odd further retrospectives showed a check framed as a fallback gets skipped
  on a run where nothing looks anomalous. The reviewer reports the outcome as `workspace_origin`
  (confirmed/mismatched/not_checked), and anything short of confirmed — an omission included —
  emits a warning-grade `review_workspace_origin_unconfirmed`. Report-only, like the #261
  test-validation notice: a review that grounded nothing must not read the same as one
  that did.
- **Permission gate: a lane decision, not a constant** (#304, superseding #272's "the flag
  stays"). `--dangerously-skip-permissions` used to be appended to *every* headless dispatch
  from `transport.py`. It is now derived: `CapabilityDescriptor.permission_posture` declares a
  lane's default (`PermissionPosture.BYPASS` on every shipped lane, so unpoliced argv is
  byte-identical to pre-#304), and a **write-denying stage posture tightens it to RESTRICTED** —
  resolution is monotone, a stage can only tighten. #272's reasoning still holds for BYPASS
  (headless dispatch is non-interactive; nobody can answer a prompt and a prompt would hang the
  run) — what changed is that a read-only stage no longer needs blanket permission to avoid one.
  RESTRICTED emits no bypass flag and instead **pre-grants exactly the tools the posture allows**,
  read from the same `ToolPolicy` bits the deny-list reads — `--allowedTools Bash,BashOutput,
  KillShell` for a write-denied stage, the write tools too for a writing stage on a RESTRICTED
  lane, so withholding blanket permission never silently withholds a stage's own declared
  authority (with no TTY, granted-or-denied are the only safe states). Probed against the CLI,
  `Bash` runs (in subagents too), default read tools run unlisted, `Write` is refused by the
  deny-list, and an ungranted tool is refused in-band rather than stalling. codex has no blanket grant to withhold (`codex exec` is
  sandboxed on every path we emit and the true bypass is never used), so there a lane-level
  RESTRICTED changes nothing and a write-denying stage reaches `--sandbox read-only` unless its
  REVIEW call is already contained by #301's disposable workspace. A lane
  that must never hold blanket permission (shared/production checkout) now declares that on its
  descriptor instead of editing the transport.
- **Headless claude stages run Bash under bash** (#627). The CLI's Bash tool uses `$SHELL`, so
  `transport.py` sets `SHELL=/bin/bash` on every `claude -p` call; under zsh an unquoted variable
  does not word-split, and stage checks silently ran nothing. A host without `/bin/bash` keeps
  its own `SHELL`. macOS's `/bin/bash` is 3.2 (no associative arrays, no `mapfile`). codex is
  unchanged: it ignores `$SHELL` and runs the account's login shell.
- **Where a lane can't enforce, the degradation is explicit** (#302 — decided, not deferred
  again). interactive×claude keeps `CapabilityDescriptor.enforces_tool_policy = False`, because
  `run_targets/workflow_shim.js` calls `agent()` with model/effort/agentType/schema and no tool
  restriction — declaring `True` would be the same silent over-promise ruled out for
  `supports_plan` (#288). But the warning event is no longer the whole answer: it reports the gap
  to the human *afterwards* while the dispatch runs as if no posture existed. So on a
  non-enforcing lane `render_prompt` states the posture **in-band**, rendered from the policy
  itself (the `_NO_ATTRIBUTION_DIRECTIVE` shape: when the engine can't remove the capability, it
  overrides the standing instruction to use it), and the per-dispatch `tool_policy_unenforced`
  event stays alongside it. Prompt convention is a weaker guarantee than a removed tool, which is
  why it is scoped to the one lane with nothing better; it retires when `agent()` gains a tool
  option (the same change that flips the flag to `True`).
  Because posture and permission gate are both derived from the stage and lane (both already
  hashed), they are dispatch metadata excluded from `content_hash` like `cwd`/`session_ref`.

## The pipeline

The standing six-stage pipeline, collapsed from the reference system's ~12–15:

```
  intake ──▶ scope ──▶ implement ──▶ test ──▶ deliver ──▶ review
  (worktree,  (plan,    (edit +      (run     (push +     (approve /
   baseline)   feasible?) commit)     suite)   open PR)    reject → fix cycle)
```

`simplify` and `optimize` are additional stage-vocabulary members, not extra steps in the
standing FULL preset. Each has its own WorkItem, checkpoint, agent, timeout, and ledger row,
so its cost and failures are visible without restoring the old opaque quality loop.

- `simplify` is opted into per TASK: SCOPE may give a decomposed child `quality_tier: full`,
  which runs `intake → implement → simplify → test → deliver → review`; `light` omits
  simplify and `none` omits both simplify and review.
- `optimize` is opted into per PROJECT (#519), for a project where speed is part of the
  product. The opt-in is one roster entry — the project's `agent_for` answering an
  `optimize` role — and `add_task` then inserts the stage after simplify (else after
  implement) into whatever pipeline it persists, so lane presets, cost-routed presets and
  decomposition children all pick it up from one place. A project that does not opt in gets a
  byte-identical pipeline to a pre-#519 engine, and a `none` quality tier declines the stage
  like any other quality pass. Speed is designed in before it is optimized: SCOPE returns a
  short `performance` note (is the work on a latency-sensitive path; the waits, blocking
  calls, round trips, hand-offs and parallelism that decide its speed; what to avoid), folded
  into the context plane so IMPLEMENT builds with it. OPTIMIZE is then a REASONING pass, not a
  measure-edit-measure loop: it first classifies the change's `impact` (`none` / `local` /
  `hot_path`) and on `none` (offline tools, docs, tests) commits nothing and stops; otherwise
  it reads the change for where time goes — complexity, repeated work, needless waits and
  polling, I/O in loops, blocking where batching fits, needless copies — and commits the clear
  LOCAL fixes, each with a one-line rationale (`changes`). Measuring is welcome, not required.
  The cross-cutting changes it deliberately does NOT make come back as `suggestions` with a
  disposition, and the engine files the `file` ones as enhancement issues under the same
  per-task cap and title dedupe as a review finding — so a task never turns into a redesign
  and the idea is not lost. The harness checks the pass for REGRESSIONS (#520): the engine
  runs the project adapter's declared `benchmark_cmd` argv ITSELF — at the last-good
  checkpoint and again at the stage's commit, back to back in the task worktree so the two
  numbers are comparable — and compares them through the pure `orchestrator/benchmark_gate.py`
  layer against an adapter-declared `benchmark_tolerance` (a 5% noise band by default). The
  commit is KEPT unless a comparable metric regressed past the tolerance, or the benchmark
  was green at the anchor and broke at the commit; a win is reported, not required, because
  the pass's fixes often sit off the one path the benchmark exercises and a win-required gate
  reverted them on noise. Before any verdict, whatever the pass left UNCOMMITTED is discarded
  (tracked files reset to the stage's commit, untracked non-ignored files cleaned, the paths
  named in a warning-grade `optimize_leftovers_discarded`), so TEST and DELIVER never run or
  ship code the commit does not contain, and the measurement then proceeds on the clean tree.
  One slower reading is not enough to revert (#665): the engine measures the pair once more,
  and only a metric that regressed both times reverts the commit. Otherwise the commit is kept
  UNVERIFIED (`regression_not_confirmed`), with both measurements in the one event. When the
  adapter's `bench_paths` say the benchmark cannot reach any file the OPTIMIZE commit changed
  (`policy_gate.bench_unreachable`, the rule REVIEW's benchmark leg uses), it is not run at all
  and the commit is kept as `optimize_benchmark_skipped`.
  When nothing can be measured — no benchmark declared, one already broken at the anchor, no
  shared metric, leftovers git would not discard, unreadable git plumbing — the
  commit is kept but marked UNVERIFIED (warning event, explicit PR heading); keeping needs no
  proof now, and the project's review-time gates still run. A not-kept pass hard-resets the
  worktree to the anchor and drops the stage's `checkpoint`, so `task.last_checkpoint` keeps
  naming the last good commit and a later retry resets to it. The stage still records SUCCESS
  through a revert — with one exception: dropping the checkpoint does not by itself take a
  commit off HEAD, and nothing between OPTIMIZE and DELIVER re-reads the tree, so the revert
  is CONFIRMED against HEAD rather than assumed from the reset's exit code, and an
  unconfirmed one (or, on the keep side, a failed measurement reset whose commit cannot be
  confirmed back on HEAD) downgrades the result to FAILURE, which reports honestly and puts
  the stage on the retry path whose dispatch resets the worktree. Every path emits exactly one
  event (`optimize_benchmark_verified` / `_regressed` / `_failed` / `_unverified` /
  `_skipped`) plus a verdict block on the stage output, because a gate that could not run must
  never read like one that passed — and the completion note's heading comes off that block's
  real `reverted` flag, so it cannot print "REVERTED" over a commit still on the branch. The
  model's own `measurements` stay in the output as profiling detail and decide nothing.
  A confirmed revert also folds an engine-written `optimize_reverted` line into the context
  later stages read (the commit, the files it changed, and why: each slower metric with both
  readings and the tolerance, vs a benchmark broken at that commit). REVIEW is told to read the
  removed diff for anything that was not speed work, so a bundled fix is not lost (#586). The next pass that reports no revert, or a non-code skip, clears the line (#564).
  Because the opt-in inserts OPTIMIZE into EVERY task's pipeline, a task that changed only
  non-code files would still pay a high-effort dispatch to hear `impact: none`. So at
  dispatch time `next_work` reads the task's own change (`base_sha`..worktree — `base_sha`
  is taken after dependency composition, so dep code is excluded) and, when every path
  matches a non-code glob, records OPTIMIZE as `skipped` on the engine lane at $0 with an
  info-grade `optimize_skipped_non_code` event (changed files, capped, plus count and the
  globs) and moves on — no WorkItem, no `stage_dispatched`, so `events_audit` and
  `lane_audit` have nothing to balance. The classifier is pure (`orchestrator/non_code.py`)
  and conservative: an unmatched path is code, the defaults are documentation and prose
  only (no json/yaml/toml, no `*.txt`), and an empty change counts as non-code. A project
  replaces the globs through the optional `non_code_globs` adapter hook (extend by
  prepending `DEFAULT_NON_CODE_GLOBS`). Uncertainty never skips: no `base_sha`, no
  worktree, or a failed git read dispatches OPTIMIZE normally with an
  `optimize_skip_check_failed` notice. The SKIPPED record IS the decision, so resume reads
  it back instead of recomputing; only a fresh PENDING record is ever considered, and a
  review fix cycle's fresh records reconsider it against the new diff. The completion note
  says "Speed pass skipped — only non-code files changed".

- **DELIVER must have pushed what it checkpointed (#500).** A DELIVER that reports success
  is checked by the engine before the result is absorbed: it runs `git ls-remote origin
  refs/heads/<branch>` in the task worktree, which reads the remote directly, unlike a
  remote-tracking ref a bare-refspec `git fetch` leaves stale. It then compares that SHA
  with the stage's checkpoint. A mismatch, or a branch the remote lacks, fails the stage
  (warning-grade `deliver_push_mismatch`), so the ordinary retry re-dispatches DELIVER with
  the mismatch as learnings. A match emits `deliver_push_verified`. A check that cannot run
  (no checkpoint/branch/worktree, no `origin`, ls-remote failed or timed out) leaves the
  stage green with a warning-grade `deliver_push_unverified`. The engine never pushes:
  DELIVER's push is an outward action to verify, not to perform for it. #378's
  completion-time PR check (`completion_pr_invalid`) stays as the backstop for what
  this cannot see, such as a PR closed or retargeted after DELIVER.

- **A stage's reported work must be on the branch (#590, #543).** A stage can report a change
  that never landed (the edit did not apply, the commit printed "nothing to commit"), and later
  stages trust the report. So the engine checks IMPLEMENT, SIMPLIFY, OPTIMIZE, TEST and DELIVER
  with git before it absorbs a success (`Engine._stage_claim_gate`). Only structured fields are
  claims: `files_changed`, `commits` (the SHAs the stage made), and the runner's checkpoint SHA.
  Prose is never read, and a TEST that only ran tests reports neither field and passes. Two
  checks run. Listed files need at least one commit since the previous checkpoint, and every
  reported SHA must be an ancestor of HEAD. A confirmed false claim fails the stage
  (warning-grade `stage_claim_false`), and the ordinary retry is told what did not land. It
  spends the normal budget and is never classified as infra. When git cannot answer, the stage
  stands with a warning-grade `stage_claim_unverified`. IMPLEMENT keeps three outcomes apart: a
  `blocked_reason` parks the task (#707); `committed: false` over a clean worktree is a pass
  with nothing to add, which may end the task as `no_change_needed` (#682); anything else that
  lists files with no commit is a false claim. The check runs before OPTIMIZE's benchmark gate,
  so a commit the engine itself reverts is never blamed on the stage.

- **DELIVER's PR must target the project's base branch (#667).** A dependent task's worktree is
  cut from its dependency's branch, and a PR opened against that branch merges nowhere useful and
  closes no issue. `base_sync.base_branch_name` resolves the base the engine already syncs the
  task with (the adapter's `base_branch`, else `origin/HEAD`, else `main`/`master`). The model
  prompt names it, and the engine-lane runner passes it as `--base` and retargets a reused PR.
  For every lane the engine then reads the PR's base through the task source's `describe_pr`
  before absorbing a SUCCESS DELIVER. Any other base fails the stage (warning-grade
  `deliver_base_mismatch`), so the ordinary retry re-dispatches DELIVER with the fix as learnings.
  A match emits `deliver_base_verified`; a check that cannot run leaves the stage green with a
  warning-grade `deliver_base_unverified`. Completion checks again and reports a wrong base
  through `completion_pr_invalid`, for a PR retargeted after DELIVER.

- **IMPLEMENT's limit follows the task's budget (#615).** `Task.implementation_budget` is pinned
  by a plan field or `add-task --implementation-budget`, set by a decomposition child, or raised
  to `long` by SCOPE's own sizing when nothing pinned it (the pure fold returns a notice; the
  engine emits `implementation_budget_set`). `engine.implement_timeout_s` maps it at dispatch:
  `short` 900s, `long` max(3600s, project default), otherwise the adapter's optional
  `implement_timeout_s` or the stage spec's 1800s. An unusable adapter value is evented as
  `implement_timeout_rejected`.

- **REVIEW's limit follows the task's budget and the diff (#624).** `Task.review_budget` is
  pinned by a plan field or `add-task --review-budget`. `engine.review_timeout_s` maps it at
  dispatch: `long` is max(1800s, project default), `standard` is the adapter's optional
  `review_timeout_s` or the stage spec's 600s, and an unpinned task whose diff (the engine's own
  `git diff --numstat`, never a model's report) has 1500+ changed lines gets `long`. A limit
  other than the spec's is evented as `review_timeout_set`. A REVIEW TIMEOUT raises the budget
  to `long` (`review_budget_raised`) and reads the attempt's retained streams into a bounded
  digest of the commands it ran and their results (`stream_probe.review_progress_digest`),
  stored on `Task.review_progress` and rendered only into later REVIEW prompts until a REVIEW
  returns (`review_progress_carried`, with `carried: 0` and a reason when there was nothing to
  read). A REVIEW that times out on its last attempt parks BLOCKED_ON_HUMAN as
  `review_timed_out_held` instead of failing the task: no verdict is not a rejected change.

- **A keep-open task's PR must not close its issue (#613).** `Task.keep_issue_open` is set from a
  plan field, an `add-task` flag, or the adapter's optional `keep_open_labels` (an explicit value
  wins and is pinned against a later label refresh; a refresh can only turn a label's match on).
  Both DELIVER lanes then write `Part of #N`. A prose instruction did not hold, so the check is
  structural: the engine-lane runner reads `closingIssuesReferences` back and repairs the PR body,
  and for every lane the engine reads the same answer through the task source's optional
  `closing_issue_numbers` hook before absorbing a SUCCESS DELIVER. A hit fails the stage
  (warning-grade `deliver_keep_open_violated`), so the ordinary retry re-dispatches DELIVER with
  the reason as learnings. A clean read emits `deliver_keep_open_verified`; a read that cannot run
  leaves the stage green with a warning-grade `deliver_keep_open_unverified`. Completion checks
  again and reports a hit through `completion_pr_invalid`, for a body rewritten after DELIVER.
  Decomposition children do not inherit the setting: each child's PR closes its own new issue, and
  no PR names the parent's. Closing keywords in commit messages are not covered: GitHub honors them
  at merge, and only the PR description gets repaired.

- **Text the task asks the PR to state (#661).** IMPLEMENT returns it as the optional `pr_notes`,
  stored on `Task.pr_notes`. A fix cycle is shown the recorded text; a non-blank value replaces it,
  and null or absent keeps it. DELIVER puts it in the PR description as one marked `## Notes` block
  (`orchestrator/pr_notes.py`). The engine-lane runner also replaces that block in a PR that is
  already open, with or without new commits, and fails the stage if it cannot; on a model lane the
  prompt asks for the same. The keep-open keyword rewrite above covers the notes. When the task's
  title or body matches the adapter's optional `pr_notes_pattern` (default: the words "in the PR")
  and there are no notes, DELIVER emits a warning-grade `pr_notes_missing` and the completion note
  says to check the PR before merging. It never fails the stage.

- **Work a task leaves undone (#604).** SCOPE and IMPLEMENT return it as the optional `cut_work`,
  a list of `{title, why, kind}`. `deferred` is work the task asked for (in its body or an issue
  comment) and did not do; `human_step` is a step on live data or systems the harness may not
  touch. The fold (`orchestrator/cut_work.py`) keeps the items on `Task.cut_work`. A later SCOPE
  replaces SCOPE's items. An IMPLEMENT only adds to or updates the list, so a fix cycle that says
  nothing keeps it, and `cut_work_done` takes out an item a pass did after all. A blocked IMPLEMENT
  changes nothing. Two items with one title in the same result become one that keeps both texts, and
  is a `human_step` if either was. IMPLEMENT and REVIEW are shown the list. When the task completes, or ends
  `no_change_needed`, `Engine._file_cut_work` opens one unlabeled issue per item through
  `file_followup_keyed` (or `file_followup`), human steps first, up to the follow-up cap, each with
  a `**Source:** <task>` line. A review finding, improvement or OPTIMIZE suggestion with the title
  of a filed item is not filed again. An item with no issue (over the cap, failed, or no hook) is
  written out in full on the completion note. A task that fails or is rejected files nothing, since
  its own issue is still open. Events: `cut_work_recorded`, `cut_work_withdrawn`,
  `cut_work_dropped`, `cut_work_filed`, `cut_work_not_filed`, `cut_work_failed`.

- **Who writes which docstrings (#382).** IMPLEMENT owns design rationale (why a choice was
  made). DELIVER's `docstring` agent owns API description (contracts, and refreshing docs
  the diff made stale). This needs no prompt text: in 156 post-#381 tasks, IMPLEMENT wrote
  99.7% of rationale docstrings unprompted. A measured null result is also why IMPLEMENT has
  no "front-load the why" clause: rationale density did not change review time or cost
  (`docs/reviews/2026-10-10-design-rationale-docstrings-review-speed.md`).

- **Per-task pipeline (schema v2–v5).** `STAGE_ORDER` is the display order; the state
  machine (`orchestrator/state_machine.py`) walks each task's own
  `Task.pipeline`, never the constant. Lane presets `full | lite | micro` (`LANE_STAGES`)
  resolve to a concrete pipeline at `add_task`; e.g. `micro` drops scope and test.
- **Deterministic stage executors** run on the `engine×none` lane — no model, $0. Intake
  (`deterministic_setup.py`) creates the worktree/branch from the remote's base branch, which
  it fetches first (#592, `base_sync.fetch_base`: the adapter's `base_branch`, else
  `origin/HEAD`, else `origin/main` or `origin/master`). The checkout's own `HEAD` is used only
  when there is no remote base; a failed fetch (`setup_base_not_fetched`) and local commits the
  remote lacks (`setup_local_commits_excluded`) are reported. A leftover `task/<N>` the base
  already contains is moved up to it, renamed aside when another checkout holds it, or left
  alone when its worktree is dirty, with a `setup_leftover_branch` notice each time; unmerged
  commits are never discarded. Intake reports any uncommitted work a
  REUSED worktree inherited from a previous, dead run (#385 — report-only: never reset,
  never adopted), and captures the test baseline — once per run for every task that starts
  from the same clean tree, keyed on (HEAD tree after #216 dep composition, `test_unit_cmd`
  argv, lockfile hash) and persisted under `<run dir>/baseline-cache/` (#553,
  `baseline_cache.py`; a reused baseline's note says `reused from #N at tree …`,
  `ORCHESTRATOR_NO_BASELINE_CACHE` opts out). A red base with at most five parsed failures
  re-runs just those ids once (#607, only when `test_unit_cmd(ids)` narrows); ones that pass
  move to `baseline_flaky`, the rest stay in `baseline_failures`, and the cached entry
  carries the split so sharers inherit it. Deterministic TEST records a failure in
  `baseline_flaky` as flaky, never caused. A REUSED branch that already holds commits from an
  earlier attempt is measured from below them (#643): `base_sha` is its merge-base with trunk
  plus the composed dependencies, the test and lint baselines run in a scratch checkout of
  that commit (recorded as not captured when it cannot be used, never taken on the carried
  code), and a `setup_reused_branch` notice lists the carried commits;
  `deterministic_test.py` runs the suite and
  classifies failures; `deterministic_deliver.py`
  pushes and opens/reuses the PR. Mechanical work is scripts, not model calls (an LLM asked
  to run `git worktree add` answers in prose and fails schema validation).
- **A base merged in after INTAKE is measured too (#671).** The pre-DELIVER sync (#585) brings a
  newer trunk into the branch, and INTAKE's baselines say nothing about what is red there. The sync
  runs on the scheduler's thread, so it only records `Task.baseline_refresh` (the base, and whether
  the lint and test halves are still due). The runner of the next TEST or ENGINE-lane DELIVER
  measures (`adapters/execution/baseline_refresh.py`), and only if something is red that the
  recorded baselines do not explain: lint runs in the task worktree first, and unit failures go
  through TEST's own re-run first. The base is then measured in a scratch checkout, through the
  run's baseline cache, and the failures TEST already has are sorted again without a second run.
  The result travels as `StageResult.baseline_refresh`, never in `structured_output`, and the fold
  adds it to `baseline_lint`, `baseline_failures` and `baseline_flaky`, for a failed stage too.
  `baseline_refreshed` records what was added. `baseline_refresh_failed` (warning) says which half
  could not be measured and why; that half stays due. A green impacted-only run leaves the test half
  due. Limits: MICRO has no TEST, so only its lint half is measured. A model DELIVER measures
  nothing, so a conflict a human merges after the task parked is measured only when a TEST or
  ENGINE-lane DELIVER follows (otherwise the warning says it was not). A trunk that IMPLEMENT merges
  on its own, with no sync before it, leaves no request.
- **Full test suites are limited per machine (#593).** `host_slots.suite_slot` is held around every
  full-suite command: TEST's (and the engine's re-run of a model TEST), INTAKE's baseline, the
  baseline of a base merged in later (#671), and both merge gates' test commands. Impacted-only runs and re-runs narrowed to the failed tests take no
  slot. The slots are `flock`ed files in `~/.cache/orchestrator/test-slots`
  (`ORCHESTRATOR_TEST_SLOT_DIR` overrides it), so every driver on the machine shares them and the
  kernel frees one when its holder dies. The default is one slot; an adapter raises it with
  `max_concurrent_test_suites`. A command's timeout starts once it holds the slot. A wait is evented
  live as `test_slot_wait_started` (naming the holder) and `test_slot_acquired` (`waited_s`);
  `status` reads them back as `test_slot_wait` and does not call the task stale while its waiter is
  alive. If slots cannot be used the suite runs anyway, with a `test_slot_unavailable` warning.
  `RegistryPool.close` ends its threads' waits, so a stopped driver does not linger.
- **TEST is mechanical; REVIEW judges the tests (#541).** TEST runs on the ENGINE lane by default
  on every lane, FULL included: `LANE_DETERMINISTIC_STAGES` is resolved onto `Task` at `add_task`,
  decomposition children inherit the parent's set, and a task (`--deterministic-stages none`) or a
  project (`model_test_stage = True`) can opt back into a model TEST. The runner cannot fix what it
  finds and retrying it re-runs identical code, so a red run that reached a verdict re-opens
  IMPLEMENT with the failing ids and output tail as a learning (`test_failed_fix_cycle`, at most
  `max_attempts - 1` per task, shared with a red policy gate, then the task fails). A run
  that only timed out or could not start
  (`failure_kinds == ["infra"]`, or no output) keeps the same-stage retry, since the code was
  never shown to be wrong. Whether the tests mean anything is REVIEW's required output:
  `tests_meaningful` plus `mutation_checks` (which mutation, which tests failed on it). For a
  panel, only `find:tests` may report them, and that lens stays on the trivial-diff rung.
  `state_machine.review_proof_gate` sends an approval on a change with a test surface back for
  another review unless it has a boolean verdict with a mutation that failed a test or a stated
  `tests_not_checked_reason`; a stated reason is evented as `test_validation_skipped`
  (`not_judged`/`unproven`), and `status` shows the verdict and how many mutations back it. A
  docs-only change or a pipeline with no TEST stage is exempt, as is a `none`-tier child, which has
  no REVIEW and so no verdict. Interactive REVIEW has no disposable copy, so it is told not to
  mutate and to state that as the reason.
- **A surviving mutant has a stopping rule (#614).** Each review samples different mutations,
  so treating every survivor as a blocking finding re-opened implement→…→review per round on
  code that was correct every time. A `mutation_checks` entry the tests missed opens a fix
  cycle only when the reviewer marks it `blocking: true` with a `blocking_reason` naming the
  spec-required behaviour or money-path/safety guard it falls on; the pure
  `state_machine.surviving_mutant_disposition` decides, and `Engine._dispose_surviving_mutants`
  applies it at the same seam as the policy-findings merge, before the verdict is read: a
  qualifying survivor becomes an `important` issue (`source: mutation_check`) that forces
  `approved=false`, a flag with no reason is demoted and evented (`surviving_mutant_demoted`),
  and every other survivor joins `non_blocking` once as a `drop` entry, deduped by fingerprint
  against what the reviewer already listed. `surviving_mutants_disposed` is the receipt. The
  rejection persists the blocking survivors' verbatim mutation text on `Task.open_mutants`; the
  re-review prompt (single reviewer and the `find:tests` lens) carries a "Named survivors to
  re-check" block telling it to re-apply those first, an approval clears the list, and a
  re-review whose `mutation_checks` match none of them is evented `named_survivor_unchecked`
  (report-only). An entry with `tests_run: 0` ran nothing, so it is neither proof nor a survivor
  (#675): it is evented `mutation_not_checked`, never becomes an issue or a noted gap, and does
  not count as re-checking a named survivor. An entry without the field is judged on
  `failed_tests` alone. `status` adds `surviving_mutations` / `blocking_mutations` /
  `not_checked_mutations` beside `proving_mutations`.
- **IMPLEMENT mutates a few of its own new lines first (#631).** A review fix cycle spent on a
  mutation the tests missed costs a whole implement-to-review pass on correct code. So IMPLEMENT is
  asked to run `mutation-check` on at most five of the riskiest guards and branches it added, and
  returns them as the optional `mutation_checks` (REVIEW's item shape, without `blocking`). The ones
  that failed a test are kept on `Task.closed_mutants` (at most 20). A later pass replaces only the
  mutations it reports again. REVIEW, or the panel's `find:tests`, is shown that list so that it
  aims at other behaviour. Survivors on `Task.open_mutants` are left out of it, because the reviewer
  must re-apply those. The list is the implementer's own claim and never proof: `review_proof_gate`
  reads only REVIEW's output, and the failing test ids are not shown. A REVIEW that must not mutate
  (interactive lane, docs-only change) does not get the list. The engine records what came back as
  `implement_self_mutation_recorded`. When no reported mutation ran a test, it reads the pass's own
  commits (`orchestrator/self_mutation.py`, merges excluded). If they added lines to product code,
  as #655 defines it, it emits the warning-grade `implement_self_mutation_skipped`, and if git could
  not say, `implement_self_mutation_check_failed`. None of these fails the stage. A pipeline without
  TEST or without REVIEW is neither asked nor checked. IMPLEMENT runs the command in the worktree it
  commits, so on SIGTERM or SIGHUP the command restores the file and kills its test run.
- **REVIEW starts a fresh provider session (#542).** Sessions chain across successful stages
  via `--resume`, which used to make REVIEW a continuation of the implementer's conversation.
  `next_work` now hands REVIEW a ref only when REVIEW itself minted it (`Task.session_stage`,
  set and cleared with `session_ref`): a warm retry of REVIEW's own failed attempt resumes,
  nothing else does, and the warm-retry policy declines to "keep" a session REVIEW would not
  be given. The cost is REVIEW's cache hits; `events_audit`'s continuity block counts it as
  a fresh dispatch.
- **Mutation checks are one command that fails loudly (#542 part d, #672).** `orchestrator
  mutation-check -C <workspace> [--project REF] --test PATH... --mutate FILE:LINE:REPLACEMENT...
  [--origin MODULE]` (`orchestrator/mutation_check.py`) is the only way the REVIEW template
  describes to prove a test or to check where the runner imports from.
  - *Command:* the adapter's `test_unit_cmd(paths)`, with the paths appended when the adapter
    ignores them, run without a shell. The adapter is `--project`, else the workspace's
    `.orchestration`; the prompt fills in `--project` from the persisted `Run.project_ref`. A
    command after `--` wins. Words quoted together are split only when that is unambiguous.
  - *Origin:* a collected probe test writes the module's `__file__` to a file, so `-q`, capture
    and xdist cannot hide it (the same probe test `adapters/project/origin_probes.py` uses). A
    path outside the workspace, or none at all, refuses the whole check.
  - *Runs:* the unmutated baseline once, then each mutation on its own, restoring the file's
    bytes and mtime. A mutation that does not parse, apply or compile stops only itself.
  - *Time:* a run of unmutated code gets `--baseline-limit` (30 s); a slower baseline is
    `baseline_too_slow` and nothing is mutated. A mutated run gets 3x the measured baseline, at
    least 20 s, so the baseline limit caps it too; `--timeout` overrides that one.
  - *Verdicts:* each run is classified from pytest's summary line and exit code. One that
    collected nothing, hit a usage error, printed no pass/fail count or timed out is
    `not_checked` (exit 2), never a survivor. Each entry's `mutation`, `failed_tests` and
    `tests_run` copy straight into `mutation_checks`, with `tests_run` 0 for every
    `not_checked`. Each run gets one extra `-v` through `PYTEST_ADDOPTS`, so a `-q` in both the
    command and the project's `addopts` cannot hide the count (#700).
- **The declared commands decide a model TEST's verdict.** On the in-process model lanes
  (headless×claude, any×codex), `test_verdict.py` re-runs the ENGINE lane's evaluation
  (`DeterministicTestRunner.evaluate`) after the model: a claimed green that the declared
  commands fail becomes a FAILURE with the real failures, and a timeout over a clean
  worktree is settled by a green declared run instead of a retry. The cell advertises this as `verifies_test_verdict`, and only then
  does the TEST prompt tell the model to skip whole-suite runs. Motivated by a model that
  ran a parallel-declared suite serially and timed out green code twice. Up to five failing
  unit tests are re-run once (narrowed via `test_unit_cmd(failed)` when the adapter honors
  it, else the whole unit command); failures that do not reproduce are recorded as
  `flaky_failures` with a `test_flaky_failures_cleared` notice (`reason: passed_on_rerun`, or
  `known_flaky_at_base` for a `baseline_flaky` test TEST never re-ran), not counted against the change.
  The re-run clears them on exit 0, or on a non-zero exit whose parsed failures are all in the
  baseline (#618). A non-zero exit that parses nothing, or any parsed failure outside the
  baseline, stays caused. An unnarrowed suite that stops early (`-x`) can stop at a baseline
  failure before reaching the flaky test; a narrowed re-run has no such gap.
- **Impacted-only TEST (#558).** An adapter may declare `impacted_tests(changed)` (and
  `test_global_paths`); `orchestrator/test_selection.py` then narrows the unit command to
  `test_unit_cmd(files)` for the tests mapped from the task's diff. Every case it cannot
  vouch for runs the full suite: no hook, a raising hook, `None`, an empty set, or a touched
  global path. The TEST result records `test_scope` (impacted|full), `tests_selected` and
  the reason; `status` and the dashboard show it, and the model TEST prompt gets the same
  list. Known gap: a regression the mapping misses passes TEST and is caught only by the
  batch-integration gate's full run, which reports and files but does not block the PR.
- **A fix with no product code in it gets a smaller re-run (#655).** On a review fix cycle,
  `orchestrator/fix_cycle.py` reads what changed since the commit the review rejected
  (`Task.review_fix_base_sha`). When that is only tests, only docs or nothing: SIMPLIFY is
  skipped; TEST selects from the touched test files (docs-only or empty runs no test), and any
  #558 fallback still means the full suite; REVIEW is given the fix's commit range and the
  findings to check, and must still prove the tests (`review_proof_gate`) and re-apply
  `Task.open_mutants`. Everything else keeps the full path: a product file in the diff, an
  unreadable range, rewritten history, or a merge or new base since the review. The range is read
  again at each stage, so a DELIVER that edits source brings the full REVIEW back. Test files are
  those in `tests/`, `test/` and `__tests__/` directories, or the adapter's `test_file_globs`.
  The project's `non_code_globs` is not used, because it may list scripts that still need tests.
  Each narrowing is recorded as `fix_cycle_narrowed` with its kind, range and reason (an event
  for SIMPLIFY and REVIEW, an info-grade `execution_notice` for TEST), and a range that could not
  be trusted as `fix_cycle_check_failed`. Lint and types still run before REVIEW (#688), and the
  integration and post-merge gates still run the full suite.
- **Dispatch/record contract.** `Engine.next_work()` emits an immutable `WorkItem` whose
  `content_hash` (over stage+prompt+schema+model+lane+attempt) is its idempotency key; the
  task holds a **dispatch lease** (`pending_work_item_id`) so an in-flight or crashed-mid-stage
  task is never re-picked. `Engine.record()` ingests the `StageResult` under a locked
  read-modify-write, re-checking the lease: a result whose `content_hash`/work-item/stage/
  model/attempt does not answer the outstanding dispatch is refused (`ContractError`) and
  audited as a warning-grade `result_rejected` event — never folded silently (#311). Cost
  is computed from the engine's own
  `model_table`, never the runner's self-report (`orchestrator/cost_ledger.py`). A headless
  claude call killed before its final usage report is priced from the per-message usage in its
  stream, and its row says `metered: "estimated"` (#616). It counts toward the run total and
  `--budget-usd`, as a floor (streamed output counts read low), and every total that includes
  one says so. With no usable usage in the stream the row stays `metered: false`, cost unknown.
- **Context plane.** Stages hand data forward through an engine-owned whitelist, not free
  text: `CONTEXT_KEYS` in `state_machine.py` names exactly which structured keys each stage
  folds into `task.context` (e.g. intake → `branch`/`worktree`/`baseline_failures`/
  `inherited_changes`, deliver → `pr_url`). The fold is bounded (per-value caps + a 16 KB
  whole-context ceiling evicted heaviest-key-first) and deterministic, so replay reproduces
  it. `DETERMINISTIC_ONLY_KEYS`
  (`change_class`) fold only from the ENGINE lane — a model can't claim "docs-only" to relax
  its own review.
- **SCOPE decomposition.** A large task may return a validated `subtasks` DAG with local
  ids, agent roles, quality tiers, implementation budgets, and local dependency edges.
  The engine files durable child tasks through the task-source `create_task` hook, records
  the local-id mapping after every acknowledged filing, and registers each child on the
  existing run DAG. The original task becomes an umbrella that depends on the child leaves:
  independent children can complete even if another branch fails, dependency failures use
  the existing transitive cascade, and the umbrella auto-completes only after every leaf
  succeeds. The umbrella has no code of its own, so a task depending on it has the leaf
  children's branches composed at INTAKE (#670). An unsupported or failed source parks the parent for approval instead of
  silently falling through to monolithic implementation. Filing is a saga around an
  external side effect, so it gets two distinct guards: a per-parent decomposition lock in
  the store (`with_decomposition_lock`) serializes the whole saga across processes and
  re-reads the parent's mapping inside the lock, so concurrent reconcilers cannot each file
  their own issue for one subtask (#354); a deterministic body marker plus the source's
  `list_tasks` hook then closes the remaining create/record CRASH window, best-effort, for
  sources that support lookup.

## The three front doors (upstream of any run)

A run consumes a DAG of tasks; three front doors produce one. Each has a deterministic module
(validate/rank/file — no model) paired with a `.claude/skills/` skill that runs the model
conversation:

- **brainstorm** (`orchestrator/brainstorm.py`, `schemas/brainstorm.json`) — a fuzzy area →
  scored candidate ideas → a ranked shortlist the human picks from. Small picks file as
  standalone enhancement issues; large ones feed spec-intake. The upstream-of-upstream.
- **spec-intake** (`orchestrator/spec_intake.py`, `schemas/spec.json`) — a known idea →
  validated, dependency-ordered spec → files each task as a GitHub issue in topological
  order, translating local `depends_on` ids into real `Depends-on: #N` refs.
- **batch-plan** (`orchestrator/batch_plan.py`, `schemas/batch_plan.json`) — a pile of
  *already-filed*, independently-authored issues → a validated dependency-ordered plan
  applied to a run via `Engine.add_task`. `candidates` gives the planner each issue's body with
  the same bounded comments the task will get (#641), and the default-branch commits that
  already name the issue (#677). Reuses spec-intake's DAG validation, over the plan
  and the run's existing graph together. An edge to a task already in the run is kept, one to a
  closed issue outside it is reported and needs no scheduling, and any other fails unless
  `--drop-external-deps` is passed (#678). `Engine.add_dependency` (`add-dependency`) adds an
  edge to a registered task until its first dispatch. `next_work` re-checks dependencies under
  the dispatch lock, so an edge added while a dispatch is being built still holds the task.

Upstream of all three, but deliberately **not** a fourth front door — it produces a repo,
not tasks — is **project_init** (`orchestrator/project_init.py`, `init-project`,
`templates/project-skeleton/`): the phase-0 skeleton for a project that does not exist yet,
paired with the `new-project` skill on the same deterministic-module + skill split. It
writes, commits, and then runs the skeleton's own verification commands, creating the
GitHub repo only on green — those commands become the adapter's declared contract in the
bootstrap step, so a skeleton that cannot pass them would hand the engine gates it can
never satisfy.

## Control loops (all in the engine; adapters supply no logic)

- **Review gate + fix cycles + convergence.** A REVIEW result reporting `approved=false`
  triggers a fix cycle: `reset_for_fix_cycle` re-opens implement→…→review (bounded by
  `max_review_cycles`). Convergence auto-approval (`_review_verdict`): a re-review whose
  blocking issues are a subset of the prior rejection's — no net-new findings — ends the
  loop. Deterministic project policy findings come from the `review_findings` hook (#65). It
  runs after TEST (`state_machine.policy_gate_stage`: IMPLEMENT on micro), so a red gate
  re-opens IMPLEMENT as `policy_gate_fix_cycle` with no review dispatched, on the same
  `test_fix_cycles` budget as a red TEST (#688). A gate with nothing blocking leaves
  `Task.policy_gate_receipt`, which REVIEW reads (`policy_gate_receipt_used`) if the worktree
  is still exactly that commit. Otherwise REVIEW runs the hook itself, and a blocking finding
  forces `approved=false`. That includes every case the early run cannot judge
  (`pre_review_gate_skipped`: no readable commit, or a merged base whose lint is not measured
  yet). Either way the gate blocks only for problems the task caused (#591,
  `orchestrator/policy_gate.py`). INTAKE records what lint and typecheck already report at
  base as `Task.baseline_lint`, a base merged in before DELIVER adds what it reports (#671), and
  only findings not in it block; the inherited ones are noted, not filed. A red benchmark
  re-runs once, records load and CPU count on every outcome (`policy_gate_result` event), and blocks only when red twice on
  a machine that was not overloaded; otherwise it is an `inconclusive` advisory. The engine
  also passes the task's changed files to a hook that accepts `changed_files` (#634), and
  when the adapter declares `bench_paths` (profile.toml `[bench] paths`) and the change
  touches none of them, the benchmark is not run and the record says `skipped`. An improvement — or a non-blocking finding (#414) —
  dispositioned `fixup` uses the same bounded tail reset after REVIEW, carrying the
  requests into IMPLEMENT and re-running delivery on the existing PR; ONE cycle serves the
  whole batch, so a handful of nits cannot exhaust `max_review_cycles`. The task retains
  the requests outside the reset REVIEW record; only a later approving review marks them
  applied. A repeated/unapplicable IMPROVEMENT fixup parks at the human gate; a FINDING one
  degrades instead — a warning-grade `review_fixup_held` plus a completion note reading
  "requested in-place fixup — not applied", because stalling an approved task over a
  trivial nit would block a headless batch. No disposition text is ever treated as evidence
  that code changed. Because the reset replaces the REVIEW record, any `file`-disposition
  finding or improvement from the superseded review is copied onto
  `Task.carried_review_filings` (#546, `review_filing_carried_forward`) and filed at
  completion unless the final review restated it (`review_filing_carried_deduped`).
- **Failure taxonomy → recovery.** `orchestrator/retry.py` does retry-with-learnings
  (learnings appended, newest last) behind a *structured* circuit breaker (a hash over the
  normalized failure set — timestamps/paths/numbers scrubbed — so the breaker actually trips).
  The engine layers on: **salvage** (keep commits an attempt made before a TIMEOUT/RATE_LIMIT/
  INFRA death, since that code isn't the defect — `SALVAGEABLE_FAILURE_STATUSES`), **warm-retry**
  (opt a failed attempt's provider session into the retry), **infra-reset** (`max_infra_resets`),
  and a **rate-limit cooldown** (park the task `not_before` a timestamp; the scheduler sleeps on
  the soonest cooldown instead of spinning). A provider-stated reset is normalized by the
  execution adapter and wins when later than the fixed cooldown. It does not consume
  `rate_limit_waits`: that bounded budget counts only blind fixed-cooldown guesses. Checkpoint
  tags let a retry hard-reset the worktree to the last good state.
  Each `Task.learnings` entry records its origin (kind, stage, attempt, review cycle), and a
  prompt's "Prior attempts" block leaves out what is settled (#666): a `failed_attempt` once its
  own stage succeeds, a `base_conflict` once IMPLEMENT does, a `review_rejection` or
  `review_fixup` once the next REVIEW returns. Until then review findings go only to IMPLEMENT
  and REVIEW, reading `applied in <sha>` after IMPLEMENT commits, and the folded `issues` context
  key follows the same rule. `state_machine.resolve_learnings` / `render_learnings` /
  `prompt_context` own the rules, and `stage_dispatched.learnings_withheld` counts what a prompt
  omitted. Nothing is deleted: the KB harvest and the retrospective read `Task.learning_texts`.
  Code that appends a learning must give it a kind, or it renders as a pre-#666 string does, in
  every stage for the rest of the task.
- **Capacity + cost bands.** `orchestrator/capacity.py` turns the current 5h utilization
  (`--util`, sensed by `usage_probe.py`) into the binding `dispatch_limit` (how many tasks may
  run) and a `dispatch_band` (which model a fresh dispatch runs on) — the execution adapter's
  own cap is merely a ceiling. `orchestrator/cost_policy.py` is the USD sibling: remaining
  budget fraction routes new tasks to cheaper lanes / the $0 deterministic runners. Distinct
  levers: rate-limit headroom vs dollars.
- **Interactive supervisor context.** Claude Code supplies context-window counters to the
  configured `orchestrator statusline` command, which caches a fresh cwd-keyed snapshot.
  Guarded interactive `next` evaluates its exact rendered prompt in memory and reserves a
  conservative prompt estimate plus 20% of the window before it writes the prompt artifact,
  emits a WorkItem, or commits `pending_work_item_id`. Insufficient/stale sensing parks the
  run in non-terminal `PARKED` with a `supervisor_parked` event and resume command. Parking
  is refused while any batch lease remains; the supervisor stops refilling, drains results,
  and retries at the lease-free boundary. A parked run is neither stale nor waiting on a
  human decision; `resume-supervisor` releases it in a fresh session.
- **Cross-provider fallthrough.** A `provider_unavailable` result (codex CLI missing / auth
  expired) can fall through to claude when the run opts in (`cross_provider_fallback`); off, it
  degrades to a normal retry-then-fail.
- **A rejected invocation is terminal, not transient.** When the provider CLI refuses to PARSE
  the argv the harness built (a removed/misspelled flag — clap's `error: unexpected argument`,
  commander's `error: unknown option`), both lanes classify `invocation_error` and the engine
  fails the task on the FIRST attempt: a retry re-sends a byte-identical command, so the whole
  attempt budget would burn in milliseconds. No breaker signature, no salvage, no cooldown and
  no cross-provider fallthrough — a bad argv is a harness bug to fix, not a provider to route
  around — and it is evented error-grade as `stage_invocation_rejected`.
- **Human approval gate.** A task parks in the non-terminal `BLOCKED_ON_HUMAN` state — via an
  explicit `hold`, a scope stage reporting `feasible=false`, an IMPLEMENT reporting a
  `blocked_reason` (#707; `approve` re-runs IMPLEMENT), or exhausted fix cycles — and the
  run cannot silently complete past it. The only exits are `Engine.approve()` (writes a durable
  approval artifact recording who/what) and `Engine.reject()` (task ends
  `completed_with_rejections`, rejection surfaced to the task source). This is the engine-side
  enforcement of the live-run checkpoint: autonomous paths park; humans release.
- **Abandon path for a killed-mid-dispatch run.** When a run dies while a dispatch is
  outstanding (`pending_work_item_id` held), every state-changing path correctly refuses —
  `record` demands the matching result, `hold`/`reject` demand a quiescent/held task — leaving
  the lease stuck. `Engine.abandon()` (`orchestrator abandon`) is the sanctioned finalize: it
  synthesizes the lease-matching abandonment internally (honest $0 cost row, `dispatch_abandoned`
  stage log + event), clears the lease, and drives the task terminal (`failed`, or
  `rejected` → `closed_infeasible` with the rejection artifact), then runs the same
  cascade/release-ports/harvest/finalize effects `reject` does. A liveness guard (the `#66`
  stream probe) refuses while the dispatch's provider stream grew within `--min-idle-s`; `--force`
  overrides when the operator knows the process is dead. Abandoning does not stop the provider
  process; the operator does that separately. If it reports later, `record` refuses the result
  (`result_rejected` event, `StaleResultError`) and the scheduler keeps driving the other tasks
  (#594). A result that garbles a lease still held stays fatal to the driver.
- **Retry path for a failed task** (#698). `Engine.retry_task()` (`orchestrator retry`) re-opens a
  `failed` task at the stage that failed; it dispatches nothing, so the driver is re-run after it.
  **Kept:** the branch and its commits, the worktree, finished stages, the PR, approvals and
  learnings. The worktree's HEAD becomes `Task.retry_anchor`, which later attempts reset to until a
  stage checkpoints again, so a second failure cannot drop the earlier commits. **Renewed:** the
  attempt count, the breaker streak, and the infra, rate-limit, salvage, test-fix and base-conflict
  budgets. `review_cycles` is not: running out of those parks a task, it does not fail it. The file
  claim and the port block were given up at the failure and are won again at dispatch.
  **Dependents:** a cascade-blocked one returns to its earlier state once no other dead task is
  above it (`Dag.release_on_retry`, decided from current states). **Refused:** a task that is not
  `failed`, a retired run, a missing worktree, and a run whose driver is alive or on another
  machine, unless that driver logged its own exit. **Write order:** run document, dependents, then
  the failed task last, so running the command again completes an interrupted one. **Finalize:** a
  finished run goes back to `running` (`run_reopened`), and the integration gate and the
  retrospective ignore receipts older than the latest `task_retried`. A gate that is red for the
  same operations keeps the bug it already filed.
- **No-change ending** (#682). When IMPLEMENT returns `committed: false`, the task has no PR, and
  git confirms it (`Engine._confirm_no_change`: no commits in `base_sha..HEAD` and a clean
  worktree), the task ends in the terminal `no_change_needed` state and its remaining stages are
  skipped. It is a success that shipped nothing: the run still finalizes `completed`, the batch
  failure breaker ignores it, and it satisfies dependents (`DEPENDENCY_SATISFIED_STATES`). No
  review confirms the claim, so the engine posts IMPLEMENT's summary on the source issue, puts it
  on the `task_completed` alert (`no_change_summary`), and leaves the issue open for a human. A
  fix cycle that adds nothing to a branch with commits or a PR continues as before (#168). A claim
  git cannot confirm also continues, with a `no_change_unconfirmed` warning event. An IMPLEMENT
  that sets `blocked_reason` is never a no-change claim: the task parks at the human gate, and its
  dependents wait (#707).
- **Retire path for a superseded run.** `Engine.retire()` (`orchestrator retire`) finalizes a
  whole run the human deliberately SUPERSEDED — the issue was amended and the batch rebuilt
  as a successor run. It is run-level, needs NO lease (the common case is a cleanly-recorded
  run the human walked away from; `--force` covers an outstanding one, billing it unmetered
  like `abandon`), and drives every non-terminal task — including `blocked_on_human`, which
  no other path can move without a rejection — to the terminal `superseded` state, then to
  run state `superseded` with a `run_superseded` event carrying the reason and successor run
  id. The defining property is that it publishes NOTHING to the task source: a superseded
  run's issues are typically live in the successor run, so `reject`/`abandon --rejected`
  marking them infeasible would be actively wrong. It also skips cascade-blocking (a
  dependent is superseded by the same call, not failed) and the `task_failed` alert, but does
  release ports and harvest learnings. Unlike the derived rollups, the run state is DECLARED,
  so a later finalize can never rewrite it. The run log dir is retained as always — this is
  about state, not cleanup. Previously the only workaround was `hold`, which silenced the
  stale alarms but left the run `running` forever, permanently occupying the monitor's
  "needs you" list.
- **Task spec snapshot + sanctioned refresh.** A task's `title`/`body` are snapshotted onto the
  Task doc once, at `add_task` (`add-task` / `batch-plan apply`), and every stage prompt for the
  rest of the run renders from that copy — that is deliberate: it is what makes a run reproducible
  and stage prompts byte-stable. What it cost was amendability: editing the upstream issue mid-run
  reached nothing and nothing said so, so the only workarounds were rebuilding the run or
  hand-patching the status JSON behind the engine. `Engine.refresh_spec()`
  (`orchestrator refresh-spec --task '#N'`) is the sanctioned move: re-resolve the task source,
  write the new title/body under the per-task lock, and emit `task_spec_refreshed` carrying a diff
  summary — emitted even when nothing changed, so "verified identical" and "never looked" don't
  read alike. `--check` is a dry run. It refuses a terminal task, and refuses while a dispatch
  lease is outstanding because that stage's prompt was ALREADY rendered from the old copy (the
  `#256` failure: a plan contradicting its own task's spec); `--force` overrides and stamps
  `leased_dispatch` on the event. Refreshing is never automatic — the engine does not re-resolve
  per stage. Staleness is visible rather than hidden: `add_task` records `spec_captured_at` /
  `spec_source_updated_at` / `spec_fingerprint`, and `orchestrator status --check-spec` (opt-in,
  like `--activity`, so the cheap poll path stays offline) flags a task whose upstream content
  fingerprint has diverged. An unreachable source degrades to `spec_check_error`, never a failed
  status dump.
- **Cross-run learnings KB.** `orchestrator/learnings_kb.py` persists a shared
  `<runs-root>/learnings-kb.jsonl` across runs: terminal tasks harvest their learnings
  (classified, fingerprint-deduped), and each new task's FIRST stage recalls relevant prior
  entries into the `prior_learnings` context key — read-only advisory text, folded once
  per task as `{stage, text}` hits. `prompt_context` renders a hit (hedged) only into the
  prompt of the stage it is about, or of every stage when it names none, and
  `stage_dispatched.prior_learnings_withheld` counts the rest (#676). That one recall serves
  every stage, so its query names no stage and at most two of its five hits are about the same
  one. The manual surface is `orchestrator kb show|add|prune|backfill-outcomes`. These filters
  keep the recall pool honest (the first two from #384): a provider capacity/rate-limit notice
  is not a learning — it is an infra event already durable in `events.jsonl`/`stage-costs.jsonl`, so `is_capacity_notice` drops it at
  harvest AND at recall (the KB is append-only, so pre-filter rows can only be neutralised
  at read time), and the drop is evented as `learnings_harvested.skipped_capacity` rather
  than being silent; and an entry is tagged with only the changed files its own text NAMES
  (`mentioned_files`), never the task's whole `files_changed` list, because file overlap
  strictly dominates `_score` and an inherited path list let a contentless failure outrank
  every real lesson in that package. `is_merge_conflict_log` drops the harness's own record of
  a branch merge that conflicted at both ends in the same way (#676), and a "recurring failure
  at X" row shares one recall slot with the row it summarizes; `prior_learnings_recalled` and
  `learnings_harvested` carry the counts. A third signal DEMOTES rather than filters (#393):
  harvest runs at task finalize, so the task's terminal state is a fact by the time a row is
  written and is stamped on it as `task_outcome`. A `review` entry from a COMPLETED task
  therefore describes a defect that the same task's fix cycle closed (`resolved_defect`),
  and `relevant_learnings` ranks it below a still-live lesson at equal file overlap — below,
  not out, because a fixed rejection is stale about its own code but still names a real
  hazard in a file. That is a fact about the finding rather than the TTL/recency guess #384
  declined to make, and it needs no update path on the append-only log; an entry missing the
  stamp (every row predating #393) counts as unresolved, so no legacy row is silently
  demoted. That last property is why the manual surface grew a maintenance half (#480): the
  stamp only reaches rows written after it merged, so the accumulated legacy population —
  the very rows #384 complained about — kept recalling at full weight and nothing demoted
  them. Both maintenance commands respect the append-only log by APPENDING an amendment
  record (`{kind: "amendment", amends: <entry id>, retired?, task_outcome?, reason?}`) that
  `read_entries` folds onto its target at read time; deleting or rewriting a row would
  destroy the evidence that it ever recalled into a run, and the global text-fingerprint
  dedupe makes a corrected re-append silently impossible anyway. `kb prune` retires rows
  from recall by deterministic selectors (id/kind/run/`--before`/`--resolved`/`--unstamped`,
  ANDed; an empty selector set selects NOTHING, never the whole KB) and they remain visible
  to `kb show --include-retired` for audit — and to the dedupe seed, so the next harvest of
  the same text cannot resurrect a pruned lesson. `kb backfill-outcomes` recovers the
  missing stamp for a legacy row from the run log's task doc
  (`<runs-root>/<run>/status-<run>-<task>.json`); a pruned run dir, an unreadable doc, or a
  non-terminal state leaves the row unstamped and REPORTED rather than guessed, holding
  #393's rule that unknown never reads as resolved. Both preview by default and write only
  under `--apply`. A distilled retrospective pattern with no sample error is likewise not
  persisted. REVIEW process retrospectives use a detector-only `process` kind:
  they never enter task prompts. `orchestrator/meta_authoring.py` groups those observations
  by their optional stage-template/agent/skill/schema/kit target and, after the same target
  appears in two distinct runs, files one evidence-backed `meta-authoring` task through a
  dedicated **engine** task source—not the product run's task source. The composition root
  resolves that source by adapter name through `project_loader.load_engine_task_source`, so
  `orchestrator/` still imports no concrete adapter: `ORCHESTRATOR_ENGINE_PROJECT` selects an
  adapter spec and defaults to the bundled `selfhost` adapter. That adapter exposes a
  dedicated engine source pinned to `cperler/sous`, independent of `SELFHOST_REPO` and
  `SELFHOST_TASKS`; only `ORCHESTRATOR_ENGINE_PROJECT` changes engine-tracker resolution.
  `Engine` requires this source explicitly (or through a config's dedicated
  `engine_task_source`), so direct embedders cannot fall back to the run project's tracker.
  `<runs-root>/meta-proposals.jsonl` is the cross-run filing ledger for both self-hosted and
  external-product runs. It records an evidence WATERMARK (row count + highest
  timestamp/run/task cursor) beside each cluster's key and ref, so a filed cluster keeps
  reporting instead of going silent after its first issue (#406): later evidence is appended
  as a comment on the tracked issue through the optional `comment_on_ref` task-source hook,
  and a recurrence after that issue CLOSED files a fresh one naming the prior ref. The ledger
  stays append-only and a same-key row is accepted only when it strictly ADVANCES the
  watermark, which is what still makes two concurrent finalizers file exactly one issue.
  Every decision leaves a receipt — `meta_proposal_filed`/`_updated`/`_refiled`/`_skipped`
  (filed, nothing newer) and `_withheld` (held under the two-run floor) — because a run that
  suppressed a dozen accumulated lessons used to log exactly what a run with nothing to say
  logged. Best-effort filing failures remain non-fatal but are surfaced, with those outcome
  counts, in `status.meta_proposals` rather than living only in `events.jsonl`.
- **Process-lesson triage.** The two-run floor means a targetless lesson — clustered on an
  exact-text hash — only files if a later run repeats it word for word, so uniquely worded
  lessons would otherwise sit in the KB unread. They are handed to the human instead:
  `orchestrator/process_triage.py`'s pure `triage_queue` partitions the KB's `process` rows
  into the filed meta-authoring clusters (current ref + evidence, read from
  `meta-proposals.jsonl`) and every lesson no filing covers, and `kb process-lessons` prints
  it. The `triage-followups` skill then has the MODEL group the uncovered lessons by meaning
  and propose concrete edits / merges / closes — the engine's lexical clustering is
  unchanged and it still never calls a model. Each human-approved decision is appended by
  `kb triage-dispose` to `<runs-root>/triage-dispositions.jsonl` (append-only, last row per
  key wins, identical re-records are no-ops, a torn final line is skipped on read and never
  fused into the next append), keyed `lesson:<kb id>` or `issue:<ref>`; the KB rows are never
  touched. The default listing excludes decided items and COUNTS them (`excluded`), and an
  issue decision stores the cluster's evidence count so new evidence brings the issue back.
- **Meta-authoring delivery gate.** Tasks sourced from issues labeled `meta-authoring`
  persist `hold_before=deliver`. They may scope, implement, test, and review normally, but
  `next_work` parks them `BLOCKED_ON_HUMAN` before DELIVER. Approval is keyed to the exact
  `before:deliver` hold, so an earlier scope/review approval cannot authorize delivery; the
  eventual PR merge remains the independent apply gate.
- **Batch scheduler.** `orchestrator/scheduler.py` is a thin hub-and-spoke loop over the DAG
  (`orchestrator/dag.py` — transitive cascade-blocking). Each tick dispatches the
  dependency-satisfied, non-terminal tasks within the capacity limit; a batch-wide circuit
  breaker pauses the run after N consecutive task failures (only genuine execution failures
  count — a human `reject` doesn't), and a paused run refuses to schedule until
  `orchestrator unpause`. All state is persisted by the engine, so a fresh scheduler on the
  same run dir resumes where a kill left off.
- **Declared-file contention gate.** Dispatch eligibility also consults what a task is
  going to *touch*, not just whether its deps are met. SCOPE declares `files` — the
  repo-relative paths the implementation expects to MODIFY — which fold onto the task doc
  (`scope_files`, deliberately not the evictable context plane). `dispatchable` then holds a
  task whose declared files collide with a live task's claim, so two tasks rewriting the same
  schema module are serialized instead of meeting at merge. `orchestrator/file_contention.py`
  is the pure half (normalization + the deferral plan; no clock, no I/O, no event sink); the
  engine owns the writes and the `dispatch_deferred_file_contention` /`file_claim_acquired` /
  `scope_file_claim_dropped` events. `next_work` applies the same gate to the single task it
  was asked for and returns `None` when it is contended — direct per-task callers
  (`orchestrator next --task <id>`, the interactive supervisor over it) never consult
  `dispatchable`, so the same self-safety rule as its terminal and BLOCKED_ON_HUMAN guards
  applies; it is a backstop for one decision, not a second one. A claim is acquired once,
  when the gate first admits the task, and released only by that task reaching a TERMINAL
  state — a failed blocker therefore cannot starve its waiter, and a review fix cycle (which
  wipes the post-SCOPE stage records) cannot hand the claim back mid-task. Holders never
  wait and waiters are ordered, so the wait graph is acyclic by construction. The whole
  read-decide-stamp sequence — including the re-read of the live claim state — runs under
  the run's dispatch lock, so two concurrent direct dispatches cannot both self-select as
  the winner for one path: locking only the stamp would leave `next_work` racy, because its
  single-candidate view (that task plus existing holders) cannot see a rival waiter that
  has not stamped yet, where `dispatchable` decides over the full symmetric set. The gate keys
  on the declared path AND the declared **edit mode** (#426): SCOPE may return
  `{"path": ..., "mode": "append"|"rewrite"}` instead of a bare path, and two `append`
  declarers on one file both run, while any `rewrite` on a path serializes everything else
  on it. Only a rewrite can produce the silent breakage the gate exists for — two
  independent additions to one file can at worst conflict textually, which is loud and
  cheap. "Append-only" is a claim about the EDIT, not the file, so the classification comes
  from SCOPE and never from a path glob the engine owns: a glob list would be
  project-specific policy inside a project-agnostic engine. The exception is the adapter's
  own list (#628): SCOPE almost never declared `append`, even for a doc it only added a
  section to, so about 11 of 20 hours of contention waiting across 61 runs were
  markdown-only. The optional `parallel_safe_paths()` hook returns globs (selfhost: `*.md`),
  and a declared or inferred claim on a matching path is stored as `append` whatever SCOPE
  wrote, at the SCOPE fold or at registration. Each move is evented as
  `file_claim_mode_relaxed` (path, glob, source), and an unusable hook or entry as
  `parallel_safe_paths_rejected`, which relaxes nothing. A `rewrite` on a path the globs do
  not match still serializes. `rewrite` is otherwise the default in every direction — a bare
  string, an absent mode, a pre-#426 task doc, and a mode the engine could not parse all mean
  `rewrite` — so the rule can only be relaxed by an explicit, well-formed claim or an
  adapter glob, and `scope_file_modes` stores only the non-default entries.
  `events_audit`'s `contention` block reports what the gate actually cost a run (deferrals,
  distinct tasks deferred, the most-contended paths, how many deferrals held an append-only
  waiter, and which paths were relaxed), so the
  strictness stays re-judgeable from any finished run instead of by hand-grepping
  `events.jsonl` — #377 shipped deliberately over-strict pending exactly that data, and
  `docs/reviews/2026-08-29-file-contention-measurement.md` records the first read of it. A
  task whose pipeline has no SCOPE stage (the `micro`/`lite` presets, a decomposition child)
  gets a model-free guess instead (#428): `add_task` runs `infer_claims_from_text` over the
  issue title and body, keeps the repo-relative file paths it names as `rewrite` claims
  (unless an adapter glob relaxes them),
  marks them `scope_files_inferred`, and records a `file_claims_inferred` receipt (empty
  when the text names no file). `refresh_spec` re-guesses until the claim is held. The guess
  only knows what the text names and the gate matches exact paths, so a miss leaves that
  file ungated as before and the integration gate below still catches the collision at
  merge. A task whose SCOPE declares nothing neither defers nor blocks. Run-level and on by
  default (`Run.serialize_file_contention`,
  `init-run --no-serialize-file-contention`). A waiting task's record does not change, so
  `status` does not call it `stale` for its age alone (#696): only when a blocker is itself
  stale, finished over the threshold ago without releasing it, or the run's driver is dead.
  Complement to the integration gate below:
  that one DETECTS the collision late, this prevents it.
- **Pre-merge batch integration gate.** At the all-tasks-terminal boundary, the engine
  resolves completed leaf-task branches in stable dependency order and merges them over
  current trunk in a disposable detached worktree. Merge conflicts are red immediately;
  otherwise the composite runs the adapter's install command and then the same declared
  unit/e2e/shell/lint/type commands as the post-merge trunk gate. The result is
  report-and-file rather than merge orchestration:
  it is persisted and included in the final notification, and one deduplicated `bug` is filed
  on red, while the run's state remains the honest rollup of its task outcomes. A dedicated
  per-run lock makes repeated/concurrent finalizers reuse the receipt instead of re-running
  the gate. Filing persists a stable-key intent before the external call; the GitHub and
  local-file sources expose a separate `file_followup_keyed` create-or-look-up hook, so
  recovery cannot duplicate an issue if the process dies before the filing receipt without
  changing the existing `file_followup` signature. Legacy sources still file on the initial
  attempt; an unresolved intent is explicitly skipped on recovery because replaying an
  unknowable external side effect could duplicate it. Dispatch eligibility reconciles an
  all-terminal/RUNNING run so restarting after a kill during the gate resumes finalization
  rather than exiting early.

## Observability

Every run is a self-contained directory, **retained until the human deletes it** —
cleanup never touches it. Since #523 it lives OUTSIDE the project tree, grouped by project
and creation date (`orchestrator/runs_layout.py`):

```
  ~/Development/runs/                       $ORCHESTRATOR_RUNS_ROOT overrides the top level
    <project name>/                         the adapter's `name`, never the checkout's dir
      learnings-kb.jsonl, queue.json        per-PROJECT shared files live here (also
      meta-proposals.jsonl,                 the meta-authoring filing ledger and the
      triage-dispositions.jsonl             process-lesson triage decisions)
      <YYYY-MM-DD>/<run>/                   the run's own store — the layout below
```

No `--root` is needed: the per-run commands key the path off the adapter's name, a fresh
run lands under today's date, and every later command (`status`, `watch`, `abandon`, …)
finds the run by `--run` alone by scanning the date dirs — the date is fixed at creation
and also persisted as `Run.run_dir`, so nothing is recomputed against a different default
root or day. An id claimed by two dirs is refused, never guessed. `--root <dir>` remains
the override for scripts and pre-#523 runs: a runs-root still auto-nests `<root>/<run>/`
(or `--shared-root` forces it), a dated project root nests by date, and the run is looked
up under `<root>/<date>/<run>/` too. `dashboard`, `panel-report` and the KB backfill walk
every shape through one walker (`iter_run_dirs`), so a bare `dashboard` spans every
project under the default root. `orchestrator runs-migrate --from <project>/runs` previews
moving legacy dirs into the dated layout; `--apply` only moves whole run dirs (never
deletes or overwrites) and leaves the legacy KB in place with a note about its new home.

```
  <run dir>/
    status-<run>.json, status-<run>-<task>.json   run + per-task documents
    events.jsonl                                   append-only audit sidecar
    driver.jsonl                                   the DRIVER's own telemetry (#323):
                                                   start (pid/ppid/argv/settings),
                                                   a heartbeat per tick + per interval
                                                   while blocked or sleeping, and an
                                                   exit record
    stage-costs.jsonl                              per-call cost ledger rows
    batch-integration-gate.json                    pre-merge composite gate detail (#370)
    approval-<run>-<task>.json                     human gate decision
    cost-summary.md, cost-report.md                rendered rollups
    stages/<task>/NN-<stage>.{json,md}             per-stage record + prose
    stages/<task>/<stage>-attempt<N>.stream.jsonl  full raw provider stream (retained
    stages/<task>/<stage>-attempt<N>.prompt.txt    the prompt that dispatch was sent —
    stages/<task>/index.md                          same stem as its stream (#314);
                                                    evidence — teed live, never pruned)
```

A review fix cycle restarts the re-run stages at attempt 0, so their files gain a
`.cycle<C>` segment after the attempt (`review-attempt0.cycle1.stream.jsonl`, #546) rather
than overwriting the earlier pass's.

- **CLIs** (`orchestrator/cli.py`): `status` (progress + cost + lane-attribution audit),
  `watch` (poll one run to terminal, alerting on stalls), `tail` (live tail of a running
  stage's stream via `stream_probe.py`), `dashboard` (`dashboard.py` — cross-session board of
  all runs, "what needs a human" lifted to an attention band; `--watch` polls in the
  terminal and `--serve` binds `web_dashboard.py` as a local HTTP server. It spans runs-roots
  and PROJECTS, not just runs (#386): extra roots come from repeatable `--also-root` or
  `$ORCHESTRATOR_DASHBOARD_ROOTS`, each row resolves its own adapter from the `project_ref`
  persisted on its run doc — `--project` is only the fallback for pre-#386 docs — and
  selection, attention-first ordering and the account-wide utilization header stay global
  across roots. A run whose adapter will not resolve degrades to one marked row, and every
  degraded row keeps the exception that caused it (#498). Since #525 `dashboard_snapshot` is
  the single structure both views read: each row carries per-task detail (title, issue and PR
  links, current stage and time in it, model, stream active/stalled/none (or waiting, naming the
  tasks and shared files, when parked at the same-file gate; #538), a per-stage list with
  status and cost, dependencies and what the task waits on), a plain-words driver summary, a
  cost breakdown by task and stage with unmetered and estimated counts, and recent events as sentences;
  attention items (blocked, parked, paused, failed task, budget, unreadable, stale) carry the
  exact commands that resolve them. `dashboard_render.py` renders it for the console in the
  order an operator asks — needs you, running now, progress by project, cost with account
  headroom, recent — as COMPACT below 100 columns (one line per run, running tasks only, no
  per-stage cost) or WIDE otherwise, picked from the terminal width; `--compact` / `--wide`
  force one), `cost-report`, `retrospective`,
  `util` (probe the account's 5h/7d utilization, feeds `--util`), `statusline` (one-line
  utilization plus context-window capture for the Claude Code status bar),
  `supervisor-context` (read that fresh payload), and `resume-supervisor` (release a
  lease-free interactive context park in a fresh session).
- **Driver telemetry** (`orchestrator/driver_log.py`, #323): `Scheduler.run` — the
  long-lived foreground process that owns a run — writes `driver.jsonl` and mirrors it to
  stderr. A heartbeat precedes each tick's dispatch and repeats every
  `--heartbeat-interval` seconds while stages run (from a background thread, naming them in
  `running`; state `running_engine_stage` when one is on the ENGINE lane, #600) and while
  sleeping (naming the wait reason and the utilization that gated it), so a driver that is
  busy or waiting out a capacity stall is distinguishable from a wedged one; SIGTERM/SIGINT/SIGHUP are trapped to end the driver's child
  processes (`orchestrator/process_tree.py`, #601) and write a last-gasp exit record, and are
  then re-raised unchanged. `status`'s `driver` block merges the #313 pid claim with the
  log's last heartbeat (`alive`, `heartbeat_age_s`, `last_state`), so a dead driver does
  not present identically to a working one. "Same host" for that claim, and for a queue
  claim, is decided by `orchestrator/host_identity.py` (#602): the Mac's hardware UUID when
  both sides have one, else the hostname without its case or `.lan`/`.local` suffix, because
  macOS renames the machine when the network changes.
- **Seams** (`orchestrator/ports/project.py`, all duck-typed/best-effort): `notify` /
  `emit_notification` for stall + transition alerts (`alerting.py`), `publish_progress` /
  `publish_note` to post progress to the task source, `file_followup` to file follow-up
  issues, and `file_followup_keyed` for idempotent create-or-look-up behavior. A raising or
  missing hook never breaks a run.
- **Alerting payloads + email** (#359): the per-task pair is symmetric — `task_failed` from
  `_terminal_effects`, and `task_completed` from `_on_task_completed` (the choke point BOTH
  `record`'s success path and the decomposition-parent path pass through, so it fires exactly
  once). Both carry `Engine._notification_facts`: pr_url/pr_number, title, per-stage outcomes,
  the task's metered cost (with #319's unmetered count alongside, never a confident $0), and
  a pointer to the retained run dir; `task_completed` adds the `render_completion_note`
  markdown already published to the PR (reused, not re-authored — the engine never calls a
  model), and `run_finalized` adds a per-task roster so a batch digest is renderable. The
  derived blocks are best-effort and a thinned payload is evented
  (`notification_facts_degraded`), so a sink treats them as optional. DELIVERY stays an
  adapter concern: `adapters/project/email_sink.py` is a stdlib-`smtplib` sink, env-configured
  (`ORCHESTRATOR_SMTP_*` / `ORCHESTRATOR_NOTIFY_EMAIL_TO`, nothing checked in), absent unless
  configured, kind-filterable, and always short-timeout — the engine's `notify_failed` guard
  covers a raising sink, but only a timeout covers one that HANGS. Wired into the selfhost
  adapter; before this it had no `notify` at all, so every dogfood batch was silent.
- **What the mail says** (#524): the facts block also carries the issue link, labels and a
  bounded excerpt of the ask (from the task doc's snapshot, including a `labels` field
  stamped at `add_task`), the review outcome, and per-stage model/effort/tokens/cost/time;
  the pure builders live in `orchestrator/notification_facts.py`. `task_completed` adds a
  bounded PR summary (diffstat, files, commits, CI state) from the SAME `describe_pr` read
  #378's delivery check makes, so completion reads the PR once and the failure/park paths
  never read it. `run_finalized` adds per-state counts, duration and run cost. The sink
  builds each mail once as a list of sections and renders it to a complete plain-text part
  and an HTML alternative. Each fact shows once, decision first: the subject carries outcome,
  task, title and PR number; the body opens with the next action (merge link, retry
  guidance, or release commands), then issue, PR, review/stages/cost, and trail. For a
  completion the review/stage/cost section IS the embedded completion note (which now has
  token columns and a ledger-backed Total line), so the PR comment and the mail cannot
  drift. `tests/test_email_snapshots.py` pins each kind's rendered subject and bodies.
- **The human-gate alert** (#409): a park is the one transition that stops the run until a
  person acts, so `task_blocked` is built by one shared `Engine._blocked_notification` and
  carries the facts block PLUS what it takes to act — `stage`/`hold_before`/`gate`/`reason`,
  an `issue_url` from the optional `issue_url(task_id)` source hook, and `actions`: the exact
  `approve` / `reject` / `abandon` CLI lines, rendered by the pure `alerting.release_commands`
  off the run's own store root so they paste and run. The email sink leads a park mail with
  ACTION NEEDED and prints that block above the cost/stage detail. All three park paths route
  through it — the `next_work` `hold_before` checkpoint, `record`'s autonomous park
  (scope-infeasible, implement-blocked, review-rejected-held, review-fixup-held) and
  `_hold_decomposition`, which until #409 parked an umbrella with no alert at all. It fires ONCE per park episode:
  the dedupe key `<stage>:<gate>` is persisted on the task doc (`notified_blocks`) and tested
  inside the store mutation, because engine memory does not survive the CLI rebuild a resumed
  driver performs — and it is cleared by `approve`, so a later re-park at the same stage
  alerts again. A run reaching PAUSED, or a driver exiting `blocked_on_orphaned_dispatches`,
  already share the transport as `run_paused` / `run_blocked`.
- **Retrospective** (`orchestrator/retrospective.py`): on a failed run, folds
  `events.jsonl` + per-stage logs into per-task failure trails, the cascade map, and recurring
  error patterns (same structured signature the breaker uses).

## Where do I start reading

1. `orchestrator/schemas/enums.py` + `schemas/work.py` — the vocabulary and the
   `WorkItem`/`StageResult` contract everything keys off.
2. `orchestrator/engine.py` — `next_work` (emit) and `record` (ingest); the whole control
   flow hangs off these two methods.
3. `orchestrator/state_machine.py` — stage transitions, the context-plane fold, fix-cycle reset.
4. `orchestrator/scheduler.py` — how a batch fans the engine over a DAG.
5. `tests/` — the behavioural spec; a `test_<subsystem>.py` exists per module, and
   reading one is the fastest way to see a subsystem's contract exercised. Run the gate the
   way CI does: `uv run pytest`, `uv run ruff check .`, `uv run mypy`.

Then, for history: `docs/` (indexed by `docs/README.md`) — the original design notes, the
phased plan, and the design-pass reviews behind the context plane, per-task pipelines,
session continuity, meta-authoring, and the review workflow. It is a frozen record: where it
disagrees with the code, the code is right.
