from __future__ import annotations

import subprocess
from pathlib import Path

from code_assist.agents.base import GeneratedProposal, WorkAgent
from code_assist.orchestrator.orchestrator import Orchestrator
from code_assist.orchestrator.models import Proposal


def _run(cmd: list[str], cwd: Path) -> None:
    subprocess.run(cmd, cwd=str(cwd), check=True, capture_output=True, text=True)


def _write(p: Path, s: str) -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(s, encoding="utf-8")


def _init_repo_with_failing_test(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    _run(["git", "init", "-b", "main"], repo)
    _run(["git", "config", "user.email", "test@example.com"], repo)
    _run(["git", "config", "user.name", "Test User"], repo)
    _write(repo / "demo" / "__init__.py", "")
    _write(repo / "demo" / "math.py", "def add(a: int, b: int) -> int:\n    return a - b\n")
    _write(repo / "tests" / "test_math.py", "from demo.math import add\n\ndef test_add():\n    assert add(2, 3) == 5\n")
    _run(["git", "add", "-A"], repo)
    _run(["git", "commit", "-m", "initial"], repo)


class AlwaysNoopAgent(WorkAgent):
    name = "always_noop"

    def propose_fix(self, *, task_id: str, repo_root: Path, worktree: Path, context_pack_path: Path, attempt: int) -> GeneratedProposal:
        # Patch that always applies (new file per attempt) but never fixes tests.
        rel = f"notes/attempt_{attempt}.txt"
        patch = (
            f"diff --git a/{rel} b/{rel}\n"
            "new file mode 100644\n"
            "index 0000000..1111111\n"
            "--- /dev/null\n"
            f"+++ b/{rel}\n"
            "@@ -0,0 +1 @@\n"
            f"+attempt {attempt}\n"
        )
        proposal = Proposal(
            task_id=task_id,
            summary=f"No-op attempt {attempt}",
            patch_path="",
            files_changed=[rel],
            risk_level="low",
            how_to_test=["python -m pytest -q"],
            assumptions=[],
            notes=[],
        )
        return GeneratedProposal(proposal=proposal, patch_text=patch)


class ForbiddenAgent(WorkAgent):
    name = "forbidden"

    def propose_fix(self, *, task_id: str, repo_root: Path, worktree: Path, context_pack_path: Path, attempt: int) -> GeneratedProposal:
        rel = ".code_assist/evil.txt"
        patch = (
            f"diff --git a/{rel} b/{rel}\n"
            "new file mode 100644\n"
            "index 0000000..1111111\n"
            "--- /dev/null\n"
            f"+++ b/{rel}\n"
            "@@ -0,0 +1 @@\n"
            "+evil\n"
        )
        proposal = Proposal(
            task_id=task_id,
            summary="Attempt forbidden write",
            patch_path="",
            files_changed=[rel],
            risk_level="high",
            how_to_test=["python -m pytest -q"],
            assumptions=[],
            notes=[],
        )
        return GeneratedProposal(proposal=proposal, patch_text=patch)


def test_budget_exhaustion_returns_fail_and_does_not_promote(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo_with_failing_test(repo)
    orch = Orchestrator.for_repo(repo)
    orch.agent = AlwaysNoopAgent()
    orch.init_repo_state()
    task = orch.create_task(objective="Fix failing tests", task_type="bugfix")

    verdict = orch.run_task(task_id=task.task_id, target_branch="main", max_repairs=2)
    assert verdict.status == "FAIL"

    # main should still be failing.
    _run(["git", "checkout", "main"], repo)
    r = subprocess.run(["python", "-m", "pytest", "-q"], cwd=str(repo), capture_output=True, text=True)
    assert r.returncode != 0


def test_policy_rejects_forbidden_patch(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo_with_failing_test(repo)
    orch = Orchestrator.for_repo(repo)
    orch.agent = ForbiddenAgent()
    orch.init_repo_state()
    task = orch.create_task(objective="Try forbidden", task_type="bugfix")

    verdict = orch.run_task(task_id=task.task_id, target_branch="main", max_repairs=1)
    assert verdict.status == "FAIL"
    assert "PROPOSAL_REJECTED" in orch.log.list_event_types(task.task_id)


