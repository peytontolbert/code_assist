from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
from pathlib import Path

from code_assist.orchestrator.models import TaskPlan


@dataclass(frozen=True)
class GeneratedPlan:
    plan: TaskPlan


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
    ) -> GeneratedPlan: ...


