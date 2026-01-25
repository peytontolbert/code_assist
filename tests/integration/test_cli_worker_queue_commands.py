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
    _run(["git", "add", "-A"], repo)
    _run(["git", "commit", "-m", "init"], repo)


def test_cli_worker_run_next_empty_queue_is_ok(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    orch = Orchestrator.for_repo(repo)
    orch.init_repo_state()

    runner = CliRunner()
    res = runner.invoke(app, ["worker-run-next", "--repo", str(repo)])
    assert res.exit_code == 0, res.stdout
    obj = json.loads(res.stdout)
    assert obj["ran"] is False
    assert obj["reason"] == "queue_empty"


def test_cli_worker_enqueue_writes_queue_file(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    orch = Orchestrator.for_repo(repo)
    orch.init_repo_state()
    task = orch.create_task(objective="noop", task_type="chore")

    runner = CliRunner()
    res = runner.invoke(
        app,
        [
            "worker-enqueue",
            "--repo",
            str(repo),
            "--task-id",
            task.task_id,
            "--type",
            "task-run",
            "--verify-profile",
            "no_gates",
            "--target-branch",
            "main",
            "--max-repairs",
            "0",
        ],
    )
    assert res.exit_code == 0, res.stdout
    out = json.loads(res.stdout)
    assert out.get("enqueued") == task.task_id

    qpath = repo / ".code_assist" / "queue.jsonl"
    assert qpath.exists()
    assert qpath.read_text(encoding="utf-8").strip()


def test_work_item_model_validate_is_backward_compatible() -> None:
    # Older queue entries didn't include planner/auto_plan keys; ensure we can still load them.
    from code_assist.orchestrator.worker_queue import WorkItem

    legacy = {
        "repo": "/tmp/repo",
        "task_id": "T-0001",
        "type": "task-run-dag",
        "verify_profile": "default",
        "target_branch": "main",
        "max_repairs": 5,
        "agent": None,
        "act_on_pass": False,
    }
    item = WorkItem.model_validate(legacy)
    assert item.task_id == "T-0001"
    assert item.auto_plan is True
    assert item.planner is None


