from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from code_assist.orchestrator.context_pack import ContextPackCompiler
from code_assist.orchestrator.metrics import compute_repo_metrics, compute_task_metrics
from code_assist.orchestrator.models import Task
from code_assist.orchestrator.orchestrator import Orchestrator


pytestmark = pytest.mark.contract


def _run(cmd: list[str], cwd: Path) -> None:
    subprocess.run(cmd, cwd=str(cwd), check=True, capture_output=True, text=True)


def test_context_pack_rg_queries_field_present(git_repo: Path, tmp_path: Path) -> None:
    # Ensure context pack always includes the rg_queries key, even if rg isn't installed.
    (git_repo / "x.py").write_text("raise ValueError('boom')\n", encoding="utf-8")
    _run(["git", "add", "-A"], git_repo)
    _run(["git", "commit", "-m", "add failing file"], git_repo)

    artifacts = tmp_path / "artifacts"
    profiles = tmp_path / "profiles"
    profiles.mkdir()
    (profiles / "default.json").write_text(json.dumps({"name": "default", "gates": []}), encoding="utf-8")
    compiler = ContextPackCompiler(git_repo, artifacts, profiles)
    task = Task(task_id="T-0001", objective="x", task_type="bugfix")
    path = compiler.compile(
        task=task,
        verify_profile="default",
        failure_bundle={"verdict": {"primary_error": "ValueError: boom", "log_refs": []}},
        worktree=git_repo,
    )
    pack = json.loads(path.read_text(encoding="utf-8"))
    assert "rg_queries" in pack
    # Retrieval/memory fields should always be present (may be empty if store isn't configured).
    assert "retrieval_snippets" in pack
    assert "episodic_memory" in pack


