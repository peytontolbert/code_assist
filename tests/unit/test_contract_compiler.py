from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from code_assist.orchestrator.contract_compiler import compile_objective_contract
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
    (repo / "src").mkdir(parents=True, exist_ok=True)
    (repo / "tests").mkdir(parents=True, exist_ok=True)
    (repo / "src" / "a.py").write_text("def f():\n    return 1\n", encoding="utf-8")
    (repo / "tests" / "test_ok.py").write_text("def test_ok():\n    assert 1 == 1\n", encoding="utf-8")
    _run(["git", "add", "-A"], repo)
    _run(["git", "commit", "-m", "init"], repo)


def test_contract_compiler_materializes_objective_spec(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_git_repo(repo)

    objective = "\n".join(
        [
            "Implement x",
            "",
            "ACCEPTANCE: a1",
            "```python",
            "def test_a1():",
            "    assert 1 == 1",
            "```",
            "",
            "INVARIANT: i1",
            "```python",
            "assert True",
            "```",
            "",
        ]
    )
    c = compile_objective_contract(objective=objective, worktree=repo)
    assert c is not None
    assert c.has_acceptance is True
    assert c.has_invariants is True
    assert c.docs_as_tests_language == "python"
    assert (repo / c.spec_file_rel).exists()
    txt = (repo / c.spec_file_rel).read_text(encoding="utf-8")
    assert "ACCEPTANCE: a1" in txt
    assert "INVARIANT: i1" in txt


def test_orchestrator_injects_objective_contract_gates(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    orch = Orchestrator.for_repo(repo)
    orch.init_repo_state()

    objective = "\n".join(
        [
            "ACCEPTANCE: a1",
            "```python",
            "def test_a1():",
            "    assert 1 == 1",
            "```",
            "",
        ]
    )
    task = orch.create_task(objective=objective, task_type="bugfix")
    worktree = repo
    contract = orch._maybe_compile_objective_contract(task=task, worktree=worktree, task_id=task.task_id, act_on_pass=True)  # type: ignore[attr-defined]
    prof = orch._load_profile("general_strict")
    prof2 = orch._inject_objective_contract_gates(profile=prof, contract=contract)  # type: ignore[attr-defined]
    names = [g.name for g in prof2.gates]
    assert "objective_spec_lint" in names
    assert "objective_docs_as_tests" in names


def test_contract_compiler_docs_objective_injects_action_space_and_verifiers(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_git_repo(repo)

    objective = "Update docs to reflect the new CLI flags."
    c = compile_objective_contract(objective=objective, worktree=repo)
    assert c is not None
    assert c.has_acceptance is True
    assert (repo / c.spec_file_rel).exists()
    txt = (repo / c.spec_file_rel).read_text(encoding="utf-8")
    assert "ACTION_SPACE: docs-only" in txt
    assert "docs_objective_verifiers_v1" in txt
    assert "ACCEPTANCE: docs_objective_docs_exist" in txt

