from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

from code_assist.orchestrator.event_log import SQLiteEventLog


@dataclass(frozen=True)
class TaskSummary:
    task_id: str
    # High-level outcomes
    verdict_status: str | None
    promoted: bool
    pr_ready: bool
    # What happened
    agents_called: list[str]
    agent_errors: list[dict[str, Any]]
    proposals_applied: list[str]
    files_changed: list[str]

    def model_dump(self) -> dict[str, Any]:
        return {
            "task_id": self.task_id,
            "verdict_status": self.verdict_status,
            "promoted": bool(self.promoted),
            "pr_ready": bool(self.pr_ready),
            "agents_called": list(self.agents_called),
            "agent_errors": list(self.agent_errors),
            "proposals_applied": list(self.proposals_applied),
            "files_changed": list(self.files_changed),
        }


def build_task_summary(*, log: SQLiteEventLog, task_id: str, verdict_status: str | None = None) -> TaskSummary:
    """
    Best-effort summary derived from the event log.

    This is intended for UX/auditing: "what happened" without requiring consumers to
    interpret the full event stream.
    """
    agents: list[str] = []
    agent_errors: list[dict[str, Any]] = []
    proposals_applied: list[str] = []
    files: list[str] = []
    promoted = False
    pr_ready = False

    seen_agents: set[str] = set()
    seen_props: set[str] = set()
    seen_files: set[str] = set()

    for e in log.list_events(task_id):
        p = e.payload if isinstance(e.payload, dict) else {}
        if e.type == "AGENT_CALLED":
            nm = p.get("agent")
            if isinstance(nm, str) and nm and nm not in seen_agents:
                seen_agents.add(nm)
                agents.append(nm)
        if e.type == "AGENT_ERROR":
            # Keep a small, structured record for UX.
            agent_errors.append(
                {
                    "agent": p.get("agent"),
                    "attempt": p.get("attempt"),
                    "candidate": p.get("candidate"),
                    "node_id": p.get("node_id"),
                    "error": p.get("error"),
                }
            )
        if e.type == "PROPOSAL_APPLIED":
            k = p.get("proposal_key")
            if isinstance(k, str) and k and k not in seen_props:
                seen_props.add(k)
                proposals_applied.append(k)
        if e.type == "PROPOSAL_ACCEPTED":
            changed = p.get("files_changed")
            if isinstance(changed, list):
                for f in changed:
                    if isinstance(f, str) and f and f not in seen_files:
                        seen_files.add(f)
                        files.append(f)
        if e.type == "PROMOTED":
            promoted = True
        if e.type == "PR_READY":
            pr_ready = True

    return TaskSummary(
        task_id=task_id,
        verdict_status=verdict_status,
        promoted=promoted,
        pr_ready=pr_ready,
        agents_called=agents,
        agent_errors=agent_errors,
        proposals_applied=proposals_applied,
        files_changed=files,
    )


