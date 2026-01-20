from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest
from typer.testing import CliRunner

from code_assist.cli import app


pytestmark = pytest.mark.integration


def _run(cmd: list[str], cwd: Path) -> None:
    subprocess.run(cmd, cwd=str(cwd), check=True, capture_output=True, text=True)


def _init_git_repo(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    _run(["git", "init", "-b", "main"], repo)
    _run(["git", "config", "user.email", "test@example.com"], repo)
    _run(["git", "config", "user.name", "Test User"], repo)
    (repo / "README.md").write_text("x\n", encoding="utf-8")
    _run(["git", "add", "-A"], repo)
    _run(["git", "commit", "-m", "init"], repo)


def test_cli_init_creates_repo_state(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_git_repo(repo)

    runner = CliRunner()
    res = runner.invoke(app, ["init", "--repo", str(repo)])
    assert res.exit_code == 0, res.stdout
    assert (repo / ".code_assist" / "db.sqlite3").exists()
    assert (repo / ".code_assist" / "profiles" / "default.json").exists()


def test_cli_config_show_emits_json(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_git_repo(repo)

    runner = CliRunner()
    runner.invoke(app, ["init", "--repo", str(repo)])
    res = runner.invoke(app, ["config-show", "--repo", str(repo)])
    assert res.exit_code == 0, res.stdout
    obj = json.loads(res.stdout)
    assert "config" in obj
    assert isinstance(obj.get("path"), (str, type(None)))


def test_cli_task_create_then_events_include_task_message(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_git_repo(repo)

    runner = CliRunner()
    runner.invoke(app, ["init", "--repo", str(repo)])

    created = runner.invoke(
        app,
        ["task-create", "--repo", str(repo), "--objective", "Test objective", "--task-type", "chore"],
    )
    assert created.exit_code == 0, created.stdout
    task = json.loads(created.stdout)
    task_id = task["task_id"]
    assert task_id.startswith("T-")

    msg = runner.invoke(
        app,
        ["task-message", "--repo", str(repo), "--task-id", task_id, "--role", "user", "--content", "hello"],
    )
    assert msg.exit_code == 0, msg.stdout

    ev = runner.invoke(app, ["task-events", "--repo", str(repo), "--task-id", task_id])
    assert ev.exit_code == 0, ev.stdout
    events = json.loads(ev.stdout)
    assert any(e.get("type") == "TASK_MESSAGE" for e in events)


def test_cli_ci_matrix_is_valid_json(tmp_path: Path) -> None:
    runner = CliRunner()
    res = runner.invoke(app, ["ci-matrix"])
    assert res.exit_code == 0, res.stdout
    obj = json.loads(res.stdout)
    assert "include" in obj and isinstance(obj["include"], list)

