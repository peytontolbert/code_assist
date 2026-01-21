from __future__ import annotations

import json
import subprocess
from pathlib import Path

from code_assist.orchestrator.models import FlakeControlSpec, GateSpec, VerifyProfile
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
    _write(repo / "README.md", "hello\n")
    _run(["git", "add", "-A"], repo)
    _run(["git", "commit", "-m", "init"], repo)


def test_envcapsule_written_for_every_verify_run(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    artifacts = tmp_path / "artifacts"
    runner = VerificationRunner(artifacts)

    profile = VerifyProfile(
        name="ok",
        gates=[GateSpec(name="ok", cmd=["python", "-c", "print('ok')"])],
    )
    v = runner.run(task_id="T-0001", profile=profile, cwd=repo, run_key="baseline")
    assert v.status == "PASS"
    assert v.envcapsule_path is not None
    assert v.replay_path is not None

    envcapsule = artifacts / "T-0001" / "envcapsules" / "baseline.json"
    assert envcapsule.exists()
    obj = json.loads(envcapsule.read_text(encoding="utf-8"))
    assert obj["run_key"] == "baseline"
    assert obj["git"]["is_git_repo"] is True
    assert "tool_versions" in obj

    replay = artifacts / "T-0001" / "replay" / "baseline.json"
    assert replay.exists()
    r = json.loads(replay.read_text(encoding="utf-8"))
    assert r["task_id"] == "T-0001"
    assert r["run_key"] == "baseline"


def test_flake_control_reruns_and_persists_oracle_run(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    artifacts = tmp_path / "artifacts"
    runner = VerificationRunner(artifacts)

    # Initial run: no CODE_ASSIST_RERUN_SEED => seed defaults to 0 => fail.
    # Reruns: set seed_start=1 => pass for 1 (odd), fail for 2 (even) => seed_sensitive.
    gate = GateSpec(
        name="seed_sensitive",
        cmd=["python", "-c", "import os,sys; s=int(os.environ.get('CODE_ASSIST_RERUN_SEED','0')); sys.exit(0 if (s%2)==1 else 1)"],
        flake=FlakeControlSpec(rerun_same_seed=0, rerun_different_seed=2, seed_env_var="CODE_ASSIST_RERUN_SEED", seed_start=1),
    )
    profile = VerifyProfile(name="flake", gates=[gate])
    v = runner.run(task_id="T-0002", profile=profile, cwd=repo, run_key="baseline")
    assert v.status == "FAIL"

    oracle = artifacts / "T-0002" / "oracle" / "flake_control" / "seed_sensitive" / "oracle_run.baseline.json"
    assert oracle.exists()
    obj = json.loads(oracle.read_text(encoding="utf-8"))
    assert obj["oracle_type"] == "flake_control"
    assert obj["classification"] in {"seed_sensitive", "flaky"}
    assert len(obj["runs"]) >= 3


