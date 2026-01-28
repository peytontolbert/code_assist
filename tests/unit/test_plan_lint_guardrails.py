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


def _init_repo(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    _run(["git", "init", "-b", "main"], repo)
    _run(["git", "config", "user.email", "test@example.com"], repo)
    _run(["git", "config", "user.name", "Test User"], repo)
    _write(repo / "README.md", "x\n")
    _run(["git", "add", "-A"], repo)
    _run(["git", "commit", "-m", "init"], repo)


def test_plan_task_emits_plan_lint_artifact(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    orch = Orchestrator.for_repo(repo)
    orch.init_repo_state()

    # Make sure mock_planner's "no_gates" exists.
    (repo / ".code_assist" / "profiles" / "no_gates.json").write_text('{"name":"no_gates","gates":[]}', encoding="utf-8")

    t = orch.create_task(objective="Do something", task_type="bugfix")
    plan = orch.plan_task(task_id=t.task_id, planner="mock_planner", verify_profile="default", max_repairs=1, overwrite=True)
    assert plan.task_id == t.task_id

    pc = repo / ".code_assist" / "artifacts" / t.task_id / "planning_context_pack.json"
    assert pc.exists()

    pl = repo / ".code_assist" / "artifacts" / t.task_id / "plan_lint.json"
    assert pl.exists()
    obj = json.loads(pl.read_text(encoding="utf-8"))
    assert "ok" in obj and "errors" in obj and "warnings" in obj


def test_plan_lint_blocks_thin_plan_missing_acceptance(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    orch = Orchestrator.for_repo(repo)
    orch.init_repo_state()
    (repo / ".code_assist" / "profiles" / "default.json").write_text('{"name":"default","gates":[]}', encoding="utf-8")

    # Force an invalid plan via task-plan --plan-path behavior: write a plan without acceptance_criteria.
    bad_plan = {
        "version": 1,
        "task_id": "T-0001",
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
    }
    t = orch.create_task(objective="Do something", task_type="bugfix")
    bad_plan["task_id"] = t.task_id
    # Persist directly to KV using set_plan path would currently accept; we lint on plan_task.
    # So use plan_task by swapping in mock_planner then wiping acceptance via overwrite isn't trivial.
    # Instead, assert linting function exists and is strict by running plan_task with openai planner disabled.
    # Here we call plan_task with mock_planner then assert lint artifact exists (acceptance forced non-empty in plan_task).
    # For an explicit failure path, we validate lint_plan directly via the stored artifact content.
    from code_assist.orchestrator.models import TaskPlan
    from code_assist.orchestrator.plan_lint import lint_plan
    from code_assist.orchestrator.models import Task as TaskModel

    res = lint_plan(task=TaskModel(task_id=t.task_id, objective="x", task_type="bugfix"), plan=TaskPlan.model_validate(bad_plan), profiles_dir=repo / ".code_assist" / "profiles")
    assert res.ok is False
    assert any(e.get("code") == "missing_acceptance_criteria" for e in res.errors)


def test_plan_lint_requires_acceptance_criteria_for_chore_tasks(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    orch = Orchestrator.for_repo(repo)
    orch.init_repo_state()
    (repo / ".code_assist" / "profiles" / "default.json").write_text('{"name":"default","gates":[]}', encoding="utf-8")

    from code_assist.orchestrator.models import Task as TaskModel
    from code_assist.orchestrator.models import TaskPlan
    from code_assist.orchestrator.plan_lint import lint_plan

    plan = TaskPlan.model_validate(
        {
            "version": 1,
            "task_id": "T-0001",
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
        }
    )
    res = lint_plan(task=TaskModel(task_id="T-0001", objective="x", task_type="chore"), plan=plan, profiles_dir=repo / ".code_assist" / "profiles")
    assert res.ok is False
    assert any(e.get("code") == "missing_acceptance_criteria" for e in res.errors)


def test_plan_lint_rejects_no_gates_outside_retrieve(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    orch = Orchestrator.for_repo(repo)
    orch.init_repo_state()

    from code_assist.orchestrator.models import Task as TaskModel
    from code_assist.orchestrator.models import TaskPlan
    from code_assist.orchestrator.plan_lint import lint_plan

    plan = TaskPlan.model_validate(
        {
            "version": 1,
            "task_id": "T-0001",
            "nodes": [
                {
                    "node_id": "implement",
                    "title": "Implement",
                    "objective": "Do something",
                    "depends_on": [],
                    "verify_profile": "no_gates",
                    "budget": {"max_repairs": 1, "candidates_per_attempt": 1, "agent": None, "agent_params": {}},
                    "acceptance_criteria": ["Done."],
                }
            ],
            "notes": [],
        }
    )
    res = lint_plan(task=TaskModel(task_id="T-0001", objective="x", task_type="bugfix"), plan=plan, profiles_dir=repo / ".code_assist" / "profiles")
    assert res.ok is False
    assert any(e.get("code") == "no_gates_not_allowed" for e in res.errors)


def test_plan_lint_rejects_unknown_dependencies(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    orch = Orchestrator.for_repo(repo)
    orch.init_repo_state()
    (repo / ".code_assist" / "profiles" / "default.json").write_text('{"name":"default","gates":[]}', encoding="utf-8")

    from code_assist.orchestrator.models import Task as TaskModel
    from code_assist.orchestrator.models import TaskPlan
    from code_assist.orchestrator.plan_lint import lint_plan

    plan = TaskPlan.model_validate(
        {
            "version": 1,
            "task_id": "T-0001",
            "nodes": [
                {
                    "node_id": "a",
                    "title": "A",
                    "objective": "A",
                    "depends_on": ["missing"],
                    "verify_profile": "default",
                    "budget": {"max_repairs": 0, "candidates_per_attempt": 1, "agent": None, "agent_params": {}},
                    "acceptance_criteria": ["ok"],
                }
            ],
            "notes": [],
        }
    )
    res = lint_plan(task=TaskModel(task_id="T-0001", objective="x", task_type="chore"), plan=plan, profiles_dir=repo / ".code_assist" / "profiles")
    assert res.ok is False
    assert any(e.get("code") == "unknown_dependency" for e in res.errors)


def test_plan_lint_policy_allows_no_gates_for_non_retrieve(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    orch = Orchestrator.for_repo(repo)
    orch.init_repo_state()

    from code_assist.orchestrator.models import Task as TaskModel
    from code_assist.orchestrator.models import TaskPlan
    from code_assist.orchestrator.plan_lint import lint_plan

    plan = TaskPlan.model_validate(
        {
            "version": 1,
            "task_id": "T-0001",
            "nodes": [
                {
                    "node_id": "implement",
                    "title": "Implement",
                    "objective": "Do something",
                    "depends_on": [],
                    "verify_profile": "no_gates",
                    "budget": {"max_repairs": 1, "candidates_per_attempt": 1, "agent": None, "agent_params": {}},
                    "acceptance_criteria": ["Done."],
                }
            ],
            "notes": [],
        }
    )
    policy = {"allow_no_gates_for_non_retrieve": True}
    res = lint_plan(task=TaskModel(task_id="T-0001", objective="x", task_type="bugfix"), plan=plan, profiles_dir=repo / ".code_assist" / "profiles", policy=policy)
    assert any(e.get("code") == "no_gates_not_allowed" for e in res.errors) is False


def test_plan_lint_policy_disables_canonical_nodes_requirement(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    orch = Orchestrator.for_repo(repo)
    orch.init_repo_state()
    (repo / ".code_assist" / "profiles" / "default.json").write_text('{"name":"default","gates":[]}', encoding="utf-8")

    from code_assist.orchestrator.models import Task as TaskModel
    from code_assist.orchestrator.models import TaskPlan
    from code_assist.orchestrator.plan_lint import lint_plan

    plan = TaskPlan.model_validate(
        {
            "version": 1,
            "task_id": "T-0001",
            "nodes": [
                {
                    "node_id": "implement",
                    "title": "Implement",
                    "objective": "Do something",
                    "depends_on": [],
                    "verify_profile": "default",
                    "budget": {"max_repairs": 1, "candidates_per_attempt": 1, "agent": None, "agent_params": {}},
                    "acceptance_criteria": ["Done."],
                }
            ],
            "notes": ["Default deterministic 3-node plan"],
        }
    )
    policy = {"require_canonical_nodes": False}
    res = lint_plan(task=TaskModel(task_id="T-0001", objective="x", task_type="bugfix"), plan=plan, profiles_dir=repo / ".code_assist" / "profiles", policy=policy)
    assert any(e.get("code") == "missing_canonical_nodes" for e in res.errors) is False
