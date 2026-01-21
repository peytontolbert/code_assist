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
    assert verdict.status == "FAIL"
    # A1 upgrade: instead of blocking on missing verifier tags, we auto-draft a verifiable contract in docs/spec.
    # The draft includes a failing acceptance test, so baseline cannot incorrectly PASS without implementation.
    assert "objective_docs_as_tests" in list(verdict.failed_gates or [])
    # Contract is materialized into the task worktree.
    worktree = repo / ".code_assist" / "worktrees" / task.task_id
    spec = (worktree / "docs" / "spec" / "objective_contract.md")
    assert spec.exists()
    txt = spec.read_text(encoding="utf-8", errors="replace")
    assert "ACCEPTANCE: a1" in txt
    assert "assert False" in txt

    # A1 gap-closer: bootstrap minimal repo-grounded traces so golden-trace oracles can contribute evidence.
    traces = (worktree / "oracle" / "traces" / "code_assist_baseline.jsonl")
    assert traces.exists()
    ttxt = traces.read_text(encoding="utf-8", errors="replace")
    assert "pytest" in ttxt or "python" in ttxt


