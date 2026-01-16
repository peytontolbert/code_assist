from __future__ import annotations

import pytest

from code_assist.agents.registry import AgentRegistry


def test_registry_lists_builtins() -> None:
    reg = AgentRegistry()
    names = [a.name for a in reg.list()]
    assert "mock" in names
    assert "openai_compat" in names


def test_registry_can_create_mock() -> None:
    reg = AgentRegistry()
    agent = reg.create("mock")
    assert agent.name == "mock"


def test_registry_unknown_agent_raises() -> None:
    reg = AgentRegistry()
    with pytest.raises(KeyError):
        reg.create("does_not_exist")


