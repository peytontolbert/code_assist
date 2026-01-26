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
        "    # BUG\n"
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


def test_agent_stats_recorded_and_best_agent_selected(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_demo_repo(repo)

    orch = Orchestrator.for_repo(repo, agent="mock")
    orch.init_repo_state()

    # Run 3 tasks so mock meets min_trials and becomes auto-selected.
    for _ in range(3):
        task = orch.create_task(objective="Fix demo tests", task_type="bugfix")
        verdict = orch.run_task(task_id=task.task_id, target_branch="main", max_repairs=2)
        assert verdict.status == "PASS"
        # Re-break main to ensure subsequent tasks need repair.
        _run(["git", "checkout", "main"], repo)
        _write(repo / "demo" / "math.py", "def add(a: int, b: int) -> int:\n    return a - b\n")
        _run(["git", "add", "-A"], repo)
        # Only commit if there are changes
        result = subprocess.run(["git", "diff", "--cached", "--quiet"], cwd=str(repo), capture_output=True)
        if result.returncode != 0:
            _run(["git", "commit", "-m", "re-break"], repo)

    best = orch.log.best_agent_for_task_type(task_type="bugfix", min_trials=3)
    assert best == "mock"

    # Now create a fresh orchestrator instance with no default agent;
    # it should auto-route to "mock" based on stats.
    orch2 = Orchestrator.for_repo(repo)
    task = orch2.create_task(objective="Fix again", task_type="bugfix")
    verdict = orch2.run_task(task_id=task.task_id, target_branch="main", max_repairs=2)
    assert verdict.status == "PASS"


