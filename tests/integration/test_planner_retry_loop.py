from __future__ import annotations

import json
import subprocess
from dataclasses import dataclass
from pathlib import Path

import pytest

from code_assist.agents.plan_base import GeneratedPlan, PlanAgent
from code_assist.orchestrator.models import PlanNode, TaskPlan
from code_assist.orchestrator.orchestrator import Orchestrator


def _run(cmd: list[str], cwd: Path) -> None:
    subprocess.run(cmd, cwd=str(cwd), check=True, capture_output=True, text=True)


def _write(p: Path, s: str) -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(s, encoding="utf-8")


def _init_repo(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    _run(["git", "init", "-b", "main"], repo)
    _run(["git", "config", "user.email", "test@example.com"], repo)
    _run(["git", "config", "user.name", "Test User"], repo)
    _write(repo / "README.md", "x\n")
    _run(["git", "add", "-A"], repo)
    _run(["git", "commit", "-m", "init"], repo)


@dataclass(frozen=True)
class RetryPlanner(PlanAgent):
    """
    Deterministic planner used to test PlanLint→retry loop.

    - First attempt: returns a plan missing acceptance_criteria => PlanLint FAIL.
    - If plan_feedback_json is present: returns a corrected plan => PlanLint PASS.
    """

    name: str = "retry_planner"
    plan_feedback_json: str | None = None

    def propose_plan(
        self,
        *,
        task_id: str,
        repo_root: Path,
        objective: str,
        task_type: str,
        verify_profile: str,
        max_repairs: int,
        planning_context_pack_path: Path | None = None,
    ) -> GeneratedPlan:
        has_feedback = bool((self.plan_feedback_json or "").strip())
        if not has_feedback:
            plan = TaskPlan(
                task_id=task_id,
                nodes=[
                    PlanNode(
                        node_id="n1",
                        title="Implement",
                        objective=objective,
                        verify_profile=verify_profile,
                        depends_on=[],
                        acceptance_criteria=[],
                    )
                ],
                notes=["invalid first plan"],
            )
            return GeneratedPlan(plan=plan)

        plan = TaskPlan(
            task_id=task_id,
            nodes=[
                PlanNode(
                    node_id="n1",
                    title="Implement",
                    objective=objective,
                    verify_profile=verify_profile,
                    depends_on=[],
                    acceptance_criteria=["Verification gates pass."],
                    allowed_prefixes=["src/", "tests/"],
                )
            ],
            notes=["fixed plan after feedback"],
        )
        return GeneratedPlan(plan=plan)


def test_plan_task_retries_on_planlint_failure(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    orch = Orchestrator.for_repo(repo)
    orch.init_repo_state()

    # Ensure verify profiles exist.
    profiles = repo / ".code_assist" / "profiles"
    profiles.mkdir(parents=True, exist_ok=True)
    (profiles / "default.json").write_text('{"name":"default","gates":[]}', encoding="utf-8")

    # Register deterministic retry planner.
    orch.planner_registry.register(
        "retry_planner",
        lambda params: RetryPlanner(plan_feedback_json=(params.get("plan_feedback_json") if isinstance(params, dict) else None)),
        source="builtin",
    )

    t = orch.create_task(objective="Do something", task_type="bugfix")
    plan = orch.plan_task(task_id=t.task_id, planner="retry_planner", verify_profile="default", max_repairs=1, overwrite=True)
    assert plan.task_id == t.task_id

    # Artifacts should include attempt history.
    a1 = repo / ".code_assist" / "artifacts" / t.task_id / "plan_candidates" / "attempt-0001.json"
    a2 = repo / ".code_assist" / "artifacts" / t.task_id / "plan_candidates" / "attempt-0002.json"
    assert a1.exists()
    assert a2.exists()

    lint1 = repo / ".code_assist" / "artifacts" / t.task_id / "plan_lint" / "attempt-0001.json"
    lint2 = repo / ".code_assist" / "artifacts" / t.task_id / "plan_lint" / "attempt-0002.json"
    assert lint1.exists()
    assert lint2.exists()

    obj1 = json.loads(lint1.read_text(encoding="utf-8"))
    obj2 = json.loads(lint2.read_text(encoding="utf-8"))
    assert obj1.get("ok") is False
    assert obj2.get("ok") is True


def test_imported_plan_is_linted_when_enabled(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    orch = Orchestrator.for_repo(repo)
    orch.init_repo_state()

    # Ensure profile exists.
    profiles = repo / ".code_assist" / "profiles"
    profiles.mkdir(parents=True, exist_ok=True)
    (profiles / "default.json").write_text('{"name":"default","gates":[]}', encoding="utf-8")

    t = orch.create_task(objective="x", task_type="bugfix")
    # Create an invalid plan file (acceptance_criteria empty).
    plan_path = tmp_path / "plan.json"
    plan_path.write_text(
        json.dumps(
            {
                "version": 1,
                "task_id": t.task_id,
                "nodes": [
                    {
                        "node_id": "n1",
                        "title": "x",
                        "objective": "y",
                        "depends_on": [],
                        "verify_profile": "default",
                        "budget": {"max_repairs": 1, "candidates_per_attempt": 1, "agent": None, "agent_params": {}},
                        "acceptance_criteria": [],
                    }
                ],
                "notes": [],
            },
            indent=2,
        ),
        encoding="utf-8",
    )

    # Simulate CLI import lint by calling lint directly (cli wiring is covered elsewhere).
    from code_assist.orchestrator.plan_lint import lint_plan
    from code_assist.orchestrator.models import Task as TaskModel

    imported = TaskPlan.model_validate(json.loads(plan_path.read_text(encoding="utf-8")))
    res = lint_plan(task=TaskModel(task_id=t.task_id, objective="x", task_type="bugfix"), plan=imported, profiles_dir=profiles)
    assert res.ok is False


