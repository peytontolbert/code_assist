from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from code_assist.orchestrator.orchestrator import Orchestrator
from code_assist.orchestrator.models import Task


def _sha256_text(txt: str) -> str:
    return hashlib.sha256(txt.encode("utf-8", errors="ignore")).hexdigest()


def test_guardrail_requires_typed_ops_when_enabled(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CODE_ASSIST_REQUIRE_TYPED_OPS", "1")
    monkeypatch.setenv("CODE_ASSIST_REQUIRE_EVIDENCE_BLOCK", "0")

    repo = tmp_path / "repo"
    repo.mkdir()
    # Minimal git repo + file to patch
    import subprocess

    subprocess.run(["git", "init", "-b", "main"], cwd=str(repo), check=True, capture_output=True, text=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=str(repo), check=True, capture_output=True, text=True)
    subprocess.run(["git", "config", "user.name", "Test User"], cwd=str(repo), check=True, capture_output=True, text=True)
    (repo / "a.py").write_text("def f():\n    return 1\n", encoding="utf-8")
    subprocess.run(["git", "add", "-A"], cwd=str(repo), check=True, capture_output=True, text=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=str(repo), check=True, capture_output=True, text=True)

    orch = Orchestrator.for_repo(repo)
    orch.init_repo_state()
    task = Task(task_id="T-0001", objective="x", task_type="bugfix")

    patch = (
        "diff --git a/a.py b/a.py\n"
        "index 1111111..2222222 100644\n"
        "--- a/a.py\n"
        "+++ b/a.py\n"
        "@@ -1,2 +1,2 @@\n"
        " def f():\n"
        "-    return 1\n"
        "+    return 2\n"
    )
    p = tmp_path / "p.diff"
    p.write_text(patch, encoding="utf-8")

    # No ops => should be rejected in strict mode.
    class P:
        ops = []
        evidence = None

    # Minimal context pack with file hashes isn't needed here.
    ev = orch._evaluate_candidate_patch(  # type: ignore[attr-defined]
        task=task,
        worktree=repo,
        proposal_key="proposal-0001",
        proposal=P(),
        patch_path=p,
        baseline_status="FAIL",
        stuck=False,
        require_evidence_patch=False,
        max_loc_delta=None,
        node_id=None,
        context_pack_path=None,
        primary_error="a.py:1: fail",
        failed_gates=["pytest"],
    )
    assert ev["policy"]["ok"] is False
    assert "typed_ops_required" in str(ev["policy"]["reason"])


def test_guardrail_evidence_block_matches_context_hashes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CODE_ASSIST_REQUIRE_TYPED_OPS", "1")
    monkeypatch.setenv("CODE_ASSIST_REQUIRE_EVIDENCE_BLOCK", "1")

    repo = tmp_path / "repo"
    repo.mkdir()
    import subprocess

    subprocess.run(["git", "init", "-b", "main"], cwd=str(repo), check=True, capture_output=True, text=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=str(repo), check=True, capture_output=True, text=True)
    subprocess.run(["git", "config", "user.name", "Test User"], cwd=str(repo), check=True, capture_output=True, text=True)
    (repo / "demo").mkdir(parents=True, exist_ok=True)
    (repo / "demo" / "__init__.py").write_text("", encoding="utf-8")
    (repo / "demo" / "math.py").write_text(
        "def add(a: int, b: int) -> int:\n"
        "    return a - b\n",
        encoding="utf-8",
    )
    subprocess.run(["git", "add", "-A"], cwd=str(repo), check=True, capture_output=True, text=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=str(repo), check=True, capture_output=True, text=True)

    orch = Orchestrator.for_repo(repo)
    orch.init_repo_state()
    task = Task(task_id="T-0001", objective="Fix add()", task_type="bugfix")

    # Craft a failure signature that forces a snippet of demo/math.py into the context pack.
    primary_error = "demo/math.py:1: AssertionError: add should add"
    failed_gates = ["pytest"]
    context_path = orch.context.compile(
        task=task,
        verify_profile="default",
        failure_bundle={"verdict": {"primary_error": primary_error, "failed_gates": failed_gates, "log_refs": []}},
        worktree=repo,
    )
    pack = json.loads(context_path.read_text(encoding="utf-8"))
    assert "file_hashes" in pack and "demo/math.py" in pack["file_hashes"]
    h = str(pack["file_hashes"]["demo/math.py"])

    # Typed op proposal + evidence block.
    proposal = type(
        "P",
        (),
        {
            "ops": [
                {
                    "type": "ModifyFunction",
                    "path": "demo/math.py",
                    "name": "add",
                    "code": "def add(a: int, b: int) -> int:\n    return a + b\n",
                }
            ],
            "evidence": {
                "files_read": [{"path": "demo/math.py", "sha256": h}],
                "symbols_changed": ["add"],
                "predicted_failure_substring": "demo/math.py:1",
                "gate_expected_to_flip": "pytest",
            },
        },
    )()

    patch_path = orch._materialize_patch_for_proposal(  # type: ignore[attr-defined]
        task_id=task.task_id,
        proposal_key="proposal-typed-0001",
        proposal=proposal,
        worktree=repo,
        patch_path=None,
        node_id=None,
    )
    assert patch_path.exists()

    ev = orch._evaluate_candidate_patch(  # type: ignore[attr-defined]
        task=task,
        worktree=repo,
        proposal_key="proposal-typed-0001",
        proposal=proposal,
        patch_path=patch_path,
        baseline_status="FAIL",
        stuck=False,
        require_evidence_patch=False,
        max_loc_delta=None,
        node_id=None,
        context_pack_path=context_path,
        primary_error=primary_error,
        failed_gates=failed_gates,
    )
    assert ev["policy"]["ok"] is True, ev
    assert ev["applies_cleanly"]["ok"] is True, ev


def test_guardrail_evidence_block_rejected_when_context_pack_missing_hashes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CODE_ASSIST_REQUIRE_TYPED_OPS", "1")
    monkeypatch.setenv("CODE_ASSIST_REQUIRE_EVIDENCE_BLOCK", "1")

    repo = tmp_path / "repo"
    repo.mkdir()
    import subprocess

    subprocess.run(["git", "init", "-b", "main"], cwd=str(repo), check=True, capture_output=True, text=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=str(repo), check=True, capture_output=True, text=True)
    subprocess.run(["git", "config", "user.name", "Test User"], cwd=str(repo), check=True, capture_output=True, text=True)
    (repo / "demo.py").write_text("def add(a: int, b: int) -> int:\n    return a - b\n", encoding="utf-8")
    subprocess.run(["git", "add", "-A"], cwd=str(repo), check=True, capture_output=True, text=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=str(repo), check=True, capture_output=True, text=True)

    orch = Orchestrator.for_repo(repo)
    orch.init_repo_state()
    task = Task(task_id="T-0001", objective="Fix add()", task_type="bugfix")

    proposal = type(
        "P",
        (),
        {
            "ops": [
                {
                    "type": "ModifyFunction",
                    "path": "demo.py",
                    "name": "add",
                    "code": "def add(a: int, b: int) -> int:\n    return a + b\n",
                }
            ],
            "evidence": {
                "files_read": [{"path": "demo.py", "sha256": "deadbeef"}],
                "symbols_changed": ["add"],
                "predicted_failure_substring": "demo.py:1",
                "gate_expected_to_flip": "pytest",
            },
        },
    )()

    patch_path = orch._materialize_patch_for_proposal(  # type: ignore[attr-defined]
        task_id=task.task_id,
        proposal_key="proposal-typed-0001",
        proposal=proposal,
        worktree=repo,
        patch_path=None,
        node_id=None,
    )
    assert patch_path.exists()

    # Provide a pack file that exists but does not include file_hashes.
    context_path = tmp_path / "pack.json"
    context_path.write_text("{}", encoding="utf-8")

    ev = orch._evaluate_candidate_patch(  # type: ignore[attr-defined]
        task=task,
        worktree=repo,
        proposal_key="proposal-typed-0001",
        proposal=proposal,
        patch_path=patch_path,
        baseline_status="FAIL",
        stuck=False,
        require_evidence_patch=False,
        max_loc_delta=None,
        node_id=None,
        context_pack_path=context_path,
        primary_error="demo.py:1: failing",
        failed_gates=["pytest"],
    )
    assert ev["policy"]["ok"] is False
    assert "evidence_unverifiable_missing_context_hashes" in str(ev["policy"]["reason"])


def test_guardrail_evidence_block_rejected_on_hash_mismatch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CODE_ASSIST_REQUIRE_TYPED_OPS", "1")
    monkeypatch.setenv("CODE_ASSIST_REQUIRE_EVIDENCE_BLOCK", "1")

    repo = tmp_path / "repo"
    repo.mkdir()
    import subprocess

    subprocess.run(["git", "init", "-b", "main"], cwd=str(repo), check=True, capture_output=True, text=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=str(repo), check=True, capture_output=True, text=True)
    subprocess.run(["git", "config", "user.name", "Test User"], cwd=str(repo), check=True, capture_output=True, text=True)
    (repo / "demo").mkdir(parents=True, exist_ok=True)
    (repo / "demo" / "__init__.py").write_text("", encoding="utf-8")
    (repo / "demo" / "math.py").write_text(
        "def add(a: int, b: int) -> int:\n"
        "    return a - b\n",
        encoding="utf-8",
    )
    subprocess.run(["git", "add", "-A"], cwd=str(repo), check=True, capture_output=True, text=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=str(repo), check=True, capture_output=True, text=True)

    orch = Orchestrator.for_repo(repo)
    orch.init_repo_state()
    task = Task(task_id="T-0001", objective="Fix add()", task_type="bugfix")

    primary_error = "demo/math.py:1: AssertionError: add should add"
    failed_gates = ["pytest"]
    context_path = orch.context.compile(
        task=task,
        verify_profile="default",
        failure_bundle={"verdict": {"primary_error": primary_error, "failed_gates": failed_gates, "log_refs": []}},
        worktree=repo,
    )
    pack = json.loads(context_path.read_text(encoding="utf-8"))
    assert "file_hashes" in pack and "demo/math.py" in pack["file_hashes"]

    proposal = type(
        "P",
        (),
        {
            "ops": [
                {
                    "type": "ModifyFunction",
                    "path": "demo/math.py",
                    "name": "add",
                    "code": "def add(a: int, b: int) -> int:\n    return a + b\n",
                }
            ],
            "evidence": {
                # Wrong hash on purpose.
                "files_read": [{"path": "demo/math.py", "sha256": "00"}],
                "symbols_changed": ["add"],
                "predicted_failure_substring": "demo/math.py:1",
                "gate_expected_to_flip": "pytest",
            },
        },
    )()

    patch_path = orch._materialize_patch_for_proposal(  # type: ignore[attr-defined]
        task_id=task.task_id,
        proposal_key="proposal-typed-0001",
        proposal=proposal,
        worktree=repo,
        patch_path=None,
        node_id=None,
    )
    assert patch_path.exists()

    ev = orch._evaluate_candidate_patch(  # type: ignore[attr-defined]
        task=task,
        worktree=repo,
        proposal_key="proposal-typed-0001",
        proposal=proposal,
        patch_path=patch_path,
        baseline_status="FAIL",
        stuck=False,
        require_evidence_patch=False,
        max_loc_delta=None,
        node_id=None,
        context_pack_path=context_path,
        primary_error=primary_error,
        failed_gates=failed_gates,
    )
    assert ev["policy"]["ok"] is False
    assert "evidence_hash_mismatch:demo/math.py" in str(ev["policy"]["reason"])


def test_guardrail_evidence_block_rejected_on_predicted_failure_mismatch(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CODE_ASSIST_REQUIRE_TYPED_OPS", "1")
    monkeypatch.setenv("CODE_ASSIST_REQUIRE_EVIDENCE_BLOCK", "1")

    repo = tmp_path / "repo"
    repo.mkdir()
    import subprocess

    subprocess.run(["git", "init", "-b", "main"], cwd=str(repo), check=True, capture_output=True, text=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=str(repo), check=True, capture_output=True, text=True)
    subprocess.run(["git", "config", "user.name", "Test User"], cwd=str(repo), check=True, capture_output=True, text=True)
    (repo / "demo.py").write_text("def add(a: int, b: int) -> int:\n    return a - b\n", encoding="utf-8")
    subprocess.run(["git", "add", "-A"], cwd=str(repo), check=True, capture_output=True, text=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=str(repo), check=True, capture_output=True, text=True)

    orch = Orchestrator.for_repo(repo)
    orch.init_repo_state()
    task = Task(task_id="T-0001", objective="Fix add()", task_type="bugfix")

    # Build a context pack that includes hashes for demo.py.
    primary_error = "demo.py:1: AssertionError: add should add"
    failed_gates = ["pytest"]
    context_path = orch.context.compile(
        task=task,
        verify_profile="default",
        failure_bundle={"verdict": {"primary_error": primary_error, "failed_gates": failed_gates, "log_refs": []}},
        worktree=repo,
    )
    pack = json.loads(context_path.read_text(encoding="utf-8"))
    h = str(pack["file_hashes"]["demo.py"])

    proposal = type(
        "P",
        (),
        {
            "ops": [
                {
                    "type": "ModifyFunction",
                    "path": "demo.py",
                    "name": "add",
                    "code": "def add(a: int, b: int) -> int:\n    return a + b\n",
                }
            ],
            "evidence": {
                "files_read": [{"path": "demo.py", "sha256": h}],
                "symbols_changed": ["add"],
                # Wrong substring on purpose.
                "predicted_failure_substring": "something_else.py:123",
                "gate_expected_to_flip": "pytest",
            },
        },
    )()

    patch_path = orch._materialize_patch_for_proposal(  # type: ignore[attr-defined]
        task_id=task.task_id,
        proposal_key="proposal-typed-0001",
        proposal=proposal,
        worktree=repo,
        patch_path=None,
        node_id=None,
    )
    assert patch_path.exists()

    ev = orch._evaluate_candidate_patch(  # type: ignore[attr-defined]
        task=task,
        worktree=repo,
        proposal_key="proposal-typed-0001",
        proposal=proposal,
        patch_path=patch_path,
        baseline_status="FAIL",
        stuck=False,
        require_evidence_patch=False,
        max_loc_delta=None,
        node_id=None,
        context_pack_path=context_path,
        primary_error=primary_error,
        failed_gates=failed_gates,
    )
    assert ev["policy"]["ok"] is False
    assert "evidence.predicted_failure_mismatch" in str(ev["policy"]["reason"])

