"""One mutation check that fails loudly instead of reading as a survivor (#542 part d).

A REVIEW proves its tests mean something by mutating a line and re-running the tests, and an
IMPLEMENT does it to a few of its own new lines before handing off (#631). Done
by hand in a shell loop, that check kept failing in ways that LOOK like results: zsh does
not word-split an unquoted ``pytest $T``, so a multi-path variable reaches pytest as one
nonexistent path; a project's ``-n auto`` collected nothing in a review workspace; a grep
over the output then printed nothing. Each time "no tests ran" read as "the mutation
survived".

``orchestrator mutation-check`` runs that check as one command:

* the test command is the project adapter's own (``test_unit_cmd`` narrowed to ``--test``), or
  argv given after ``--``, and is executed without a shell, so nothing is word-split;
* ``--origin MODULE`` first asks the test runner itself where it imports MODULE from (a
  collected probe that WRITES the path to a file, so no output capture can hide it) and
  refuses to go on when that is outside the workspace or cannot be established (#672);
* the UNMUTATED baseline runs once, and must pass with a non-zero count;
* then each ``--mutate`` is applied, run and restored on its own. The file is restored in
  ``finally`` and re-read to confirm it is byte-identical. The CLI turns SIGTERM and SIGHUP into
  an exception (``exit_on_signals``) so that ``finally`` runs: IMPLEMENT uses the command in the
  worktree it commits, where a mutation left behind by a shell time limit would ship;
* each run is classified from the runner's own summary line, and a run that collected no
  tests, exited with a usage error, printed no pass/fail count, or ran out of time is
  ``not_checked`` with a reason (exit 2), never a survivor;
* a mutated ``.py`` file must still compile, checked before any run: a replacement aimed
  one line off (diff hunk numbers, pred-night-1120 #621 and #2136) broke the syntax, the
  test run then failed at collection, and that read as a killed mutant.

There is one time rule per kind of run. A run of UNMUTATED code (origin probe, baseline) gets
``baseline_limit_s``; a slower baseline is refused as ``baseline_too_slow`` before anything is
mutated. A MUTATED run gets a budget derived from the measured baseline
(``mutated_timeout_s``), so the baseline limit bounds both.

The count parsing follows pytest's terminal summary (``3 passed, 1 failed in 0.12s``,
``no tests ran in 0.01s``) and its exit codes (4 usage error, 5 no tests collected). That is
a convention of the runner, not of any project: a runner whose output carries no such
summary is reported as ``no_count`` — loud, never green — so the command is safe to point at
anything and decides nothing it cannot read.
"""

from __future__ import annotations

import contextlib
import os
import re
import shlex
import signal
import subprocess
import threading
import time
from collections.abc import Callable, Iterator, Sequence
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Literal

RunStatus = Literal[
    "passed", "failed", "no_tests", "usage_error", "no_count", "runner_error", "timeout"
]

#: Limit on a run of UNMUTATED code (origin probe, baseline). Every mutated run costs about as
#: much again: prediction #2191's two chained checks at 50 s per run overran the reviewer's
#: 120 s shell limit when one test file would have decided both (#542).
DEFAULT_BASELINE_LIMIT_S = 30.0

# A mutated run's budget: this many baselines, with a floor for very short ones.
_MUTATED_TIMEOUT_FACTOR = 3.0
_MUTATED_TIMEOUT_FLOOR_S = 20.0

#: Exit code for every outcome that is NOT a verdict (bad baseline, unreadable run, timeout).
EXIT_NOT_CHECKED = 2

_TAIL_CHARS = 2000
_MAX_FAILED_IDS = 20
_MAX_ID_CHARS = 300
# How much of the ORIGINAL line the one-line ``mutation`` label shows: the engine keeps only the
# label's first 120 characters, and the replacement is what tells two mutations apart.
_MAX_LABEL_ORIGINAL = 40

# pytest's terminal summary line: counts, then the duration ("in 0.12s", "in 61.0s (0:01:01)").
_SUMMARY_DURATION = re.compile(r"\bin \d+(?:\.\d+)?s\b")
_COUNT = re.compile(
    r"\b(\d+) (passed|failed|errors?|skipped|xfailed|xpassed|deselected|rerun)\b"
)
_NO_TESTS = re.compile(r"\bno tests ran\b")
# Failed ids come only from pytest's closing block: a captured log line can also start "ERROR ".
_SUMMARY_HEADER = "short test summary info"
_FAILED_ID = re.compile(r"^(?:FAILED|ERROR) (\S.*?)(?: - .*)?$", re.MULTILINE)

