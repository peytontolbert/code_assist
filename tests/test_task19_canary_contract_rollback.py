from __future__ import annotations

import json
import subprocess
from pathlib import Path

from code_assist.orchestrator.models import (
    CanaryGateSpec,
    CanaryThresholdSpec,
    ContractTestsGateSpec,
    GateSpec,
    RollbackEvidenceGateSpec,
    SandboxSpec,
    VerifyProfile,
)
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


def test_canary_gate_reads_snapshot_and_checks_thresholds(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    _write(
        repo / "slo_snapshot.json",
        json.dumps({"metrics": {"error_rate": 0.01, "p95_ms": 120.0}}, indent=2),
    )
    _run(["git", "add", "-A"], repo)
    _run(["git", "commit", "-m", "init"], repo)

    artifacts = tmp_path / "artifacts"
    runner = VerificationRunner(artifacts)
    prof = VerifyProfile(
        name="canary",
        sandbox=SandboxSpec(type="local"),
        gates=[
            GateSpec(
                name="canary_gate",
                type="canary",
                canary=CanaryGateSpec(
                    snapshot_path="slo_snapshot.json",
                    thresholds=[
                        CanaryThresholdSpec(metric="error_rate", op="<=", value=0.05),
                        CanaryThresholdSpec(metric="p95_ms", op="<=", value=250.0),
                    ],
                ),
                hard=True,
                timeout_seconds=60,
            )
        ],
    )
    verdict = runner.run(task_id="T-1901", profile=prof, cwd=repo)
    assert verdict.status == "PASS"
    o = artifacts / "T-1901" / "oracle" / "canary" / "canary_gate"
    assert (o / "oracle_spec.json").exists()
    assert (o / "oracle_run.json").exists()
    assert (o / "slo_snapshot.json").exists()


def test_rollback_evidence_gate_validates_proof(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    _write(
        repo / "rollback_proof.json",
        json.dumps({"from": "v2", "to": "v1", "duration_seconds": 12.3, "ok": True}, indent=2),
    )
    _run(["git", "add", "-A"], repo)
    _run(["git", "commit", "-m", "init"], repo)

    artifacts = tmp_path / "artifacts"
    runner = VerificationRunner(artifacts)
    prof = VerifyProfile(
        name="rb",
        sandbox=SandboxSpec(type="local"),
        gates=[
            GateSpec(
                name="rb",
                type="rollback_evidence",
                rollback_evidence=RollbackEvidenceGateSpec(proof_path="rollback_proof.json"),
                hard=True,
                timeout_seconds=60,
            )
        ],
    )
    verdict = runner.run(task_id="T-1902", profile=prof, cwd=repo)
    assert verdict.status == "PASS"
    o = artifacts / "T-1902" / "oracle" / "rollback_evidence" / "rb"
    assert (o / "oracle_spec.json").exists()
    assert (o / "oracle_run.json").exists()
    assert (o / "rollback_proof.json").exists()


def test_contract_tests_gate_reads_report(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    _write(repo / "contract_report.json", json.dumps({"status": "PASS", "ok": True}, indent=2))
    _run(["git", "add", "-A"], repo)
    _run(["git", "commit", "-m", "init"], repo)

    artifacts = tmp_path / "artifacts"
    runner = VerificationRunner(artifacts)
    prof = VerifyProfile(
        name="ct",
        sandbox=SandboxSpec(type="local"),
        gates=[
            GateSpec(
                name="ct",
                type="contract_tests",
                contract_tests=ContractTestsGateSpec(report_path="contract_report.json", require_pass=True),
                hard=True,
                timeout_seconds=60,
            )
        ],
    )
    verdict = runner.run(task_id="T-1903", profile=prof, cwd=repo)
    assert verdict.status == "PASS"
    o = artifacts / "T-1903" / "oracle" / "contract_tests" / "ct"
    assert (o / "oracle_spec.json").exists()
    assert (o / "oracle_run.json").exists()
    assert (o / "contract_report.json").exists()


