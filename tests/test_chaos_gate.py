from __future__ import annotations

import subprocess
from pathlib import Path

from code_assist.orchestrator.models import ChaosGateSpec, GateSpec, SandboxSpec, VerifyProfile
from code_assist.orchestrator.verification import VerificationRunner


def _run(cmd: list[str], cwd: Path) -> None:
    subprocess.run(cmd, cwd=str(cwd), check=True, capture_output=True, text=True)


def _init_git_repo(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    _run(["git", "init", "-b", "main"], repo)
    _run(["git", "config", "user.email", "test@example.com"], repo)
    _run(["git", "config", "user.name", "Test User"], repo)


def test_chaos_gate_runs_faults_and_passes(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    # Ensure there's at least one commit (some helpers assume git history exists).
    (repo / "README.md").write_text("x\n", encoding="utf-8")
    _run(["git", "add", "-A"], repo)
    _run(["git", "commit", "-m", "init"], repo)

    artifacts = tmp_path / "artifacts"
    runner = VerificationRunner(artifacts)
    prof = VerifyProfile(
        name="chaos",
        sandbox=SandboxSpec(type="local"),
        gates=[
            GateSpec(
                name="chaos",
                type="chaos",
                cmd=["python", "-c", "import os; print(os.environ.get('CHAOS_FAULT',''));"],
                chaos=ChaosGateSpec(faults=["latency", "disk_full"], attempts_per_fault=1),
                hard=True,
                timeout_seconds=60,
            )
        ],
    )
    verdict = runner.run(task_id="T-CHAOS-1", profile=prof, cwd=repo)
    assert verdict.status == "PASS"
    o = artifacts / "T-CHAOS-1" / "oracle" / "chaos" / "chaos"
    assert (o / "oracle_spec.json").exists()
    assert (o / "oracle_run.json").exists()