# pytest exit codes (pytest.ExitCode): 2 interrupted, 3 internal error, 4 usage error,
# 5 no tests collected. A usage error (a test path that does not exist — the unsplit zsh
# ``$T`` — or an unknown option) also prints "no tests ran"; the exit code names it better.
_RC_USAGE = 4
_RC_NO_TESTS = 5
_RC_ABORTED = (2, 3)


@dataclass(frozen=True)
class RunOutcome:
    """One test-command run, classified from its exit code and summary line."""

    status: RunStatus
    returncode: int | None
    passed: int = 0
    failed: int = 0  # failed + errors: anything that counts as a test going red
    duration_s: float = 0.0
    tail: str = ""
    failed_tests: tuple[str, ...] = ()


def mutated_timeout_s(baseline_s: float) -> float:
    """A mutated run's budget, from the measured baseline. A baseline may take at most the
    baseline limit, so that limit also caps this one (3 x 30 s by default)."""
    return max(_MUTATED_TIMEOUT_FLOOR_S, _MUTATED_TIMEOUT_FACTOR * baseline_s)


def parse_failed_tests(output: str) -> tuple[str, ...]:
    """The test ids pytest's closing summary names as FAILED or ERROR, bounded."""
    _, header, block = output.rpartition(_SUMMARY_HEADER)
    if not header:
        return ()
    ids = list(dict.fromkeys(m[:_MAX_ID_CHARS] for m in _FAILED_ID.findall(block)))
    if len(ids) > _MAX_FAILED_IDS:
        ids = [*ids[:_MAX_FAILED_IDS], f"... and {len(ids) - _MAX_FAILED_IDS} more"]
    return tuple(ids)


def parse_summary(output: str) -> dict[str, int] | None:
    """The counts on the runner's LAST summary line, or ``None`` when there is none.

    Searched from the bottom so a test that prints "3 passed" mid-run cannot pass for the
    summary. ``{}`` (an empty dict) means the summary said "no tests ran"."""
    for line in reversed(output.splitlines()):
        if not _SUMMARY_DURATION.search(line):
            continue
        counts: dict[str, int] = {}
        for n, kind in _COUNT.findall(line):
            key = "error" if kind.startswith("error") else kind
            counts[key] = counts.get(key, 0) + int(n)
        if counts:
            return counts
        if _NO_TESTS.search(line):
            return {}
    return None


def classify_run(returncode: int, output: str, *, duration_s: float = 0.0) -> RunOutcome:
    """Classify a finished run. Pure: no I/O, so every rule is unit-testable."""
    tail = output[-_TAIL_CHARS:]
    counts = parse_summary(output)

    def outcome(status: RunStatus, passed: int = 0, failed: int = 0) -> RunOutcome:
        return RunOutcome(status, returncode, passed, failed, round(duration_s, 3), tail,
                          parse_failed_tests(output) if failed else ())

    if returncode == _RC_USAGE:
        return outcome("usage_error")
    if returncode == _RC_NO_TESTS or counts == {}:
        return outcome("no_tests")
    if counts is None:
        return outcome("usage_error" if returncode in _RC_ABORTED else "no_count")
    passed = counts.get("passed", 0) + counts.get("xpassed", 0)
    failed = counts.get("failed", 0) + counts.get("error", 0)
    if passed + failed == 0:  # everything skipped / deselected: nothing was exercised
        return outcome("no_tests")
    if failed:
        return outcome("failed", passed, failed)
    if returncode != 0:  # red exit with no red test (e.g. a coverage floor): not a result
        return outcome("runner_error", passed, failed)
    return outcome("passed", passed, failed)


def _with_readable_summary(env: dict[str, str] | None) -> dict[str, str]:
    """``env`` (default: this process's) with one ``-v`` added to ``PYTEST_ADDOPTS`` (#700).

    A command's ``-q`` on top of a project's ``addopts = "-q"`` makes pytest drop its summary
    line, and every check then came back ``no_count``. Verbosity flags add up, so one ``-v``
    cancels one ``-q``. A runner other than pytest ignores the variable."""
    out = dict(os.environ if env is None else env)
    out["PYTEST_ADDOPTS"] = f"{out.get('PYTEST_ADDOPTS', '')} -v".strip()
    return out


