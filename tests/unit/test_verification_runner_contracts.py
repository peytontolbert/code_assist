from __future__ import annotations

from pathlib import Path

import pytest

from code_assist.orchestrator.models import GateSpec, SandboxSpec, SetupSpec, VerifyProfile
from code_assist.orchestrator.verification import VerificationRunner


pytestmark = pytest.mark.contract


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


def test_verification_setup_steps_run_before_gates(tmp_path: Path) -> None:
    artifacts = tmp_path / "artifacts"
    runner = VerificationRunner(artifacts)
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "README.md").write_text("x", encoding="utf-8")

    profile = VerifyProfile(
        name="setup_then_gate",
        sandbox=SandboxSpec(type="local"),
        setup=[
            SetupSpec(
                name="mk",
                cmd=["python", "-c", "open('setup_ran','w').write('1')"],
                timeout_seconds=30,
                skip_if_missing=False,
            )
        ],
        gates=[GateSpec(name="check", cmd=["python", "-c", "import pathlib; assert pathlib.Path('setup_ran').exists()"], hard=True)],
    )
    verdict = runner.run(task_id="T-0001", profile=profile, cwd=repo)
    assert verdict.status == "PASS"
    assert verdict.setup_results and verdict.setup_results[0].status == "PASS"


def test_docker_cmd_includes_cache_network_and_limits(tmp_path: Path) -> None:
    artifacts = tmp_path / "artifacts"
    runner = VerificationRunner(artifacts)
    repo = tmp_path / "repo"
    repo.mkdir()
    env = {"PYTHONDONTWRITEBYTECODE": "1"}
    sandbox = SandboxSpec(
        type="docker",
        skip_if_missing=True,
        image="python:3.12-slim",
        workdir="/repo",
        network="none",
        cpus=1.5,
        memory="256m",
        pip_cache=True,
    )
    cmd = runner._build_docker_cmd(
        cmd=["python", "-c", "print('ok')"],
        cwd=repo,
        env=env,
        sandbox=sandbox,
        image=sandbox.image or "",
        workdir=sandbox.workdir,
    )
    # network/limits
    assert "--network" in cmd and "none" in cmd
    assert "--cpus" in cmd and "1.5" in cmd
    assert "--memory" in cmd and "256m" in cmd
    # pip cache mount + env
    assert "PIP_CACHE_DIR=/pip-cache" in cmd
    assert any(x.endswith(":/pip-cache") for x in cmd if isinstance(x, str))


