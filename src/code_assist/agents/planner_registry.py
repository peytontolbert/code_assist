from __future__ import annotations

from dataclasses import dataclass
from importlib import metadata
from typing import Callable, Optional

from code_assist.agents.plan_base import PlanAgent
from code_assist.agents.hf_local_planner import HFLocalPlannerAgent
from code_assist.agents.openai_compat_planner import OpenAICompatPlannerAgent
from code_assist.agents.template_planner import TemplatePlannerAgent


PlannerFactory = Callable[[dict[str, str]], PlanAgent]


@dataclass(frozen=True)
class PlannerInfo:
    name: str
    source: str  # "builtin" | "plugin:<dist>"


class PlannerRegistry:
    """
    Registry for creating PlanAgents by name.

    Plugins can be discovered via entry points group: `code_assist.plan_agents`
    Each entry point must resolve to a PlannerFactory: (params: dict[str,str]) -> PlanAgent
    """

    ENTRYPOINT_GROUP = "code_assist.plan_agents"

    def __init__(self):
        self._factories: dict[str, PlannerFactory] = {}
        self._infos: dict[str, PlannerInfo] = {}
        self._load_builtins()
        self._load_plugins()

    def _load_builtins(self) -> None:
        self.register("openai_compat_planner", lambda params: OpenAICompatPlannerAgent.from_env_or_params(params), source="builtin")
        self.register("hf_local_planner", lambda params: HFLocalPlannerAgent.from_params(params), source="builtin")
        self.register("template_planner", lambda params: TemplatePlannerAgent.from_params(params), source="builtin")

    def _load_plugins(self) -> None:
        try:
            eps = metadata.entry_points()
            group = eps.select(group=self.ENTRYPOINT_GROUP)  # py3.10+
        except Exception:
            group = []
        for ep in group:
            try:
                factory = ep.load()
                if not callable(factory):
                    continue
                self.register(ep.name, factory, source=f"plugin:{ep.value}")
            except Exception:
                continue

    def register(self, name: str, factory: PlannerFactory, *, source: str = "builtin") -> None:
        self._factories[name] = factory
        self._infos[name] = PlannerInfo(name=name, source=source)

    def list(self) -> list[PlannerInfo]:
        return [self._infos[k] for k in sorted(self._infos)]

    def create(self, name: str, params: Optional[dict[str, str]] = None) -> PlanAgent:
        if name not in self._factories:
            known = ", ".join(sorted(self._factories))
            raise KeyError(f"Unknown planner {name!r}. Known: {known}")
        return self._factories[name](params or {})