@contextlib.contextmanager
def exit_on_signals() -> Iterator[None]:
    """Within the block, SIGTERM and SIGHUP raise ``SystemExit`` instead of ending the process on
    the spot, so a mutated file is restored and the test run killed (#631).

    Only the first one raises: a repeat must not interrupt that clean-up. A signal the caller
    already ignores (``nohup``) stays ignored, and a thread other than the main one cannot install
    handlers, so there it does nothing."""
    previous: dict[signal.Signals, Any] = {}

    def stop(signum: int, _frame: object) -> None:
        for sig in previous:
            signal.signal(sig, signal.SIG_IGN)
        raise SystemExit(128 + signum)

    if threading.current_thread() is threading.main_thread():
        for sig in (signal.SIGTERM, signal.SIGHUP):
            if signal.getsignal(sig) is not signal.SIG_IGN:
                previous[sig] = signal.getsignal(sig)
        for sig in previous:
            signal.signal(sig, stop)
    try:
        yield
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)


def _kill_group(proc: subprocess.Popen[str]) -> None:
    with contextlib.suppress(ProcessLookupError):
        os.killpg(proc.pid, signal.SIGKILL)


def run_tests(
    argv: list[str], *, cwd: Path, timeout_s: float, env: dict[str, str] | None = None
) -> RunOutcome:
    """Run ``argv`` (no shell) in ``cwd`` with a hard budget, and classify it.

    The child gets its own process group so a timeout kills pytest-xdist workers too, not
    just the parent. Nothing else reaches that group, so an interrupted check kills it too.
    stderr is merged into stdout because pytest prints usage errors there."""
    start = time.monotonic()
    try:
        proc = subprocess.Popen(
            argv, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
            start_new_session=True, env=_with_readable_summary(env),
        )
    except OSError as exc:
        return RunOutcome("usage_error", None, tail=f"could not start {argv[0]!r}: {exc}")
    try:
        output, _ = proc.communicate(timeout=timeout_s)
    except subprocess.TimeoutExpired:
        _kill_group(proc)
        output, _ = proc.communicate()
        return RunOutcome("timeout", None, duration_s=round(time.monotonic() - start, 3),
                          tail=(output or "")[-_TAIL_CHARS:])
    except BaseException:
        _kill_group(proc)
        proc.wait()
        raise
    return classify_run(proc.returncode, output or "", duration_s=time.monotonic() - start)


@dataclass(frozen=True)
class Mutation:
    file: str
    line: int  # 1-indexed
    replacement: str

    @classmethod
    def parse(cls, spec: str) -> Mutation:
        """``FILE:LINE:REPLACEMENT`` — the replacement may itself contain colons."""
        parts = spec.split(":", 2)
        if len(parts) != 3 or not parts[1].isdigit() or int(parts[1]) < 1:
            raise ValueError(f"--mutate expects FILE:LINE:REPLACEMENT, got {spec!r}")
        return cls(parts[0], int(parts[1]), parts[2])


def _apply(original: str, mutation: Mutation) -> tuple[str, str, str]:
    """``(mutated text, original line, mutated line)``. The replacement takes the place of
    the line's text after its indentation, so ``return x + 1`` keeps the original's indent."""
    lines = original.splitlines(keepends=True)
    if mutation.line > len(lines):
        raise ValueError(f"{mutation.file} has {len(lines)} lines; no line {mutation.line}")
    old = lines[mutation.line - 1]
    body = old.rstrip("\r\n")
    ending = old[len(body):]
    indent = body[: len(body) - len(body.lstrip())]
    new_body = mutation.replacement if mutation.replacement[:1].isspace() else (
        indent + mutation.replacement
    )
    if new_body == body:
        raise ValueError(f"the mutation does not change {mutation.file}:{mutation.line}")
    lines[mutation.line - 1] = new_body + ending
    return "".join(lines), body, new_body


# --- which command runs the tests ----------------------------------------------------------

