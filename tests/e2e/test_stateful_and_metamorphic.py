from __future__ import annotations

import json
import subprocess
from pathlib import Path

from code_assist.orchestrator.models import GateSpec, MetamorphicGateSpec, PropertiesGateSpec, SandboxSpec, VerifyProfile
from code_assist.orchestrator.verification import VerificationRunner


def _run(cmd: list[str], cwd: Path) -> None:
    subprocess.run(cmd, cwd=str(cwd), check=True, capture_output=True, text=True)


def _write(p: Path, s: str) -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(s, encoding="utf-8")


def _init_git_repo(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    _run(["git", "init", "-b", "main"], repo)
    _run(["git", "config", "user.email", "test@example.com"], repo)
    _run(["git", "config", "user.name", "Test User"], repo)


def test_properties_gate_state_machine_spec_compiles_and_runs(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_git_repo(repo)

    # Simple state machine: x starts at 0, inc updates x, invariant x>=0.
    _write(
        repo / "docs" / "spec" / "stateful.md",
        "INVARIANT: counter_state\n\n"
        "```state_machine\n"
        "name: Counter\n"
        "init:\n"
        "  x: 0\n"
        "rules:\n"
        "  - name: inc\n"
        "    updates:\n"
        "      x: self.x + 1\n"
        "invariants:\n"
        "  - self.x >= 0\n"
        "settings:\n"
        "  max_examples: 10\n"
        "  stateful_step_count: 10\n"
        "```\n",
    )

    # Minimal pytest run; generated tests must import hypothesis (dev dep here).
    _write(repo / "pytest.ini", "[pytest]\naddopts = -q\n")
    _run(["git", "add", "-A"], repo)
    _run(["git", "commit", "-m", "init"], repo)

    artifacts = tmp_path / "artifacts"
    runner = VerificationRunner(artifacts)
    prof = VerifyProfile(
        name="props",
        sandbox=SandboxSpec(type="local"),
        gates=[
            GateSpec(
                name="properties",
                type="properties",
                properties=PropertiesGateSpec(spec_dirs=["docs/spec"], out_dir=".code_assist/oracle/properties/generated"),
                hard=True,
                timeout_seconds=120,
            )
        ],
    )
    verdict = runner.run(task_id="T-0001", profile=prof, cwd=repo)
    assert verdict.status == "PASS"
    # Oracle artifacts should exist.
    oracle_dir = artifacts / "T-0001" / "oracle" / "properties" / "properties"
    assert (oracle_dir / "oracle_spec.json").exists()
    assert (oracle_dir / "oracle_run.json").exists()


def test_metamorphic_gate_smoke(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_git_repo(repo)

    # Script normalizes whitespace and lowercases, so variants should match.
    _write(
        repo / "norm.py",
        "import sys\n"
        "s = sys.argv[1]\n"
        "print(' '.join(s.split()).lower())\n",
    )
    _write(
        repo / "oracle" / "metamorphic" / "cases.jsonl",
        json.dumps(
            {
                "id": "ws",
                "baseline": {"cmd": ["python", "norm.py", "Hello   World"]},
                "variants": [
                    {"id": "spaces", "cmd": ["python", "norm.py", "Hello World"]},
                    {"id": "case", "cmd": ["python", "norm.py", "hello world"]},
                ],
            }
        )
        + "\n",
    )
    _run(["git", "add", "-A"], repo)
    _run(["git", "commit", "-m", "init"], repo)

    artifacts = tmp_path / "artifacts"
    runner = VerificationRunner(artifacts)
    prof = VerifyProfile(
        name="meta",
        sandbox=SandboxSpec(type="local"),
        gates=[
            GateSpec(
                name="metamorphic",
                type="metamorphic",
                metamorphic=MetamorphicGateSpec(trace_paths=["oracle/metamorphic"], require_nonempty=True),
                hard=True,
                timeout_seconds=120,
            )
        ],
    )
    verdict = runner.run(task_id="T-0002", profile=prof, cwd=repo)
    assert verdict.status == "PASS"
    oracle_dir = artifacts / "T-0002" / "oracle" / "metamorphic" / "metamorphic"
    assert (oracle_dir / "oracle_spec.json").exists()
    assert (oracle_dir / "oracle_run.json").exists()


