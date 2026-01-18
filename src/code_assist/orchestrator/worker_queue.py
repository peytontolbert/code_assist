from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal


WorkType = Literal["task-run", "task-run-dag"]


@dataclass(frozen=True)
class WorkItem:
    repo: str
    task_id: str
    type: WorkType = "task-run"
    verify_profile: str = "default"
    target_branch: str = "main"
    max_repairs: int = 5
    agent: str | None = None
    act_on_pass: bool = False

    def model_dump(self) -> dict[str, Any]:
        return {
            "repo": self.repo,
            "task_id": self.task_id,
            "type": self.type,
            "verify_profile": self.verify_profile,
            "target_branch": self.target_branch,
            "max_repairs": self.max_repairs,
            "agent": self.agent,
            "act_on_pass": bool(self.act_on_pass),
        }

    @classmethod
    def model_validate(cls, obj: dict[str, Any]) -> "WorkItem":
        return cls(
            repo=str(obj["repo"]),
            task_id=str(obj["task_id"]),
            type=str(obj.get("type") or "task-run"),  # type: ignore[arg-type]
            verify_profile=str(obj.get("verify_profile") or "default"),
            target_branch=str(obj.get("target_branch") or "main"),
            max_repairs=int(obj.get("max_repairs") or 5),
            agent=(str(obj["agent"]) if obj.get("agent") is not None else None),
            act_on_pass=bool(obj.get("act_on_pass") or False),
        )


class FileWorkerQueue:
    """
    Minimal local worker queue abstraction (file-backed JSONL).
    Remote runners can implement the same interface later.
    """

    def __init__(self, path: Path):
        self.path = path
        self.path.parent.mkdir(parents=True, exist_ok=True)

    def enqueue(self, item: WorkItem) -> None:
        with self.path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(item.model_dump(), ensure_ascii=False) + "\n")

    def dequeue(self) -> WorkItem | None:
        if not self.path.exists():
            return None
        lines = [ln for ln in self.path.read_text(encoding="utf-8").splitlines() if ln.strip()]
        if not lines:
            return None
        first = json.loads(lines[0])
        rest = lines[1:]
        self.path.write_text("\n".join(rest) + ("\n" if rest else ""), encoding="utf-8")
        if not isinstance(first, dict):
            return None
        return WorkItem.model_validate(first)


