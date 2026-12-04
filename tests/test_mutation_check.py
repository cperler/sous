"""``orchestrator mutation-check`` fails loudly instead of reading as a survivor (#542 part d).

Reviewers' hand-rolled mutation loops kept reporting "survived" for runs that never ran a
test: zsh passed ``pytest $T`` as one nonexistent path, ``-n auto`` collected nothing, a grep
printed nothing. The command classifies each run from pytest's own summary and exit code,
and anything that is not a readable pass/fail result exits 2 as ``not_checked``.
"""

from __future__ import annotations

import importlib.util
import json
import os
import signal
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path

import pytest

from orchestrator import cli
from orchestrator.mutation_check import (
    EXIT_NOT_CHECKED,
    Mutation,
    _with_readable_summary,
    classify_run,
    exit_on_signals,
    mutated_timeout_s,
    mutation_check,
    parse_failed_tests,
    parse_summary,
    split_quoted_command,
)
from orchestrator.ports.project import ADAPTER_CONTRACT_VERSION

SOURCE = "def add(a, b):\n    return a + b\n"


@pytest.fixture
def proj(tmp_path: Path) -> Path:
    """A tiny pytest project: calc.add plus one test that pins it."""
    (tmp_path / "calc.py").write_text(SOURCE)
    tests = tmp_path / "tests"
    tests.mkdir()
    (tests / "test_calc.py").write_text(
        "from calc import add\n\n\ndef test_add():\n    assert add(2, 3) == 5\n"
    )
    (tmp_path / "pytest.ini").write_text("[pytest]\npythonpath = .\n")
    return tmp_path


