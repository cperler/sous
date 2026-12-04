"""Did an IMPLEMENT pass add product code (#631)? The git read behind the report-only check.

IMPLEMENT is asked to run ``mutation-check`` on a few of its own new lines. ``Engine`` reads this
when it reported no mutation that ran, to tell a pass that skipped the check from one that had
nothing to check. Product code is what #655 calls product code: neither a test file nor
documentation (``orchestrator.fix_cycle``). A pass that only deletes lines added nothing to mutate.
"""

from __future__ import annotations

import subprocess
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from .fix_cycle import DEFAULT_TEST_FILE_GLOBS, FILES_SHOWN
from .gitcmd import run_git
from .non_code import DEFAULT_NON_CODE_GLOBS, classify_non_code


@dataclass(frozen=True)
class PassAdditions:
    """The product files the commits in ``diff_from..diff_to`` added lines to, sorted."""

    diff_from: str
    diff_to: str
    files: tuple[str, ...]

    def event_fields(self) -> dict[str, object]:
        return {"diff_from": self.diff_from, "diff_to": self.diff_to,
                "files": list(self.files[:FILES_SHOWN]), "files_count": len(self.files)}


def read_pass_additions(
    worktree: object, since: object, test_globs: Sequence[str] = DEFAULT_TEST_FILE_GLOBS
) -> tuple[PassAdditions | None, str | None]:
    """``(additions, None)``, or ``(None, why)`` when git could not say. Never raises.

    Reads the pass's own commits one by one rather than one diff, because a pass that resolves a
    base conflict merges trunk, and trunk's code is not the implementer's."""
    if not since:
        return None, "no earlier checkpoint or base_sha to read the pass from"
    if not worktree or not Path(str(worktree)).is_dir():
        return None, "task worktree missing"
    cwd = str(worktree)
    try:
        at = run_git(cwd, "rev-parse", "--verify", "HEAD")
        head = at.stdout.strip()
        if at.returncode != 0:
            return None, f"could not read HEAD: {(at.stderr or '').strip()[:200]}"
        log = run_git(cwd, "log", "--first-parent", "--no-merges", "--no-renames", "--numstat",
                      "-z", "--format=", f"{since}..{head}")
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        return None, f"git read raised {type(exc).__name__}: {exc}"[:300]
    if log.returncode != 0:
        return None, f"git log {str(since)[:12]}..{head[:12]} failed: " \
                     f"{(log.stderr or '').strip()[:200]}"
    added: set[str] = set()
    for row in log.stdout.split("\0"):
        count, _, rest = row.strip("\n").partition("\t")
        if count.isdigit() and int(count) > 0:  # a binary file reads "-"
            added.add(rest.partition("\t")[2])
    not_tests = classify_non_code(sorted(added), test_globs).code
    product = classify_non_code(not_tests, DEFAULT_NON_CODE_GLOBS).code
    return PassAdditions(str(since), head, product), None
