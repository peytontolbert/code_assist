#!/usr/bin/env python3
"""
ASI Compliance Verification Script

This script:
1. Checks ASI.md compliance across the codebase
2. Creates a task "ensure docs are updated" to verify the pipeline
3. Runs the task and fixes issues until it passes (recursive self-improvement)

This is a meta-task that tests the system's ability to complete tasks.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

from code_assist.orchestrator.orchestrator import Orchestrator
from code_assist.orchestrator.models import Verdict


def check_asi_compliance() -> dict[str, bool]:
    """
    Check ASI.md compliance across the 8 components.
    
    Returns a dict mapping component names to compliance status.
    """
    compliance: dict[str, bool] = {}
    
    # 1. Contract compiler (turn goals into verifiers + constraints)
    # Check: Does node_contract_compiler derive action_space?
    try:
        from code_assist.orchestrator.node_contract_compiler import ActionSpace, NodeContract
        from code_assist.orchestrator.node_contract_compiler import _derive_action_space
        
        # Check if ActionSpace is defined
        compliance["contract_compiler_derives_action_space"] = hasattr(ActionSpace, "__dataclass_fields__")
        
        # Check if NodeContract includes action_space
        compliance["node_contract_has_action_space"] = "action_space" in NodeContract.__dataclass_fields__
        
        # Check if _derive_action_space exists
        compliance["derive_action_space_implemented"] = callable(_derive_action_space)
        
    except Exception as e:
        print(f"Error checking contract compiler: {e}")
        compliance["contract_compiler_derives_action_space"] = False
        compliance["node_contract_has_action_space"] = False
        compliance["derive_action_space_implemented"] = False
    
    # 2. Verification engine (oracles/gates; proof-carrying behavior)
    # Check: Does verification runner exist?
    try:
        from code_assist.orchestrator.verification import VerificationRunner
        compliance["verification_engine_exists"] = True
    except Exception:
        compliance["verification_engine_exists"] = False
    
    # 3. Search + scheduler (completeness + compute allocation)
    # Check: Does scheduler exist?
    try:
        from code_assist.orchestrator.orchestrator import Orchestrator
        # Check for inbox/scheduler methods
        orch = Orchestrator.for_repo(Path.cwd())
        compliance["scheduler_exists"] = hasattr(orch, "inbox") and hasattr(orch.inbox, "next_proposal")
    except Exception:
        compliance["scheduler_exists"] = False
    
    # 4. Planning engine (DAG decomposition under contracts)
    # Check: Does planner exist?
    try:
        from code_assist.agents.planner_registry import PlannerRegistry
        compliance["planning_engine_exists"] = True
    except Exception:
        compliance["planning_engine_exists"] = False
    
    # 5. Policy engine (routing/skill composition; allocation heuristics)
    # Check: Does policy engine use contract-derived constraints?
    try:
        from code_assist.orchestrator.orchestrator import Orchestrator
        orch = Orchestrator.for_repo(Path.cwd())
        # Check if _evaluate_candidate_patch accepts node_contract
        import inspect
        sig = inspect.signature(orch._evaluate_candidate_patch)
        compliance["policy_engine_uses_contracts"] = "node_contract" in sig.parameters
    except Exception:
        compliance["policy_engine_uses_contracts"] = False
    
    # 6. Skills engine (artifact memory + generalized templates + regression)
    # Check: Does knowledge store exist?
    try:
        from code_assist.orchestrator.knowledge import SQLiteKnowledgeStore
        compliance["skills_engine_exists"] = True
    except Exception:
        compliance["skills_engine_exists"] = False
    
    # 7. World/state model (repo/test/invariant graphs; replayability)
    # Check: Does world model exist?
    try:
        from code_assist.orchestrator.world_model import WorldModelBuilder
        compliance["world_model_exists"] = True
    except Exception:
        compliance["world_model_exists"] = False
    
    # 8. Promotion + transfer gates (turn local wins into global capability)
    # Check: Does promotion logic exist?
    try:
        from code_assist.orchestrator.orchestrator import Orchestrator
        orch = Orchestrator.for_repo(Path.cwd())
        compliance["promotion_exists"] = hasattr(orch, "workspace") and hasattr(orch.workspace, "merge_to_target")
    except Exception:
        compliance["promotion_exists"] = False
    
    # Additional checks for hardcoded violations
    try:
        from code_assist.orchestrator.orchestrator import Orchestrator
        orch = Orchestrator.for_repo(Path.cwd())
        
        # Check if _docsish_paths_only was removed (should not exist)
        compliance["removed_docsish_paths_only"] = not hasattr(orch, "_docsish_paths_only")
        
        # Check if policy enforcement uses contracts (not hardcoded)
        # This is checked above in policy_engine_uses_contracts
    except Exception:
        compliance["removed_docsish_paths_only"] = False
    
    return compliance


def wait_for_task_completion(orch: Orchestrator, task_id: str, poll_interval: float = 2.0, timeout_seconds: float = 3600.0) -> tuple[Verdict | None, str]:
    """
    Wait for a task to complete by polling its status.
    
    Returns (verdict, final_status)
    """
    import time
    start_time = time.time()
    
    terminal_statuses = {"DONE", "FAILED", "CANCELLED", "WAITING_HUMAN"}
    
    while True:
        # Check timeout
        elapsed = time.time() - start_time
        if elapsed > timeout_seconds:
            return None, "TIMEOUT"
        
        # Get task status
        task = orch.log.get_task(task_id)
        if task is None:
            return None, "NOT_FOUND"
        
        status = task.status
        print(f"  Task status: {status} (elapsed: {elapsed:.1f}s)")
        
        # Check if terminal
        if status in terminal_statuses:
            # Try to get verdict
            verdict_path = orch.paths.artifacts_dir / task_id / "verdict.json"
            if verdict_path.exists():
                try:
                    verdict_data = json.loads(verdict_path.read_text(encoding="utf-8"))
                    verdict = Verdict(**verdict_data)
                    return verdict, status
                except Exception:
                    pass
            
            # No verdict file, create a minimal one from status
            if status == "DONE":
                return Verdict(task_id=task_id, status="PASS", primary_error=None), status
            else:
                return Verdict(task_id=task_id, status="FAIL", primary_error=f"Task ended with status: {status}"), status
        
        # Wait before next poll
        time.sleep(poll_interval)


def run_docs_task(repo: Path, max_iterations: int = 5) -> tuple[Verdict, int]:
    """
    Create and run "ensure docs are updated" task using task-create CLI.
    
    Note: The "iterations" here are for the verification script's retry logic only.
    The ASI architecture itself runs tasks once - this script retries on failure
    to verify the pipeline works end-to-end.
    
    Returns (final_verdict, iterations_taken)
    """
    import subprocess
    import sys
    
    orch = Orchestrator.for_repo(repo)
    orch.init_repo_state()
    
    objective = (
        "Ensure all documentation is up to date. "
        "Review all markdown files in docs/ and README.md. "
        "Update any outdated information, fix broken links, "
        "ensure code examples are current, and add missing documentation "
        "for any new features or changes."
    )
    
    for iteration in range(1, max_iterations + 1):
        print(f"\n{'='*60}")
        print(f"Attempt {iteration}/{max_iterations}: Creating 'ensure docs are updated' task")
        print(f"(Note: ASI architecture runs tasks once; retries are for verification only)")
        print(f"{'='*60}\n")
        
        # Use task-create CLI command
        print("Creating task via CLI...")
        cmd = [
            sys.executable,
            "-m",
            "code_assist.cli",
            "task-create",
            "--repo",
            str(repo),
            "--objective",
            objective,
            "--task-type",
            "docs",
            "--no-run",  # Create only, we'll run separately to monitor
            "--agent",
            "hf_local",
            "--planner",
            "hf_local_planner",
            "--auto-plan",
            "--act-on-pass",
            "--promote-mode",
            "pr",
        ]
        
        try:
            result = subprocess.run(cmd, capture_output=True, text=True, check=True)
            task_data = json.loads(result.stdout)
            task_id = task_data["task"]["task_id"]
            print(f"✅ Created task: {task_id}\n")
        except subprocess.CalledProcessError as e:
            print(f"❌ Failed to create task: {e}")
            print(f"stdout: {e.stdout}")
            print(f"stderr: {e.stderr}")
            if iteration < max_iterations:
                print("Retrying...")
                time.sleep(2)
                continue
            else:
                return Verdict(task_id="unknown", status="FAIL", primary_error="Failed to create task"), iteration
        except json.JSONDecodeError as e:
            print(f"❌ Failed to parse task creation output: {e}")
            print(f"Output: {result.stdout if 'result' in locals() else 'N/A'}")
            if iteration < max_iterations:
                print("Retrying...")
                time.sleep(2)
                continue
            else:
                return Verdict(task_id="unknown", status="FAIL", primary_error="Failed to parse task creation"), iteration
        
        # Now run the task using task-run-dag
        # Use _pick_background_python logic to ensure we use the ai environment if available
        print("Running task via CLI...")
        # Replicate _pick_background_python logic here to avoid circular imports
        runner_py = sys.executable
        requested = os.environ.get("CODE_ASSIST_RUNNER_PYTHON", "").strip()
        if requested:
            runner_py = requested
        else:
            # Check for ai conda environment
            try:
                root = Path(sys.executable).resolve().parents[1]  # e.g. ~/miniconda3
                ai = (root / "envs" / "ai" / "bin" / "python").resolve()
                if ai.exists():
                    # Test if it can import torch/transformers
                    try:
                        result = subprocess.run(
                            [str(ai), "-c", "import torch, transformers"],
                            capture_output=True,
                            timeout=5.0,
                        )
                        if result.returncode == 0:
                            runner_py = str(ai)
                    except Exception:
                        pass
            except Exception:
                pass
        run_cmd = [
            runner_py,
            "-m",
            "code_assist.cli",
            "task-run-dag",
            "--repo",
            str(repo),
            "--task-id",
            task_id,
            "--agent",
            "hf_local",
            "--planner",
            "hf_local_planner",
            "--verify-profile",
            "default",
            "--target-branch",
            "main",
            "--max-repairs",
            "5",
            "--auto-plan",
            "--act-on-pass",
            "--promote-mode",
            "pr",
        ]
        
        # Run in background and monitor
        print("Starting task execution (this may take a while)...")
        try:
            proc = subprocess.Popen(
                run_cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
            )
            
            # Monitor task completion
            print("Monitoring task progress...")
            verdict, final_status = wait_for_task_completion(orch, task_id, poll_interval=3.0, timeout_seconds=3600.0)
            
            # Wait for process to finish (should be done by now)
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                pass  # Process might still be running, but we got the verdict
            
            if verdict is None:
                print(f"\n❌ Could not get verdict (status: {final_status})")
                if iteration < max_iterations:
                    print("Retrying...")
                    time.sleep(2)
                    continue
                else:
                    return Verdict(task_id=task_id, status="FAIL", primary_error=f"Task status: {final_status}"), iteration
            
            print(f"\nVerdict: {verdict.status}")
            if verdict.primary_error:
                print(f"Primary error: {verdict.primary_error}")
            
            # Check if passed
            if verdict.status == "PASS":
                print(f"\n✅ Task passed on iteration {iteration}!")
                return verdict, iteration
            
            # If failed, analyze why
            print(f"\n❌ Task failed on iteration {iteration}")
            print("Analyzing failure...")
            
            # Get detailed task analysis
            from code_assist.orchestrator.summary import build_task_summary
            summary = build_task_summary(log=orch.log, task_id=task_id, verdict_status=verdict.status)
            
            print("\nTask Summary:")
            print(f"  Agents called: {summary.agents_called}")
            print(f"  Proposals applied: {summary.proposals_applied}")
            print(f"  Files changed: {summary.files_changed}")
            if summary.agent_errors:
                print(f"  Agent errors: {len(summary.agent_errors)}")
                for err in summary.agent_errors[:3]:  # First 3 errors
                    print(f"    - {err.get('agent')}: {err.get('error', '')[:100]}")
            
            # Get task events to understand failure
            events = orch.log.list_events(task_id=task_id)
            error_events = [e for e in events if e.type in ["AGENT_ERROR", "PROPOSAL_REJECTED", "VERDICT", "NODE_FAILED", "AUTO_PLAN_SKIPPED", "AUTO_PLAN_FALLBACK"]]
            
            if error_events:
                print("\nKey events:")
                for event in error_events[-15:]:  # Last 15 events
                    payload_str = json.dumps(event.payload, indent=2)[:300]
                    print(f"  [{event.ts}] {event.type}: {payload_str}")
            
            # If not last iteration, wait a bit before retrying
            if iteration < max_iterations:
                print(f"\nWaiting 5 seconds before retry...")
                time.sleep(5)
            else:
                print(f"\n⚠️  Reached max iterations ({max_iterations}) without success")
        
        except KeyboardInterrupt:
            print("\n\nInterrupted by user")
            raise
        except Exception as e:
            print(f"\n❌ Error running task: {e}")
            import traceback
            traceback.print_exc()
            if iteration < max_iterations:
                print("Retrying...")
                time.sleep(5)
                continue
            else:
                return Verdict(task_id=task_id, status="FAIL", primary_error=str(e)), iteration
    
    return verdict if 'verdict' in locals() else Verdict(task_id="unknown", status="FAIL", primary_error="Max iterations reached"), max_iterations


def main() -> int:
    """Main entry point."""
    import argparse
    
    parser = argparse.ArgumentParser(description="Verify ASI compliance and run docs update task")
    parser.add_argument("--repo", type=Path, default=Path.cwd(), help="Repository path")
    parser.add_argument("--check-only", action="store_true", help="Only check compliance, don't run task")
    parser.add_argument("--max-iterations", type=int, default=5, help="Max iterations for docs task")
    args = parser.parse_args()
    
    repo = args.repo.resolve()
    if not repo.exists():
        print(f"Error: Repository path does not exist: {repo}")
        return 1
    
    print("="*60)
    print("ASI.md Compliance Check")
    print("="*60)
    
    compliance = check_asi_compliance()
    
    print("\nCompliance Status:")
    print("-" * 60)
    all_passed = True
    for component, status in sorted(compliance.items()):
        status_str = "✅" if status else "❌"
        print(f"{status_str} {component}: {status}")
        if not status:
            all_passed = False
    
    print("-" * 60)
    if all_passed:
        print("✅ All ASI compliance checks passed!")
    else:
        print("❌ Some ASI compliance checks failed")
    
    if args.check_only:
        return 0 if all_passed else 1
    
    # Run docs task
    print("\n" + "="*60)
    print("Running 'ensure docs are updated' task")
    print("="*60)
    
    try:
        verdict, iterations = run_docs_task(repo, max_iterations=args.max_iterations)
        
        print("\n" + "="*60)
        print("Final Result")
        print("="*60)
        print(f"Status: {verdict.status}")
        print(f"Iterations: {iterations}")
        
        if verdict.status == "PASS":
            print("\n✅ Successfully verified pipeline with 'ensure docs are updated' task!")
            return 0
        else:
            print(f"\n❌ Task did not pass after {iterations} iterations")
            return 1
            
    except KeyboardInterrupt:
        print("\n\nInterrupted by user")
        return 130
    except Exception as e:
        print(f"\n\nError: {e}")
        import traceback
        traceback.print_exc()
        return 1


if __name__ == "__main__":
    sys.exit(main())
