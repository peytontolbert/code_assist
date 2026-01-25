from __future__ import annotations

import json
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
    _write(
        repo / "demo" / "__init__.py",
        "",
    )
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


def _patch_noop() -> str:
    # Applies cleanly but does not fix the bug.
    return (
        "diff --git a/demo/math.py b/demo/math.py\n"
        "index 1111111..2222222 100644\n"
        "--- a/demo/math.py\n"
        "+++ b/demo/math.py\n"
        "@@ -1,3 +1,4 @@\n"
        " def add(a: int, b: int) -> int:\n"
        "     # BUG: should add\n"
        "+    # (no-op change)\n"
        "     return a - b\n"
    )


def _patch_fix() -> str:
    return (
        "diff --git a/demo/math.py b/demo/math.py\n"
        "index 1111111..3333333 100644\n"
        "--- a/demo/math.py\n"
        "+++ b/demo/math.py\n"
        "@@ -1,4 +1,4 @@\n"
        " def add(a: int, b: int) -> int:\n"
        "     # BUG: should add\n"
        "     # (no-op change)\n"
        "-    return a - b\n"
        "+    return a + b\n"
    )


def test_orchestrator_repairs_then_promotes(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_demo_repo(repo)

    orch = Orchestrator.for_repo(repo)
    orch.init_repo_state()
    task = orch.create_task(objective="Fix failing demo tests", task_type="bugfix")

    inbox = repo / ".code_assist" / "inbox" / task.task_id
    inbox.mkdir(parents=True, exist_ok=True)

    # Queue two proposals: first doesn't fix, second fixes.
    _write(inbox / "patch-0001.diff", _patch_noop())
    _write(
        inbox / "proposal-0001.json",
        json.dumps(
            {
                "task_id": task.task_id,
                "summary": "No-op change (should not fix)",
                "patch_path": "patch-0001.diff",
                "files_changed": ["demo/math.py"],
                "risk_level": "low",
                "how_to_test": ["python -m pytest -q"],
                "assumptions": [],
                "notes": [],
            },
            indent=2,
        ),
    )
    _write(inbox / "patch-0002.diff", _patch_fix())
    _write(
        inbox / "proposal-0002.json",
        json.dumps(
            {
                "task_id": task.task_id,
                "summary": "Fix add() implementation",
                "patch_path": "patch-0002.diff",
                "files_changed": ["demo/math.py"],
                "risk_level": "low",
                "how_to_test": ["python -m pytest -q"],
                "assumptions": [],
                "notes": [],
            },
            indent=2,
        ),
    )

    # Default behavior: PASS should NOT auto-merge into main (PR-only / approval required).
    verdict = orch.run_task(task_id=task.task_id, target_branch="main", max_repairs=5)
    assert verdict.status == "PASS"

    # main branch should still be buggy until a human explicitly approves a merge.
    _run(["git", "checkout", "main"], repo)
    proc = subprocess.run(["python", "-m", "pytest", "-q"], cwd=str(repo), capture_output=True, text=True)
    assert proc.returncode != 0

    # Attempting to auto-merge without approval must be blocked.
    # Use a fresh task (new branch from buggy main) so the executor reaches the promotion path.
    import pytest

    task2 = orch.create_task(objective="Fix failing demo tests (merge attempt)", task_type="bugfix")
    inbox2 = repo / ".code_assist" / "inbox" / task2.task_id
    inbox2.mkdir(parents=True, exist_ok=True)
    _write(inbox2 / "patch-0001.diff", _patch_noop())
    _write(
        inbox2 / "proposal-0001.json",
        json.dumps(
            {
                "task_id": task2.task_id,
                "summary": "No-op change (should not fix)",
                "patch_path": "patch-0001.diff",
                "files_changed": ["demo/math.py"],
                "risk_level": "low",
                "how_to_test": ["python -m pytest -q"],
                "assumptions": [],
                "notes": [],
            },
            indent=2,
        ),
    )
    _write(inbox2 / "patch-0002.diff", _patch_fix())
    _write(
        inbox2 / "proposal-0002.json",
        json.dumps(
            {
                "task_id": task2.task_id,
                "summary": "Fix add() implementation",
                "patch_path": "patch-0002.diff",
                "files_changed": ["demo/math.py"],
                "risk_level": "low",
                "how_to_test": ["python -m pytest -q"],
                "assumptions": [],
                "notes": [],
            },
            indent=2,
        ),
    )

    with pytest.raises(Exception):
        orch.run_task(task_id=task2.task_id, target_branch="main", max_repairs=5, promote_mode="merge")

    # Approve merge and retry: should merge and make main pass.
    approval_path = repo / ".code_assist" / "approvals" / f"{task2.task_id}.json"
    approval_path.parent.mkdir(parents=True, exist_ok=True)
    approval_path.write_text('{"approved": true}\n', encoding="utf-8")
    verdict2 = orch.run_task(task_id=task2.task_id, target_branch="main", max_repairs=5, promote_mode="merge")
    assert verdict2.status == "PASS"
    _run(["git", "checkout", "main"], repo)
    subprocess.run(["python", "-m", "pytest", "-q"], cwd=str(repo), check=True)


