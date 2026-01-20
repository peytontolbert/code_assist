from __future__ import annotations

import json
import subprocess
from dataclasses import dataclass
from pathlib import Path

from code_assist.agents.plan_base import GeneratedPlan, GeneratedPlanningSearch, PlanAgent
from code_assist.orchestrator.models import PlanNode, TaskPlan
from code_assist.orchestrator.orchestrator import Orchestrator


def _run(cmd: list[str], cwd: Path) -> None:
    subprocess.run(cmd, cwd=str(cwd), check=True, capture_output=True, text=True)


def _write(p: Path, s: str) -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(s, encoding="utf-8")


def _init_repo(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    _run(["git", "init", "-b", "main"], repo)
    _run(["git", "config", "user.email", "test@example.com"], repo)
    _run(["git", "config", "user.name", "Test User"], repo)
    _write(repo / "README.md", "hello planning search\n")
    _run(["git", "add", "-A"], repo)
    _run(["git", "commit", "-m", "init"], repo)


@dataclass(frozen=True)
class SearchPlanner(PlanAgent):
    """
    Deterministic planner for testing the planning search phase.
    """

    name: str = "search_planner"

    def propose_planning_search(
        self,
        *,
        task_id: str,
        repo_root: Path,
        objective: str,
        task_type: str,
        verify_profile: str,
        max_repairs: int,
        planning_context_pack_path: Path | None = None,
    ) -> GeneratedPlanningSearch:
        return GeneratedPlanningSearch(patterns=["hello planning search"])

    def propose_plan(
        self,
        *,
        task_id: str,
        repo_root: Path,
        objective: str,
        task_type: str,
        verify_profile: str,
        max_repairs: int,
        planning_context_pack_path: Path | None = None,
    ) -> GeneratedPlan:
        plan = TaskPlan(
            task_id=task_id,
            nodes=[
                PlanNode(
                    node_id="n1",
                    title="Implement",
                    objective=objective,
                    verify_profile=verify_profile,
                    depends_on=[],
                    acceptance_criteria=["Verification gates pass."],
                    allowed_prefixes=["src/", "tests/"],
                )
            ],
            notes=["search planner"],
        )
        return GeneratedPlan(plan=plan)


def test_planning_search_phase_writes_artifacts_and_context_pack(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)

    # Enable planning_search via JSON config (avoid requiring PyYAML).
    cfg_path = repo / ".code_assist" / "config.json"
    _write(cfg_path, json.dumps({"planning_search": {"enabled": True}}, indent=2))

    orch = Orchestrator.for_repo(repo)
    orch.init_repo_state()

    profiles = repo / ".code_assist" / "profiles"
    profiles.mkdir(parents=True, exist_ok=True)
    (profiles / "default.json").write_text('{"name":"default","gates":[]}', encoding="utf-8")

    orch.planner_registry.register("search_planner", lambda _params: SearchPlanner(), source="builtin")

    t = orch.create_task(objective="Make a plan", task_type="bugfix")
    orch.plan_task(task_id=t.task_id, planner="search_planner", verify_profile="default", max_repairs=1, overwrite=True)

    pack_path = repo / ".code_assist" / "artifacts" / t.task_id / "planning_context_pack.json"
    assert pack_path.exists()
    pack = json.loads(pack_path.read_text(encoding="utf-8"))
    assert pack.get("kind") == "planning"
    ps = pack.get("planner_search")
    assert isinstance(ps, dict)
    assert "patterns" in ps and "results" in ps
    assert any(r.get("hits") for r in (ps.get("results") or []) if isinstance(r, dict))

    search_art = repo / ".code_assist" / "artifacts" / t.task_id / "planning_search" / "latest.json"
    assert search_art.exists()


