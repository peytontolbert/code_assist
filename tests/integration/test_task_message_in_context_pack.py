from __future__ import annotations

import json
import subprocess
from pathlib import Path

from code_assist.orchestrator.context_pack import ContextPackCompiler
from code_assist.orchestrator.event_log import SQLiteEventLog
from code_assist.orchestrator.models import Event, Task


def test_task_messages_are_included_in_context_pack(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-b", "main"], cwd=str(repo), check=True, capture_output=True, text=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=str(repo), check=True, capture_output=True, text=True)
    subprocess.run(["git", "config", "user.name", "Test User"], cwd=str(repo), check=True, capture_output=True, text=True)
    (repo / "README.md").write_text("x", encoding="utf-8")
    subprocess.run(["git", "add", "-A"], cwd=str(repo), check=True, capture_output=True, text=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=str(repo), check=True, capture_output=True, text=True)

    artifacts = tmp_path / "artifacts"
    profiles = tmp_path / "profiles"
    profiles.mkdir()
    (profiles / "default.json").write_text(json.dumps({"name": "default", "gates": []}), encoding="utf-8")

    db = tmp_path / "db.sqlite3"
    log = SQLiteEventLog(db)
    log.ensure_schema()
    task = Task(task_id="T-0001", objective="docs", task_type="bugfix")
    log.append(
        Event(
            task_id=task.task_id,
            type="TASK_MESSAGE",
            payload={"role": "user", "content": "Please update docs/reference/CLI.md"},
        )
    )

    compiler = ContextPackCompiler(repo, artifacts, profiles)
    path = compiler.compile(
        task=task,
        verify_profile="default",
        failure_bundle={"verdict": {"primary_error": None, "log_refs": []}},
        chat_history=[{"role": "user", "content": "Please update docs/reference/CLI.md"}],
        worktree=repo,
    )
    pack = json.loads(path.read_text(encoding="utf-8"))
    assert "chat_history" in pack
    assert pack["chat_history"] and pack["chat_history"][0]["content"] == "Please update docs/reference/CLI.md"


