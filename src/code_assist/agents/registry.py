from __future__ import annotations

from dataclasses import dataclass
from importlib import metadata
from typing import Callable, Optional

from code_assist.agents.base import WorkAgent
from code_assist.agents.mock import MockAgent
from code_assist.agents.hf_local import HFLocalAgent
from code_assist.agents.openai_compat import OpenAICompatAgent


AgentFactory = Callable[[dict[str, str]], WorkAgent]


@dataclass(frozen=True)
class AgentInfo:
    name: str
    source: str  # "builtin" | "plugin:<dist>"


class AgentRegistry:
    """
    Minimal registry for creating WorkAgents by name.

    - Built-ins are always available.
    - Plugins can be discovered via entry points group: `code_assist.work_agents`
      Each entry point must resolve to an AgentFactory: (params: dict[str,str]) -> WorkAgent
    """

    ENTRYPOINT_GROUP = "code_assist.work_agents"

    def __init__(self):
        self._factories: dict[str, AgentFactory] = {}
        self._infos: dict[str, AgentInfo] = {}
        self._load_builtins()
        self._load_plugins()

    def _load_builtins(self) -> None:
        self.register("mock", lambda _params: MockAgent(), source="builtin")
        self.register("openai_compat", lambda params: OpenAICompatAgent.from_env_or_params(params), source="builtin")
        self.register("hf_local", lambda params: HFLocalAgent.from_params(params), source="builtin")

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
                # Ignore broken plugins; orchestrator core must stay stable.
                continue

    def register(self, name: str, factory: AgentFactory, *, source: str = "builtin") -> None:
        self._factories[name] = factory
        self._infos[name] = AgentInfo(name=name, source=source)

    def list(self) -> list[AgentInfo]:
        return [self._infos[k] for k in sorted(self._infos)]

    def create(self, name: str, params: Optional[dict[str, str]] = None) -> WorkAgent:
        if name not in self._factories:
            known = ", ".join(sorted(self._factories))
            raise KeyError(f"Unknown agent {name!r}. Known: {known}")
        return self._factories[name](params or {})


