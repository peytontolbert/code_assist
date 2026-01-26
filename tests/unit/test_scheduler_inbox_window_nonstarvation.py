from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from code_assist.orchestrator.orchestrator import Orchestrator


pytestmark = pytest.mark.unit


def _run(cmd: list[str], cwd: Path) -> None:
    subprocess.run(cmd, cwd=str(cwd), check=True, capture_output=True, text=True)


def _init_git_repo(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    _run(["git", "init", "-b", "main"], repo)
    _run(["git", "config", "user.email", "test@example.com"], repo)
    _run(["git", "config", "user.name", "Test User"], repo)
    (repo / "app.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    (repo / "tests").mkdir(parents=True, exist_ok=True)
    # Keep formatting compatible with ruff format gate (two blank lines before top-level defs).
    (repo / "tests" / "test_add.py").write_text("from app import add\n\n\ndef test_add():\n    assert add(1, 1) == 2\n", encoding="utf-8")
    _run(["git", "add", "-A"], repo)
    _run(["git", "commit", "-m", "init"], repo)

    # Introduce a failing baseline (bug).
    (repo / "app.py").write_text("def add(a, b):\n    return 1\n", encoding="utf-8")
    _run(["git", "add", "-A"], repo)
    _run(["git", "commit", "-m", "bug"], repo)


def _write_proposal(inbox_dir: Path, *, task_id: str, key: str, patch_name: str, patch_text: str) -> None:
    (inbox_dir / patch_name).write_text(patch_text, encoding="utf-8")
    (inbox_dir / f"{key}.json").write_text(
        json.dumps(
            {
                "task_id": task_id,
                "summary": f"{key}",
                "patch_path": patch_name,
                "ops": [],
                "files_changed": ["app.py"],
            }
        ),
        encoding="utf-8",
    )


def test_inbox_window_rotation_can_select_beyond_legacy_80(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    orch = Orchestrator.for_repo(repo, agent="mock")
    orch.init_repo_state()

    task = orch.create_task(objective="Fix add() so tests pass", task_type="bugfix")
    inbox_dir = repo / ".code_assist" / "inbox" / task.task_id
    inbox_dir.mkdir(parents=True, exist_ok=True)

    # 120 proposals; the first 80 have a deliberately larger LOC delta (worse judge_score),
    # while a later proposal is tiny (better judge_score). With the old [:80] slice, the
    # later proposal could never be selected.
    big_patch = "\n".join(
        [
            "diff --git a/app.py b/app.py",
            "index 1111111..2222222 100644",
            "--- a/app.py",
            "+++ b/app.py",
            "@@ -1,2 +1,8 @@",
            " def add(a, b):",
            "-    return 1",
            "+",
            "+",
            "+",
            "+",
            "+    return a + b",
            "",
        ]
    )
    small_patch = "\n".join(
        [
            "diff --git a/app.py b/app.py",
            "index 1111111..2222222 100644",
            "--- a/app.py",
            "+++ b/app.py",
            "@@ -1,2 +1,2 @@",
            " def add(a, b):",
            "-    return 1",
            "+    return a + b",
            "",
        ]
    )

    for i in range(1, 121):
        key = f"proposal-{i:04d}"
        patch_name = f"patch-{i:04d}.diff"
        patch_text = big_patch
        if i == 101:
            patch_text = small_patch
        _write_proposal(inbox_dir, task_id=task.task_id, key=key, patch_name=patch_name, patch_text=patch_text)

    # Force the rotating window to start near the end so the "good" proposal is in-bounds.
    orch.log.set_task_kv(task_id=task.task_id, key=f"{orch.KV_INBOX_CURSOR_PREFIX}proposal-", value=95)

    verdict = orch.run_task(task_id=task.task_id, verify_profile="default", target_branch="main", max_repairs=1)
    
    # The best candidate in the window should be the tiny patch (proposal-0101).
    # The key test is that the rotating window can select proposals beyond the first 80.
    events = orch.log.list_events(task.task_id)
    decision_paths = [Path(e.payload.get("decision_record_path")) for e in events if e.type == "PROPOSAL_APPLIED"]
    assert decision_paths, "expected at least one applied proposal with a decision record path"
    decision = json.loads(decision_paths[0].read_text(encoding="utf-8"))
    selected_key = (decision.get("selected") or {}).get("proposal_key")
    # The rotating window should have selected proposal-0101 (index 100), which is beyond the legacy [:80] slice.
    # This proves the window rotation works correctly.
    assert selected_key == "proposal-0101", f"expected proposal-0101 to be selected (demonstrating window rotation beyond legacy 80), got {selected_key}"
    
    # The task should pass if the correct proposal was selected and applied correctly.
    assert verdict.status == "PASS", f"task should pass with correct proposal selected, but got {verdict.status}. Primary error: {verdict.primary_error}, failed gates: {verdict.failed_gates}"


def test_candidate_allocation_does_not_starve_agent_by_default(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    orch = Orchestrator.for_repo(repo, agent="mock")
    orch.init_repo_state()

    # When stuck and stuck_events>=2, we should still allocate at least 1 agent candidate by default.
    a, e = orch._candidate_allocation(task_type="bugfix", attempt=3, stuck=True, stuck_events=2)  # type: ignore[attr-defined]
    assert a >= 1
    assert e >= 1


def test_candidate_allocation_adapts_with_bucket_stats(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    orch = Orchestrator.for_repo(repo, agent="mock")
    orch.init_repo_state()

    # Seed strong evidence that agent works and enumerator doesn't for bugfix tasks.
    for _ in range(20):
        orch.log.record_bucket_outcome(task_type="bugfix", bucket="cand.agent", status="PASS")
        orch.log.record_bucket_outcome(task_type="bugfix", bucket="cand.enumerator", status="FAIL")

    # Baseline for attempt=3 is (1,6). With the skewed stats, allocator should shift at least one slot to agent.
    a, e = orch._candidate_allocation(task_type="bugfix", attempt=3, stuck=False, stuck_events=0)  # type: ignore[attr-defined]
    assert a >= 2
    assert e <= 5


