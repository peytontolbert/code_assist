from __future__ import annotations

import subprocess
from pathlib import Path

from code_assist.agents.base import GeneratedProposal, WorkAgent
from code_assist.orchestrator.models import Proposal
from code_assist.orchestrator.orchestrator import Orchestrator


def _run(cmd: list[str], cwd: Path) -> None:
    subprocess.run(cmd, cwd=str(cwd), check=True, capture_output=True, text=True)


class _SrcTouchingAgent(WorkAgent):
    name = "test_src_touching"

    def propose_fix(
        self,
        *,
        task_id: str,
        repo_root: Path,
        worktree: Path,
        context_pack_path: Path,
        attempt: int,
    ) -> GeneratedProposal:
        patch = "\n".join(
            [
                "diff --git a/src/demo.py b/src/demo.py",
                "--- a/src/demo.py",
                "+++ b/src/demo.py",
                "@@",
                "-def demo() -> str:",
                "-    return 'ok'",
                "+def demo() -> str:",
                "+    return 'ok'  # no-op",
                "",
            ]
        )
        return GeneratedProposal(
            proposal=Proposal(task_id=task_id, summary="touch src/demo.py"),
            patch_text=patch,
        )


def test_run_task_dag_final_verify_uses_resolved_profile(git_repo: Path) -> None:
    """
    Regression test: when verify_profile is \"default\", run_task_dag final verify must use
    the resolved profile (general_strict/docs_strict), not default.json.
    """
    repo = git_repo
    (repo / "tests").mkdir(parents=True, exist_ok=True)
    (repo / "tests" / "test_ok.py").write_text("def test_ok():\n    assert True\n", encoding="utf-8")
    _run(["git", "add", "-A"], repo)
    _run(["git", "commit", "-m", "add passing pytest"], repo)

    orch = Orchestrator.for_repo(repo, agent="mock")
    orch.init_repo_state()
    task = orch.create_task(objective="Fix failing tests", task_type="bugfix")

    verdict = orch.run_task_dag(
        task_id=task.task_id,
        verify_profile="default",
        target_branch="main",
        max_repairs=0,
        act_on_pass=False,
        promote_mode="pr",
    )
    assert verdict.status == "PASS"
    gate_names = {gr.name for gr in (verdict.gate_results or [])}
    # general_strict should include these gate names (PASS/SKIP depending on tool availability).
    assert {"ruff", "format", "pytest"} <= gate_names


def test_run_task_dag_docsish_agent_prevalidation_rejects_non_docs_patch(git_repo: Path) -> None:
    """
    Regression test: in DAG node repair, agent-generated patches must be rejected with the
    docs-only guardrail for docs-ish objectives, even when baseline is failing.
    """
    repo = git_repo
    (repo / "docs" / "spec").mkdir(parents=True, exist_ok=True)
    # Has INVARIANT block but no markdown table -> SpecLint fails hard; triggers repair loop.
    (repo / "docs" / "spec" / "x.md").write_text(
        "\n".join(
            [
                "# demo spec",
                "",
                "INVARIANT: inv_demo",
                "",
                "```python",
                "def test_inv_demo():",
                "    assert True",
                "```",
                "",
            ]
        ),
        encoding="utf-8",
    )
    (repo / "src").mkdir(parents=True, exist_ok=True)
    (repo / "src" / "demo.py").write_text("def demo() -> str:\n    return 'ok'\n", encoding="utf-8")
    _run(["git", "add", "-A"], repo)
    _run(["git", "commit", "-m", "add docs/spec + src demo"], repo)

    orch = Orchestrator.for_repo(repo)
    orch.init_repo_state()
    orch.agent = _SrcTouchingAgent()

    task = orch.create_task(objective="ensure docs are updated", task_type="bugfix")
    verdict = orch.run_task_dag(
        task_id=task.task_id,
        verify_profile="default",
        target_branch="main",
        max_repairs=1,
        act_on_pass=False,
        promote_mode="pr",
    )
    assert verdict.status == "FAIL"

    events = orch.log.list_events(task.task_id)
    rejected = [e for e in events if e.type == "PROPOSAL_REJECTED"]
    assert rejected, "expected at least one PROPOSAL_REJECTED event"
    reasons = [str(e.payload.get("reason") or "") for e in rejected if isinstance(e.payload, dict)]
    assert any("Docs objective requires touching docs/ or README.md" in r for r in reasons)
    # Early prevalidation should prevent writing junk proposals.
    assert not any(e.type == "AGENT_PROPOSAL_WRITTEN" for e in events)


