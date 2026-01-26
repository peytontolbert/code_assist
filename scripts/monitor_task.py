#!/usr/bin/env python3
"""Monitor a task until completion and show detailed results."""

import json
import sys
import time
from pathlib import Path

from code_assist.orchestrator.orchestrator import Orchestrator
from code_assist.orchestrator.summary import build_task_summary


def monitor_task(repo: Path, task_id: str, poll_interval: float = 3.0) -> None:
    """Monitor task and show detailed results."""
    orch = Orchestrator.for_repo(repo)
    orch.init_repo_state()
    
    terminal_statuses = {"DONE", "FAILED", "CANCELLED", "WAITING_HUMAN"}
    
    print(f"Monitoring task {task_id}...")
    print("=" * 60)
    
    while True:
        task = orch.log.get_task(task_id)
        if task is None:
            print(f"Task {task_id} not found")
            return
        
        status = task.status
        print(f"Status: {status}")
        
        if status in terminal_statuses:
            print("\n" + "=" * 60)
            print("TASK COMPLETED")
            print("=" * 60)
            
            # Get verdict
            verdict_path = orch.paths.artifacts_dir / task_id / "verdict.json"
            if verdict_path.exists():
                verdict_data = json.loads(verdict_path.read_text(encoding="utf-8"))
                print(f"\nVerdict: {verdict_data.get('status', 'UNKNOWN')}")
                if verdict_data.get('primary_error'):
                    print(f"Primary Error: {verdict_data['primary_error']}")
            
            # Get summary
            summary = build_task_summary(log=orch.log, task_id=task_id, verdict_status=verdict_data.get('status') if verdict_path.exists() else None)
            
            print(f"\nTask Summary:")
            print(f"  Agents called: {summary.agents_called}")
            print(f"  Proposals applied: {summary.proposals_applied}")
            print(f"  Files changed: {summary.files_changed}")
            print(f"  Promoted: {summary.promoted}")
            print(f"  PR ready: {summary.pr_ready}")
            
            if summary.agent_errors:
                print(f"\n  Agent Errors ({len(summary.agent_errors)}):")
                for err in summary.agent_errors:
                    print(f"    - {err.get('agent')} (attempt {err.get('attempt')}): {err.get('error', '')[:200]}")
            
            # Get key events
            events = orch.log.list_events(task_id=task_id)
            key_events = [e for e in events if e.type in [
                "TASK_CREATED", "AUTO_PLAN_SKIPPED", "AUTO_PLAN_FALLBACK", "AUTO_PLAN_USED",
                "TASK_PLANNED", "NODE_STARTED", "NODE_FAILED", "NODE_DONE",
                "AGENT_CALLED", "AGENT_ERROR", "PROPOSAL_APPLIED", "PROPOSAL_REJECTED",
                "VERDICT", "PROMOTED", "PR_READY"
            ]]
            
            print(f"\nKey Events ({len(key_events)}):")
            for event in key_events:
                payload_str = json.dumps(event.payload, indent=2)[:200]
                print(f"  [{event.ts}] {event.type}")
                if payload_str and payload_str != "{}":
                    print(f"    {payload_str}")
            
            return
        
        time.sleep(poll_interval)


if __name__ == "__main__":
    if len(sys.argv) < 3:
        print("Usage: python scripts/monitor_task.py <repo> <task_id>")
        sys.exit(1)
    
    repo = Path(sys.argv[1])
    task_id = sys.argv[2]
    monitor_task(repo, task_id)
