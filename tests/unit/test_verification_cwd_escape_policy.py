from __future__ import annotations

import json
from pathlib import Path

from code_assist.orchestrator.models import GateSpec, GoldenTracesGateSpec, VerifyProfile
from code_assist.orchestrator.verification import VerificationRunner


def _write(p: Path, s: str) -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(s, encoding="utf-8")


def test_golden_traces_case_cwd_must_not_escape_repo_root(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()

    trace_file = repo / "oracle" / "traces" / "demo.jsonl"
    _write(
        trace_file,
        "\n".join(
            [
                json.dumps(
                    {
                        "id": "case_escape",
                        "cmd": ["python", "-c", "print('hi')"],
                        "cwd": "..",
                        "expect": {"return_code": 0, "stdout": "hi\n"},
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
                hard=True,
            )
        ],
    )
    verdict = runner.run(task_id="T-0001", profile=profile, cwd=repo)
    assert verdict.status == "FAIL"
    assert verdict.gate_results[0].status == "FAIL"
    assert verdict.gate_results[0].return_code == 126


