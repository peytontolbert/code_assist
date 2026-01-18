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
    _write(repo / "README.md", "x\n")
    _run(["git", "add", "-A"], repo)
    _run(["git", "commit", "-m", "init"], repo)


def test_confidence_and_coverage_are_persisted_into_per_run_verdict_and_can_block(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)

    # No gates so baseline would PASS; but require acceptance coverage + high confidence.
    profiles = repo / ".code_assist" / "profiles"
    profiles.mkdir(parents=True, exist_ok=True)
    (profiles / "no_gates.json").write_text('{"name":"no_gates","gates":[]}', encoding="utf-8")

    _write(
        repo / ".code_assist" / "config.json",
        json.dumps(
            {
                "oracle_confidence": {"enabled": True, "minimum_required": 0.9},
                "oracle_coverage": {"enabled": True, "min_acceptance_blocks": 1},
            },
            indent=2,
        ),
    )

    orch = Orchestrator.for_repo(repo, agent="mock")
    orch.init_repo_state()
    t = orch.create_task(objective="", task_type="bugfix")

    v = orch.run_task(task_id=t.task_id, verify_profile="no_gates", target_branch="main", max_repairs=0, act_on_pass=False)
    assert v.status == "FAIL"

    per_run = repo / ".code_assist" / "artifacts" / t.task_id / "verdicts" / "baseline.json"
    obj = json.loads(per_run.read_text(encoding="utf-8"))
    assert "confidence_score" in obj
    assert "coverage_actual" in obj
    assert obj.get("coverage_pass") is False


