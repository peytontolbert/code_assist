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

    # With CAAM templates enabled by default, the orchestrator should select a deterministic template
    # and avoid relying on the failing planner.
    assert [n.node_id for n in plan.nodes] == ["retrieve", "implement", "finalize"]
    assert any("code_assist:template_plan" in (s or "") for s in (plan.notes or []))

    # And should emit a PLAN_TEMPLATE_PROPOSED event rather than blocking for human.
    events = orch.log.list_events(task.task_id)
    assert any(e.type == "PLAN_TEMPLATE_PROPOSED" for e in events)
    assert orch.log.get_task(task.task_id).status != "WAITING_HUMAN"


def test_plan_task_overrides_node_verify_profile_default_sentinel(git_repo: Path, monkeypatch) -> None:
    """
    Regression: planners frequently output verify_profile=\"default\" by copying schema examples.
    Orchestrator must treat that as a sentinel and replace it with the resolved profile.
    """
    repo = git_repo
    orch = Orchestrator.for_repo(repo)
    orch.init_repo_state()

    task = orch.create_task(objective="ensure docs are updated", task_type="chore")

    class _PlannerDefaultProfile(PlanAgent):
        name = "test_planner_default_profile"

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
                        title="r",
                        objective="r",
                        depends_on=[],
                        verify_profile="no_gates",
                        acceptance_criteria=["r"],
                        budget={"max_repairs": 0, "candidates_per_attempt": 1, "agent": None, "agent_params": {}},
                    ),
                    PlanNode(
                        node_id="implement",
                        title="i",
                        objective="i",
                        depends_on=["retrieve"],
                        verify_profile="default",
                        acceptance_criteria=["i"],
                        budget={"max_repairs": 1, "candidates_per_attempt": 1, "agent": None, "agent_params": {}},
                    ),
                ],
            )
            return GeneratedPlan(plan=plan)

    orch.planner_registry.register("test_planner_default_profile", lambda _params: _PlannerDefaultProfile(), source="test")
    # Disable template planner for this test so we exercise planner output handling.
    monkeypatch.setenv("CODE_ASSIST_TEMPLATE_PLANNER_ENABLED", "0")
    plan = orch.plan_task(
        task_id=task.task_id,
        planner="test_planner_default_profile",
        verify_profile="docs_strict",
        max_repairs=1,
        overwrite=True,
    )
    assert plan.node_map()["implement"].verify_profile == "docs_strict"


