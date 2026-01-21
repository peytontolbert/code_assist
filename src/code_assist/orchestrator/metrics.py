from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from typing import Any

from code_assist.orchestrator.event_log import SQLiteEventLog


@dataclass(frozen=True)
class TaskMetrics:
    task_id: str
    # Verification attempts (repair loops). For DAG nodes, we count node_repair attempts too.
    attempts: int
    # Gate durations aggregated by gate name.
    gate_durations_ms: dict[str, dict[str, int | float]]  # {gate: {count, total_ms, mean_ms}}
    # Outcome summary
    has_promoted: bool

    def model_dump(self) -> dict[str, Any]:
        return {
            "task_id": self.task_id,
            "attempts": self.attempts,
            "gate_durations_ms": self.gate_durations_ms,
            "has_promoted": self.has_promoted,
        }


def compute_task_metrics(*, log: SQLiteEventLog, task_id: str) -> TaskMetrics:
    """
    Best-effort metrics derived from the event log.
    """
    events = log.list_events(task_id)
    # Attempts is intended to reflect how many repair loop iterations happened.
    # For DAG tasks, attempts may occur in multiple independent node scopes.
    #
    # We track the max attempt number per scope (task-level repair vs per-node repair)
    # and then sum across scopes. This avoids double-counting multiple verification runs
    # within a single attempt (e.g., multiple profiles) while still reflecting multi-node work.
    attempts_by_scope: dict[str, int] = {}
    has_promoted = False

    gate_counts: dict[str, int] = defaultdict(int)
    gate_total_ms: dict[str, int] = defaultdict(int)

    for e in events:
        if e.type == "PROMOTED":
            has_promoted = True
        if e.type == "VERIFICATION_RUN":
            p = e.payload if isinstance(e.payload, dict) else {}
            kind = p.get("kind")
            if kind in {"repair", "node_repair"}:
                try:
                    a = int(p.get("attempt") or 0)
                except Exception:
                    a = 0
                scope = "task"
                if kind == "node_repair":
                    node_id = p.get("node_id")
                    scope = f"node:{node_id}" if isinstance(node_id, str) and node_id else "node:unknown"
                prev = int(attempts_by_scope.get(scope, 0))
                if a > prev:
                    attempts_by_scope[scope] = a
        if e.type == "GATE_RESULT":
            p = e.payload if isinstance(e.payload, dict) else {}
            gate = p.get("gate")
            dur = p.get("duration_ms")
            if isinstance(gate, str) and gate:
                try:
                    d = int(dur) if dur is not None else 0
                except Exception:
                    d = 0
                gate_counts[gate] += 1
                gate_total_ms[gate] += max(0, d)

    gate_durations_ms: dict[str, dict[str, int | float]] = {}
    for gate in sorted(gate_counts.keys()):
        c = int(gate_counts[gate])
        t = int(gate_total_ms[gate])
        gate_durations_ms[gate] = {
            "count": c,
            "total_ms": t,
            "mean_ms": (t / c) if c else 0.0,
        }

    return TaskMetrics(
        task_id=task_id,
        attempts=int(sum(int(v) for v in attempts_by_scope.values())),
        gate_durations_ms=gate_durations_ms,
        has_promoted=has_promoted,
    )


def compute_repo_metrics(*, log: SQLiteEventLog) -> dict[str, Any]:
    """
    Repo-level metrics from stored tasks and agent stats.
    """
    tasks = log.list_tasks()
    total = len(tasks)
    done = sum(1 for t in tasks if t.status == "DONE")
    failed = sum(1 for t in tasks if t.status == "FAILED")

    # Mean attempts across tasks (best-effort from VERIFICATION_RUN events).
    attempts: list[int] = []
    for t in tasks:
        m = compute_task_metrics(log=log, task_id=t.task_id)
        attempts.append(int(m.attempts))
    mean_attempts = (sum(attempts) / len(attempts)) if attempts else 0.0

    return {
        "tasks_total": total,
        "tasks_done": done,
        "tasks_failed": failed,
        "success_rate": (done / total) if total else 0.0,
        "mean_attempts": mean_attempts,
        "agent_stats": log.list_agent_stats(),
    }


