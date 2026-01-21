from __future__ import annotations

import subprocess
from pathlib import Path

from code_assist.orchestrator.context_pack import ContextPackCompiler
from code_assist.orchestrator.models import Task


def _run(cmd: list[str], cwd: Path) -> None:
    subprocess.run(cmd, cwd=str(cwd), check=True, capture_output=True, text=True)


def test_context_pack_does_not_read_files_outside_worktree(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir(parents=True, exist_ok=True)
    _run(["git", "init", "-b", "main"], repo)
    _run(["git", "config", "user.email", "test@example.com"], repo)
    _run(["git", "config", "user.name", "Test User"], repo)
    (repo / "README.md").write_text("x\n", encoding="utf-8")
    _run(["git", "add", "-A"], repo)
    _run(["git", "commit", "-m", "init"], repo)

    # Create a file outside the repo that would be sensitive if read.
    outside = tmp_path / "secret.py"
    outside.write_text("SECRET = 'nope'\n", encoding="utf-8")

    artifacts = tmp_path / "artifacts"
    compiler = ContextPackCompiler(repo, artifacts, profiles_dir=(repo / ".code_assist" / "profiles"))

    # Malicious-looking primary_error that tries to trick snippet extraction into reading ../secret.py.
    primary_error = f"../{outside.name}:1: boom"

    task = Task(task_id="T-0001", objective="x", task_type="bugfix", status="INTAKE")
    out_path = compiler.compile(
        task=task,
        verify_profile="default",
        failure_bundle={"verdict": {"primary_error": primary_error}},
        chat_history=[],
        worktree=repo,
    )
    txt = out_path.read_text(encoding="utf-8", errors="replace")
    assert "SECRET = 'nope'" not in txt


