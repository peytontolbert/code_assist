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
    (repo / "app.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    (repo / "tests").mkdir(parents=True, exist_ok=True)
    # Missing `import pytest` on purpose (NameError).
    (repo / "tests" / "test_uses_pytest.py").write_text(
        "from app import add\n\n\n"
        "def test_uses_pytest():\n"
        "    with pytest.raises(Exception):\n"
        "        add(1, 2)\n",
        encoding="utf-8",
    )
    _run(["git", "add", "-A"], repo)
    _run(["git", "commit", "-m", "init"], repo)


def test_patch_grammar_inserts_missing_import_for_pytest_nameerror(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    orch = Orchestrator.for_repo(repo, agent="mock")
    orch.init_repo_state()

    task = orch.create_task(objective="Fix failing tests", task_type="bugfix")
    _ = orch.run_task(task_id=task.task_id, verify_profile="default", target_branch="main", max_repairs=1, act_on_pass=True)

    inbox = repo / ".code_assist" / "inbox" / task.task_id
    diffs = sorted(inbox.glob("proposal-enum-grammar-*.diff"))
    assert diffs, "expected grammar diff proposals"
    txt = "\n".join([p.read_text(encoding="utf-8", errors="replace") for p in diffs[:50]])
    assert "import pytest" in txt


