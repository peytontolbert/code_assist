from __future__ import annotations

import json
import subprocess
from pathlib import Path

from code_assist.orchestrator.orchestrator import Orchestrator


def _run(cmd: list[str], cwd: Path) -> None:
    subprocess.run(cmd, cwd=str(cwd), check=True, capture_output=True, text=True)


def test_inbox_ignores_proposal_with_path_traversal_patch_path(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir(parents=True, exist_ok=True)
    _run(["git", "init", "-b", "main"], repo)
    _run(["git", "config", "user.email", "test@example.com"], repo)
    _run(["git", "config", "user.name", "Test User"], repo)
    (repo / "README.md").write_text("x\n", encoding="utf-8")
    _run(["git", "add", "-A"], repo)
    _run(["git", "commit", "-m", "init"], repo)

    orch = Orchestrator.for_repo(repo)
    orch.init_repo_state()

    task = orch.create_task(objective="Fix failing tests", task_type="bugfix")

    # Write a malformed/untrusted proposal referencing a patch path outside the inbox dir.
    inbox_dir = repo / ".code_assist" / "inbox" / task.task_id
    inbox_dir.mkdir(parents=True, exist_ok=True)
    (inbox_dir / "proposal-0001.json").write_text(
        json.dumps(
            {
                "task_id": task.task_id,
                "summary": "evil",
                "patch_path": "../../etc/passwd",
                "ops": [],
                "files_changed": [],
            },
            indent=2,
        ),
        encoding="utf-8",
    )

    # Listing proposals should not raise.
    props = orch.inbox.list_proposals(task.task_id, is_consumed=orch.log.is_proposal_consumed)
    assert props == []


