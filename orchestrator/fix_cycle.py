"""What did a review fix cycle change since the commit the review rejected (#655)?

Of 82 fix cycles opened by REVIEW since Nov 10, 49 changed only tests or docs, or nothing, yet
each re-ran SIMPLIFY, the test suite and a review of the whole branch. A cycle this module
calls a :class:`FixCycle` skips SIMPLIFY, runs only the touched tests and is reviewed over its
own commits. The caller decides what to narrow and records it.

Every other cycle keeps the full path: one that touches product code, and one whose range
cannot be read or does not hold only the fix. That includes a range with a merge in it, because
the merged tree is not what the review saw.

The docs globs are ``DEFAULT_NON_CODE_GLOBS``, never the project's own ``non_code_globs``. That
hook says what cannot change a *benchmark*, so a project may list tools and scripts in it, and
those still need their tests run and a review. The test globs name directories, never file
names such as ``test_*.py``, which product modules use too (``orchestrator/test_selection.py``).
A project replaces them through the optional ``test_file_globs`` adapter hook.
"""

from __future__ import annotations

import subprocess
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from .base_sync import is_ancestor
from .gitcmd import run_git
from .non_code import DEFAULT_NON_CODE_GLOBS, classify_non_code, read_globs
from .test_selection import changed_files

FixCycleKind = Literal["tests-only", "docs-only", "empty"]

DEFAULT_TEST_FILE_GLOBS: tuple[str, ...] = (
    "tests/**", "*/tests/**", "test/**", "*/test/**", "__tests__/**", "*/__tests__/**",
)

# How many changed paths an event or a prompt names. The full count always goes with them.
FILES_SHOWN = 50

_CHANGED = {
    "tests-only": "only tests (and possibly docs) changed",
    "docs-only": "only docs changed",
    "empty": "no file changed",
}


@dataclass(frozen=True)
class FixCycle:
    """A fix cycle with no product code in it. ``diff_from`` is the commit the rejecting review
    saw and ``diff_to`` is HEAD. ``tests-only`` means at least one test file, the rest docs."""

    kind: FixCycleKind
    diff_from: str
    diff_to: str
    changed_files: tuple[str, ...]

    @property
    def reason(self) -> str:
        return f"review fix cycle: {_CHANGED[self.kind]} since the reviewed commit " \
               f"{self.diff_from[:12]}"

    def event_fields(self) -> dict[str, object]:
        """What every record of a narrowing says about the cycle behind it."""
        return {
            "kind": self.kind, "diff_from": self.diff_from, "diff_to": self.diff_to,
            "changed_files": list(self.changed_files[:FILES_SHOWN]),
            "changed_files_count": len(self.changed_files),
            "reason": self.reason,
        }


def resolve_test_file_globs(project: object) -> tuple[tuple[str, ...], str | None]:
    """The project's test-file globs, and a notice when its declaration was unusable. An empty
    list is honoured: tests then count as product code."""
    return read_globs(project, "test_file_globs", DEFAULT_TEST_FILE_GLOBS)


def classify_fix_files(
    changed: Sequence[str], test_globs: Sequence[str] = DEFAULT_TEST_FILE_GLOBS
) -> FixCycleKind | None:
    """The kind of fix these files make, or None when one of them is product code. A file under
    a test directory is a test file even when it is Markdown, because a test may read it."""
    tests = classify_non_code(changed, test_globs)
    if not classify_non_code(tests.code, DEFAULT_NON_CODE_GLOBS).all_non_code:
        return None
    if tests.non_code:
        return "tests-only"
    return "docs-only" if tests.code else "empty"


def read_fix_cycle(
    worktree: object,
    reviewed_sha: str | None,
    base_sha: object,
    test_globs: Sequence[str] = DEFAULT_TEST_FILE_GLOBS,
) -> tuple[FixCycle | None, str | None]:
    """Classify the worktree's change since ``reviewed_sha``, uncommitted files included.

    Returns ``(cycle, None)`` for a cycle that may be narrowed, ``(None, None)`` when there was
    no review fix cycle or it changed product code, and ``(None, why)`` when the range cannot be
    trusted to be the fix alone. Never raises."""
    if not reviewed_sha:
        return None, None
    if not worktree or not Path(str(worktree)).is_dir():
        return None, "task worktree missing"
    cwd = str(worktree)
    short = reviewed_sha[:12]
    try:
        changed = changed_files(cwd, reviewed_sha)
        if changed is None:
            return None, f"git diff against the reviewed commit {short} failed"
        kind = classify_fix_files(changed, test_globs)
        if kind is None:
            return None, None
        if not is_ancestor(cwd, reviewed_sha, "HEAD"):
            return None, f"the reviewed commit {short} is not known to be an ancestor of HEAD"
        if not base_sha or not is_ancestor(cwd, str(base_sha), reviewed_sha):
            return None, f"the task's base is not known to be in the reviewed commit {short}"
        head = run_git(cwd, "rev-parse", "HEAD")
        merges = run_git(cwd, "rev-list", "--merges", "--count", f"{reviewed_sha}..HEAD")
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        return None, f"git read raised {type(exc).__name__}: {exc}"
    if head.returncode != 0 or merges.returncode != 0:
        return None, "could not read HEAD or the commits since the review"
    if merges.stdout.strip() != "0":
        return None, f"a merge landed since the reviewed commit {short}"
    return FixCycle(kind, reviewed_sha, head.stdout.strip(), tuple(changed)), None
