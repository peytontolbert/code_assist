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
        # Touch prod code only (no docs). This should be rejected for docs-ish objectives.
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


def test_docsish_objective_rejects_non_docs_patches_even_when_baseline_fails(git_repo: Path) -> None:
    repo = git_repo

    # Ensure baseline docs_strict will FAIL deterministically (SpecLint MISSING_EDGE_CASE_TABLE).
    (repo / "docs" / "spec").mkdir(parents=True, exist_ok=True)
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
    verdict = orch.run_task(task_id=task.task_id, verify_profile="default", target_branch="main", max_repairs=1, act_on_pass=False)
    assert verdict.status == "FAIL"

    # Ensure the agent proposals were rejected specifically by the docs-ish guardrail (not "touch tests/").
    events = orch.log.list_events(task.task_id)
    rejected = [e for e in events if e.type == "PROPOSAL_REJECTED"]
    assert rejected, "expected at least one PROPOSAL_REJECTED event"
    reasons = [str(e.payload.get("reason") or "") for e in rejected if isinstance(e.payload, dict)]
    assert any("Docs objective requires touching docs/ or README.md" in r for r in reasons)


