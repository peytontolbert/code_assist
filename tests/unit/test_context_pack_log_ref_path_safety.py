from __future__ import annotations

import subprocess
from pathlib import Path

from code_assist.orchestrator.context_pack import ContextPackCompiler
from code_assist.orchestrator.models import Task


def _run(cmd: list[str], cwd: Path) -> None:
    subprocess.run(cmd, cwd=str(cwd), check=True, capture_output=True, text=True)


def test_context_pack_does_not_read_log_refs_outside_artifacts_dir(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir(parents=True, exist_ok=True)
    _run(["git", "init", "-b", "main"], repo)
    _run(["git", "config", "user.email", "test@example.com"], repo)
    _run(["git", "config", "user.name", "Test User"], repo)
    (repo / "README.md").write_text("x\n", encoding="utf-8")
    _run(["git", "add", "-A"], repo)
    _run(["git", "commit", "-m", "init"], repo)

    outside = tmp_path / "secret.log"
    outside.write_text("TOP_SECRET\n", encoding="utf-8")

    artifacts = tmp_path / "artifacts"
    compiler = ContextPackCompiler(repo, artifacts, profiles_dir=(repo / ".code_assist" / "profiles"))

    task = Task(task_id="T-0001", objective="x", task_type="bugfix", status="INTAKE")
    out_path = compiler.compile(
        task=task,
        verify_profile="default",
        failure_bundle={"verdict": {"primary_error": "boom", "log_refs": [str(outside)]}},
        chat_history=[],
        worktree=repo,
    )
    txt = out_path.read_text(encoding="utf-8", errors="replace")
    assert "TOP_SECRET" not in txt


