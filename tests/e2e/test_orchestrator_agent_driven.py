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
    _write(
        repo / "demo" / "math.py",
        "def add(a: int, b: int) -> int:\n"
        "    # BUG: should add\n"
        "    return a - b\n",
    )
    _write(
        repo / "tests" / "test_math.py",
        "from demo.math import add\n\n\n"
        "def test_add():\n"
        "    assert add(2, 3) == 5\n",
    )
    _run(["git", "add", "-A"], repo)
    _run(["git", "commit", "-m", "initial buggy demo"], repo)


def test_agent_driven_repair_without_inbox(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_demo_repo(repo)

    orch = Orchestrator.for_repo(repo, agent="mock")
    orch.init_repo_state()
    task = orch.create_task(objective="Fix failing demo tests", task_type="bugfix")

    verdict = orch.run_task(task_id=task.task_id, target_branch="main", max_repairs=3)
    assert verdict.status == "PASS"
    # Verify the fix works by checking out the task branch (not main, since we didn't merge)
    worktree = orch.workspace.worktree_path(task.task_id)
    if worktree.exists():
        subprocess.run(["python", "-m", "pytest", "-q"], cwd=str(worktree), check=True)


