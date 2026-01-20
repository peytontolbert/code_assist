from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest
from typer.testing import CliRunner

from code_assist.cli import app
from code_assist.orchestrator.orchestrator import Orchestrator
from code_assist.orchestrator.processes import is_pid_running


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


def test_cli_task_process_start_list_logs_stop(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_git_repo(repo)

    orch = Orchestrator.for_repo(repo)
    orch.init_repo_state()
    task = orch.create_task(objective="Run a long-lived process", task_type="chore")
    wt = orch.workspace.ensure_worktree(task.task_id, base_branch="main")
    assert wt.exists()

    runner = CliRunner()

    start = runner.invoke(
        app,
        [
            "task-process-start",
            "--repo",
            str(repo),
            "--task-id",
            task.task_id,
            "--name",
            "app",
            "--",
            "python",
            "-c",
            "import time\nimport pathlib\npathlib.Path('started.txt').write_text('1')\nprint('hello', flush=True)\ntime.sleep(60)\n",
        ],
    )
    assert start.exit_code == 0, start.stdout
    started = json.loads(start.stdout)["started"]
    pid = int(started["pid"])
    assert pid > 0
    assert is_pid_running(pid) is True

    procs = runner.invoke(app, ["task-process-list", "--repo", str(repo), "--task-id", task.task_id])
    assert procs.exit_code == 0, procs.stdout
    listed = json.loads(procs.stdout)
    assert any(p.get("name") == "app" and int(p.get("pid")) == pid for p in listed)

    logs = runner.invoke(app, ["task-process-logs", "--repo", str(repo), "--task-id", task.task_id, "--name", "app", "--tail-chars", "5000"])
    assert logs.exit_code == 0
    # The log file always contains a "# START ..." header written by the process manager.
    assert "# START" in logs.stdout

    stopped = runner.invoke(app, ["task-process-stop", "--repo", str(repo), "--task-id", task.task_id, "--name", "app", "--timeout-seconds", "2.0"])
    assert stopped.exit_code == 0, stopped.stdout
    obj = json.loads(stopped.stdout)
    assert obj.get("stopped") is True

