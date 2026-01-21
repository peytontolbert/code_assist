from __future__ import annotations

import subprocess
from pathlib import Path

from code_assist.orchestrator.orchestrator import Orchestrator


def _run(cmd: list[str], cwd: Path) -> None:
    subprocess.run(cmd, cwd=str(cwd), check=True, capture_output=True, text=True)


def _init_git_repo(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    _run(["git", "init", "-b", "main"], repo)
    _run(["git", "config", "user.email", "test@example.com"], repo)
    _run(["git", "config", "user.name", "Test User"], repo)
    (repo / "README.md").write_text("hello\n", encoding="utf-8")
    _run(["git", "add", "-A"], repo)
    _run(["git", "commit", "-m", "init"], repo)


def test_enumerator_enqueues_skill_patches_into_inbox(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    orch = Orchestrator.for_repo(repo)
    orch.init_repo_state()

    task = orch.create_task(objective="Fix crash", task_type="bugfix")

    # Seed a skill artifact into the same knowledge store.
    orch.knowledge.add_skill_artifact(
        skill_id="S-enum",
        task_type="bugfix",
        objective="Fix crash",
        failure_text="ValueError: bad",
        patch_text="diff --git a/README.md b/README.md\n--- a/README.md\n+++ b/README.md\n@@\n+note\n",
        verifier_profile="general_strict",
        verifier_summary={"status": "PASS"},
        contract={"task_type": "bugfix"},
        preconditions={"touched_paths": ["README.md"]},
        replay={},
    )

    ctx = tmp_path / "ctx.json"
    ctx.write_text("{}", encoding="utf-8")

    wrote = orch._enumerator_enqueue_candidates(  # type: ignore[attr-defined]
        task=task,
        attempt=1,
        context_pack_path=ctx,
        primary_error="ValueError: bad",
        max_candidates=2,
    )
    assert wrote >= 1

    inbox_task_dir = orch.paths.inbox_dir / task.task_id
    assert inbox_task_dir.exists()
    # At least one proposal JSON should exist.
    assert any(p.name.endswith(".json") for p in inbox_task_dir.iterdir())


