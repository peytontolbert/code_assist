from __future__ import annotations

import subprocess
from pathlib import Path

from code_assist.orchestrator.orchestrator import Orchestrator


def _run(cmd: list[str], cwd: Path) -> None:
    subprocess.run(cmd, cwd=str(cwd), check=True, capture_output=True, text=True)


def _write(p: Path, s: str) -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(s, encoding="utf-8")


def _init_demo_repo(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    _run(["git", "init", "-b", "main"], repo)
    _run(["git", "config", "user.email", "test@example.com"], repo)
    _run(["git", "config", "user.name", "Test User"], repo)
    _write(repo / "demo" / "__init__.py", "")
    _write(repo / "demo" / "math.py", "def add(a: int, b: int) -> int:\n    return a - b\n")
    _write(repo / "tests" / "test_math.py", "from demo.math import add\n\n\ndef test_add():\n    assert add(2, 3) == 5\n")
    _run(["git", "add", "-A"], repo)
    _run(["git", "commit", "-m", "initial"], repo)


def test_rollback_records_event_and_clean_removes_worktree(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_demo_repo(repo)

    orch = Orchestrator.for_repo(repo, agent="mock")
    orch.init_repo_state()
    task = orch.create_task(objective="Fix demo", task_type="bugfix")
    # Approve merge so the task can promote
    approval_path = repo / ".code_assist" / "approvals" / f"{task.task_id}.json"
    approval_path.parent.mkdir(parents=True, exist_ok=True)
    approval_path.write_text('{"approved": true}\n', encoding="utf-8")
    verdict = orch.run_task(task_id=task.task_id, target_branch="main", max_repairs=2, promote_mode="merge")
    assert verdict.status == "PASS"

    wt = orch.workspace.worktree_path(task.task_id)
    assert wt.exists()

    merge_commit = orch.rollback_task(task_id=task.task_id, no_edit=True)
    assert merge_commit
    assert "ROLLED_BACK" in orch.log.list_event_types(task.task_id)

    orch.workspace.remove_worktree(task.task_id)
    assert not wt.exists()


