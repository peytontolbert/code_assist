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


def test_enumerator_fallback_generates_contract_variants_when_memory_empty(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    orch = Orchestrator.for_repo(repo, agent="mock")
    orch.init_repo_state()

    task = orch.create_task(objective="Add a new endpoint for widgets", task_type="feature")
    _ = orch.run_task(task_id=task.task_id, verify_profile="default", target_branch="main", max_repairs=1, act_on_pass=True)

    # The fallback enumerator should have produced at least one enumerator proposal (heuristic or grammar).
    inbox = repo / ".code_assist" / "inbox" / task.task_id
    assert inbox.exists()
    heuristic_proposals = sorted([p.name for p in inbox.glob("proposal-enum-heuristic-*.json")])
    grammar_proposals = sorted([p.name for p in inbox.glob("proposal-enum-grammar-*.json")])
    all_proposals = sorted([p.name for p in inbox.glob("*.json")])
    assert heuristic_proposals or grammar_proposals, f"expected enumerator proposals (heuristic or grammar) in inbox, found: {all_proposals}"


