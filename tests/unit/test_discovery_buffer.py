from __future__ import annotations

from code_assist.orchestrator.discovery_buffer import DiscoveryBuffer


def test_discovery_buffer_scores_prefer_higher_reward() -> None:
    buf = DiscoveryBuffer(task_id="T-0001", node_id=None, c=1.0)
    candidates = [
        {"proposal_key": "a", "judge_score": 0.8},
        {"proposal_key": "b", "judge_score": 0.2},
    ]
    buf.update_from_candidates(candidates)
    scores = buf.score_candidates(candidates)
    assert scores["a"] > scores["b"]


def test_discovery_buffer_visit_penalty() -> None:
    buf = DiscoveryBuffer(task_id="T-0001", node_id=None, c=1.0)
    candidates = [
        {"proposal_key": "a", "judge_score": 0.5},
        {"proposal_key": "b", "judge_score": 0.5},
    ]
    buf.update_from_candidates(candidates)
    scores0 = buf.score_candidates(candidates)
    buf.record_selected("a")
    scores1 = buf.score_candidates(candidates)
    assert scores1["a"] <= scores0["a"]


def test_discovery_buffer_updates_max_reward() -> None:
    buf = DiscoveryBuffer(task_id="T-0001", node_id=None, c=1.0)
    buf.record_outcome("x", 0.2)
    buf.record_outcome("x", 0.6)
    assert buf.states["x"].max_reward == 0.6
