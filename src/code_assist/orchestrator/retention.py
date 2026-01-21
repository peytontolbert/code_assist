from __future__ import annotations

import gzip
import shutil
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any


@dataclass(frozen=True)
class RetentionResult:
    tasks_seen: int
    tasks_deleted: int
    files_compressed: int

    def model_dump(self) -> dict[str, Any]:
        return {
            "tasks_seen": self.tasks_seen,
            "tasks_deleted": self.tasks_deleted,
            "files_compressed": self.files_compressed,
        }


def _is_task_dir(p: Path) -> bool:
    return p.is_dir() and p.name.startswith("T-")


def compress_gate_logs(*, artifacts_dir: Path, task_id: str) -> int:
    """
    Best-effort: gzip gate logs for a task, leaving .gz next to original and removing originals.
    Returns number of files compressed.
    """
    gates_dir = artifacts_dir / task_id / "gates"
    if not gates_dir.exists():
        return 0
    n = 0
    for log in gates_dir.glob("*.log"):
        gz = log.with_suffix(log.suffix + ".gz")
        try:
            with log.open("rb") as f_in, gzip.open(gz, "wb") as f_out:
                shutil.copyfileobj(f_in, f_out)
            log.unlink(missing_ok=True)
            n += 1
        except Exception:
            continue
    return n


def compress_setup_logs(*, artifacts_dir: Path, task_id: str) -> int:
    """
    Best-effort: gzip setup logs for a task, leaving .gz next to original and removing originals.
    Returns number of files compressed.
    """
    setup_dir = artifacts_dir / task_id / "setup"
    if not setup_dir.exists():
        return 0
    n = 0
    for log in setup_dir.glob("*.log"):
        gz = log.with_suffix(log.suffix + ".gz")
        try:
            with log.open("rb") as f_in, gzip.open(gz, "wb") as f_out:
                shutil.copyfileobj(f_in, f_out)
            log.unlink(missing_ok=True)
            n += 1
        except Exception:
            continue
    return n


def compress_task_logs(*, artifacts_dir: Path, task_id: str) -> int:
    """
    Best-effort: compress both setup + gate logs.
    """
    return int(compress_setup_logs(artifacts_dir=artifacts_dir, task_id=task_id)) + int(
        compress_gate_logs(artifacts_dir=artifacts_dir, task_id=task_id)
    )


def prune_artifacts(
    *,
    artifacts_dir: Path,
    keep_last: int = 25,
    max_age_days: int | None = None,
    compress_logs: bool = True,
) -> RetentionResult:
    """
    Rotate artifacts by keeping the most recent N task dirs (by mtime), optionally also removing
    older-than max_age_days. Optionally compress gate logs for kept tasks.
    """
    if not artifacts_dir.exists():
        return RetentionResult(tasks_seen=0, tasks_deleted=0, files_compressed=0)

    task_dirs = [p for p in artifacts_dir.iterdir() if _is_task_dir(p)]
    task_dirs.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    tasks_seen = len(task_dirs)

    cutoff_ts = None
    if max_age_days is not None:
        cutoff_ts = time.time() - (float(max_age_days) * 86400.0)

    keep: list[Path] = task_dirs[: max(0, int(keep_last))]
    delete: list[Path] = []
    for p in task_dirs[max(0, int(keep_last)) :]:
        delete.append(p)
    if cutoff_ts is not None:
        for p in task_dirs:
            try:
                if p.stat().st_mtime < cutoff_ts and p not in delete:
                    delete.append(p)
            except Exception:
                continue

    tasks_deleted = 0
    for p in delete:
        try:
            shutil.rmtree(p)
            tasks_deleted += 1
        except Exception:
            continue

    files_compressed = 0
    if compress_logs:
        for p in keep:
            # Compress both setup + gate logs for kept tasks.
            files_compressed += compress_task_logs(artifacts_dir=artifacts_dir, task_id=p.name)

    return RetentionResult(tasks_seen=tasks_seen, tasks_deleted=tasks_deleted, files_compressed=files_compressed)


