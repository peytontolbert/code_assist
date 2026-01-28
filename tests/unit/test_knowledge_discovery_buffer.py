from __future__ import annotations

from pathlib import Path

import pytest

from code_assist.orchestrator.knowledge import SQLiteKnowledgeStore


pytestmark = pytest.mark.unit


def test_knowledge_persists_and_loads_discovery_buffer(tmp_path: Path) -> None:
    db_path = tmp_path / "db.sqlite3"
    k = SQLiteKnowledgeStore(db_path)
    k.ensure_schema()

    buf = {
        "task_id": "T-0001",
        "node_id": None,
        "c": 1.25,
        "total_expansions": 3,
        "states": {
            "proposal-0001": {"max_reward": 0.7, "visits": 2, "last_reward": 0.7},
            "proposal-0002": {"max_reward": 0.2, "visits": 1, "last_reward": 0.1},
        },
    }
    k.save_discovery_buffer_dict(buf=buf)

    loaded = k.load_discovery_buffer_dict(task_id="T-0001", node_id=None)
    assert loaded is not None
    assert loaded["task_id"] == "T-0001"
    assert loaded["node_id"] is None
    assert loaded["c"] == pytest.approx(1.25)
    assert loaded["total_expansions"] == 3
    assert loaded["states"]["proposal-0001"]["visits"] == 2


def test_knowledge_load_discovery_buffer_missing_returns_none(tmp_path: Path) -> None:
    db_path = tmp_path / "db.sqlite3"
    k = SQLiteKnowledgeStore(db_path)
    k.ensure_schema()
    assert k.load_discovery_buffer_dict(task_id="T-missing", node_id=None) is None

