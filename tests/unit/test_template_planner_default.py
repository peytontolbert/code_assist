from __future__ import annotations

import pytest
from pathlib import Path

from code_assist.orchestrator.orchestrator import Orchestrator


def test_template_planner_selects_docs_template_for_docs_profile(git_repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # Ensure deterministic template planning is enabled regardless of environment.
    monkeypatch.setenv("CODE_ASSIST_TEMPLATE_PLANNER_ENABLED", "1")

    repo = git_repo
    orch = Orchestrator.for_repo(repo)
    orch.init_repo_state()
    task = orch.create_task(objective="Update docs", task_type="chore")

    plan = orch.plan_task(task_id=task.task_id, planner="template_planner", verify_profile="docs_strict", max_repairs=1, overwrite=True)
    assert [n.node_id for n in plan.nodes] == ["retrieve", "implement", "finalize"]
    assert plan.node_map()["implement"].verify_profile == "docs_strict"
    assert any("template=T_docs" in (s or "") for s in (plan.notes or []))


def test_template_planner_selects_investigation_for_debug_task_type(git_repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CODE_ASSIST_TEMPLATE_PLANNER_ENABLED", "1")

    repo = git_repo
    orch = Orchestrator.for_repo(repo)
    orch.init_repo_state()
    task = orch.create_task(objective="Investigate why CI is flaky", task_type="debug")

    plan = orch.plan_task(task_id=task.task_id, planner="template_planner", verify_profile="default", max_repairs=1, overwrite=True)
    assert [n.node_id for n in plan.nodes] == ["retrieve", "triage", "implement", "finalize"]
    assert any("template=T_investigation" in (s or "") for s in (plan.notes or []))


def test_template_planner_selects_tooling_ops_for_ci_task_type(git_repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CODE_ASSIST_TEMPLATE_PLANNER_ENABLED", "1")

    repo = git_repo
    orch = Orchestrator.for_repo(repo)
    orch.init_repo_state()
    task = orch.create_task(objective="Fix GitHub Actions failure", task_type="ci")

    plan = orch.plan_task(task_id=task.task_id, planner="template_planner", verify_profile="default", max_repairs=1, overwrite=True)
    assert [n.node_id for n in plan.nodes] == ["retrieve", "reproduce_env", "implement", "finalize"]
    assert any("template=T_tooling_ops" in (s or "") for s in (plan.notes or []))

