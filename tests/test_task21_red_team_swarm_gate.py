from __future__ import annotations

import json
import subprocess
from pathlib import Path

from code_assist.orchestrator.models import GateSpec, RedTeamSwarmGateSpec, SandboxSpec, VerifyProfile
from code_assist.orchestrator.verification import VerificationRunner


def _run(cmd: list[str], cwd: Path) -> None:
    subprocess.run(cmd, cwd=str(cwd), check=True, capture_output=True, text=True)


def _write(p: Path, s: str) -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(s, encoding="utf-8")


def _init_git_repo(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    _run(["git", "init", "-b", "main"], repo)
    _run(["git", "config", "user.email", "test@example.com"], repo)
    _run(["git", "config", "user.name", "Test User"], repo)


def test_red_team_swarm_gate_emits_logs_minimized_payloads_and_regression_patch(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_git_repo(repo)

    # Target "vulnerable" command: signals exploit success when payload contains a classic token.
    _write(
        repo / "vuln.py",
        "\n".join(
            [
                "import os",
                "p = os.environ.get('REDTEAM_PAYLOAD', '')",
                "if 'OR 1=1' in p:",
                "    print('EXPLOIT_SUCCESS')",
                "else:",
                "    print('OK')",
                "",
            ]
        ),
    )
    _write(repo / "pytest.ini", "[pytest]\naddopts = -q\n")
    _run(["git", "add", "-A"], repo)
    _run(["git", "commit", "-m", "init"], repo)

    artifacts = tmp_path / "artifacts"
    runner = VerificationRunner(artifacts)
    prof = VerifyProfile(
        name="redteam",
        sandbox=SandboxSpec(type="local"),
        gates=[
            GateSpec(
                name="redteam",
                type="red_team_swarm",
                cmd=["python", "vuln.py"],
                red_team_swarm=RedTeamSwarmGateSpec(
                    suites=["injection", "dependency_confusion"],
                    max_attempts_per_suite=10,
                    interesting_regex=r"EXPLOIT_SUCCESS",
                    interesting_on_nonzero=False,
                    minimize_enabled=True,
                    minimize_max_steps=50,
                    minimize_timeout_seconds=2,
                    dependency_confusion_fail_on_risky=False,
                ),
                hard=True,
                timeout_seconds=30,
            )
        ],
    )

    verdict = runner.run(task_id="T-RT1", profile=prof, cwd=repo)
    assert verdict.status == "FAIL"

    oracle_dir = artifacts / "T-RT1" / "oracle" / "security" / "red_team_swarm" / "redteam"
    assert (oracle_dir / "oracle_spec.json").exists()
    assert (oracle_dir / "oracle_run.json").exists()
    assert (oracle_dir / "attempts.jsonl").exists()
    assert (oracle_dir / "minimized_payloads.json").exists()
    assert (oracle_dir / "regression_tests.patch").exists()

    obj = json.loads((oracle_dir / "minimized_payloads.json").read_text(encoding="utf-8"))
    mins = list(obj.get("minimized") or [])
    assert mins, "expected at least one minimized payload"
    first = mins[0]
    assert len(first["minimized_payload"]) <= len(first["payload"])


