from __future__ import annotations

import subprocess
import json
from pathlib import Path

import pytest

from code_assist.agents.base import GeneratedProposal, WorkAgent
from code_assist.agents.plan_base import GeneratedPlan, PlanAgent
from code_assist.agents.registry import AgentRegistry
from code_assist.agents.planner_registry import PlannerRegistry
from code_assist.orchestrator.models import PlanNode, Proposal, TaskPlan


class TestAgent(WorkAgent):
    """
    Deterministic test agent (replaces the removed built-in mock agent).

    Strategy:
    - If the demo bug signature is present, return the known patch.
    - Otherwise emit a tiny no-op patch to keep behavior deterministic in tests.
    """

    name = "mock"

    @property
    def kernel_version(self) -> str:
        return "test-mock-v1"

    def propose_fix(
        self,
        *,
        task_id: str,
        repo_root: Path,
        worktree: Path,
        context_pack_path: Path,
        attempt: int,
    ) -> GeneratedProposal:
        pack = json.loads(Path(context_pack_path).read_text(encoding="utf-8"))
        primary_error = ((pack.get("failure_bundle") or {}).get("verdict") or {}).get("primary_error") or ""

        # Deterministic rule for the demo test repo.
        if "assert add(2, 3) == 5" in primary_error or "test_math.py" in primary_error:
            target = worktree / "demo" / "math.py"
            old_text = target.read_text(encoding="utf-8")
            if "return a - b" not in old_text:
                raise RuntimeError("TestAgent expected demo/math.py to contain 'return a - b'")
            new_text = old_text.replace("return a - b", "return a + b", 1)

            old_lines = old_text.splitlines()
            new_lines = new_text.splitlines()
            n = len(old_lines)
            patch_lines: list[str] = [
                "diff --git a/demo/math.py b/demo/math.py",
                "index 1111111..3333333 100644",
                "--- a/demo/math.py",
                "+++ b/demo/math.py",
                f"@@ -1,{n} +1,{n} @@",
            ]
            for o, nn in zip(old_lines, new_lines):
                if o == nn:
                    patch_lines.append(f" {o}")
                else:
                    patch_lines.append(f"-{o}")
                    patch_lines.append(f"+{nn}")
            patch = "\n".join(patch_lines) + "\n"
            proposal = Proposal(
                task_id=task_id,
                summary="Fix add() implementation",
                patch_path="",
                files_changed=["demo/math.py"],
                risk_level="low",
                how_to_test=["python -m pytest -q"],
                assumptions=[],
                notes=["TestAgent deterministic rule matched demo failure signature and generated a patch from worktree content."],
            )
            return GeneratedProposal(proposal=proposal, patch_text=patch)

        tracked = ((pack.get("repo_map") or {}).get("tracked_files_sample") or []) if isinstance(pack, dict) else []
        tracked = [p for p in tracked if isinstance(p, str) and p and not p.startswith(".code_assist/")]
        node_action_space = (pack.get("node_action_space") or {}) if isinstance(pack, dict) else {}
        allowed_prefixes = node_action_space.get("allowed_prefixes") or []
        allowed_prefixes = [p for p in allowed_prefixes if isinstance(p, str) and p]

        def _is_allowed_path(path: str) -> bool:
            if path in allowed_prefixes:
                return True
            return any(path.startswith(prefix) for prefix in allowed_prefixes if prefix.endswith("/"))

        if allowed_prefixes:
            tracked_allowed = [p for p in tracked if _is_allowed_path(p)]
        else:
            tracked_allowed = tracked

        target_rel = (
            next((p for p in tracked_allowed if p.startswith("docs/") and p.endswith(".md")), None)
            or (("README.md" if _is_allowed_path("README.md") else None) if allowed_prefixes else "README.md")
            or (tracked_allowed[0] if tracked_allowed else None)
        )
        if target_rel is None:
            target_rel = "README.md"

        target = worktree / target_rel
        old_text = target.read_text(encoding="utf-8", errors="replace") if target.exists() else ""
        if target_rel.endswith(".py"):
            suffix = f"\n# noop (test fallback attempt {attempt})\n"
        else:
            suffix = f"\nnoop (test fallback attempt {attempt})\n"
        new_text = old_text + suffix

        old_lines = old_text.splitlines()
        new_lines = new_text.splitlines()
        n_old = max(1, len(old_lines))
        n_new = max(1, len(new_lines))

        patch_lines = [
            f"diff --git a/{target_rel} b/{target_rel}",
            "index 1111111..2222222 100644",
            f"--- a/{target_rel}",
            f"+++ b/{target_rel}",
            f"@@ -1,{n_old} +1,{n_new} @@",
        ]
        for o in old_lines:
            patch_lines.append(f" {o}")
        for nn in new_lines[len(old_lines) :]:
            patch_lines.append(f"+{nn}")
        noop = "\n".join(patch_lines) + "\n"
        proposal = Proposal(
            task_id=task_id,
            summary="No-op change (test fallback)",
            patch_path="",
            files_changed=[target_rel],
            risk_level="low",
            how_to_test=["python -m pytest -q"],
            assumptions=[],
            notes=["TestAgent fallback (expected to fail gates)."],
        )
        return GeneratedProposal(proposal=proposal, patch_text=noop)


