"""Headless claude stages run their Bash tool under bash, not the host's zsh (#627).

Each test puts a stand-in CLI on PATH and lets the real transport spawn it, so what is
checked is the environment the child process received.
"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest

import adapters.execution.transport as T
from orchestrator.schemas.enums import ExecutionMode, Provider, Stage
from orchestrator.schemas.work import LanePolicy, WorkItem


def _work(cwd: Path, provider: Provider, env: dict[str, str] | None = None) -> WorkItem:
    return WorkItem.create(
        id="wi-1", run_id="r1", task_id="t1", stage=Stage.IMPLEMENT,
        prompt="go", schema_ref="implement", model="m",
        lane_policy=LanePolicy(execution_mode=ExecutionMode.HEADLESS, provider=provider),
        created_at=datetime.now(UTC).isoformat(), env=env,
    ).model_copy(update={"cwd": str(cwd), "timeout_s": 30})


@pytest.fixture
def child_env(tmp_path, monkeypatch):
    """Install stand-in ``claude``/``codex`` binaries; return a reader for the env they saw."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    dump = tmp_path / "child-env.txt"
    for name in ("claude", "codex"):
        cli = bin_dir / name
        cli.write_text(f'#!/bin/sh\nenv > "{dump}"\necho "{{}}"\n', encoding="utf-8")
        cli.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}:/usr/bin:/bin")
    monkeypatch.setenv("SHELL", "/bin/zsh")
    monkeypatch.setenv("STAGE_SHELL_MARKER", "inherited")

    def read() -> dict[str, str]:
        lines = dump.read_text(encoding="utf-8").splitlines()
        return dict(line.split("=", 1) for line in lines if "=" in line)

    return read


@pytest.mark.parametrize("streaming", [True, False])
@pytest.mark.parametrize("task_env", [None, {"PORT": "42010"}])
def test_claude_stage_is_spawned_with_bash(tmp_path, child_env, streaming, task_env) -> None:
    root = tmp_path / "run" if streaming else None
    T.claude_cli_transport(run_log_root=root)(_work(tmp_path, Provider.CLAUDE, task_env))

    env = child_env()
    assert env["SHELL"] == "/bin/bash"
    assert env["STAGE_SHELL_MARKER"] == "inherited"  # the rest of the env still comes through
    if task_env:
        assert env["PORT"] == "42010"


def test_task_env_shell_wins(tmp_path, child_env) -> None:
    T.claude_cli_transport()(_work(tmp_path, Provider.CLAUDE, {"SHELL": "/bin/sh"}))
    assert child_env()["SHELL"] == "/bin/sh"


@pytest.mark.parametrize("task_env", [None, {"PORT": "42010"}])
def test_shell_is_left_alone_without_bash(tmp_path, child_env, monkeypatch, task_env) -> None:
    monkeypatch.setattr(T, "_CLAUDE_STAGE_SHELL", str(tmp_path / "no-bash-here"))
    T.claude_cli_transport()(_work(tmp_path, Provider.CLAUDE, task_env))
    assert child_env()["SHELL"] == "/bin/zsh"


def test_codex_keeps_the_host_shell(tmp_path, child_env) -> None:
    """codex ignores ``$SHELL`` and runs the login shell, so its env is not touched."""
    T.codex_cli_transport()(_work(tmp_path, Provider.CODEX))
    assert child_env()["SHELL"] == "/bin/zsh"
