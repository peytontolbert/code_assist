from __future__ import annotations

import subprocess
import time
from pathlib import Path

from code_assist.orchestrator.models import GateSpec, PlanNode, TaskPlan, VerifyProfile
from code_assist.orchestrator.orchestrator import Orchestrator
from code_assist.orchestrator.verification import VerificationRunner


def _run(cmd: list[str], cwd: Path) -> None:
    subprocess.run(cmd, cwd=str(cwd), check=True, capture_output=True, text=True)


def _write(p: Path, s: str) -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(s, encoding="utf-8")


def _init_repo_with_failing_test(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    _run(["git", "init", "-b", "main"], repo)
    _run(["git", "config", "user.email", "test@example.com"], repo)
    _run(["git", "config", "user.name", "Test User"], repo)
    _write(repo / "demo" / "__init__.py", "")
    _write(repo / "demo" / "math.py", "def add(a: int, b: int) -> int:\n    return a - b\n")
    _write(repo / "tests" / "test_math.py", "from demo.math import add\n\ndef test_add():\n    assert add(2, 3) == 5\n")
    _run(["git", "add", "-A"], repo)
    _run(["git", "commit", "-m", "initial"], repo)


def test_verification_suite_timeout_caps_total_runtime(tmp_path: Path) -> None:
    artifacts = tmp_path / "artifacts"
    runner = VerificationRunner(artifacts)
    repo = tmp_path / "repo"
    repo.mkdir()

    # A gate that would normally sleep longer than the suite budget.
    profile = VerifyProfile(
        name="timeout_suite",
        gates=[
            GateSpec(
                name="sleep",
                cmd=["python", "-c", "import time; time.sleep(2)"],
                timeout_seconds=10,
            )
        ],
    )
    t0 = time.time()
    verdict = runner.run(task_id="T-0001", profile=profile, cwd=repo, run_key="suite", suite_timeout_seconds=1)
    elapsed = time.time() - t0
    assert verdict.status == "FAIL"
    # Best-effort: should fail quickly (suite-capped), not after ~10s.
    assert elapsed < 5.0


def test_node_evaluation_budget_max_verification_runs_prevents_repairs(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo_with_failing_test(repo)
    orch = Orchestrator.for_repo(repo, agent="mock")
    orch.init_repo_state()

    # no_gates profile needed for a prep node, but here we just keep a single node.
    task = orch.create_task(objective="Fix failing tests", task_type="bugfix")
    plan = TaskPlan(
        task_id=task.task_id,
        nodes=[
            PlanNode(
                node_id="fix",
                title="Fix",
                objective="Fix failing tests",
                verify_profile="default",
                budget={"max_repairs": 2, "candidates_per_attempt": 1, "agent": "mock", "agent_params": {}},
                evaluation={"budget": {"max_verification_runs": 1}},
            )
        ],
    )
    orch.set_plan(task_id=task.task_id, plan=plan)

    verdict = orch.run_task_dag(task_id=task.task_id, target_branch="main", verify_profile="default", max_repairs=2, agent="mock")
    assert verdict.status == "FAIL"
    # Budget should prevent generating/applying repairs (no agent calls), since baseline already consumed the only verify run.
    assert "AGENT_CALLED" not in orch.log.list_event_types(task.task_id)