def _pytest(*paths: str) -> list[str]:
    return [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", *paths]


def _check(proj: Path, *mutations: str, argv: list[str] | None = None, **kw):
    """Run the check over the project's one test file; returns (exit code, report)."""
    return mutation_check(argv or _pytest("tests/test_calc.py"), cwd=proj,
                          mutations=mutations, **kw)


def _adapter(where: Path, unit_cmd: str) -> Path:
    """A minimal project adapter dir whose ``test_unit_cmd(files)`` body is ``unit_cmd``."""
    where.mkdir()
    (where / "__init__.py").write_text(
        f"CONTRACT_VERSION = {ADAPTER_CONTRACT_VERSION}\n\n\n"
        "class Config:\n"
        "    name = 'demo'\n"
        "    classifier = task_source = None\n"
        "    def install_cmd(self): return ['true']\n"
        "    test_e2e_cmd = test_shell_cmd = typecheck_cmd = infra_reset = install_cmd\n"
        "    def agent_for(self, stage, role=None): return None\n"
        f"    def test_unit_cmd(self, files=None): {unit_cmd}\n\n\n"
        "def get_config(): return Config()\n"
    )
    return where


def _tree(root: Path) -> set[str]:
    return {str(p.relative_to(root)) for p in root.rglob("*") if "__pycache__" not in p.parts}


# --- pure classification ----------------------------------------------------------------

@pytest.mark.parametrize(("output", "expected"), [
    ("..F.\n1 failed, 3 passed in 0.12s\n", {"failed": 1, "passed": 3}),
    ("==== 2 passed in 0.10s ====\n", {"passed": 2}),
    ("== 1 failed, 2 passed, 1 error, 3 warnings in 61.02s (0:01:01) ==",
     {"failed": 1, "passed": 2, "error": 1}),
    ("created: 8/8 workers\n8 workers [4 items]\n....\n4 passed in 1.31s\n", {"passed": 4}),
    ("\nno tests ran in 0.01s\n", {}),
    ("collected 0 items\n", None),
    ("", None),
])
def test_parse_summary(output: str, expected: dict | None) -> None:
    assert parse_summary(output) == expected


def test_a_count_printed_mid_run_is_not_the_summary() -> None:
    assert parse_summary("log: 3 passed earlier\nsomething else\n") is None


@pytest.mark.parametrize(("rc", "output", "status"), [
    (0, "3 passed in 0.1s", "passed"),
    (1, "1 failed, 2 passed in 0.1s", "failed"),
    (2, "1 error in 0.1s", "failed"),  # import broken by the mutant: a test went red
    (5, "no tests ran in 0.01s", "no_tests"),
    (0, "no tests ran in 0.01s", "no_tests"),
    (0, "3 skipped in 0.1s", "no_tests"),
    (4, "ERROR: file or directory not found: a b\n\nno tests ran in 0.01s", "usage_error"),
    (4, "", "usage_error"),
    (2, "Interrupted", "usage_error"),
    (0, "", "no_count"),
    (1, "some other runner's output", "no_count"),
    (1, "3 passed in 0.1s\nFAIL Required test coverage of 90% not reached", "runner_error"),
])
def test_classify_run(rc: int, output: str, status: str) -> None:
    assert classify_run(rc, output).status == status


def test_mutation_spec_keeps_colons_in_the_replacement() -> None:
    m = Mutation.parse("pkg/x.py:12:return {'a': 1}")
    assert (m.file, m.line, m.replacement) == ("pkg/x.py", 12, "return {'a': 1}")
    with pytest.raises(ValueError):
        Mutation.parse("pkg/x.py:zero:x")


def test_failed_ids_come_from_the_closing_summary_only() -> None:
    output = (
        "ERROR    root:calc.py:3 a captured log line, not a test\n"
        "=== short test summary info ===\n"
        "FAILED tests/test_a.py::test_x[a b] - assert 1 == 2\n"
        "ERROR tests/test_b.py - ImportError: no\n"
        "1 failed, 1 error in 0.1s\n"
    )
    assert parse_failed_tests(output) == ("tests/test_a.py::test_x[a b]", "tests/test_b.py")
    assert parse_failed_tests("ERROR    root:calc.py:3 x\n1 failed in 0.1s") == ()
    many = "short test summary info\n" + "".join(f"FAILED t.py::t{i}\n" for i in range(25))
    assert len(parse_failed_tests(many)) == 21
    assert parse_failed_tests(many)[-1] == "... and 5 more"


def test_a_mutated_runs_budget_follows_the_baseline() -> None:
    assert mutated_timeout_s(0.5) == 20  # the floor
    assert mutated_timeout_s(10) == 30
    assert mutated_timeout_s(30) == 90  # the default baseline limit caps it
    assert mutated_timeout_s(60) == 180  # a raised baseline limit raises it in step


# --- real runs --------------------------------------------------------------------------

def test_mutation_that_breaks_the_code_is_killed(proj: Path) -> None:
    """``+`` -> ``-`` keeps the file size and lands in the same second the baseline compiled
    calc.py, which is exactly when Python would reuse the stale .pyc and run the original."""
    mtime_ns = (proj / "calc.py").stat().st_mtime_ns
    code, report = _check(proj, "calc.py:2:return a - b")
    assert (code, report["outcome"]) == (0, "checked")
    [entry] = report["mutations"]
    assert entry["outcome"] == "killed"
    # The three fields a REVIEW mutation_checks entry carries, ready to copy.
    assert entry["mutation"] == "calc.py:2 return a + b -> return a - b"
    assert entry["failed_tests"] == ["tests/test_calc.py::test_add"]
    assert entry["tests_run"] == 1
    assert (entry["original"], entry["mutated"]) == ("    return a + b", "    return a - b")
    assert (proj / "calc.py").read_text() == SOURCE
    assert (proj / "calc.py").stat().st_mtime_ns == mtime_ns  # restored untouched


def test_mutation_the_tests_miss_survives(proj: Path) -> None:
    code, report = _check(proj, "calc.py:2:return (a + b) * 1")
    assert (code, report["outcome"]) == (0, "checked")
    [entry] = report["mutations"]
    assert (entry["outcome"], entry["failed_tests"], entry["tests_run"]) == ("survived", [], 1)
    assert report["baseline"]["passed"] == 1
    assert (proj / "calc.py").read_text() == SOURCE


def test_several_mutations_share_one_baseline_and_are_judged_alone(
    proj: Path, monkeypatch
) -> None:
    """Each mutation is applied to the ORIGINAL file, and a bad spec stops only itself."""
    from orchestrator import mutation_check as mod

    seen: list[str] = []
    real = mod.run_tests

    def recording(argv, **kw):
        seen.append((proj / "calc.py").read_text().splitlines()[1].strip())
        return real(argv, **kw)

    monkeypatch.setattr(mod, "run_tests", recording)
    code, report = _check(proj, "calc.py:2:return a - b", "calc.py:99:x", "not a spec",
                          "calc.py:2:return (a + b) * 1")
    assert (code, report["outcome"]) == (EXIT_NOT_CHECKED, "partly_checked")
    assert [m["outcome"] for m in report["mutations"]] == [
        "killed", "not_checked", "not_checked", "survived"]
    assert "no line 99" in report["mutations"][1]["reason"]
    assert "FILE:LINE:REPLACEMENT" in report["mutations"][2]["reason"]
    assert seen == ["return a + b", "return a - b", "return (a + b) * 1"]
    assert (proj / "calc.py").read_text() == SOURCE


def test_when_every_spec_is_bad_nothing_runs(proj: Path) -> None:
    code, report = _check(proj, "calc.py:99:x", "missing.py:1:x")
    assert (code, report["outcome"]) == (EXIT_NOT_CHECKED, "not_checked")
    assert "baseline" not in report


def test_a_file_that_cannot_be_restored_stops_the_remaining_mutations(
    proj: Path, monkeypatch
) -> None:
    from orchestrator import mutation_check as mod

    real = mod._run_mutated
    monkeypatch.setattr(mod, "_run_mutated", lambda *a, **kw: (real(*a, **kw)[0], False))
    code, report = _check(proj, "calc.py:2:return a - b", "calc.py:2:return (a + b) * 1")
    assert code == EXIT_NOT_CHECKED
    first, second = report["mutations"]
    assert "not restored" in first["reason"] and first["tests_run"] == 0
    assert (second["outcome"], second["reason"]) == ("not_checked", "not run")


def test_a_killed_mutant_without_printed_ids_still_names_a_failure(proj: Path) -> None:
    """An empty failed_tests list would be read as a survivor."""
    _, report = _check(proj, "calc.py:2:return a - b",
                       argv=[*_pytest("tests/test_calc.py"), "--no-summary"])
    [entry] = report["mutations"]
    assert (entry["outcome"], entry["failed_tests"]) == ("killed", ["1 failed (ids not printed)"])


def test_a_long_original_line_does_not_push_the_replacement_out_of_the_label(proj: Path) -> None:
    """The engine keeps a mutation's first 120 characters, so two mutations of one long line
    would otherwise read as the same one."""
    (proj / "calc.py").write_text(SOURCE + f"LONG = {'x' * 150!r}\n")
    _, report = _check(proj, "calc.py:3:LONG = 1")
    label = report["mutations"][0]["mutation"]
    assert label.startswith("calc.py:3 LONG = ") and label.endswith("... -> LONG = 1")
    assert len(label) < 120


def test_unsplit_path_list_is_not_checked_never_survived(proj: Path) -> None:
    """The zsh ``pytest $T`` case: two paths arrive as ONE argument, and one does not exist."""
    code, report = _check(proj, "calc.py:2:return (a + b) * 1",
                          argv=_pytest("tests/test_calc.py tests/test_other.py"))
    assert code == EXIT_NOT_CHECKED
    assert (report["failed_run"], report["reason"]) == ("baseline", "usage_error")
    [entry] = report["mutations"]  # the mutation never ran on a bad baseline
    assert entry["reason"] == "not run: baseline usage_error" and "run" not in entry
    assert (proj / "calc.py").read_text() == SOURCE


def test_baseline_with_no_tests_collected_is_not_checked(proj: Path) -> None:
    (proj / "tests" / "test_empty.py").write_text("x = 1\n")
    code, report = _check(proj, argv=_pytest("tests/test_empty.py"))
    assert code == EXIT_NOT_CHECKED
    assert (report["failed_run"], report["reason"]) == ("baseline", "no_tests")


def test_command_printing_no_count_is_not_checked(proj: Path) -> None:
    code, report = _check(proj, argv=[sys.executable, "-c", "pass"])
    assert code == EXIT_NOT_CHECKED
    assert (report["failed_run"], report["reason"]) == ("baseline", "no_count")


def test_a_doubled_quiet_flag_still_gives_a_verdict(proj: Path, monkeypatch) -> None:
    # #700: the project's addopts and the declared command each pass -q, which together hide
    # pytest's count. An option the caller already set in PYTEST_ADDOPTS is kept.
    (proj / "pytest.ini").write_text("[pytest]\npythonpath = .\naddopts = -q\n")
    monkeypatch.setenv("PYTEST_ADDOPTS", "--strict-markers")
    code, report = _check(proj, "calc.py:2:    return a - b", argv=_pytest())
    assert (code, report["mutations"][0]["outcome"]) == (0, "killed"), report
    assert _with_readable_summary(None)["PYTEST_ADDOPTS"] == "--strict-markers -v"


def test_mutated_run_that_collects_nothing_is_not_checked(proj: Path) -> None:
    """A mutant that makes pytest collect nothing (here the test file mutates itself away)
    is reported against the MUTATION, with tests_run 0, and the file is still restored."""
    test_file = proj / "tests" / "test_calc.py"
    before = test_file.read_bytes()
    code, report = _check(proj, "tests/test_calc.py:4:def helper_add():")
    assert (code, report["outcome"]) == (EXIT_NOT_CHECKED, "not_checked")
    [entry] = report["mutations"]
    assert (entry["outcome"], entry["reason"], entry["tests_run"]) == ("not_checked", "no_tests", 0)
    assert test_file.read_bytes() == before


def test_mutated_run_with_a_usage_error_is_not_checked(proj: Path) -> None:
    """The mutant breaks the conftest's option registration, so pytest exits with rc 4."""
    (proj / "conftest.py").write_text(
        "def pytest_addoption(parser):\n    parser.addoption('--tier')\n")
    code, report = _check(proj, "conftest.py:2:pass",
                          argv=[*_pytest("tests/test_calc.py"), "--tier=x"])
    assert code == EXIT_NOT_CHECKED
    [entry] = report["mutations"]
    assert (entry["outcome"], entry["reason"]) == ("not_checked", "usage_error")


def test_hanging_mutant_times_out_and_the_next_one_still_runs(proj: Path) -> None:
    """``timeout_s`` overrides the derived budget of the mutated runs only."""
    code, report = _check(proj, "calc.py:2:import time; time.sleep(60); return a + b",
                          "calc.py:2:return a - b", timeout_s=5)
    assert (code, report["outcome"]) == (EXIT_NOT_CHECKED, "partly_checked")
    hung, killed = report["mutations"]
    assert (hung["outcome"], hung["reason"], hung["tests_run"]) == ("not_checked", "timeout", 0)
    assert hung["run"]["duration_s"] < 30
    assert killed["outcome"] == "killed"
    assert report["limits"] == {"baseline_s": 30.0, "mutated_s": 5}
    assert (proj / "calc.py").read_text() == SOURCE


def test_without_an_override_the_mutated_budget_is_derived(proj: Path) -> None:
    _, report = _check(proj, "calc.py:2:return a - b")
    assert report["limits"]["mutated_s"] == pytest.approx(
        mutated_timeout_s(report["baseline"]["duration_s"]), abs=0.01)


def test_a_slow_baseline_is_refused_before_anything_is_mutated(proj: Path) -> None:
    """#542 (i): a baseline over its limit means every mutated run would be too slow as well."""
    (proj / "tests" / "test_calc.py").write_text(
        "import time\n\n\ndef test_slow():\n    time.sleep(60)\n")
    code, report = _check(proj, "calc.py:2:return a - b", baseline_limit_s=3)
    assert code == EXIT_NOT_CHECKED
    assert (report["failed_run"], report["reason"]) == ("baseline", "baseline_too_slow")
    assert "narrowest test file" in report["message"] and "--baseline-limit" in report["message"]
    [entry] = report["mutations"]
    assert entry["reason"] == "not run: baseline baseline_too_slow" and "run" not in entry


def test_a_mutation_that_changes_nothing_is_refused(proj: Path) -> None:
    code, report = _check(proj, "calc.py:2:return a + b")
    assert code == EXIT_NOT_CHECKED
    assert "does not change" in report["mutations"][0]["reason"]


def test_a_mutation_that_breaks_the_syntax_is_not_checked_never_killed(proj: Path) -> None:
    """pred-night-1120 #621/#2136: a replacement aimed one line off broke the indentation, the
    run failed at collection, and the tool called it killed. It is refused before any run."""
    code, report = _check(proj, "calc.py:1:return a - b")
    assert code == EXIT_NOT_CHECKED
    assert "does not compile" in report["mutations"][0]["reason"]
    assert "baseline" not in report
    assert (proj / "calc.py").read_text() == SOURCE


# --- --origin (#672) --------------------------------------------------------------------

def test_origin_inside_the_workspace_is_reported_and_leaves_nothing_behind(proj: Path) -> None:
    before = _tree(proj)
    code, report = _check(proj, origin="calc")
    assert (code, report["outcome"]) == (0, "origin_confirmed")
    assert report["origin"]["path"] == str((proj / "calc.py").resolve())
    assert report["origin"]["inside_workspace"] is True
    assert "baseline" not in report  # --origin alone runs only the probe
    assert _tree(proj) == before


def test_origin_survives_a_runner_that_swallows_all_output(proj: Path) -> None:
    """The print-based check came back empty under -q, capture and xdist workers. Here a
    conftest discards everything a test writes to stdout/stderr, even under -s."""
    (proj / "conftest.py").write_text(
        "import os, pytest\n\n"
        "@pytest.fixture(autouse=True)\n"
        "def swallow():\n"
        "    saved = os.dup(1), os.dup(2)\n"
        "    null = os.open(os.devnull, os.O_WRONLY)\n"
        "    os.dup2(null, 1); os.dup2(null, 2)\n"
        "    yield\n"
        "    os.dup2(saved[0], 1); os.dup2(saved[1], 2)\n"
    )
    code, report = _check(proj, argv=[*_pytest("tests/test_calc.py"), "-q", "-s"], origin="calc")
    assert (code, report["origin"]["inside_workspace"]) == (0, True), report


@pytest.mark.skipif(importlib.util.find_spec("xdist") is None, reason="pytest-xdist not installed")
def test_origin_and_mutations_work_under_xdist(proj: Path) -> None:
    (proj / "pytest.ini").write_text("[pytest]\npythonpath = .\naddopts = -q -n 2\n")
    code, report = _check(proj, "calc.py:2:return a - b", origin="calc")
    assert (code, report["mutations"][0]["outcome"]) == (0, "killed"), report


def test_origin_outside_the_workspace_runs_no_mutation(proj: Path, tmp_path_factory) -> None:
    """A copied environment that imports a SIBLING worktree: mutating this one proves nothing."""
    sibling = tmp_path_factory.mktemp("sibling")
    (sibling / "calc.py").write_text(SOURCE)
    (proj / "pytest.ini").write_text(f"[pytest]\npythonpath = {sibling}\n")
    (proj / "conftest.py").write_text(f"import sys\nsys.path.insert(0, {str(sibling)!r})\n")
    code, report = _check(proj, "calc.py:2:return a - b", origin="calc")
    assert code == EXIT_NOT_CHECKED
    assert (report["failed_run"], report["reason"]) == ("origin", "outside_workspace")
    assert report["origin"]["path"] == str((sibling / "calc.py").resolve())
    assert "baseline" not in report and "run" not in report["mutations"][0]


@pytest.mark.parametrize(("module", "why"), [
    ("no_such_module", "recorded no path"),
    ("nspkg", "namespace package"),
    ("calc; import os", "dotted module name"),
])
def test_an_origin_that_cannot_be_established_is_not_confirmed(
    proj: Path, module: str, why: str
) -> None:
    (proj / "nspkg").mkdir()
    before = _tree(proj)
    code, report = _check(proj, "calc.py:2:return a - b", origin=module)
    assert code == EXIT_NOT_CHECKED
    assert (report["failed_run"], report["reason"]) == ("origin", "undetermined")
    assert why in report["message"]
    assert _tree(proj) == before


def test_an_origin_probe_over_the_limit_is_not_confirmed(proj: Path) -> None:
    (proj / "conftest.py").write_text("import time\ntime.sleep(60)\n")
    before = _tree(proj)
    code, report = _check(proj, origin="calc", baseline_limit_s=2)
    assert (code, report["reason"]) == (EXIT_NOT_CHECKED, "undetermined")
    assert "timeout" in report["message"]
    assert _tree(proj) == before


def test_the_probe_sits_beside_the_tests_that_run(proj: Path) -> None:
    """pytest puts a collected file's own directory on sys.path, so placement decides imports."""
    (proj / "tests" / "unit").mkdir()
    (proj / "tests" / "unit" / "test_u.py").write_text("def test_u():\n    pass\n")
    _, report = mutation_check(_pytest(), cwd=proj, tests=["tests/unit/test_u.py::test_u"],
                               origin="calc")
    assert report["origin"]["argv"][-1].startswith("tests/unit/test_worktree_origin_probe_")
    _, report = mutation_check(_pytest(), cwd=proj, origin="calc")
    assert report["origin"]["argv"][-1].startswith("tests/test_worktree_origin_probe_")


def test_the_probe_is_never_written_outside_the_workspace(
    proj: Path, tmp_path_factory
) -> None:
    """A directory named in the command (an option's value) may belong to another checkout."""
    elsewhere = tmp_path_factory.mktemp("elsewhere")
    _, report = mutation_check([*_pytest(), "--confcutdir", str(elsewhere)], cwd=proj,
                               origin="calc")
    assert report["origin"]["argv"][-1].startswith("tests/test_worktree_origin_probe_")


# --- the adapter's test command (#672) ---------------------------------------------------

def test_the_workspaces_own_adapter_supplies_the_command(proj: Path) -> None:
    _adapter(proj / ".orchestration", f"return {_pytest()!r} + ['--strict-markers', *(files or [])]")
    code, report = mutation_check(cwd=proj, tests=["tests/test_calc.py"],
                                  mutations=["calc.py:2:return a - b"], origin="calc")
    assert (code, report["mutations"][0]["outcome"]) == (0, "killed"), report
    assert report["argv"] == [*_pytest(), "--strict-markers", "tests/test_calc.py"]


def test_an_adapter_that_ignores_files_gets_the_paths_appended(
    proj: Path, tmp_path_factory
) -> None:
    """The scaffolded adapter's shape, given by --project from outside the workspace."""
    ref = _adapter(tmp_path_factory.mktemp("elsewhere") / "adapter", f"return {_pytest()!r}")
    (proj / "tests" / "test_red.py").write_text("def test_red():\n    assert False\n")
    code, report = mutation_check(cwd=proj, project=str(ref), tests=["tests/test_calc.py"],
                                  mutations=["calc.py:2:return a - b"])
    assert (code, report["argv"]) == (0, _pytest("tests/test_calc.py"))


def test_an_explicit_command_wins_over_the_adapter(proj: Path) -> None:
    _adapter(proj / ".orchestration", "raise RuntimeError('must not be asked')")
    code, report = mutation_check(_pytest(), cwd=proj, tests=["tests/test_calc.py"])
    assert (code, report["argv"]) == (0, _pytest("tests/test_calc.py"))


@pytest.mark.parametrize(("body", "why"), [
    (None, "no adapter at"),
    ("return ['true']", "declares no unit test command"),
    ("return []", "declares no unit test command"),
    ("raise RuntimeError('boom')", "boom"),
])
def test_no_usable_adapter_command_is_a_report_not_a_traceback(
    proj: Path, body: str | None, why: str
) -> None:
    if body is not None:
        _adapter(proj / ".orchestration", body)
    code, report = mutation_check(cwd=proj, tests=["tests/test_calc.py"],
                                  mutations=["calc.py:2:return a - b"])
    assert code == EXIT_NOT_CHECKED
    assert (report["failed_run"], report["reason"]) == ("command", "no_command")
    assert why in report["message"]


def test_an_adapter_that_does_not_load_is_a_report_not_an_exit(proj: Path) -> None:
    code, report = mutation_check(cwd=proj, project="no-such-adapter", tests=["tests/test_calc.py"])
    assert (code, report["reason"]) == (EXIT_NOT_CHECKED, "no_command")
    assert "no-such-adapter" in report["message"]


def test_the_adapters_whole_suite_is_never_run(proj: Path) -> None:
    _adapter(proj / ".orchestration", f"return {_pytest()!r} + (files or [])")
    code, report = mutation_check(cwd=proj, mutations=["calc.py:2:return a - b"])
    assert (code, report["reason"]) == (EXIT_NOT_CHECKED, "no_test_paths")
    assert "baseline" not in report


# --- CLI --------------------------------------------------------------------------------

def test_cli_prints_json_and_exits_2_with_a_loud_stderr(proj: Path, capsys) -> None:
    rc = cli.main(["mutation-check", "-C", str(proj), "--mutate", "calc.py:2:return a - b",
                   "--", *_pytest("tests/test_calc.py tests/x.py")])
    out = capsys.readouterr()
    assert rc == EXIT_NOT_CHECKED
    assert json.loads(out.out)["outcome"] == "not_checked"
    assert "NOT CHECKED" in out.err and "not a surviving mutation" in out.err
    assert "file or directory not found" in out.err  # the runner's own words, not silence


def test_cli_names_every_unread_mutation_on_stderr(proj: Path, capsys) -> None:
    rc = cli.main(["mutation-check", "-C", str(proj), "--mutate", "calc.py:99:x",
                   "--mutate", "tests/test_calc.py:4:def helper_add():",
                   "--mutate", "calc.py:2:return a - b", "--", *_pytest("tests/test_calc.py")])
    err = capsys.readouterr().err
    assert rc == EXIT_NOT_CHECKED
    assert err.count("NOT CHECKED") == 2
    assert "calc.py:99:x: bad --mutate" in err and "def helper_add():: no_tests" in err


def test_cli_parses_the_documented_command(proj: Path, capsys) -> None:
    """The shape REVIEW is given: --test takes several paths, --mutate repeats, no command."""
    (proj / "tests" / "test_more.py").write_text("def test_more():\n    pass\n")
    ref = _adapter(proj / "adapter", f"return {_pytest()!r} + (files or [])")
    rc = cli.main(["mutation-check", "-C", str(proj), "--project", str(ref),
                   "--test", "tests/test_calc.py", "tests/test_more.py", "--origin", "calc",
                   "--mutate", "calc.py:2:return a - b",
                   "--mutate", "calc.py:2:return (a + b) * 1", "--baseline-limit", "25"])
    report = json.loads(capsys.readouterr().out)
    assert rc == 0
    assert report["argv"] == _pytest("tests/test_calc.py", "tests/test_more.py")
    assert [(m["outcome"], m["tests_run"]) for m in report["mutations"]] == [
        ("killed", 2), ("survived", 2)]
    assert report["limits"]["baseline_s"] == 25


def test_cli_accepts_test_paths_before_an_explicit_command(proj: Path, capsys) -> None:
    rc = cli.main(["mutation-check", "-C", str(proj), "--test", "tests/test_calc.py",
                   "--", *_pytest()])
    assert (rc, json.loads(capsys.readouterr().out)["outcome"]) == (0, "baseline_passed")


def test_cli_reports_a_killed_mutant(proj: Path, capsys) -> None:
    rc = cli.main(["mutation-check", "-C", str(proj), "--mutate", "calc.py:2:return a - b",
                   "--", *_pytest("tests/test_calc.py")])
    assert rc == 0
    assert json.loads(capsys.readouterr().out)["mutations"][0]["outcome"] == "killed"


def test_cli_splits_a_command_quoted_as_one_word(proj: Path, capsys) -> None:
    """pred-2041-2116: three reviewers passed ``-- "<test command>"`` as one word and every
    check read usage_error. The quoted command now runs as if written out word by word."""
    quoted = " ".join(_pytest("tests/test_calc.py"))
    rc = cli.main(["mutation-check", "-C", str(proj), "--mutate", "calc.py:2:return a - b",
                   "--", quoted])
    assert rc == 0
    assert json.loads(capsys.readouterr().out)["mutations"][0]["outcome"] == "killed"


def test_split_leaves_separate_words_and_real_paths_alone(tmp_path: Path) -> None:
    words = ["pytest", "tests/a b.py"]
    assert split_quoted_command(words, cwd=tmp_path) == words
    assert split_quoted_command(["pytest"], cwd=tmp_path) == ["pytest"]
    (tmp_path / "my runner").write_text("")
    assert split_quoted_command(["my runner"], cwd=tmp_path) == ["my runner"]
    assert split_quoted_command(["uv run pytest -q"], cwd=tmp_path) == ["uv", "run", "pytest", "-q"]
    assert split_quoted_command(["pytest", "a.py b.py"], cwd=tmp_path) == ["pytest", "a.py b.py"]


def test_split_a_quoted_command_followed_by_test_paths(tmp_path: Path) -> None:
    """pred-maint-1118: the #2112 and #1533 reviewers passed ``-- "$T" tests/x.py`` -- the
    command quoted as one word, then a path -- and read usage_error, because only a LONE
    quoted word was split. The first word now splits whatever follows it."""
    got = split_quoted_command(["uv run python -m pytest -q", "tests/x.py"], cwd=tmp_path)
    assert got == ["uv", "run", "python", "-m", "pytest", "-q", "tests/x.py"]


def test_cli_splits_a_quoted_command_followed_by_a_path(proj: Path, capsys) -> None:
    quoted = " ".join(_pytest("tests/test_calc.py")[:-1])
    rc = cli.main(["mutation-check", "-C", str(proj), "--mutate", "calc.py:2:return a - b",
                   "--", quoted, "tests/test_calc.py"])
    assert rc == 0
    assert json.loads(capsys.readouterr().out)["mutations"][0]["outcome"] == "killed"


def test_split_a_later_word_only_when_every_piece_is_a_path(tmp_path: Path) -> None:
    """#542: zsh's quoted ``"$TESTS"`` after the program reached pytest as one bogus path."""
    for name in ("a.py", "b.py", "c d.py"):
        (tmp_path / name).write_text("")

    def split(*words: str) -> list[str]:
        return split_quoted_command(["pytest", *words], cwd=tmp_path)[1:]

    assert split("a.py b.py") == ["a.py", "b.py"]
    assert split("a.py::test_x b.py") == ["a.py::test_x", "b.py"]
    assert split("a.py missing.py") == ["a.py missing.py"]
    assert split("c d.py") == ["c d.py"]  # a real path containing a space
    assert split("-k", "a or b") == ["-k", "a or b"]
    assert split("-k", "it's a.py") == ["-k", "it's a.py"]  # not valid shell quoting
    assert split("-c", "x = 1; " * 2000) == ["-c", "x = 1; " * 2000]  # too long for a path


@pytest.mark.parametrize("joined", ["command", "--test"])
def test_a_joined_path_list_runs_every_file(proj: Path, joined: str) -> None:
    (proj / "tests" / "test_more.py").write_text("def test_more():\n    pass\n")
    both = "tests/test_calc.py tests/test_more.py"
    code, report = (mutation_check(_pytest(both), cwd=proj) if joined == "command"
                    else mutation_check(_pytest(), cwd=proj, tests=[both]))
    assert (code, report["baseline"]["passed"]) == (0, 2)


def test_review_prompts_state_the_command_once_and_name_the_runs_adapter() -> None:
    """The single reviewer and the panel's find:tests lens get the same block; with no
    project_ref the flag is omitted and the workspace's own adapter is used."""
    from orchestrator.schemas.enums import Stage
    from orchestrator.stages import (
        _MUTATION_CHECK_HEADING,
        _mutation_check_directive,
        render_prompt,
        render_review_plan,
    )

    common = {"task_id": "t1", "title": "x", "body": ""}
    for ref in (None, "/repos/my project/.orchestration"):
        block = _mutation_check_directive(ref)
        assert render_prompt(Stage.REVIEW, project_ref=ref, **common).count(block) == 1
        plan = render_review_plan(project_ref=ref, **common)
        assert [f.lens for f in plan.finders if block in f.prompt] == ["find:tests"]
    assert "--project '/repos/my project/.orchestration' --test" in block
    assert "--project" not in _mutation_check_directive(None)
    assert "--origin MODULE" in block and "not a surviving mutation" in block
    # No other stage's prompt changes.
    assert _MUTATION_CHECK_HEADING not in render_prompt(Stage.TEST, project_ref="p", **common)


# --- interrupted in a live worktree (#631) ------------------------------------------------

def _wait_for(ready: Callable[[], bool], what: str) -> None:
    deadline = time.monotonic() + 30
    while not ready():
        assert time.monotonic() < deadline, f"timed out waiting for {what}"
        time.sleep(0.02)


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


@pytest.mark.parametrize("sig", [signal.SIGTERM, signal.SIGHUP])
def test_a_terminated_check_restores_the_file_and_kills_its_test_run(proj: Path, sig) -> None:
    """IMPLEMENT runs the command in the worktree it commits, so a shell time limit must not leave
    the mutation in the tree."""
    pid_file = proj / "child.pid"
    (proj / "tests" / "test_calc.py").write_text(
        "import os, pathlib, time\nfrom calc import add\n\n\ndef test_add():\n"
        "    if add(2, 3) != 5:\n"
        f"        pathlib.Path({str(pid_file)!r}).write_text(str(os.getpid()) + '.')\n"
        "        time.sleep(120)\n"
    )
    check = subprocess.Popen(
        [sys.executable, "-c", "import sys; from orchestrator.cli import main; sys.exit(main())",
         "mutation-check", "-C", str(proj), "--timeout", "120",
         "--mutate", "calc.py:2:return a - b", "--", *_pytest("tests/test_calc.py")],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        # A signal ignored by whoever runs this suite (nohup) would stay ignored in the child.
        preexec_fn=lambda: signal.signal(sig, signal.SIG_DFL),
    )
    try:
        _wait_for(lambda: pid_file.exists() and pid_file.read_text().endswith("."), "the mutant")
        assert (proj / "calc.py").read_text() != SOURCE
        child = int(pid_file.read_text().rstrip("."))
        check.send_signal(sig)
        assert check.wait(timeout=30) == 128 + sig
    finally:
        check.kill()
        check.wait()
    assert (proj / "calc.py").read_text() == SOURCE
    _wait_for(lambda: not _alive(child), "the test run to die")


def test_only_the_first_signal_raises_and_the_callers_handlers_come_back() -> None:
    before = signal.getsignal(signal.SIGTERM), signal.getsignal(signal.SIGHUP)
    cleaned = False
    with pytest.raises(SystemExit) as stopped, exit_on_signals():
        try:
            os.kill(os.getpid(), signal.SIGTERM)
            time.sleep(5)
        finally:
            os.kill(os.getpid(), signal.SIGTERM)  # a repeat must not cut the clean-up short
            os.kill(os.getpid(), signal.SIGHUP)
            cleaned = True
    assert cleaned and stopped.value.code == 128 + signal.SIGTERM
    assert (signal.getsignal(signal.SIGTERM), signal.getsignal(signal.SIGHUP)) == before


def test_a_signal_the_caller_ignores_stays_ignored() -> None:
    before = signal.signal(signal.SIGHUP, signal.SIG_IGN)
    try:
        with exit_on_signals():
            os.kill(os.getpid(), signal.SIGHUP)
            assert signal.getsignal(signal.SIGHUP) is signal.SIG_IGN
    finally:
        signal.signal(signal.SIGHUP, before)


def test_a_restore_cut_short_is_done_again(proj: Path, monkeypatch) -> None:
    """A signal can land while the original is being written back, which truncates the file."""
    real, writes = Path.write_bytes, []

    def write(path: Path, data: bytes) -> int:
        writes.append(data)
        if len(writes) == 2:  # the first restore
            real(path, b"")
            raise SystemExit(143)
        return real(path, data)

    monkeypatch.setattr(Path, "write_bytes", write)
    with pytest.raises(SystemExit):
        _check(proj, "calc.py:2:return a - b")
    assert (proj / "calc.py").read_text() == SOURCE
