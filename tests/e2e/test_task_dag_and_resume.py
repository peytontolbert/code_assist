from __future__ import annotations

import json
import subprocess
from pathlib import Path

from code_assist.orchestrator.models import PlanNode, TaskPlan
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


def _patch_fix() -> str:
    return (
        "diff --git a/demo/math.py b/demo/math.py\n"
        "index 1111111..3333333 100644\n"
        "--- a/demo/math.py\n"
        "+++ b/demo/math.py\n"
        "@@ -1,3 +1,3 @@\n"
        " def add(a: int, b: int) -> int:\n"
        "     # BUG: should add\n"
        "-    return a - b\n"
        "+    return a + b\n"
    )


def test_task_dag_executes_nodes_and_promotes(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_demo_repo(repo)

    orch = Orchestrator.for_repo(repo, agent="mock")
    orch.init_repo_state()
    task = orch.create_task(objective="Fix failing demo tests", task_type="bugfix")

    plan = TaskPlan(
        task_id=task.task_id,
        nodes=[
            PlanNode(
                node_id="prep",
                title="Prep",
                objective="No-op step to validate DAG ordering",
                verify_profile="no_gates",
            ),
            PlanNode(
                node_id="implement",
                title="Implement fix",
                objective="Fix failing tests",
                verify_profile="default",
                depends_on=["prep"],
            ),
        ],
        notes=["Test plan"],
    )
    orch.set_plan(task_id=task.task_id, plan=plan)

    verdict = orch.run_task_dag(task_id=task.task_id, target_branch="main", verify_profile="default", max_repairs=3, agent="mock")
    assert verdict.status == "PASS"

    # Verify the fix works by checking the worktree (not main, since we didn't merge)
    worktree = orch.workspace.worktree_path(task.task_id)
    if worktree.exists():
        subprocess.run(["python", "-m", "pytest", "-q"], cwd=str(worktree), check=True)


def test_task_dag_resume_after_failed_node(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_demo_repo(repo)

    orch = Orchestrator.for_repo(repo)
    orch.init_repo_state()
    task = orch.create_task(objective="Fix failing demo tests", task_type="bugfix")

    plan = TaskPlan(
        task_id=task.task_id,
        nodes=[
            PlanNode(node_id="prep", title="Prep", objective="No-op", verify_profile="no_gates"),
            PlanNode(node_id="implement", title="Implement fix", objective="Fix failing tests", verify_profile="default", depends_on=["prep"]),
        ],
    )
    orch.set_plan(task_id=task.task_id, plan=plan)

    # First run: no agent and no proposals -> should fail at "implement".
    verdict1 = orch.run_task_dag(task_id=task.task_id, target_branch="main", verify_profile="default", max_repairs=1, agent=None)
    assert verdict1.status == "FAIL"

    # Seed a proposal for the implement node and resume.
    inbox = repo / ".code_assist" / "inbox" / task.task_id
    _write(inbox / "patch-implement-0001.diff", _patch_fix())
    _write(
        inbox / "proposal-implement-0001.json",
        json.dumps(
            {
                "task_id": task.task_id,
                "summary": "Fix add() implementation",
                "patch_path": "patch-implement-0001.diff",
                "files_changed": ["demo/math.py"],
                "risk_level": "low",
                "how_to_test": ["python -m pytest -q"],
                "assumptions": [],
                "notes": [],
            },
            indent=2,
        ),
    )

    verdict2 = orch.run_task_dag(task_id=task.task_id, target_branch="main", verify_profile="default", max_repairs=1, agent=None)
    assert verdict2.status == "PASS"


