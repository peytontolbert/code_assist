from __future__ import annotations

import subprocess
from pathlib import Path

from code_assist.orchestrator.models import PlanNode, TaskPlan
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


def test_run_task_dag_writes_node_specs_decisions_and_phase_events(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_clean_repo(repo)

    orch = Orchestrator.for_repo(repo, agent="mock")
    orch.init_repo_state()

    # No-op verify profile so baseline passes quickly; we only care about orchestration outputs.
    profiles = repo / ".code_assist" / "profiles"
    profiles.mkdir(parents=True, exist_ok=True)
    (profiles / "no_gates.json").write_text('{"name":"no_gates","gates":[]}', encoding="utf-8")

    task = orch.create_task(objective="update docs and add tests", task_type="chore")
    plan = TaskPlan(
        task_id=task.task_id,
        nodes=[
            PlanNode(
                node_id="docs",
                title="Docs update",
                objective="Update README to clarify usage",
                verify_profile="no_gates",
                role="implementer",
                acceptance_criteria=["README.md updated"],
                allowed_prefixes=["README.md", "docs/"],
            ),
            PlanNode(
                node_id="tests",
                title="Add tests",
                objective="Add missing coverage",
                depends_on=["docs"],
                verify_profile="no_gates",
                role="test_writer",
                acceptance_criteria=["Add at least one new test"],
                allowed_prefixes=["tests/"],
            ),
        ],
        notes=["test plan"],
    )
    orch.set_plan(task_id=task.task_id, plan=plan)

    v = orch.run_task_dag(task_id=task.task_id, verify_profile="no_gates", target_branch="main", max_repairs=1)
    assert v.status == "PASS"

    # Task-level learning artifact should always exist.
    learning = repo / ".code_assist" / "artifacts" / task.task_id / "learning.json"
    assert learning.exists()
    # Compatibility alias requested by stabilizer contracts.
    learn = repo / ".code_assist" / "artifacts" / task.task_id / "learn.json"
    assert learn.exists()

    # Node spec artifacts should exist for each node.
    spec_docs = repo / ".code_assist" / "artifacts" / task.task_id / "specs" / "docs.json"
    spec_tests = repo / ".code_assist" / "artifacts" / task.task_id / "specs" / "tests.json"
    assert spec_docs.exists()
    assert spec_tests.exists()

    # Decision records should exist for attempt 1, even if a node ends up with no acceptable proposal.
    dec_docs = repo / ".code_assist" / "artifacts" / task.task_id / "decisions" / "docs" / "attempt-0001.json"
    dec_tests = repo / ".code_assist" / "artifacts" / task.task_id / "decisions" / "tests" / "attempt-0001.json"
    assert dec_docs.exists()
    assert dec_tests.exists()

    # Phase marker events should include node_id in at least some payloads.
    evs = orch.log.list_events(task.task_id, limit=500)
    phase_with_node = [e for e in evs if e.type in {"PHASE_STARTED", "PHASE_ENDED"} and (e.payload or {}).get("node_id")]
    assert phase_with_node, "expected node-scoped PHASE_* events"

    # If any proposal was applied, we should also have a machine-readable observation delta JSON artifact.
    applied = [e for e in evs if e.type == "PROPOSAL_APPLIED"]
    if applied:
        paths = []
        for e in applied:
            p = e.payload or {}
            if isinstance(p, dict) and p.get("observation_delta_json"):
                paths.append(str(p.get("observation_delta_json")))
        assert paths, "expected at least one observation_delta_json path in PROPOSAL_APPLIED payloads"
        for p in paths:
            assert Path(p).exists(), f"observation_delta_json missing on disk: {p}"


