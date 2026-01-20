from __future__ import annotations

from pathlib import Path

from code_assist.agents.plan_base import GeneratedPlan, PlanAgent
from code_assist.orchestrator.models import PlanNode, TaskPlan


class MockPlannerAgent(PlanAgent):
    """
    Deterministic planner for tests/demos.

    Emits a simple 3-node plan:
    - retrieve (no-op verification; intended to be instant if user supplies a no-gates profile)
    - implement (runs the chosen verify profile)
    - finalize (runs the chosen verify profile; no patching expected)
    """

    name = "mock_planner"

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
        plan = TaskPlan(
            task_id=task_id,
            nodes=[
                PlanNode(
                    node_id="retrieve",
                    title="Gather context",
                    objective="Review failure signals and locate relevant code",
                    verify_profile="no_gates",
                    depends_on=[],
                    acceptance_criteria=["Context gathered; ready to implement."],
                ),
                PlanNode(
                    node_id="implement",
                    title="Implement fix",
                    objective=objective,
                    verify_profile=verify_profile,
                    depends_on=["retrieve"],
                    acceptance_criteria=["Verification gates pass for the target profile."],
                ),
                PlanNode(
                    node_id="finalize",
                    title="Finalize",
                    objective="Re-run verification and ensure clean state for promotion",
                    verify_profile=verify_profile,
                    depends_on=["implement"],
                    acceptance_criteria=["No remaining failing gates."],
                ),
            ],
            notes=["MockPlannerAgent deterministic 3-node plan."],
        )
        for n in plan.nodes:
            n.budget.max_repairs = max_repairs
        # Only "implement" should spend repair budget in practice, but keep it simple/deterministic.
        return GeneratedPlan(plan=plan)


