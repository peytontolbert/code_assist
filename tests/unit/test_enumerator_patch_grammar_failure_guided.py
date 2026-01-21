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
    (repo / "app.py").write_text("def add(a, b):\n    return 1\n", encoding="utf-8")
    (repo / "tests").mkdir(parents=True, exist_ok=True)
    # Keep formatting compatible with ruff format gate (two blank lines before top-level defs).
    (repo / "tests" / "test_add.py").write_text("from app import add\n\n\ndef test_add():\n    assert add(1, 1) == 2\n", encoding="utf-8")
    _run(["git", "add", "-A"], repo)
    _run(["git", "commit", "-m", "init"], repo)


def test_patch_grammar_failure_guided_emits_return_a_plus_b(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    orch = Orchestrator.for_repo(repo, agent="mock")
    orch.init_repo_state()

    task = orch.create_task(objective="Fix add() so tests pass", task_type="bugfix")
    _ = orch.run_task(task_id=task.task_id, verify_profile="default", target_branch="main", max_repairs=1, act_on_pass=True)

    inbox = repo / ".code_assist" / "inbox" / task.task_id
    diffs = sorted(inbox.glob("proposal-enum-grammar-*.diff"))
    assert diffs, "expected grammar diff proposals"
    txt = "\n".join([p.read_text(encoding="utf-8", errors="replace") for p in diffs[:50]])
    assert "return a + b" in txt, "expected failure-guided grammar to enumerate return a + b"