def _exists(path: str, cwd: Path) -> bool:
    try:
        return bool(path) and (cwd / path).exists()
    except OSError:  # e.g. a long `-c` program is too long for a file name
        return False


def _path_part(word: str) -> str:
    """``tests/a.py::test_x`` -> ``tests/a.py``."""
    return word.split("::", 1)[0]


def _split_joined_paths(word: str, cwd: Path) -> list[str]:
    """A word that is really several test paths (zsh's ``"$TESTS"``), split: only when it names
    no file itself and EVERY piece is an existing path, or a node id in one. Anything else is
    kept whole, so a wrong path still fails loudly."""
    if not word.split()[1:] or _exists(word, cwd):
        return [word]
    try:
        pieces = shlex.split(word)
    except ValueError:  # an unbalanced quote: an expression such as -k "it's", not paths
        return [word]
    return pieces if all(_exists(_path_part(p), cwd) for p in pieces) else [word]


def split_quoted_command(argv: Sequence[str], *, cwd: Path) -> list[str]:
    """Split the words of a test command that were quoted together.

    The run has no shell, so ``-- "uv run pytest -q" tests/t.py`` was taken as one program name
    and the check came back ``usage_error`` (pred-2041-2116, pred-maint-1118). The FIRST word is
    split when it contains whitespace and names no existing file. A LATER word is split only
    when every piece of it is an existing path (``-- pytest "a.py b.py"``, #542), so an option's
    value such as ``-k "a or b"`` is never touched."""
    if not argv:
        return []
    first = [argv[0]]
    if argv[0].split()[1:] and not _exists(argv[0], cwd):
        with contextlib.suppress(ValueError):
            first = shlex.split(argv[0])
    return [*first, *(piece for word in argv[1:] for piece in _split_joined_paths(word, cwd))]


#: ``command_for(paths)``: the argv that runs those test paths.
CommandFor = Callable[[Sequence[str]], list[str]]


class _NoCommand(Exception):
    """No usable test command; the message says why."""


def _adapter_command(project: str | None, cwd: Path) -> CommandFor:
    """The project adapter's unit-test command, from ``project`` (a ``--project`` spec) or the
    workspace's own ``.orchestration``.

    An adapter may ignore ``files`` and return its whole-suite argv (a scaffolded one does);
    the paths are then appended, which is how a pytest command is narrowed."""
    from .project_loader import load_project

    own = cwd / ".orchestration"
    spec = project or (str(own) if own.is_dir() else None)
    if spec is None:
        raise _NoCommand(f"no test command: pass --project, or the command after -- (there is "
                         f"no adapter at {own})")

    def declared(files: list[str] | None = None) -> list[str]:
        try:
            unit = load_project(spec).test_unit_cmd
            argv = list(unit(files)) if files else list(unit())
        except (Exception, SystemExit) as exc:  # project code; load_project exits on a bad one
            raise _NoCommand(f"project adapter {spec!r} gave no test command: "
                             f"{type(exc).__name__}: {exc}") from exc
        if not argv or argv == ["true"]:  # the no-op sentinel
            raise _NoCommand(f"project adapter {spec!r} declares no unit test command")
        return argv

    def command_for(paths: Sequence[str]) -> list[str]:
        whole = declared()
        if not paths:
            return whole
        narrowed = declared(list(paths))
        return [*whole, *paths] if narrowed == whole else narrowed

    return command_for


# --- the origin probe ----------------------------------------------------------------------

#: Placeholder an adapter puts where the probe test file belongs in its test argv
#: (``adapters.project.origin_probes`` builds its own probe from the same test below).
PROBE_FILE = "__WORKTREE_ORIGIN_PROBE_FILE__"

MODULE_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*(\.[A-Za-z_][A-Za-z0-9_]*)*$")

#: The probe test. It writes to a file rather than stdout because a test runner captures stdout
#: by default, and xdist's workers swallow it even under ``-s``.
PROBE_TEST = '''import os
import pathlib


def test_worktree_origin_probe() -> None:
    """Record where this runner really imports {module} from (#502)."""
    destination = os.environ.get("WORKTREE_ORIGIN_PROBE_OUT")
    if not destination:
        # Swept up by an unrelated run of the suite that overlapped this probe's brief
        # lifetime: report nothing rather than failing somebody else's test run. The probe
        # itself then finds no output file and fails closed, which is the safe direction.
        return

    import {module} as _probed_module

    pathlib.Path(destination).write_text(str(_probed_module.__file__))
'''


