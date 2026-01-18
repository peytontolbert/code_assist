from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class Cancelled(RuntimeError):
    task_id: str

    def __str__(self) -> str:  # pragma: no cover
        return f"Task cancelled: {self.task_id}"


def cancel_flag_path(*, state_dir: Path, task_id: str) -> Path:
    return state_dir / "cancel" / f"{task_id}.cancel"


def request_cancel(*, state_dir: Path, task_id: str) -> Path:
    p = cancel_flag_path(state_dir=state_dir, task_id=task_id)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text("1\n", encoding="utf-8")
    return p


def clear_cancel(*, state_dir: Path, task_id: str) -> None:
    p = cancel_flag_path(state_dir=state_dir, task_id=task_id)
    try:
        if p.exists():
            p.unlink()
    except Exception:
        pass


def is_cancelled(*, state_dir: Path, task_id: str) -> bool:
    p = cancel_flag_path(state_dir=state_dir, task_id=task_id)
    try:
        return p.exists()
    except Exception:
        return False


