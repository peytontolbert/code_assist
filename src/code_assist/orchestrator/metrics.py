"""
Metrics collection and monitoring.

This module implements Priority 4.2 (Metrics & Monitoring) from ARCHITECTURAL_IMPROVEMENTS.md.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass
class GateMetrics:
    """Metrics for a single gate execution."""
    gate_name: str
    duration_ms: float
    status: str  # "PASS", "FAIL", "SKIP"
    return_code: int | None = None
    error_message: str | None = None


@dataclass
class CandidateMetrics:
    """Metrics for a candidate evaluation."""
    proposal_key: str
    source: str
    voi_score: float | None = None
    outcome: str | None = None  # "PASS", "FAIL", "REJECTED"
    evaluation_duration_ms: float | None = None
    verification_duration_ms: float | None = None


class MetricsCollector:
    """
    Collect and expose system metrics.
    
    Currently logs to a simple in-memory store. Can be extended to export
    to Prometheus, StatsD, or other monitoring systems.
    """
    
    def __init__(self):
        self._gate_metrics: list[GateMetrics] = []
        self._candidate_metrics: list[CandidateMetrics] = []
        self._task_metrics: dict[str, dict[str, Any]] = {}
    
    def record_gate_execution(
        self,
        *,
        gate_name: str,
        duration_ms: float,
        status: str,
        return_code: int | None = None,
        error_message: str | None = None,
    ) -> None:
        """Record metrics for a gate execution."""
        metrics = GateMetrics(
            gate_name=gate_name,
            duration_ms=duration_ms,
            status=status,
            return_code=return_code,
            error_message=error_message,
        )
        self._gate_metrics.append(metrics)
    
    def record_candidate_evaluation(
        self,
        *,
        proposal_key: str,
        source: str,
        voi_score: float | None = None,
        outcome: str | None = None,
        evaluation_duration_ms: float | None = None,
        verification_duration_ms: float | None = None,
    ) -> None:
        """Record metrics for a candidate evaluation."""
        metrics = CandidateMetrics(
            proposal_key=proposal_key,
            source=source,
            voi_score=voi_score,
            outcome=outcome,
            evaluation_duration_ms=evaluation_duration_ms,
            verification_duration_ms=verification_duration_ms,
        )
        self._candidate_metrics.append(metrics)
    
    def get_gate_stats(self, gate_name: str | None = None) -> dict[str, Any]:
        """Get statistics for gate executions."""
        metrics = self._gate_metrics
        if gate_name:
            metrics = [m for m in metrics if m.gate_name == gate_name]
        
        if not metrics:
            return {"count": 0}
        
        durations = [m.duration_ms for m in metrics]
        statuses = [m.status for m in metrics]
        
        return {
            "count": len(metrics),
            "mean_duration_ms": sum(durations) / len(durations) if durations else 0.0,
            "min_duration_ms": min(durations) if durations else 0.0,
            "max_duration_ms": max(durations) if durations else 0.0,
            "pass_count": statuses.count("PASS"),
            "fail_count": statuses.count("FAIL"),
            "skip_count": statuses.count("SKIP"),
            "pass_rate": statuses.count("PASS") / len(statuses) if statuses else 0.0,
        }
    
    def get_candidate_stats(self, source: str | None = None) -> dict[str, Any]:
        """Get statistics for candidate evaluations."""
        metrics = self._candidate_metrics
        if source:
            metrics = [m for m in metrics if m.source == source]
        
        if not metrics:
            return {"count": 0}
        
        voi_scores = [m.voi_score for m in metrics if m.voi_score is not None]
        outcomes = [m.outcome for m in metrics if m.outcome is not None]
        
        return {
            "count": len(metrics),
            "mean_voi": sum(voi_scores) / len(voi_scores) if voi_scores else None,
            "pass_count": outcomes.count("PASS"),
            "fail_count": outcomes.count("FAIL"),
            "rejected_count": outcomes.count("REJECTED"),
            "pass_rate": outcomes.count("PASS") / len(outcomes) if outcomes else 0.0,
        }
    
    def clear(self) -> None:
        """Clear all collected metrics."""
        self._gate_metrics.clear()
        self._candidate_metrics.clear()
        self._task_metrics.clear()


# Global metrics collector instance
_global_collector: MetricsCollector | None = None


def get_metrics_collector() -> MetricsCollector:
    """Get the global metrics collector instance."""
    global _global_collector
    if _global_collector is None:
        _global_collector = MetricsCollector()
    return _global_collector


# Task and repo metrics computation (existing functionality)
from code_assist.orchestrator.event_log import SQLiteEventLog
from code_assist.orchestrator.models import BaseModel


class TaskMetrics(BaseModel):
    """Task-level metrics computed from event log."""
    task_id: str
    attempts: int
    gate_durations_ms: dict[str, dict[str, Any]]


def compute_task_metrics(*, log: SQLiteEventLog, task_id: str) -> TaskMetrics:
    """
    Compute lightweight metrics from the event log for a task.
    
    This is the existing metrics computation function (not the new MetricsCollector).
    """
    events = log.list_events(task_id=task_id)
    
    # Count attempts from VERIFICATION_RUN events (task + node scopes).
    task_attempt_max = 0
    node_attempt_max: dict[str, int] = {}
    for e in events:
        if e.type != "VERIFICATION_RUN":
            continue
        payload = e.payload if isinstance(e.payload, dict) else {}
        kind = str(payload.get("kind") or "")
        attempt = payload.get("attempt")
        try:
            attempt_i = int(attempt)
        except Exception:
            continue
        if kind == "repair":
            if attempt_i > task_attempt_max:
                task_attempt_max = attempt_i
        elif kind == "node_repair":
            node_id = str(payload.get("node_id") or "")
            if node_id:
                cur = int(node_attempt_max.get(node_id, 0))
                if attempt_i > cur:
                    node_attempt_max[node_id] = attempt_i

    attempts = int(task_attempt_max) + sum(int(v) for v in node_attempt_max.values())
    # Backward compatibility: if no VERIFICATION_RUN attempts were recorded, fall back to REPAIR_ATTEMPT_STARTED count.
    if attempts == 0:
        attempts = len([e for e in events if e.type == "REPAIR_ATTEMPT_STARTED"])
    
    # Aggregate gate durations
    gate_durations: dict[str, list[float]] = {}
    for event in events:
        if event.type == "GATE_RESULT":
            payload = event.payload if isinstance(event.payload, dict) else {}
            gate_name = str(payload.get("gate") or "")
            duration_ms = payload.get("duration_ms")
            if gate_name and duration_ms is not None:
                try:
                    duration = float(duration_ms)
                    if gate_name not in gate_durations:
                        gate_durations[gate_name] = []
                    gate_durations[gate_name].append(duration)
                except Exception:
                    pass
    
    # Compute aggregates
    gate_durations_ms: dict[str, dict[str, Any]] = {}
    for gate, durations in gate_durations.items():
        if durations:
            gate_durations_ms[gate] = {
                "mean_ms": sum(durations) / len(durations),
                "min_ms": min(durations),
                "max_ms": max(durations),
                "count": len(durations),
            }
    
    return TaskMetrics(
        task_id=task_id,
        attempts=attempts,
        gate_durations_ms=gate_durations_ms,
    )


def compute_repo_metrics(*, log: SQLiteEventLog) -> dict[str, Any]:
    """
    Compute repository-level metrics from the event log.
    """
    tasks = log.list_tasks()
    tasks_total = len(tasks)
    
    # Count successes and failures
    successes = len([t for t in tasks if t.status == "PASS"])
    failures = len([t for t in tasks if t.status == "FAIL"])
    success_rate = successes / tasks_total if tasks_total > 0 else 0.0
    
    # Agent stats
    agent_stats = log.list_agent_stats()
    
    return {
        "tasks_total": tasks_total,
        "successes": successes,
        "failures": failures,
        "success_rate": success_rate,
        "agent_stats": [s for s in agent_stats],
    }