def _probe_dir(words: Sequence[str], cwd: Path) -> Path:
    """Where the probe test goes: beside the tests being run, because pytest puts a collected
    file's own directory on ``sys.path`` and a probe elsewhere can import another copy. Always
    inside the workspace."""
    root = cwd.resolve()
    named = [cwd / _path_part(w) for w in words if _exists(_path_part(w), cwd)]
    candidates = [
        *(p.parent for p in named if p.is_file() and p.suffix == ".py"),
        *(p for p in [*named, cwd / "tests", cwd / "test"]
          if p.is_dir() and p.resolve() != root),
    ]
    return next((d for d in candidates if d.resolve().is_relative_to(root)), cwd)


def probe_origin(
    module: str, command_for: CommandFor, *, cwd: Path, directory: Path, limit_s: float
) -> dict[str, object]:
    """Where the test runner imports ``module`` from: ``{module, path, inside_workspace}``.

    ``path`` is None when that could not be established. ``reason`` says what is wrong with
    anything but a path inside ``cwd``. Both probe files are removed whatever happens."""
    report: dict[str, object] = {"module": module, "path": None, "inside_workspace": False}
    if not MODULE_RE.match(module):
        return {**report, "reason": f"--origin expects a dotted module name, got {module!r}"}
    probe = directory / f"test_worktree_origin_probe_{os.getpid()}.py"
    out = directory / f".worktree-origin-probe-{os.getpid()}.txt"
    env = {**os.environ, "WORKTREE_ORIGIN_PROBE_OUT": str(out.resolve()),
           "PYTHONDONTWRITEBYTECODE": "1"}
    try:
        argv = command_for([os.path.relpath(probe, cwd)])
        probe.write_text(PROBE_TEST.format(module=module))
        run = run_tests(argv, cwd=cwd, timeout_s=limit_s, env=env)
        found = out.read_text().strip() if out.is_file() else ""
    except (OSError, _NoCommand) as exc:
        return {**report, "reason": f"the origin probe could not run: {exc}"}
    finally:
        probe.unlink(missing_ok=True)
        out.unlink(missing_ok=True)
    report.update(argv=argv, run=asdict(run))
    if not found:
        return {**report, "reason": f"the probe test recorded no path for {module} (its run: "
                                    f"{run.status})"}
    if found == "None":
        return {**report, "reason": f"{module} has no __file__ (a namespace package); name a "
                                    "module inside it"}
    path = (cwd / found).resolve()
    report["path"] = str(path)
    if not path.is_relative_to(cwd.resolve()):
        return {**report, "reason": f"the test runner imports {module} from {path}, outside the "
                                    "workspace: results here are about another checkout's code"}
    return {**report, "inside_workspace": True}


# --- the mutations -------------------------------------------------------------------------

@dataclass(frozen=True)
class _Prepared:
    """A mutation checked against the live file and ready to apply."""

    target: Path
    original: bytes
    mutated: bytes
    label: str
    old: str
    new: str


def _prepare(spec: str, cwd: Path) -> _Prepared:
    """Parse ``spec`` and build the mutated text. Raises ValueError saying what is wrong."""
    mutation = Mutation.parse(spec)
    target = cwd / mutation.file
    try:
        original = target.read_bytes()
    except OSError as exc:
        raise ValueError(str(exc)) from exc
    text, old, new = _apply(original.decode(), mutation)  # UnicodeDecodeError is a ValueError
    if target.suffix == ".py":
        try:
            compile(text, str(target), "exec")
        except SyntaxError as exc:  # IndentationError included
            raise ValueError(
                f"mutated {mutation.file} does not compile ({exc.__class__.__name__}: {exc.msg}, "
                f"line {exc.lineno}); re-read the live line numbers") from exc
    shown = old.strip()
    if len(shown) > _MAX_LABEL_ORIGINAL:
        shown = shown[:_MAX_LABEL_ORIGINAL] + "..."
    label = f"{mutation.file}:{mutation.line} {shown} -> {new.strip()}"
    return _Prepared(target, original, text.encode(), label, old, new)


