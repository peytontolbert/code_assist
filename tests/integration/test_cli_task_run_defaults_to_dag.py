from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest
from typer.testing import CliRunner

from code_assist.cli import app
from code_assist.orchestrator.orchestrator import Orchestrator


pytestmark = pytest.mark.integration


def _run(cmd: list[str], cwd: Path) -> None:
    subprocess.run(cmd, cwd=str(cwd), check=True, capture_output=True, text=True)


def _init_git_repo(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    _run(["git", "init", "-b", "main"], repo)
    _run(["git", "config", "user.email", "test@example.com"], repo)
    _run(["git", "config", "user.name", "Test User"], repo)
    (repo / "README.md").write_text("x\n", encoding="utf-8")
    # Minimal passing pytest suite so the default verify profile (default→general_strict→pytest)
    # can succeed even with max_repairs=0 (no agent fixes).
    (repo / "tests").mkdir(parents=True, exist_ok=True)
    (repo / "tests" / "test_smoke.py").write_text("def test_smoke() -> None:\n    assert True\n", encoding="utf-8")
    _run(["git", "add", "-A"], repo)
    _run(["git", "commit", "-m", "init"], repo)


def _event_types(orch: Orchestrator, task_id: str) -> list[str]:
    orch.init_repo_state()
    events = orch.log.list_events(task_id, limit=5000)
    return [e.type for e in events]


def test_task_run_defaults_to_dag_and_legacy_flag_uses_single_step(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_git_repo(repo)

    orch = Orchestrator.for_repo(repo)
    orch.init_repo_state()

    # Default behavior: task-run executes via DAG runner (emits NODE_STARTED).
    task_a = orch.create_task(objective="No-op task A", task_type="bugfix")
    runner = CliRunner()
    res_a = runner.invoke(
        app,
        [
            "task-run",
            "--repo",
            str(repo),
            "--task-id",
            task_a.task_id,
            "--verify-profile",
            "default",
            "--max-repairs",
            "0",
            "--promote-mode",
            "pr",
        ],
    )
    assert res_a.exit_code == 0, res_a.stdout
    _ = json.loads(res_a.stdout)  # Ensure output is valid JSON.
    types_a = _event_types(orch, task_a.task_id)
    assert "NODE_STARTED" in types_a
    # Artifacts should include streaming events jsonl.
    assert (repo / ".code_assist" / "artifacts" / task_a.task_id / "events.jsonl").exists()

    # Legacy behavior: task-run uses the old single-step runner (no NODE_STARTED).
    task_b = orch.create_task(objective="No-op task B", task_type="bugfix")
    res_b = runner.invoke(
        app,
        [
            "task-run",
            "--repo",
            str(repo),
            "--task-id",
            task_b.task_id,
            "--verify-profile",
            "default",
            "--max-repairs",
            "0",
            "--promote-mode",
            "pr",
            "--legacy-single-step",
        ],
    )
    assert res_b.exit_code == 0, res_b.stdout
    _ = json.loads(res_b.stdout)
    types_b = _event_types(orch, task_b.task_id)
    assert "NODE_STARTED" not in types_b


