from __future__ import annotations

import pytest
import subprocess
from pathlib import Path

from code_assist.orchestrator.orchestrator import Orchestrator


def _run(cmd: list[str], cwd: Path) -> None:
    subprocess.run(cmd, cwd=str(cwd), check=True, capture_output=True, text=True)


def _init_repo(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    _run(["git", "init", "-b", "main"], repo)
    _run(["git", "config", "user.email", "test@example.com"], repo)
    _run(["git", "config", "user.name", "Test User"], repo)
    (repo / "README.md").write_text("x\n", encoding="utf-8")
    _run(["git", "add", "-A"], repo)
    _run(["git", "commit", "-m", "init"], repo)


def test_parallel_planning_selects_candidate(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    orch = Orchestrator.for_repo(repo)
    orch.init_repo_state()

    # Force orchestrator down the parallel-planning path (skip template short-circuit).
    monkeypatch.setenv("CODE_ASSIST_TEMPLATE_PLANNER_ENABLED", "0")

    # Ensure profiles referenced by template plans exist.
    (repo / ".code_assist" / "profiles" / "no_gates.json").write_text('{"name":"no_gates","gates":[]}', encoding="utf-8")
    (repo / ".code_assist" / "profiles" / "default.json").write_text('{"name":"default","gates":[]}', encoding="utf-8")

    orch.config.planning_parallel.enabled = True
    orch.config.planning_parallel.planners = ["template_planner"]
    orch.config.planning_parallel.max_workers = 1

    t = orch.create_task(objective="Do something", task_type="bugfix")
    plan = orch.plan_task(task_id=t.task_id, planner="template_planner", verify_profile="default", max_repairs=1, overwrite=True)
    assert plan.task_id == t.task_id

    events = [e.type for e in orch.log]
    assert "PLAN_PARALLEL_CANDIDATE" in events
    assert "PLAN_PARALLEL_SELECTED" in events