class TestPlanner(PlanAgent):
    """
    Deterministic test planner (replaces the removed built-in mock_planner).
    """

    name = "mock_planner"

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
                    node_id="retrieve",
                    title="Gather context",
                    objective="Review failure signals and locate relevant code",
                    verify_profile="no_gates",
                    depends_on=[],
                    acceptance_criteria=["Context gathered; ready to implement."],
                ),
                PlanNode(
                    node_id="implement",
                    title="Implement fix",
                    objective=objective,
                    verify_profile=verify_profile,
                    depends_on=["retrieve"],
                    acceptance_criteria=["Verification gates pass for the target profile."],
                ),
                PlanNode(
                    node_id="finalize",
                    title="Finalize",
                    objective="Re-run verification and ensure clean state for promotion",
                    verify_profile=verify_profile,
                    depends_on=["implement"],
                    acceptance_criteria=["No remaining failing gates."],
                ),
            ],
            notes=["TestPlanner deterministic 3-node plan."],
        )
        for n in plan.nodes:
            n.budget.max_repairs = max_repairs
        return GeneratedPlan(plan=plan)


@pytest.fixture(autouse=True)
def _register_test_agents(monkeypatch: pytest.MonkeyPatch) -> None:
    """
    Register test-only agents so unit/integration tests remain deterministic
    without shipping mock agents in production.
    """
    original_load = AgentRegistry._load_builtins
    original_planner_load = PlannerRegistry._load_builtins

    def _load_builtins(self: AgentRegistry) -> None:
        original_load(self)
        self.register("mock", lambda _params: TestAgent(), source="test")

    def _load_planner_builtins(self: PlannerRegistry) -> None:
        original_planner_load(self)
        self.register("mock_planner", lambda _params: TestPlanner(), source="test")

    monkeypatch.setattr(AgentRegistry, "_load_builtins", _load_builtins)
    monkeypatch.setattr(PlannerRegistry, "_load_builtins", _load_planner_builtins)


def _run(cmd: list[str], cwd: Path) -> None:
    subprocess.run(cmd, cwd=str(cwd), check=True, capture_output=True, text=True)


def init_git_repo(repo: Path) -> None:
    """
    Initialize a tiny git repo suitable for orchestrator tests.
    We set deterministic author info so CI machines don't need global git config.
    """
    repo.mkdir(parents=True, exist_ok=True)
    _run(["git", "init", "-b", "main"], repo)
    _run(["git", "config", "user.email", "test@example.com"], repo)
    _run(["git", "config", "user.name", "Test User"], repo)


@pytest.fixture()
def git_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    init_git_repo(repo)
    (repo / "README.md").write_text("x\n", encoding="utf-8")
    _run(["git", "add", "-A"], repo)
    _run(["git", "commit", "-m", "init"], repo)
    return repo


