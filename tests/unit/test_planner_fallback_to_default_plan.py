from __future__ import annotations

from pathlib import Path

from code_assist.agents.plan_base import GeneratedPlan, PlanAgent
from code_assist.orchestrator.models import PlanNode, TaskPlan
from code_assist.orchestrator.orchestrator import Orchestrator


class _BadPlanner(PlanAgent):
    name = "test_bad_planner"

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
        # Intentionally invalid: depends_on references nodes that do not exist.
        plan = TaskPlan(
            task_id=task_id,
            nodes=[
                PlanNode(
                    node_id="string",
                    title="x",
                    objective="y",
                    depends_on=["node_id", "..."],
                    verify_profile=verify_profile,
                    acceptance_criteria=["Done."],
                    budget={"max_repairs": 1, "candidates_per_attempt": 1, "agent": None, "agent_params": {}},
                )
            ],
            notes=["bad planner output"],
        )
        return GeneratedPlan(plan=plan)


def test_plan_task_falls_back_to_default_plan_when_planner_fails_plan_lint(git_repo: Path) -> None:
    repo = git_repo
    orch = Orchestrator.for_repo(repo)
    orch.init_repo_state()

    task = orch.create_task(objective="ensure docs are updated", task_type="chore")
    orch.planner_registry.register("test_bad_planner", lambda _params: _BadPlanner(), source="test")

    plan = orch.plan_task(
        task_id=task.task_id,
        planner="test_bad_planner",
        verify_profile="docs_strict",
        max_repairs=1,
        overwrite=True,
    )

    # Should have fallen back to the deterministic 3-node plan.
    assert [n.node_id for n in plan.nodes] == ["retrieve", "implement", "finalize"]
    assert any("Default deterministic 3-node plan" in (s or "") for s in (plan.notes or []))

    # And should emit a PLAN_FALLBACK event rather than blocking for human.
    events = orch.log.list_events(task.task_id)
    assert any(e.type == "PLAN_FALLBACK" for e in events)
    assert orch.log.get_task(task.task_id).status != "WAITING_HUMAN"


