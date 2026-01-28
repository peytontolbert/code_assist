from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from code_assist.orchestrator.models import PlanNode
from code_assist.orchestrator.node_contract_compiler import compile_node_contract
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


def test_node_contract_compiler_materializes_node_spec_and_does_not_overwrite(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_git_repo(repo)

    node = PlanNode(
        node_id="implement",
        title="Implement",
        objective="Implement the thing (no explicit ACCEPTANCE tags here)",
        verify_profile="general_strict",
        acceptance_criteria=["Function returns correct value", "Errors are handled"],
        allowed_prefixes=["src/"],
    )
    c = compile_node_contract(node=node, worktree=repo)
    assert c is not None
    assert (repo / c.spec_file_rel).exists()
    txt = (repo / c.spec_file_rel).read_text(encoding="utf-8")
    # Default stub is intentionally non-failing so autonomous runs can proceed.
    # It includes a minimal INVARIANT block for SpecLint/properties gate compatibility.
    assert "INVARIANT: i1" in txt
    assert "assert True" in txt

    # Strengthen contract manually; compiler must not overwrite it.
    strengthened = "\n".join(
        [
            "ACCEPTANCE: a1",
            "```python",
            "def test_node_implement_a1():",
            "    assert True",
            "```",
            "",
        ]
    )
    (repo / c.spec_file_rel).write_text(strengthened, encoding="utf-8")
    c2 = compile_node_contract(node=node, worktree=repo)
    assert c2 is not None
    assert (repo / c2.spec_file_rel).read_text(encoding="utf-8") == strengthened


def test_orchestrator_injects_node_contract_gates(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    orch = Orchestrator.for_repo(repo)
    orch.init_repo_state()

    node = PlanNode(
        node_id="n1",
        title="Node",
        objective="ACCEPTANCE: a1\n```python\nassert True\n```\n",
        verify_profile="general_strict",
        acceptance_criteria=["x"],
    )
    c = compile_node_contract(node=node, worktree=repo)
    assert c is not None
    prof = orch._load_profile("general_strict")
    prof2 = orch._inject_node_contract_gates(profile=prof, contract=c, node_id=node.node_id)  # type: ignore[attr-defined]
    names = [g.name for g in prof2.gates]
    assert any(n.startswith("node_n1_spec_lint") for n in names)
    assert any(n.startswith("node_n1_docs_as_tests") for n in names)


def test_node_allowed_prefixes_enforced_in_candidate_eval(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    orch = Orchestrator.for_repo(repo, agent="mock")
    orch.init_repo_state()

    task = orch.create_task(objective="x", task_type="bugfix")
    worktree = repo

    patch_text = "\n".join(
        [
            "diff --git a/src/a.py b/src/a.py",
            "--- a/src/a.py",
            "+++ b/src/a.py",
            "@@",
            "-def f():",
            "+def f():",
            "     return 1",
            "",
        ]
    )
    patch_path = tmp_path / "p.diff"
    patch_path.write_text(patch_text, encoding="utf-8")

    ev = orch._evaluate_candidate_patch(  # type: ignore[attr-defined]
        task=task,
        worktree=worktree,
        proposal_key="proposal-x",
        proposal=type("P", (), {"ops": None})(),  # duck-typed minimal
        patch_path=patch_path,
        baseline_status="FAIL",
        stuck=False,
        require_evidence_patch=False,
        max_loc_delta=None,
        node_id="n1",
        node_allowed_prefixes=["tests/"],
        context_pack_path=None,
        primary_error="x",
        failed_gates=[],
    )
    assert bool(ev.get("policy", {}).get("ok")) is False
    assert "node_allowed_prefixes_violation" in str(ev.get("policy", {}).get("reason") or "")


def test_node_contract_compiler_docs_objective_sets_docs_only_action_space(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_git_repo(repo)

    node = PlanNode(
        node_id="docs",
        title="Docs",
        objective="Update documentation for the CLI.",
        verify_profile="general_strict",
        acceptance_criteria=["Docs reflect current behavior"],
    )
    c = compile_node_contract(node=node, worktree=repo, task_objective="Update docs for the CLI")
    assert c is not None
    txt = (repo / c.spec_file_rel).read_text(encoding="utf-8")
    assert "ACTION_SPACE: docs-only" in txt

