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
    (repo / "src").mkdir(parents=True, exist_ok=True)
    (repo / "tests").mkdir(parents=True, exist_ok=True)
    (repo / "src" / "a.py").write_text("def f():\n    return 1\n", encoding="utf-8")
    (repo / "tests" / "test_ok.py").write_text("def test_ok():\n    assert 1 == 1\n", encoding="utf-8")
    _run(["git", "add", "-A"], repo)
    _run(["git", "commit", "-m", "init"], repo)


def test_skill_transfer_records_run(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    orch = Orchestrator.for_repo(repo, agent="mock")
    orch.init_repo_state()

    # Create a fake promoted skill directly via the knowledge store (minimal).
    assert orch.knowledge is not None
    skill_id = "S-test-skill"
    # Build a real, valid unified diff patch by editing README and capturing `git diff`,
    # then resetting so the patch can be replayed cleanly by the transfer runner.
    (repo / "README.md").write_text("changed\n", encoding="utf-8")
    patch_text = subprocess.run(["git", "diff"], cwd=str(repo), check=True, capture_output=True, text=True).stdout
    _run(["git", "checkout", "--", "README.md"], repo)
    orch.knowledge.add_skill_artifact(
        skill_id=skill_id,
        task_type="bugfix",
        objective="x",
        failure_text="y",
        patch_text=patch_text,
        verifier_profile="general_strict",
        verifier_summary={"status": "PASS"},
        contract={},
        preconditions={"repo_head": subprocess.run(["git", "rev-parse", "HEAD"], cwd=str(repo), check=True, capture_output=True, text=True).stdout.strip()},
        replay={},
    )

    res = orch.run_skill_transfer(skill_id=skill_id, target_branch="main", verify_profile="general_strict", force=True)
    assert res["skill_id"] == skill_id
    assert res["status"] in {"PASS", "FAIL"}
    runs = orch.knowledge.list_skill_transfer_runs(skill_id=skill_id, limit=10)
    assert runs, "expected at least one transfer run"
    assert runs[0]["verdict_status"] in {"PASS", "FAIL", "SKIP"}

    # Matrix run should also record runs (and accept sandbox overrides even when only using local).
    m = orch.run_skill_transfer_matrix(
        skill_id=skill_id,
        target_branch="main",
        verify_profiles=["general_strict"],
        sandbox_variants=["local"],
        force=True,
    )
    assert m["skill_id"] == skill_id
    assert m["overall_status"] in {"PASS", "FAIL", "SKIP", "MIXED"}


