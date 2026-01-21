from __future__ import annotations

from pathlib import Path

import pytest

from code_assist.orchestrator.event_log import SQLiteEventLog
from code_assist.orchestrator.metrics import compute_task_metrics
from code_assist.orchestrator.models import Event


pytestmark = pytest.mark.contract


def test_metrics_attempts_sum_scopes(tmp_path: Path) -> None:
    db = tmp_path / "db.sqlite3"
    log = SQLiteEventLog(db)
    log.ensure_schema()

    task_id = "T-0001"
    # Task-level repair attempts: max attempt=2
    log.append(Event(task_id=task_id, type="VERIFICATION_RUN", payload={"kind": "repair", "attempt": 1}))
    log.append(Event(task_id=task_id, type="VERIFICATION_RUN", payload={"kind": "repair", "attempt": 2}))
    # Node-level repair attempts: node A max=3, node B max=1
    log.append(Event(task_id=task_id, type="VERIFICATION_RUN", payload={"kind": "node_repair", "node_id": "A", "attempt": 1}))
    log.append(Event(task_id=task_id, type="VERIFICATION_RUN", payload={"kind": "node_repair", "node_id": "A", "attempt": 3}))
    log.append(Event(task_id=task_id, type="VERIFICATION_RUN", payload={"kind": "node_repair", "node_id": "B", "attempt": 1}))

    m = compute_task_metrics(log=log, task_id=task_id)
    assert m.attempts == 2 + 3 + 1


