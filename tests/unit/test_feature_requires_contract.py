from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from code_assist.orchestrator.orchestrator import Orchestrator


pytestmark = pytest.mark.unit


def _run(cmd: list[str], cwd: Path) -> None:
    subprocess.run(cmd, cwd=str(cwd), check=True, capture_output=True, text=True)


def _init_git_repo(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    _run(["git", "init", "-b", "main"], repo)
    _run(["git", "config", "user.email", "test@example.com"], repo)
    _run(["git", "config", "user.name", "Test User"], repo)
    (repo / "README.md").write_text("x\n", encoding="utf-8")
    (repo / "tests").mkdir(parents=True, exist_ok=True)
    (repo / "tests" / "test_ok.py").write_text("def test_ok():\n    assert True\n", encoding="utf-8")
    _run(["git", "add", "-A"], repo)
    _run(["git", "commit", "-m", "init"], repo)


def test_feature_task_blocks_without_contract_when_baseline_passes(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    orch = Orchestrator.for_repo(repo, agent="mock")
    orch.init_repo_state()

    task = orch.create_task(objective="Add a new endpoint for widgets", task_type="feature")
    verdict = orch.run_task(task_id=task.task_id, verify_profile="default", target_branch="main", max_repairs=0, act_on_pass=True, promote_mode="pr")
    # A1 upgrade: instead of blocking on missing verifier tags, we auto-draft a verifiable contract in spec.
    # The draft is intentionally non-failing by default so autonomous runs can proceed and refine the contract.
    # Since the stub only has INVARIANT (not ACCEPTANCE), the objective_docs_as_tests gate is not injected.
    # The baseline should PASS because the stub contract is non-failing.
    assert verdict.status == "PASS"
    # Contract is materialized into the task worktree.
    worktree = repo / ".code_assist" / "worktrees" / task.task_id
    spec = (worktree / "spec" / "objective_contract.md")
    assert spec.exists()
    txt = spec.read_text(encoding="utf-8", errors="replace")
    assert "INVARIANT: i1" in txt
    assert "assert True" in txt  # The stub is non-failing

    # A1 gap-closer: bootstrap minimal repo-grounded traces so golden-trace oracles can contribute evidence.
    traces = (worktree / "oracle" / "traces" / "code_assist_baseline.jsonl")
    assert traces.exists()
    ttxt = traces.read_text(encoding="utf-8", errors="replace")
    assert "pytest" in ttxt or "python" in ttxt


