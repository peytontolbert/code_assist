from __future__ import annotations

import json
from pathlib import Path

from code_assist.orchestrator.models import GateSpec, GoldenTracesGateSpec, VerifyProfile
from code_assist.orchestrator.verification import VerificationRunner


def _write(p: Path, s: str) -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(s, encoding="utf-8")


def test_golden_traces_gate_replays_and_writes_oracle_artifacts(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()

    # Repo-owned traces (convention).
    trace_file = repo / "oracle" / "traces" / "demo.jsonl"
    _write(
        trace_file,
        "\n".join(
            [
                json.dumps(
                    {
                        "id": "case_ok",
                        "cmd": ["python", "-c", "print('hi')"],
                        "expect": {"return_code": 0, "stdout": "hi\\n"},
                    }
                ),
                json.dumps(
                    {
                        "id": "case_fail",
                        "cmd": ["python", "-c", "print('bye')"],
                        "expect": {"return_code": 0, "stdout": "hi\\n"},
                    }
                ),
                "",
            ]
        ),
    )

    artifacts = tmp_path / "artifacts"
    runner = VerificationRunner(artifacts)
    profile = VerifyProfile(
        name="gt",
        gates=[
            GateSpec(
                name="golden",
                cmd=[],
                type="golden_traces",
                golden_traces=GoldenTracesGateSpec(trace_paths=["oracle/traces"], require_nonempty=True),
            )
        ],
    )
    verdict = runner.run(task_id="T-0001", profile=profile, cwd=repo)
    assert verdict.status == "FAIL"
    assert "golden" in verdict.failed_gates

    # Oracle inputs/outputs persisted.
    oracle_dir = artifacts / "T-0001" / "oracle" / "golden_traces" / "golden"
    assert (oracle_dir / "oracle_spec.json").exists()
    assert (oracle_dir / "oracle_run.json").exists()
    # Diffs written for failing cases.
    diffs = oracle_dir / "diffs"
    assert diffs.exists()
    assert any(p.suffix == ".json" for p in diffs.iterdir())


