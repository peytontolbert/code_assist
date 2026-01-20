from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
from pathlib import Path

from code_assist.orchestrator.models import TaskPlan


@dataclass(frozen=True)
class GeneratedPlan:
    plan: TaskPlan


@dataclass(frozen=True)
class GeneratedPlanningSearch:
    patterns: list[str]


class PlanAgent(ABC):
    """
    Planner agents propose a multi-step TaskPlan (DAG).

    The orchestrator is responsible for validation, persistence, and execution.
    """

    name: str

    @abstractmethod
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
    ) -> GeneratedPlan: ...

    def propose_planning_search(
        self,
        *,
        task_id: str,
        repo_root: Path,
        objective: str,
        task_type: str,
        verify_profile: str,
        max_repairs: int,
        planning_context_pack_path: Path | None = None,
    ) -> GeneratedPlanningSearch:
        # Default: no search phase.
        return GeneratedPlanningSearch(patterns=[])