def _run_mutated(
    prepared: _Prepared, argv: list[str], *, cwd: Path, timeout_s: float
) -> tuple[RunOutcome, bool]:
    """Apply, run, restore. Returns the run and whether the file is back byte for byte."""
    # Stale bytecode would run the ORIGINAL code: a .pyc is reused when the source's mtime
    # (whole seconds) and size match, and a same-length mutant written in the same second as
    # the baseline's compile matches both. So the mutant gets an mtime two seconds off the
    # original's, and the mutated run writes no bytecode for a later run to pick up.
    # Restoring puts back the original bytes AND times, leaving the file untouched.
    target = prepared.target
    stat = target.stat()
    env = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1"}

    def restore() -> None:
        target.write_bytes(prepared.original)
        os.utime(target, ns=(stat.st_atime_ns, stat.st_mtime_ns))

    try:
        target.write_bytes(prepared.mutated)
        os.utime(target, ns=(stat.st_atime_ns, stat.st_mtime_ns + 2_000_000_000))
        run = run_tests(argv, cwd=cwd, timeout_s=timeout_s, env=env)
    finally:
        try:
            restore()
        except BaseException:  # a signal in the middle of the write leaves a truncated file
            restore()
            raise
    return run, target.read_bytes() == prepared.original


def _entry(
    mutation: str, outcome: str, *, reason: str | None = None,
    prepared: _Prepared | None = None, run: RunOutcome | None = None,
) -> dict[str, object]:
    """One mutation's result. ``mutation``, ``failed_tests`` and ``tests_run`` are the fields a
    ``mutation_checks`` entry carries, ready to copy. ``tests_run`` is 0 for every
    ``not_checked``, whatever the run counted, so the copy never reads as a survivor (#675)."""
    failed: list[str] = []
    tests_run = 0
    if run is not None and outcome != "not_checked":
        tests_run = run.passed + run.failed
        failed = list(run.failed_tests)
        if outcome == "killed" and not failed:  # the runner printed a count but no ids
            failed = [f"{run.failed} failed (ids not printed)"]
    entry: dict[str, object] = {"mutation": mutation, "outcome": outcome,
                                "failed_tests": failed, "tests_run": tests_run}
    if reason is not None:
        entry["reason"] = reason
    if prepared is not None:
        entry.update(original=prepared.old, mutated=prepared.new)
    if run is not None:
        entry["run"] = asdict(run)
    return entry


