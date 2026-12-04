# Stack → adapter commands (cheat-sheet)

The bootstrap interview maps a project's stack to the project-config adapter's command
methods (`install_cmd`, `test_unit_cmd`, `test_e2e_cmd`, `typecheck_cmd`, `types_cmd`,
`infra_reset`, `benchmark_cmd`). The generated adapter runs lint and typecheck as
deterministic REVIEW gates, and both merge gates (batch integration + trunk) run the same pair.
The machine-readable version is the `[commands.*]` tables in `manifest.toml`; this is the
human reference. Commands are a `list[str]` (argv), never a shell string.

**Method names are the ENGINE's legs, not the tools' (#412).** The `lint` column below
generates `typecheck_cmd` (the engine's LINT leg) and the `typecheck` column generates
`types_cmd` (its STATIC-TYPING leg, #243). A stack with only one static-analysis command
puts it on `typecheck_cmd` and leaves `types_cmd` a no-op. Mapping `typecheck` →
`typecheck_cmd` looks right and is not: it hides the linter from both merge gates.

| Stack | install | test (unit) | lint | typecheck | e2e |
|---|---|---|---|---|---|
| **python (uv)** | `uv sync` | `uv run python -m pytest -q` | `uv run python -m ruff check .` | `uv run python -m mypy .` | — |
| **python (poetry)** | `poetry install` | `poetry run python -m pytest -q` | `poetry run python -m ruff check .` | `poetry run python -m mypy .` | — |
| **typescript (pnpm)** | `pnpm install` | `pnpm test` | — | `pnpm exec tsc --noEmit` | `pnpm exec playwright test` |
| **node (npm)** | `npm ci` | `npm test` | — | `npm run typecheck` | `npm run e2e` |
| **go** | `go mod download` | `go test ./...` | — | `go vet ./...` | — |
| **rust** | `cargo fetch` | `cargo test` | — | `cargo clippy` | — |

Notes:
- **`bench`** (optional, no stack default) generates `benchmark_cmd()` (#529). The generated
  policy gate, which the engine runs before REVIEW (#688), runs it after lint/typecheck and records the load average and CPU count with
  every result. rc 0 passes. rc 1 re-runs once and blocks only if both runs are rc 1 on a
  machine that was not overloaded (1-minute load below the CPU count); otherwise it is an
  advisory `inconclusive` that is not filed as an issue (#591). Any other first-run rc, a
  timeout (1800s) or a failure to start is an advisory UNVERIFIED finding, never green. A red
  benchmark can therefore take two runs inside the gate. The engine's OPTIMIZE gate (#520) runs the
  same argv before and after the speed pass and needs rc 0 and a ONE-LINE JSON metrics object
  as the last stdout line, so a benchmark that pretty-prints multi-line JSON needs a compact
  mode. It reverts the pass only on a regression that the same metric shows twice, the second
  time in a re-run (#665), or on a benchmark the change broke; a pass that leaves the numbers
  flat is kept. With `[bench] paths` declared, an OPTIMIZE commit that changes none of them is
  kept without running the benchmark. Without `bench` the method is the no-op,
  neither gate runs, and an OPTIMIZE commit is kept marked UNVERIFIED. `benchmark_tolerance`
  is not generated, so the OPTIMIZE gate uses its 5% noise band.
- **`lint` and `typecheck` at base** (#591): INTAKE runs both at `base_sha` and records what
  they report. The gate blocks only on findings that record does not contain, and reports the
  rest as an advisory that is not filed. Findings are matched without their line numbers, and
  a second copy of an inherited error counts as new. Output the gate cannot read blocks, so a
  tool it does not recognize behaves as if there were no baseline. It reads
  `path:line[:col]: message`, `path(line,col): message`, and a `message` line followed by
  `--> path:line:col`.
- **`non_code_globs`** (optional, not generated): when every file a task changed matches one,
  the engine skips OPTIMIZE with no model call. Unset, it uses
  `orchestrator.non_code.DEFAULT_NON_CODE_GLOBS` (Markdown/reST/AsciiDoc, `docs/**`,
  LICENSE/CHANGELOG-style files); a declared value replaces the defaults, so extend with
  `(*DEFAULT_NON_CODE_GLOBS, "experiments/**")`. Keep config and data files out of it.
- A stage's command method should **fail closed** (exit non-zero) until set, so an
  unconfigured run doesn't vacuously pass — see the generated adapter's `test_unit_cmd`.
- **`test_unit_cmd(files)` narrows on pytest (#618).** A `test_unit` containing a `pytest` token
  generates a method that appends `files`, so TEST's flaky re-run runs only the failed tests.
  Any other runner ignores `files`, and the re-run repeats the full command. Keep a pytest
  `test_unit` free of a pinned test path, or a narrowed run still includes that path.
- Delete the command methods for layers a project lacks (no e2e → leave the no-op).
- These are defaults; the interview confirms/overrides them against what's actually in the
  repo (lockfiles, `package.json` scripts, `pyproject.toml`, Makefile targets).
- Python commands use **module invocation** (`python -m pytest`), not the bare console
  script (#396). A console script bakes its interpreter into a shebang, so a `.venv` copied
  from another worktree runs THAT worktree's python and a review can pass on the wrong
  source; `python -m` resolves the interpreter through the runner and cannot inherit a stale
  path. Note it also puts the project root on `sys.path`, which bare `pytest` does not.
- A **python** profile gets `fresh_install_paths()` and `worktree_origin_probes()` generated
  for it from `profile.toml`'s `[worktree]` table (#391) — `.venv`, a module probe for the
  detected package, and one origin probe per declared `test_unit`/`typecheck` gate whose
  KIND follows the command form: `python -m ...` proves the runner's interpreter
  (`interpreter_probe`), a bare console script proves its shebang (`launcher_probes`). A
  runner whose environment lives outside the tree (poetry, pipenv) gets neither, since a
  healthy worktree would fail both. Any other stack declares them by hand:
  `fresh_install_paths()` for environment artifacts that cannot move between worktrees,
  `worktree_origin_probes()` for the test runner and imported project source.
  Each named probe is `(name, argv, kind)`, prints its absolute path as its final stdout line,
  and uses `kind="launcher"` only when the final executable symlink may target a shared
  interpreter; imported modules use `kind="runner-source"` (or the weaker `"source"`) so their
  real path must remain inside the worktree. Route a module probe through the project's own
  test command — `adapters.project.origin_probes.runner_source_probe` does this, and it is what
  a pytest profile generates. A bare `python -c "import pkg; print(pkg.__file__)"` proves
  nothing about what the tests import (#502): it puts the workspace's cwd first on `sys.path`,
  so it reports the local source even when the runner imports another worktree's install.
  If probes are omitted, verification is explicitly recorded as skipped.
