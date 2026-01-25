from __future__ import annotations

import json
import subprocess
from pathlib import Path

from code_assist.orchestrator.models import GateSpec, SpecLintGateSpec, VerifyProfile
from code_assist.orchestrator.orchestrator import Orchestrator
from code_assist.orchestrator.verification import VerificationRunner


def _run(cmd: list[str], cwd: Path) -> None:
    subprocess.run(cmd, cwd=str(cwd), check=True, capture_output=True, text=True)


def _write(p: Path, s: str) -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(s, encoding="utf-8")


def _init_clean_repo(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    _run(["git", "init", "-b", "main"], repo)
    _run(["git", "config", "user.email", "test@example.com"], repo)
    _run(["git", "config", "user.name", "Test User"], repo)
    _write(repo / "README.md", "hello\n")
    _write(repo / "src" / "demo.py", "def public_api(x: int) -> int:\n    return x\n")
    _run(["git", "add", "-A"], repo)
    _run(["git", "commit", "-m", "init"], repo)


def test_speclint_gate_writes_report_and_questions(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _write(repo / "src" / "demo.py", "def api(x: int) -> int:\n    return x\n")

    artifacts = tmp_path / "artifacts"
    runner = VerificationRunner(artifacts)
    profile = VerifyProfile(
        name="speclint_only",
        gates=[
            GateSpec(
                name="speclint",
                type="spec_lint",
                spec_lint=SpecLintGateSpec(spec_dirs=["spec"]),
            )
        ],
    )
    verdict = runner.run(task_id="T-0001", profile=profile, cwd=repo, run_key="baseline")
    assert verdict.status == "FAIL"
    oracle_dir = artifacts / "T-0001" / "oracle" / "spec_lint" / "speclint"
    assert (oracle_dir / "oracle_spec.json").exists()
    assert (oracle_dir / "spec_lint_report.json").exists()
    assert (oracle_dir / "oracle_questions.json").exists()
    report = json.loads((oracle_dir / "spec_lint_report.json").read_text(encoding="utf-8"))
    assert report["ok"] is False
    assert report["errors"], "expected at least one spec lint error"
    qs = json.loads((oracle_dir / "oracle_questions.json").read_text(encoding="utf-8"))
    assert qs["questions"], "expected auto-questions"


def test_speclint_missing_specs_can_skip_when_configured(tmp_path: Path) -> None:
    """
    If a repo hasn't adopted the spec/ convention yet (no markdown specs found),
    SpecLint can be configured to report but not fail the suite (treat as "missing").
    """
    repo = tmp_path / "repo"
    repo.mkdir()
    _write(repo / "src" / "demo.py", "def api(x: int) -> int:\n    return x\n")

    artifacts = tmp_path / "artifacts"
    runner = VerificationRunner(artifacts)
    profile = VerifyProfile(
        name="speclint_only_missing_ok",
        gates=[
            GateSpec(
                name="speclint",
                type="spec_lint",
                spec_lint=SpecLintGateSpec(spec_dirs=["spec"], missing_policy="skip", auto_questions=False, blocking_questions=False),
                hard=True,
            )
        ],
    )
    verdict = runner.run(task_id="T-0001", profile=profile, cwd=repo, run_key="baseline")
    assert verdict.status == "PASS"
    assert verdict.gate_results and verdict.gate_results[0].status == "SKIP"
    oracle_dir = artifacts / "T-0001" / "oracle" / "spec_lint" / "speclint"
    report = json.loads((oracle_dir / "spec_lint_report.json").read_text(encoding="utf-8"))
    assert report["ok"] is False
    assert report["stats"]["spec_files"] == 0


def test_orchestrator_blocks_on_speclint_questions(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_clean_repo(repo)
    orch = Orchestrator.for_repo(repo, agent="mock")
    orch.init_repo_state()

    # Create a profile that runs ONLY SpecLint (so we can observe WAITING_HUMAN deterministically).
    prof = {
        "name": "speclint_only",
        "gates": [
            {
                "name": "speclint",
                "type": "spec_lint",
                "cmd": [],
                "spec_lint": {"spec_dirs": ["spec"], "auto_questions": True, "blocking_questions": True},
                "hard": True,
            }
        ],
    }
    (repo / ".code_assist" / "profiles" / "speclint_only.json").write_text(json.dumps(prof, indent=2), encoding="utf-8")

    task = orch.create_task(objective="", task_type="bugfix")
    v = orch.run_task(task_id=task.task_id, verify_profile="speclint_only", target_branch="main", max_repairs=1, act_on_pass=False)
    assert v.status == "FAIL"
    assert orch.log.get_task(task.task_id).status == "WAITING_HUMAN"
    assert "ORACLE_BLOCKED" in orch.log.list_event_types(task.task_id)