def test_events_jsonl_is_written_with_gate_results(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _run(["git", "init", "-b", "main"], repo)
    _run(["git", "config", "user.email", "test@example.com"], repo)
    _run(["git", "config", "user.name", "Test User"], repo)
    (repo / "demo").mkdir(parents=True, exist_ok=True)
    (repo / "tests").mkdir(parents=True, exist_ok=True)
    (repo / "demo" / "__init__.py").write_text("", encoding="utf-8")
    (repo / "demo" / "math.py").write_text(
        "def add(a: int, b: int) -> int:\n"
        "    # BUG: should add\n"
        "    return a - b\n",
        encoding="utf-8",
    )
    (repo / "tests" / "test_math.py").write_text(
        "from demo.math import add\n\n\n"
        "def test_add():\n"
        "    assert add(2, 3) == 5\n",
        encoding="utf-8",
    )
    _run(["git", "add", "-A"], repo)
    _run(["git", "commit", "-m", "initial buggy demo"], repo)

    orch = Orchestrator.for_repo(repo, agent="mock")
    orch.init_repo_state()
    task = orch.create_task(objective="Fix failing tests", task_type="bugfix")
    verdict = orch.run_task(task_id=task.task_id, target_branch="main", max_repairs=3)
    assert verdict.status == "PASS"

    jsonl_path = repo / ".code_assist" / "artifacts" / task.task_id / "events.jsonl"
    assert jsonl_path.exists()
    lines = [ln for ln in jsonl_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
    assert len(lines) >= 1
    objs = [json.loads(ln) for ln in lines]
    assert all(o.get("task_id") == task.task_id for o in objs)
    # Should include per-gate events for correlation/streaming.
    assert any(o.get("type") == "GATE_RESULT" for o in objs)


def test_metrics_computation_smoke(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _run(["git", "init", "-b", "main"], repo)
    _run(["git", "config", "user.email", "test@example.com"], repo)
    _run(["git", "config", "user.name", "Test User"], repo)
    (repo / "demo").mkdir(parents=True, exist_ok=True)
    (repo / "tests").mkdir(parents=True, exist_ok=True)
    (repo / "demo" / "__init__.py").write_text("", encoding="utf-8")
    (repo / "demo" / "math.py").write_text(
        "def add(a: int, b: int) -> int:\n"
        "    # BUG: should add\n"
        "    return a - b\n",
        encoding="utf-8",
    )
    (repo / "tests" / "test_math.py").write_text(
        "from demo.math import add\n\n\n"
        "def test_add():\n"
        "    assert add(2, 3) == 5\n",
        encoding="utf-8",
    )
    _run(["git", "add", "-A"], repo)
    _run(["git", "commit", "-m", "initial buggy demo"], repo)

    orch = Orchestrator.for_repo(repo, agent="mock")
    orch.init_repo_state()
    task = orch.create_task(objective="Fix failing tests", task_type="bugfix")
    verdict = orch.run_task(task_id=task.task_id, target_branch="main", max_repairs=3)
    assert verdict.status == "PASS"

    tm = compute_task_metrics(log=orch.log, task_id=task.task_id).model_dump()
    assert tm["task_id"] == task.task_id
    assert isinstance(tm["attempts"], int)
    assert isinstance(tm["gate_durations_ms"], dict)

    rm = compute_repo_metrics(log=orch.log)
    assert rm["tasks_total"] >= 1
    assert 0.0 <= float(rm["success_rate"]) <= 1.0
    assert isinstance(rm["agent_stats"], list)


def test_decision_record_and_verdict_artifacts_are_machine_queryable(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _run(["git", "init", "-b", "main"], repo)
    _run(["git", "config", "user.email", "test@example.com"], repo)
    _run(["git", "config", "user.name", "Test User"], repo)
    (repo / "demo").mkdir(parents=True, exist_ok=True)
    (repo / "tests").mkdir(parents=True, exist_ok=True)
    (repo / "demo" / "__init__.py").write_text("", encoding="utf-8")
    (repo / "demo" / "math.py").write_text(
        "def add(a: int, b: int) -> int:\n"
        "    # BUG: should add\n"
        "    return a - b\n",
        encoding="utf-8",
    )
    (repo / "tests" / "test_math.py").write_text(
        "from demo.math import add\n\n\n"
        "def test_add():\n"
        "    assert add(2, 3) == 5\n",
        encoding="utf-8",
    )
    _run(["git", "add", "-A"], repo)
    _run(["git", "commit", "-m", "initial buggy demo"], repo)

    orch = Orchestrator.for_repo(repo, agent="mock")
    orch.init_repo_state()
    task = orch.create_task(objective="Fix failing tests", task_type="bugfix")
    verdict = orch.run_task(task_id=task.task_id, target_branch="main", max_repairs=3)
    assert verdict.status == "PASS"

    artifacts_root = repo / ".code_assist" / "artifacts" / task.task_id
    # Learn artifacts (requested: learn_on_pass/fail)
    assert (artifacts_root / "learning.json").exists()
    assert (artifacts_root / "learn_on_pass.json").exists()
    learn = json.loads((artifacts_root / "learn_on_pass.json").read_text(encoding="utf-8"))
    assert learn["task_id"] == task.task_id
    assert learn["verdict_status"] == "PASS"

    # Decision records are written per attempt.
    decisions = sorted((artifacts_root / "decisions").glob("attempt-*.json"))
    assert decisions, "expected at least one decision record"
    dr = json.loads(decisions[-1].read_text(encoding="utf-8"))
    assert dr["task_id"] == task.task_id
    assert isinstance(dr.get("agent_selection"), dict)
    assert isinstance(dr.get("candidates"), dict)
    assert isinstance(dr["candidates"].get("evaluated"), list)
    assert dr.get("selected", {}).get("proposal_key")
    # Patch identity + history (hashes of prior patches).
    assert isinstance(dr.get("prior_attempts", {}).get("patch_hashes"), list)
    assert dr["prior_attempts"]["patch_hashes"], "expected applied patch hashes to be recorded"
    # Outcome reference should point at a verdict artifact.
    assert isinstance(dr.get("outcome_ref"), dict)
    vp = dr["outcome_ref"].get("verdict_path")
    assert vp and Path(vp).exists()


