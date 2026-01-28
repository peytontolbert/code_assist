from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from code_assist.agents.plan_base import GeneratedPlan, PlanAgent
from code_assist.orchestrator.models import Task, TaskPlan
from code_assist.orchestrator.template_selector import build_template_plan


@dataclass(frozen=True)
class TemplatePlannerConfig:
    enabled: bool = True


class TemplatePlannerAgent(PlanAgent):
    """
    Deterministic CAAM planner: selects a plan template based on task_type + objective heuristics.

    This planner does not call any model; it is used as a reliable default and fallback.
    """

    name = "template_planner"

    def __init__(self, config: TemplatePlannerConfig | None = None):
        self.config = config or TemplatePlannerConfig()

    @classmethod
    def from_params(cls, params: dict[str, str]) -> "TemplatePlannerAgent":
        enabled_raw = str(params.get("enabled", "1") or "1").strip().lower()
        enabled = enabled_raw not in {"0", "false", "no", "off"}
        return cls(TemplatePlannerConfig(enabled=enabled))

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
        if not self.config.enabled:
            raise RuntimeError("template_planner disabled")
        task = Task(task_id=task_id, objective=objective, task_type=task_type)
        _sel, tpl = build_template_plan(task=task, verify_profile=verify_profile, max_repairs=max_repairs)
        plan = tpl.plan
        plan.task_id = task_id
        return GeneratedPlan(plan=plan)

