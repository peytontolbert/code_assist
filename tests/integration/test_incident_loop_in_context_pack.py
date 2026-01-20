from __future__ import annotations

import json
import subprocess
from pathlib import Path

from code_assist.orchestrator.context_pack import ContextPackCompiler
from code_assist.orchestrator.models import Task


def _run(cmd: list[str], cwd: Path) -> None:
    subprocess.run(cmd, cwd=str(cwd), check=True, capture_output=True, text=True)


def test_incident_artifacts_are_included_in_context_pack(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _run(["git", "init", "-b", "main"], repo)
    _run(["git", "config", "user.email", "test@example.com"], repo)
    _run(["git", "config", "user.name", "Test User"], repo)
    (repo / "README.md").write_text("x", encoding="utf-8")
    _run(["git", "add", "-A"], repo)
    _run(["git", "commit", "-m", "init"], repo)

    artifacts = tmp_path / "artifacts"
    profiles = tmp_path / "profiles"
    profiles.mkdir()
    (profiles / "default.json").write_text(json.dumps({"name": "default", "gates": []}), encoding="utf-8")

    task = Task(task_id="T-INC-1", objective="incident", task_type="incident")

    # Write an incident artifact where the compiler expects it.
    inc_path = artifacts / task.task_id / "incident" / "detect" / "1.json"
    inc_path.parent.mkdir(parents=True, exist_ok=True)
    inc_path.write_text(json.dumps({"summary": "db outage", "severity": "SEV1"}, indent=2), encoding="utf-8")

    compiler = ContextPackCompiler(repo, artifacts, profiles)
    out = compiler.compile(task=task, verify_profile="default", failure_bundle={"verdict": {"primary_error": None, "log_refs": []}}, worktree=repo)
    pack = json.loads(out.read_text(encoding="utf-8"))
    inc = pack.get("incident")
    assert isinstance(inc, dict)
    items = inc.get("artifacts")
    assert isinstance(items, list)
    assert any(isinstance(x, dict) and x.get("path", "").startswith("incident/") for x in items)


