from __future__ import annotations

import json
import subprocess
from pathlib import Path

from code_assist.orchestrator.orchestrator import Orchestrator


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
    _run(["git", "add", "-A"], repo)
    _run(["git", "commit", "-m", "init"], repo)


def test_regulatory_evidence_gate_fails_when_missing(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)

    orch = Orchestrator.for_repo(repo, agent="mock")
    orch.init_repo_state()

    # Profile that enforces evidence presence.
    profiles = repo / ".code_assist" / "profiles"
    profiles.mkdir(parents=True, exist_ok=True)
    (profiles / "reg.json").write_text(
        json.dumps(
            {
                "name": "reg",
                "gates": [
                    {
                        "name": "soc2",
                        "type": "regulatory_evidence",
                        "hard": True,
                        "regulatory_evidence": {
                            "framework": "SOC2",
                            "require_nonempty": True,
                            "controls": [
                                {
                                    "control_id": "CC6.1",
                                    "required_paths": ["evidence/soc2/cc6_1.txt"],
                                }
                            ],
                        },
                    }
                ],
            },
            indent=2,
        ),
        encoding="utf-8",
    )

    t = orch.create_task(objective="Enforce regulatory evidence", task_type="chore")
    v = orch.run_task(task_id=t.task_id, verify_profile="reg", target_branch="main", max_repairs=0, act_on_pass=False)
    assert v.status == "FAIL"

    oracle_dir = repo / ".code_assist" / "artifacts" / t.task_id / "oracle" / "regulatory_evidence" / "soc2"
    assert (oracle_dir / "oracle_spec.json").exists()
    assert (oracle_dir / "oracle_run.json").exists()
    assert (oracle_dir / "evidence_report.json").exists()


def test_regulatory_evidence_gate_passes_and_copies_evidence(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)

    # Provide evidence in-repo (owned by repo, copied into artifacts).
    _write(repo / "evidence" / "soc2" / "cc6_1.txt", "ok\n")
    _run(["git", "add", "-A"], repo)
    _run(["git", "commit", "-m", "add evidence"], repo)

    orch = Orchestrator.for_repo(repo, agent="mock")
    orch.init_repo_state()

    profiles = repo / ".code_assist" / "profiles"
    profiles.mkdir(parents=True, exist_ok=True)
    (profiles / "reg.json").write_text(
        json.dumps(
            {
                "name": "reg",
                "gates": [
                    {
                        "name": "soc2",
                        "type": "regulatory_evidence",
                        "hard": True,
                        "regulatory_evidence": {
                            "framework": "SOC2",
                            "controls": [
                                {
                                    "control_id": "CC6.1",
                                    "required_paths": ["evidence/soc2/cc6_1.txt"],
                                }
                            ],
                        },
                    }
                ],
            },
            indent=2,
        ),
        encoding="utf-8",
    )

    t = orch.create_task(objective="Enforce regulatory evidence", task_type="chore")
    v = orch.run_task(task_id=t.task_id, verify_profile="reg", target_branch="main", max_repairs=0, act_on_pass=False)
    assert v.status == "PASS"

    oracle_dir = repo / ".code_assist" / "artifacts" / t.task_id / "oracle" / "regulatory_evidence" / "soc2"
    copied = oracle_dir / "evidence" / "evidence" / "soc2" / "cc6_1.txt"
    assert copied.exists()


