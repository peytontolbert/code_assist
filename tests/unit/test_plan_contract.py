from __future__ import annotations

import pytest

from code_assist.orchestrator.plan_contract import parse_plan_nodes, parse_plan_policy


pytestmark = pytest.mark.unit


def test_parse_plan_policy_reads_json_block() -> None:
    contract = "\n".join(
        [
            "Some intro",
            "PLAN_POLICY:",
            "```json",
            '{"require_canonical_nodes": false, "max_nodes": 5}',
            "```",
            "",
        ]
    )
    policy = parse_plan_policy(contract)
    assert isinstance(policy, dict)
    assert policy.get("require_canonical_nodes") is False
    assert policy.get("max_nodes") == 5


def test_parse_plan_nodes_reads_json_blocks() -> None:
    contract = "\n".join(
        [
            "PLAN_NODE: retrieve",
            "```json",
            '{"title": "Retrieve", "objective": "Gather context"}',
            "```",
            "",
            "PLAN_NODE: implement",
            "```json",
            '{"title": "Implement", "objective": "Apply changes"}',
            "```",
            "",
        ]
    )
    nodes = parse_plan_nodes(contract)
    assert nodes == [
        ("retrieve", {"title": "Retrieve", "objective": "Gather context"}),
        ("implement", {"title": "Implement", "objective": "Apply changes"}),
    ]


def test_parse_plan_nodes_skips_invalid_blocks() -> None:
    contract = "\n".join(
        [
            "PLAN_NODE: bad",
            "```json",
            '{"title": "Bad",',
            "```",
            "",
            "PLAN_NODE: good",
            "```json",
            '{"title": "Good"}',
            "```",
        ]
    )
    nodes = parse_plan_nodes(contract)
    assert nodes == [("good", {"title": "Good"})]
