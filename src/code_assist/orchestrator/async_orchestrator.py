"""
Async wrapper for concurrent task execution.

This module implements Priority 3.1 (Concurrent Task Execution) from ARCHITECTURAL_IMPROVEMENTS.md.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

from code_assist.orchestrator.models import Verdict
from code_assist.orchestrator.orchestrator import Orchestrator


class ConcurrentOrchestrator:
    """
    Orchestrator that can run multiple tasks concurrently.
    
    Wraps the synchronous Orchestrator with async support.
    """
    
    def __init__(self, orchestrator: Orchestrator, max_concurrent: int = 4):
        self.orchestrator = orchestrator
        self.max_concurrent = max_concurrent
        self.semaphore = asyncio.Semaphore(max_concurrent)
    
    async def run_task_async(
        self,
        *,
        task_id: str,
        verify_profile: str = "default",
        target_branch: str = "main",
        max_repairs: int = 5,
        agent: str | None = None,
        agent_params: dict[str, str] | None = None,
        act_on_pass: bool = False,
        export_artifacts_dir: Path | None = None,
        promote_mode: str = "pr",
    ) -> Verdict:
        """
        Run a task asynchronously with concurrency control.
        """
        async with self.semaphore:
            # Run task in executor to avoid blocking
            loop = asyncio.get_event_loop()
            return await loop.run_in_executor(
                None,
                lambda: self.orchestrator.run_task(
                    task_id=task_id,
                    verify_profile=verify_profile,
                    target_branch=target_branch,
                    max_repairs=max_repairs,
                    agent=agent,
                    agent_params=agent_params,
                    act_on_pass=act_on_pass,
                    export_artifacts_dir=export_artifacts_dir,
                    promote_mode=promote_mode,
                ),
            )
    
    async def run_task_dag_async(
        self,
        *,
        task_id: str,
        verify_profile: str = "default",
        target_branch: str = "main",
        max_repairs: int = 5,
        agent: str | None = None,
        agent_params: dict[str, str] | None = None,
        act_on_pass: bool = False,
        export_artifacts_dir: Path | None = None,
        promote_mode: str = "pr",
        auto_plan: bool = True,
        planner: str | None = None,
        planner_params: dict[str, str] | None = None,
    ) -> Verdict:
        """
        Run a task DAG asynchronously with concurrency control.
        """
        async with self.semaphore:
            loop = asyncio.get_event_loop()
            return await loop.run_in_executor(
                None,
                lambda: self.orchestrator.run_task_dag(
                    task_id=task_id,
                    verify_profile=verify_profile,
                    target_branch=target_branch,
                    max_repairs=max_repairs,
                    agent=agent,
                    agent_params=agent_params,
                    act_on_pass=act_on_pass,
                    export_artifacts_dir=export_artifacts_dir,
                    promote_mode=promote_mode,
                    auto_plan=auto_plan,
                    planner=planner,
                    planner_params=planner_params,
                ),
            )
    
    async def run_multiple_tasks(
        self,
        *,
        tasks: list[dict[str, Any]],
    ) -> list[Verdict]:
        """
        Run multiple tasks concurrently.
        
        Args:
            tasks: List of task configurations (dict with task_id and other params)
        
        Returns:
            List of verdicts in the same order as tasks
        """
        async def run_one(task_config: dict[str, Any]) -> Verdict:
            task_id = task_config.pop("task_id")
            return await self.run_task_dag_async(task_id=task_id, **task_config)
        
        return await asyncio.gather(*[run_one(t.copy()) for t in tasks])
