from __future__ import annotations

import pytest

from code_assist.orchestrator.deficit_resolution import expand_plan_for_deficits
from code_assist.orchestrator.models import PlanNode, Task, TaskPlan


pytestmark = pytest.mark.unit


def _base_plan(task_id: str) -> TaskPlan:
    return TaskPlan(
        task_id=task_id,
        nodes=[
            PlanNode(
                node_id="retrieve",
                title="Retrieve",
                objective="Gather context",
                role="retrieve",
                depends_on=[],
                verify_profile="no_gates",
                budget={"max_repairs": 0, "candidates_per_attempt": 1, "agent": None, "agent_params": {}},
                acceptance_criteria=["context gathered"],
            ),
            PlanNode(
                node_id="implement",
                title="Implement",
                objective="Apply fix",
                role="implement",
                depends_on=["retrieve"],
                verify_profile="general_strict",
                budget={"max_repairs": 2, "candidates_per_attempt": 1, "agent": None, "agent_params": {}},
                acceptance_criteria=["gates pass"],
            ),
            PlanNode(
                node_id="finalize",
                title="Finalize",
                objective="Harden",
                role="finalize",
                depends_on=["implement"],
                verify_profile="general_strict",
                budget={"max_repairs": 1, "candidates_per_attempt": 1, "agent": None, "agent_params": {}},
                acceptance_criteria=["promotion quality"],
            ),
        ],
        notes=[],
    )


def test_deficit_expansion_adds_specify_and_rewires_implement() -> None:
    task = Task(task_id="T-1", objective="Add feature", task_type="feature")
    plan = _base_plan(task.task_id)

    new_plan, reasons = expand_plan_for_deficits(task=task, plan=plan, deficits=["D_spec"], max_repairs=4)

    node_ids = [n.node_id for n in new_plan.nodes]
    assert "specify" in node_ids
    assert new_plan.node_map()["specify"].depends_on == ["retrieve"]
    assert new_plan.node_map()["implement"].depends_on == ["specify"]
    assert any("D_spec" in r for r in reasons)


def test_deficit_expansion_finalize_waits_for_all_inserted_evidence_nodes() -> None:
    task = Task(task_id="T-2", objective="Fix bug", task_type="bugfix")
    plan = _base_plan(task.task_id)

    new_plan, reasons = expand_plan_for_deficits(task=task, plan=plan, deficits=["D_tests", "D_sec", "D_perf"], max_repairs=4)

    # All evidence-buying nodes are present.
    node_ids = {n.node_id for n in new_plan.nodes}
    assert {"oracle_upgrade", "security_review", "benchmark"} <= node_ids

    # Finalize should depend on all inserted nodes (order doesn't matter).
    finalize_deps = set(new_plan.node_map()["finalize"].depends_on or [])
    assert {"oracle_upgrade", "security_review", "benchmark"} <= finalize_deps
    assert reasons

