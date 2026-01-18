from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from code_assist.cli import oracle_trace_record, task_question
from code_assist.orchestrator.models import DifferentialTracesGateSpec, GateSpec, PropertiesGateSpec, VerifyProfile
from code_assist.orchestrator.orchestrator import Orchestrator
from code_assist.orchestrator.verification import VerificationRunner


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
    _run(["git", "add", "-A"], repo)
    _run(["git", "commit", "-m", "init"], repo)


def test_oracle_trace_record_appends_jsonl(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_clean_repo(repo)
    oracle_trace_record(repo=repo, trace_file="oracle/traces/t.jsonl", trace_id="x", cwd=None, cmd=["python", "-c", "print('hi')"])
    path = repo / "oracle" / "traces" / "t.jsonl"
    assert path.exists()
    lines = [ln for ln in path.read_text(encoding="utf-8").splitlines() if ln.strip()]
    assert len(lines) == 1
    obj = json.loads(lines[0])
    assert obj["id"] == "x"
    assert obj["expect"]["stdout"] == "hi\n"


def test_properties_gate_compiles_invariant_blocks_and_runs_pytest(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _write(
        repo / "docs" / "spec" / "inv.md",
        "\n".join(
            [
                "INVARIANT: inv_ok",
                "```python",
                "def test_inv_ok():",
                "    assert 2 + 2 == 4",
                "```",
                "",
            ]
        )
        + "\n",
    )
    artifacts = tmp_path / "artifacts"
    runner = VerificationRunner(artifacts)
    profile = VerifyProfile(
        name="props",
        gates=[
            GateSpec(
                name="properties",
                type="properties",
                properties=PropertiesGateSpec(spec_dirs=["docs/spec"], out_dir=".code_assist/oracle/properties/generated"),
            )
        ],
    )
    verdict = runner.run(task_id="T-0001", profile=profile, cwd=repo)
    assert verdict.status == "PASS"
    oracle_dir = artifacts / "T-0001" / "oracle" / "properties" / "properties"
    assert (oracle_dir / "oracle_spec.json").exists()
    assert (oracle_dir / "generated_tests.json").exists()


def test_properties_gate_failure_writes_pin_instructions(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _write(
        repo / "docs" / "spec" / "inv.md",
        "\n".join(
            [
                "INVARIANT: inv_fail",
                "```python",
                "def test_inv_fail():",
                "    assert False",
                "```",
                "",
            ]
        )
        + "\n",
    )
    artifacts = tmp_path / "artifacts"
    runner = VerificationRunner(artifacts)
    profile = VerifyProfile(
        name="props",
        gates=[
            GateSpec(
                name="properties",
                type="properties",
                properties=PropertiesGateSpec(spec_dirs=["docs/spec"], out_dir=".code_assist/oracle/properties/generated"),
            )
        ],
    )
    verdict = runner.run(task_id="T-0099", profile=profile, cwd=repo)
    assert verdict.status == "FAIL"
    oracle_dir = artifacts / "T-0099" / "oracle" / "properties" / "properties"
    assert (oracle_dir / "oracle_run.json").exists()
    assert (oracle_dir / "pin_instructions.md").exists()


def test_differential_traces_gate_detects_divergence(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _write(
        repo / "oracle" / "differential_traces" / "d.jsonl",
        "\n".join(
            [
                json.dumps({"id": "same", "cmd_a": ["python", "-c", "print('x')"], "cmd_b": ["python", "-c", "print('x')"]}),
                json.dumps({"id": "diff", "cmd_a": ["python", "-c", "print('a')"], "cmd_b": ["python", "-c", "print('b')"]}),
                "",
            ]
        ),
    )
    artifacts = tmp_path / "artifacts"
    runner = VerificationRunner(artifacts)
    profile = VerifyProfile(
        name="diff",
        gates=[
            GateSpec(
                name="diff",
                type="differential_traces",
                differential_traces=DifferentialTracesGateSpec(trace_paths=["oracle/differential_traces"]),
            )
        ],
    )
    verdict = runner.run(task_id="T-0002", profile=profile, cwd=repo)
    assert verdict.status == "FAIL"
    oracle_dir = artifacts / "T-0002" / "oracle" / "differential_traces" / "diff"
    assert (oracle_dir / "oracle_spec.json").exists()
    assert (oracle_dir / "oracle_run.json").exists()


def test_ambiguity_budget_blocks_when_question_unanswered(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_clean_repo(repo)
    orch = Orchestrator.for_repo(repo, agent="mock")
    orch.init_repo_state()
    task = orch.create_task(objective="", task_type="bugfix")
    task_question(repo=repo, task_id=task.task_id, question="What should the output be?", blocking=True, sla_hours=None)
    v = orch.run_task(task_id=task.task_id, verify_profile="no_gates", target_branch="main", max_repairs=1, act_on_pass=False)
    assert v.status == "FAIL"
    assert orch.log.get_task(task.task_id).status == "WAITING_HUMAN"


