from __future__ import annotations

from pathlib import Path

import pytest
import subprocess

from code_assist.orchestrator.models import GateSpec, SandboxSpec, SetupSpec, SpecLintGateSpec, DocsAsTestsGateSpec, VerifyProfile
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


def test_spec_lint_runs_before_setup_and_can_short_circuit(tmp_path: Path) -> None:
    """
    SpecLint is a setup-free gate; verification should not run expensive setup if SpecLint fails hard.
    """
    artifacts = tmp_path / "artifacts"
    runner = VerificationRunner(artifacts)
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "spec").mkdir(parents=True, exist_ok=True)
    # Has an INVARIANT block, but intentionally no markdown table => MISSING_EDGE_CASE_TABLE.
    (repo / "spec" / "x.md").write_text(
        "\n".join(
            [
                "# demo spec",
                "",
                "INVARIANT: inv_demo",
                "",
                "```python",
                "def test_inv_demo():",
                "    assert True",
                "```",
                "",
            ]
        ),
        encoding="utf-8",
    )

    profile = VerifyProfile(
        name="speclint_preflight",
        sandbox=SandboxSpec(type="local"),
        setup=[
            # If this runs, it would create a file we can detect.
            SetupSpec(name="mk_setup_marker", cmd=["python", "-c", "open('setup_ran','w').write('1')"]),
        ],
        gates=[
            GateSpec(
                name="spec_lint",
                type="spec_lint",
                spec_lint=SpecLintGateSpec(spec_dirs=["spec"], auto_questions=False, blocking_questions=False),
                hard=True,
            )
        ],
    )
    verdict = runner.run(task_id="T-0001", profile=profile, cwd=repo, run_key="baseline")
    assert verdict.status == "FAIL"
    assert "spec_lint" in (verdict.failed_gates or [])
    # The key assertion: setup did not run.
    assert verdict.setup_results == []
    assert not (repo / "setup_ran").exists()


def test_docs_as_tests_can_skip_when_no_blocks(tmp_path: Path) -> None:
    """
    If no ACCEPTANCE/INVARIANT blocks exist under spec_dirs, docs_as_tests may be configured
    to SKIP instead of running the test runner on an empty generated dir.
    """
    artifacts = tmp_path / "artifacts"
    runner = VerificationRunner(artifacts)
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "README.md").write_text("x", encoding="utf-8")

    profile = VerifyProfile(
        name="docs_as_tests_missing_ok",
        sandbox=SandboxSpec(type="local"),
        gates=[
            GateSpec(
                name="docs_as_tests",
                type="docs_as_tests",
                docs_as_tests=DocsAsTestsGateSpec(spec_dirs=["spec"], tags=["ACCEPTANCE"], language="python", missing_policy="skip"),
                hard=True,
            )
        ],
    )
    verdict = runner.run(task_id="T-0001", profile=profile, cwd=repo, run_key="baseline")
    assert verdict.status == "PASS"
    assert verdict.gate_results and verdict.gate_results[0].status == "SKIP"


def test_cmd_gate_can_skip_when_no_matching_changed_files(tmp_path: Path) -> None:
    """
    Repo-wide linters can be configured to SKIP when no relevant files changed in the worktree.
    """
    artifacts = tmp_path / "artifacts"
    runner = VerificationRunner(artifacts)
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "README.md").write_text("x", encoding="utf-8")

    subprocess.run(["git", "init", "-b", "main"], cwd=str(repo), check=True, capture_output=True, text=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=str(repo), check=True, capture_output=True, text=True)
    subprocess.run(["git", "config", "user.name", "Test User"], cwd=str(repo), check=True, capture_output=True, text=True)
    subprocess.run(["git", "add", "-A"], cwd=str(repo), check=True, capture_output=True, text=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=str(repo), check=True, capture_output=True, text=True)

    profile = VerifyProfile(
        name="cmd_skip_when_no_py_changes",
        sandbox=SandboxSpec(type="local"),
        gates=[
            GateSpec(
                name="lint",
                cmd=["python", "-c", "import sys; sys.exit(2)"],
                only_if_changed_globs=["**/*.py"],
                skip_if_no_changed_match=True,
                hard=True,
            )
        ],
    )
    verdict = runner.run(task_id="T-0001", profile=profile, cwd=repo, run_key="baseline")
    assert verdict.status == "PASS"
    assert verdict.gate_results and verdict.gate_results[0].status == "SKIP"

    # Now introduce a python change; gate should run (and fail due to exit code 2).
    (repo / "src").mkdir(parents=True, exist_ok=True)
    (repo / "src" / "x.py").write_text("print('hi')\n", encoding="utf-8")
    verdict2 = runner.run(task_id="T-0002", profile=profile, cwd=repo, run_key="baseline")
    assert verdict2.status == "FAIL"
    assert verdict2.gate_results and verdict2.gate_results[0].status == "FAIL"


def test_preflight_soft_failure_does_not_skip_setup(tmp_path: Path) -> None:
    """
    Regression test: preflight should only short-circuit the suite when the preflight gate is hard.
    """
    artifacts = tmp_path / "artifacts"
    runner = VerificationRunner(artifacts)
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "spec").mkdir(parents=True, exist_ok=True)
    # Intentionally fails MISSING_EDGE_CASE_TABLE.
    (repo / "spec" / "x.md").write_text(
        "\n".join(
            [
                "# demo spec",
                "",
                "INVARIANT: inv_demo",
                "",
                "```python",
                "def test_inv_demo():",
                "    assert True",
                "```",
                "",
            ]
        ),
        encoding="utf-8",
    )

    profile = VerifyProfile(
        name="soft_preflight",
        sandbox=SandboxSpec(type="local"),
        setup=[
            SetupSpec(name="mk_setup_marker", cmd=["python", "-c", "open('setup_ran','w').write('1')"]),
        ],
        gates=[
            # Soft spec_lint failure should not skip setup.
            GateSpec(
                name="spec_lint",
                type="spec_lint",
                spec_lint=SpecLintGateSpec(spec_dirs=["spec"], auto_questions=False, blocking_questions=False),
                hard=False,
            )
        ],
    )
    verdict = runner.run(task_id="T-0001", profile=profile, cwd=repo, run_key="baseline")
    assert verdict.status == "FAIL"
    assert (repo / "setup_ran").exists()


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


