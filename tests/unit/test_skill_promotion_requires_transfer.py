from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

from code_assist.orchestrator.models import Proposal
from code_assist.orchestrator.orchestrator import Orchestrator


pytestmark = pytest.mark.unit


def _run(cmd: list[str], cwd: Path) -> None:
    subprocess.run(cmd, cwd=str(cwd), check=True, capture_output=True, text=True)


def _init_git_repo(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    _run(["git", "init", "-b", "main"], repo)
    _run(["git", "config", "user.email", "test@example.com"], repo)
    _run(["git", "config", "user.name", "Test User"], repo)
    (repo / "README.md").write_text("x\n", encoding="utf-8")
    (repo / "tests").mkdir(parents=True, exist_ok=True)
    (repo / "tests" / "test_ok.py").write_text("def test_ok():\n    assert True\n", encoding="utf-8")
    _run(["git", "add", "-A"], repo)
    _run(["git", "commit", "-m", "init"], repo)


def test_skill_promotion_blocked_when_transfer_profile_fails(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = tmp_path / "repo"
    _init_git_repo(repo)

    # Force transfer to run a deliberately failing profile.
    monkeypatch.setenv("CODE_ASSIST_SKILL_TRANSFER_PROFILES", "transfer_fail")

    orch = Orchestrator.for_repo(repo, agent="mock")
    orch.init_repo_state()

    # Create a failing transfer profile in the orchestrator profiles dir.
    profiles_dir = orch.paths.profiles_dir
    profiles_dir.mkdir(parents=True, exist_ok=True)
    (profiles_dir / "transfer_fail.json").write_text(
        "\n".join(
            [
                "{",
                '  "name": "transfer_fail",',
                '  "sandbox": {"type": "local"},',
                '  "gates": [',
                '    {"name": "always_fail", "cmd": ["python", "-c", "import sys; sys.exit(1)"], "hard": true}',
                "  ]",
                "}",
                "",
            ]
        ),
        encoding="utf-8",
    )

    task = orch.create_task(objective="Add a passing test (promotion should be blocked by transfer)", task_type="bugfix")

    # Pre-seed inbox with a simple evidence patch (adds a second passing test file).
    inbox = repo / ".code_assist" / "state" / "inbox" / task.task_id
    inbox.mkdir(parents=True, exist_ok=True)
    patch = "\n".join(
        [
            "diff --git a/tests/test_added.py b/tests/test_added.py",
            "new file mode 100644",
            "index 0000000..1111111",
            "--- /dev/null",
            "+++ b/tests/test_added.py",
            "@@ -0,0 +1,2 @@",
            "+def test_added():",
            "+    assert True",
            "",
        ]
    )
    proposal_key = "proposal-0001"
    (inbox / f"{proposal_key}.diff").write_text(patch, encoding="utf-8")
    proposal = Proposal(
        task_id=task.task_id,
        summary="add a passing test",
        patch_path=f"{proposal_key}.diff",
        ops=[],
        files_changed=["tests/test_added.py"],
        risk_level="low",
        how_to_test=["pytest -q"],
        assumptions=[],
        notes=[],
    )
    (inbox / f"{proposal_key}.json").write_text(proposal.model_dump_json(indent=2), encoding="utf-8")

    verdict = orch.run_task(task_id=task.task_id, verify_profile="default", target_branch="main", max_repairs=1, act_on_pass=True)
    assert verdict.status in {"PASS", "FAIL"}  # run completes deterministically

    # Ensure no skill was promoted due to transfer failure.
    events = orch.log.list_events(task.task_id, limit=500)
    promoted = [e for e in events if e.type == "SKILL_PROMOTED"]
    assert not promoted, "expected promotion to be blocked by failing transfer gate"


def test_skill_promotion_requires_strong_oracle_evidence_when_no_evidence_patch(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    orch = Orchestrator.for_repo(repo, agent="mock")
    orch.init_repo_state()

    # Task is eligible for promotion attempts (act_on_pass=True), but we'll provide a proposal that
    # does NOT modify tests/specs (no evidence patch) and also doesn't generate any oracle evidence,
    # so promotion should be suppressed.
    task = orch.create_task(objective="Touch README only (should not promote without strong oracle evidence)", task_type="bugfix")

    inbox = repo / ".code_assist" / "state" / "inbox" / task.task_id
    inbox.mkdir(parents=True, exist_ok=True)
    patch = "\n".join(
        [
            "diff --git a/README.md b/README.md",
            "index 1111111..2222222 100644",
            "--- a/README.md",
            "+++ b/README.md",
            "@@ -1 +1 @@",
            "-x",
            "+x changed",
            "",
        ]
    )
    proposal_key = "proposal-0001"
    (inbox / f"{proposal_key}.diff").write_text(patch, encoding="utf-8")
    proposal = Proposal(
        task_id=task.task_id,
        summary="touch README",
        patch_path=f"{proposal_key}.diff",
        ops=[],
        files_changed=["README.md"],
        risk_level="low",
        how_to_test=["pytest -q"],
        assumptions=[],
        notes=[],
    )
    (inbox / f"{proposal_key}.json").write_text(proposal.model_dump_json(indent=2), encoding="utf-8")

    verdict = orch.run_task(task_id=task.task_id, verify_profile="default", target_branch="main", max_repairs=1, act_on_pass=True)
    assert verdict.status in {"PASS", "FAIL"}  # doesn't matter; promotion is the behavior we check

    events = orch.log.list_events(task.task_id, limit=500)
    promoted = [e for e in events if e.type == "SKILL_PROMOTED"]
    assert not promoted, "expected promotion to be suppressed without evidence patch or strong oracle evidence"


