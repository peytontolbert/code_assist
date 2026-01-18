from __future__ import annotations

import json
import subprocess
from pathlib import Path

from code_assist.orchestrator.models import GateSpec, VerifyProfile
from code_assist.orchestrator.verification import VerificationRunner


def _run(cmd: list[str], cwd: Path) -> None:
    subprocess.run(cmd, cwd=str(cwd), check=True, capture_output=True, text=True)


def _write(p: Path, s: str) -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(s, encoding="utf-8")


def _init_repo(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    _run(["git", "init", "-b", "main"], repo)
    _run(["git", "config", "user.email", "test@example.com"], repo)
    _run(["git", "config", "user.name", "Test User"], repo)
    _write(repo / "README.md", "# Demo\n")
    _write(repo / "docs" / "adr" / "0001.md", "DECISION: no redis\nRATIONALE: keep deps minimal\n")
    _write(repo / "app.py", "print('hello')\n")
    _run(["git", "add", "-A"], repo)
    _run(["git", "commit", "-m", "init"], repo)


def test_adr_compliance_fails_on_forbidden_term_in_diff(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)

    # Introduce forbidden term in working tree diff.
    _write(repo / "app.py", "print('redis')\n")

    artifacts = tmp_path / "artifacts"
    vr = VerificationRunner(artifacts)
    profile = VerifyProfile(
        name="p",
        gates=[
            GateSpec(
                name="adr",
                type="adr_compliance",
                adr_compliance={
                    "doc_globs": ["docs/adr/**/*.md"],
                    "enforce_on": "diff",
                    "require_nonempty": True,
                },
            )
        ],
    )
    verdict = vr.run(task_id="T-0001", profile=profile, cwd=repo, extra_env={})
    assert verdict.status == "FAIL"

    report = artifacts / "T-0001" / "oracle" / "adr_compliance" / "adr" / "adr_compliance_report.json"
    obj = json.loads(report.read_text(encoding="utf-8"))
    assert obj.get("status") == "FAIL"
    assert any(h.get("term") == "redis" for h in (obj.get("hits") or []))


def test_adr_compliance_passes_when_clean(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)

    artifacts = tmp_path / "artifacts"
    vr = VerificationRunner(artifacts)
    profile = VerifyProfile(
        name="p",
        gates=[
            GateSpec(
                name="adr",
                type="adr_compliance",
                adr_compliance={
                    "doc_globs": ["docs/adr/**/*.md"],
                    "enforce_on": "diff",
                    "require_nonempty": True,
                },
            )
        ],
    )
    verdict = vr.run(task_id="T-0001", profile=profile, cwd=repo, extra_env={})
    assert verdict.status == "PASS"