def mutation_check(
    command: Sequence[str] = (), *, cwd: Path, tests: Sequence[str] = (),
    project: str | None = None, mutations: Sequence[str] = (), origin: str | None = None,
    baseline_limit_s: float = DEFAULT_BASELINE_LIMIT_S, timeout_s: float | None = None,
) -> tuple[int, dict[str, object]]:
    """The origin probe when asked, one baseline, then each mutation. Returns ``(exit code,
    JSON-able report)``.

    ``command`` is an explicit test command; without one the project adapter's is used.
    ``mutations`` are ``FILE:LINE:REPLACEMENT`` specs. ``timeout_s`` overrides the derived
    budget of the mutated runs only.

    The report's ``mutations`` has one entry per spec, in order (see ``_entry``). ``outcome`` is
    ``checked`` (every mutation has a verdict), ``origin_confirmed`` / ``baseline_passed`` (no
    mutation given), ``partly_checked`` or ``not_checked``; the last two exit 2. When a step
    every mutation depends on failed, ``failed_run`` (``command`` / ``origin`` / ``baseline``),
    ``reason`` and ``message`` name it."""
    limits: dict[str, float | None] = {"baseline_s": baseline_limit_s, "mutated_s": timeout_s}
    entries: list[dict[str, object]] = []
    prepared: list[_Prepared | None] = []
    for spec in mutations:
        ready: _Prepared | None = None
        try:
            ready = _prepare(spec, cwd)
            entries.append(_entry(ready.label, "not_checked", prepared=ready, reason="not run"))
        except ValueError as exc:
            entries.append(_entry(spec, "not_checked", reason=f"bad --mutate: {exc}"))
        prepared.append(ready)
    report: dict[str, object] = {"argv": None, "cwd": str(cwd), "limits": limits,
                                 "mutations": entries}

    def refuse(failed_run: str, reason: str, message: str) -> tuple[int, dict[str, object]]:
        for ready, entry in zip(prepared, entries, strict=True):
            if ready is not None:
                entry["reason"] = f"not run: {failed_run} {reason}"
        return EXIT_NOT_CHECKED, {**report, "outcome": "not_checked", "failed_run": failed_run,
                                  "reason": reason, "message": message}

    paths = [piece for word in tests for piece in _split_joined_paths(word, cwd)]
    words = split_quoted_command(command, cwd=cwd)
    try:
        command_for: CommandFor = (
            (lambda extra: [*words, *extra]) if words else _adapter_command(project, cwd)
        )
        argv = command_for(paths)
    except _NoCommand as exc:
        return refuse("command", "no_command", str(exc))

    if origin is not None:
        found = probe_origin(origin, command_for, cwd=cwd, limit_s=baseline_limit_s,
                             directory=_probe_dir([*paths, *words[1:]], cwd))
        report["origin"] = found
        if not found["inside_workspace"]:
            return refuse("origin", "outside_workspace" if found["path"] else "undetermined",
                          str(found["reason"]))
        if not mutations:
            return 0, {**report, "outcome": "origin_confirmed"}
    if mutations and not any(prepared):
        return EXIT_NOT_CHECKED, {**report, "outcome": "not_checked"}
    if not words and not paths:
        return refuse("command", "no_test_paths",
                      "pass --test with the narrowest test file that covers the mutated line; "
                      "the project's whole suite is not run here")

    report["argv"] = argv
    baseline = run_tests(argv, cwd=cwd, timeout_s=baseline_limit_s)
    report["baseline"] = asdict(baseline)
    if baseline.status == "timeout":
        return refuse("baseline", "baseline_too_slow",
                      f"the unmutated run took longer than {baseline_limit_s:g} s; pass the "
                      "narrowest test file that covers the mutated line, or raise "
                      "--baseline-limit")
    if baseline.status != "passed":
        return refuse("baseline", baseline.status, "the unmutated run was not a clean pass")
    if not mutations:
        return 0, {**report, "outcome": "baseline_passed"}

    budget = timeout_s if timeout_s is not None else mutated_timeout_s(baseline.duration_s)
    limits["mutated_s"] = round(budget, 3)
    for i, ready in enumerate(prepared):
        if ready is None:
            continue
        run, restored = _run_mutated(ready, argv, cwd=cwd, timeout_s=budget)
        if not restored:  # every later run would test a tree nobody asked for
            entries[i] = _entry(ready.label, "not_checked", prepared=ready, run=run,
                                reason=f"{ready.target} was not restored byte-for-byte")
            break
        outcome = {"failed": "killed", "passed": "survived"}.get(run.status, "not_checked")
        entries[i] = _entry(ready.label, outcome, prepared=ready, run=run,
                            reason=run.status if outcome == "not_checked" else None)
    unread = sum(entry["outcome"] == "not_checked" for entry in entries)
    if not unread:
        return 0, {**report, "outcome": "checked"}
    return EXIT_NOT_CHECKED, {
        **report, "outcome": "not_checked" if unread == len(entries) else "partly_checked"}


def unread_runs(report: dict[str, object]) -> list[str]:
    """One message per run in ``report`` that gave no verdict, with the runner's own last
    output: what the CLI prints to stderr, so a ``not_checked`` is never quiet."""
    def described(name: object, why: object, run: object) -> str:
        tail = str(run.get("tail") or "").strip() if isinstance(run, dict) else ""
        line = (f"mutation-check: NOT CHECKED: {name}: {why}. This is not a surviving mutation.")
        return f"{line}\n{tail}" if tail else line

    messages: list[str] = []
    if (failed := report.get("failed_run")) is not None:
        origin = report.get("origin")
        run = report.get("baseline")
        if failed == "origin" and isinstance(origin, dict):
            run = origin.get("run")
        messages.append(described(f"{failed} {report['reason']}", report["message"], run))
    entries = report["mutations"]
    for entry in entries if isinstance(entries, list) else []:
        # An entry a failed shared step stopped is already covered by that step's message.
        stopped = failed is not None and str(entry.get("reason")).startswith("not run")
        if entry["outcome"] == "not_checked" and not stopped:
            messages.append(described(entry["mutation"], entry.get("reason"), entry.get("run")))
    return messages
