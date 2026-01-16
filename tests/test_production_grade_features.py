from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from code_assist.orchestrator.policy import PolicyEngine, PolicyError
from code_assist.orchestrator.verification import VerificationRunner
from code_assist.orchestrator.models import GateSpec, SandboxSpec, VerifyProfile
from code_assist.orchestrator.context_pack import ContextPackCompiler
from code_assist.orchestrator.models import Task


def test_policy_blocks_binary_patch() -> None:
    pe = PolicyEngine()
    with pytest.raises(PolicyError):
        pe.validate_patch_text("GIT binary patch\nliteral 0\n")


def test_policy_blocks_denied_paths() -> None:
    pe = PolicyEngine()
    patch = (
        "diff --git a/.env b/.env\n"
        "new file mode 100644\n"
        "index 0000000..1111111\n"
        "--- /dev/null\n"
        "+++ b/.env\n"
        "@@ -0,0 +1 @@\n"
        "+SECRET=1\n"
    )
    with pytest.raises(PolicyError):
        pe.validate_patch_text(patch)


def test_verification_docker_sandbox_skips_if_missing(tmp_path: Path) -> None:
    # This test must be portable: if docker isn't installed, it should SKIP gates and not raise.
    artifacts = tmp_path / "artifacts"
    runner = VerificationRunner(artifacts)
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "README.md").write_text("x", encoding="utf-8")

    profile = VerifyProfile(
        name="dock",
        sandbox=SandboxSpec(type="docker", skip_if_missing=True, image="python:3.12-slim", workdir="/repo"),
        gates=[GateSpec(name="noop", cmd=["python", "-c", "print('ok')"], hard=True)],
    )
    verdict = runner.run(task_id="T-0001", profile=profile, cwd=repo)
    # If docker exists, it should PASS; if missing, SKIP (and verdict PASS because no failed_gates).
    assert verdict.status == "PASS"
    assert verdict.gate_results[0].status in {"PASS", "SKIP"}


def test_context_pack_rg_queries_field_present(tmp_path: Path) -> None:
    # Ensure context pack always includes the rg_queries key, even if rg isn't installed.
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-b", "main"], cwd=str(repo), check=True, capture_output=True, text=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=str(repo), check=True, capture_output=True, text=True)
    subprocess.run(["git", "config", "user.name", "Test User"], cwd=str(repo), check=True, capture_output=True, text=True)
    (repo / "x.py").write_text("raise ValueError('boom')\n", encoding="utf-8")
    subprocess.run(["git", "add", "-A"], cwd=str(repo), check=True, capture_output=True, text=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=str(repo), check=True, capture_output=True, text=True)

    artifacts = tmp_path / "artifacts"
    profiles = tmp_path / "profiles"
    profiles.mkdir()
    (profiles / "default.json").write_text(json.dumps({"name": "default", "gates": []}), encoding="utf-8")
    compiler = ContextPackCompiler(repo, artifacts, profiles)
    task = Task(task_id="T-0001", objective="x", task_type="bugfix")
    path = compiler.compile(task=task, verify_profile="default", failure_bundle={"verdict": {"primary_error": "ValueError: boom", "log_refs": []}}, worktree=repo)
    pack = json.loads(path.read_text(encoding="utf-8"))
    assert "rg_queries" in pack


