from __future__ import annotations

from pathlib import Path

import pytest

from code_assist.orchestrator.orchestrator import Orchestrator


pytestmark = pytest.mark.contract


def test_ensure_plan_default_is_three_node_dag(git_repo: Path) -> None:
    orch = Orchestrator.for_repo(git_repo, agent="mock")
    orch.init_repo_state()

    t = orch.create_task(objective="Do a thing", task_type="bugfix")
    plan = orch.ensure_plan(
        task_id=t.task_id,
        verify_profile="general_strict",
        max_repairs=2,
        agent="mock",
        agent_params={"x": "y"},
    )

    ids = [n.node_id for n in plan.nodes]
    assert ids == ["retrieve", "implement", "finalize"]

    retrieve = plan.node_map()["retrieve"]
    implement = plan.node_map()["implement"]
    finalize = plan.node_map()["finalize"]

    assert retrieve.verify_profile == "no_gates"
    assert implement.verify_profile == "general_strict"
    assert finalize.verify_profile == "general_strict"

    assert retrieve.depends_on == []
    assert implement.depends_on == ["retrieve"]
    assert finalize.depends_on == ["implement"]

    assert retrieve.acceptance_criteria
    assert implement.acceptance_criteria
    assert finalize.acceptance_criteria

    # Budgets are deterministic: retrieve/finalize do not repair; implement carries max_repairs.
    assert int(retrieve.budget.max_repairs) == 0
    assert int(implement.budget.max_repairs) == 2
    assert int(finalize.budget.max_repairs) == 0

    # Agent is only set for implement by default.
    assert retrieve.budget.agent is None
    assert implement.budget.agent == "mock"
    assert finalize.budget.agent is None



