from __future__ import annotations

import json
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


def test_artifact_prune_compresses_setup_and_gate_logs(tmp_path: Path) -> None:
    artifacts = tmp_path / "artifacts"
    t = artifacts / "T-0001"
    (t / "gates").mkdir(parents=True, exist_ok=True)
    (t / "setup").mkdir(parents=True, exist_ok=True)
    (t / "gates" / "a.log").write_text("gate\n", encoding="utf-8")
    (t / "setup" / "b.log").write_text("setup\n", encoding="utf-8")

    res = prune_artifacts(artifacts_dir=artifacts, keep_last=1, max_age_days=None, compress_logs=True)
    assert res.tasks_seen == 1
    assert res.tasks_deleted == 0
    assert res.files_compressed == 2
    assert (t / "gates" / "a.log").exists() is False
    assert (t / "setup" / "b.log").exists() is False
    assert (t / "gates" / "a.log.gz").exists()
    assert (t / "setup" / "b.log.gz").exists()


def test_ci_export_artifacts_copies_task_dir(tmp_path: Path) -> None:
    artifacts = tmp_path / "artifacts"
    src = artifacts / "T-0001"
    src.mkdir(parents=True, exist_ok=True)
    (src / "verdict.json").write_text("{}", encoding="utf-8")
    out = tmp_path / "export"
    res = export_task_artifacts(artifacts_dir=artifacts, task_id="T-0001", export_dir=out)
    assert res.exported is True
    assert (out / "T-0001" / "verdict.json").exists()


def test_ci_export_artifacts_does_not_dereference_symlinks(tmp_path: Path) -> None:
    artifacts = tmp_path / "artifacts"
    src = artifacts / "T-0001"
    src.mkdir(parents=True, exist_ok=True)

    outside = tmp_path / "outside.txt"
    outside.write_text("secret\n", encoding="utf-8")
    link = src / "leak.txt"
    try:
        link.symlink_to(outside)
    except Exception:
        # If symlinks aren't supported, skip the assertion.
        return

    out = tmp_path / "export"
    _ = export_task_artifacts(artifacts_dir=artifacts, task_id="T-0001", export_dir=out)
    exported = out / "T-0001" / "leak.txt"
    assert exported.exists()
    assert exported.is_symlink()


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


def test_worker_queue_dequeue_skips_malformed_lines(tmp_path: Path) -> None:
    qpath = tmp_path / "queue.jsonl"
    qpath.write_text(
        "\n".join(
            [
                "{ this is not json }",
                json.dumps({"repo": "/tmp/repo", "task_id": "T-0002", "type": "task-run", "verify_profile": "default", "target_branch": "main", "max_repairs": 1}),
                "",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    q = FileWorkerQueue(qpath)
    got = q.dequeue()
    assert got is not None
    assert got.task_id == "T-0002"
    # queue consumed
    assert q.dequeue() is None


