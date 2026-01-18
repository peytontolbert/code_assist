from __future__ import annotations

import subprocess
from pathlib import Path

from code_assist.orchestrator.orchestrator import Orchestrator


def _run(cmd: list[str], cwd: Path) -> None:
    subprocess.run(cmd, cwd=str(cwd), check=True, capture_output=True, text=True)


def _write(p: Path, s: str) -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(s, encoding="utf-8")


def _init_clean_repo(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    _run(["git", "init", "-b", "main"], repo)
    _run(["git", "config", "user.email", "test@example.com"], repo)
    _run(["git", "config", "user.name", "Test User"], repo)
    _write(repo / "README.md", "hello\n")
    _write(repo / "demo.py", "def ok() -> int:\n    return 1\n")
    _run(["git", "add", "-A"], repo)
    _run(["git", "commit", "-m", "init"], repo)


def test_chore_task_calls_agent_on_pass_and_emits_task_summary(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_clean_repo(repo)

    orch = Orchestrator.for_repo(repo, agent="mock")
    orch.init_repo_state()

    # Add a no-op verify profile so baseline passes quickly (we only care about orchestration/events).
    profiles = repo / ".code_assist" / "profiles"
    profiles.mkdir(parents=True, exist_ok=True)
    (profiles / "no_gates.json").write_text('{"name":"no_gates","gates":[]}', encoding="utf-8")

    task = orch.create_task(objective="ensure docs are updated", task_type="chore")
    v = orch.run_task(task_id=task.task_id, verify_profile="no_gates", target_branch="main", max_repairs=1)
    assert v.status == "PASS"

    types = orch.log.list_event_types(task.task_id)
    # chore defaults to act-on-pass, so we should see agent activity even though baseline is PASS.
    assert "AGENT_CALLED" in types
    assert "TASK_SUMMARY" in types
    # New production-grade phase markers should exist.
    assert "PHASE_STARTED" in types
    assert "PHASE_ENDED" in types
    # Always-on learning artifact should be written.
    learning = repo / ".code_assist" / "artifacts" / task.task_id / "learning.json"
    assert learning.exists()
    # Decision record should be written for the attempt.
    decision = repo / ".code_assist" / "artifacts" / task.task_id / "decisions" / "attempt-0001.json"
    assert decision.exists()


def test_docs_objective_rejects_non_docs_patch_when_baseline_pass(tmp_path: Path) -> None:
    """
    Guardrail: for docs-ish objectives (baseline PASS), the orchestrator should reject proposals that
    do not touch docs/ or README.md (prevents meaningless no-op patches in src/).
    """
    repo = tmp_path / "repo"
    _init_clean_repo(repo)

    orch = Orchestrator.for_repo(repo, agent="mock")
    orch.init_repo_state()

    profiles = repo / ".code_assist" / "profiles"
    profiles.mkdir(parents=True, exist_ok=True)
    (profiles / "no_gates.json").write_text('{"name":"no_gates","gates":[]}', encoding="utf-8")

    task = orch.create_task(objective="ensure docs are updated", task_type="bugfix")
    v = orch.run_task(task_id=task.task_id, verify_profile="no_gates", target_branch="main", max_repairs=1)
    assert v.status == "PASS"
    assert "PROPOSAL_REJECTED" in orch.log.list_event_types(task.task_id)


