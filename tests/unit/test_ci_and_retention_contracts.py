from __future__ import annotations

from pathlib import Path

import pytest

from code_assist.orchestrator.ci import export_task_artifacts
from code_assist.orchestrator.retention import prune_artifacts
from code_assist.orchestrator.worker_queue import FileWorkerQueue, WorkItem


pytestmark = pytest.mark.contract


def test_artifact_prune_deletes_old_task_dirs(tmp_path: Path) -> None:
    artifacts = tmp_path / "artifacts"
    (artifacts / "T-0001").mkdir(parents=True, exist_ok=True)
    (artifacts / "T-0002").mkdir(parents=True, exist_ok=True)
    (artifacts / "T-0003").mkdir(parents=True, exist_ok=True)
    # Touch mtimes so ordering is stable: 1 oldest -> 3 newest
    (artifacts / "T-0001").touch()
    (artifacts / "T-0002").touch()
    (artifacts / "T-0003").touch()

    res = prune_artifacts(artifacts_dir=artifacts, keep_last=2, max_age_days=None, compress_logs=False)
    assert res.tasks_seen == 3
    assert res.tasks_deleted == 1
    assert (artifacts / "T-0001").exists() is False
    assert (artifacts / "T-0002").exists()
    assert (artifacts / "T-0003").exists()


def test_ci_export_artifacts_copies_task_dir(tmp_path: Path) -> None:
    artifacts = tmp_path / "artifacts"
    src = artifacts / "T-0001"
    src.mkdir(parents=True, exist_ok=True)
    (src / "verdict.json").write_text("{}", encoding="utf-8")
    out = tmp_path / "export"
    res = export_task_artifacts(artifacts_dir=artifacts, task_id="T-0001", export_dir=out)
    assert res.exported is True
    assert (out / "T-0001" / "verdict.json").exists()


def test_worker_queue_enqueue_dequeue(tmp_path: Path) -> None:
    qpath = tmp_path / "queue.jsonl"
    q = FileWorkerQueue(qpath)
    item = WorkItem(
        repo="/tmp/repo",
        task_id="T-0001",
        type="task-run",
        verify_profile="default",
        target_branch="main",
        max_repairs=1,
        agent=None,
    )
    q.enqueue(item)
    got = q.dequeue()
    assert got is not None
    assert got.task_id == "T-0001"
    assert q.dequeue() is None


