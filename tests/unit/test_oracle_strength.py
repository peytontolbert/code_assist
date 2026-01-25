from __future__ import annotations

import json
from pathlib import Path

import pytest

from code_assist.orchestrator.oracle_strength import (
    compute_mutation_score_actual,
    compute_overfit_risk,
    compute_quality_actual,
)


pytestmark = pytest.mark.unit


def test_oracle_strength_reads_quality_and_mutation_artifacts(tmp_path: Path) -> None:
    artifacts = tmp_path / "artifacts"
    task_id = "T-0001"
    run_key = "final"

    # quality.json under docs_as_tests and properties
    (artifacts / task_id / "oracle" / "docs_as_tests" / "docs_as_tests").mkdir(parents=True, exist_ok=True)
    (artifacts / task_id / "oracle" / "properties" / "properties").mkdir(parents=True, exist_ok=True)
    (artifacts / task_id / "oracle" / "docs_as_tests" / "docs_as_tests" / "quality.json").write_text(
        json.dumps({"total_files": 2, "total_asserts": 10, "trivial_asserts": 1, "grep_based_checks": 0}),
        encoding="utf-8",
    )
    (artifacts / task_id / "oracle" / "properties" / "properties" / "quality.json").write_text(
        json.dumps({"total_files": 1, "total_asserts": 3, "trivial_asserts": 0, "grep_based_checks": 1}),
        encoding="utf-8",
    )

    q = compute_quality_actual(artifacts_dir=artifacts, task_id=task_id, run_key=run_key)
    assert q.total_files == 3
    assert q.total_asserts == 13
    assert q.trivial_asserts == 1
    assert q.grep_based_checks == 1
    assert q.trivial_assert_ratio is not None

    # mutation oracle_run.<run>.json
    (artifacts / task_id / "oracle" / "mutation" / "mutation").mkdir(parents=True, exist_ok=True)
    (artifacts / task_id / "oracle" / "mutation" / "mutation" / "oracle_run.final.json").write_text(
        json.dumps({"mutations_total": 10, "mutations_killed": 7, "mutations_survived": 3}),
        encoding="utf-8",
    )
    m = compute_mutation_score_actual(artifacts_dir=artifacts, task_id=task_id, run_key=run_key)
    assert m.total == 10
    assert m.killed == 7
    assert m.score is not None
    assert abs(m.score - 0.7) < 1e-9


def test_overfit_risk_is_bounded_and_reasoned() -> None:
    q = compute_quality_actual(artifacts_dir=Path("/does-not-exist"), task_id="T", run_key="x")
    m = compute_mutation_score_actual(artifacts_dir=Path("/does-not-exist"), task_id="T", run_key="x")
    risk, reasons = compute_overfit_risk(
        verdict_status="PASS",
        coverage_actual={"acceptance_blocks": 0, "invariant_blocks": 0, "golden_trace_cases": 0, "differential_cases": 0, "fuzz_iterations": 0},
        operational_invariants_actual={"canary_gates_total": 0},
        quality=q,
        mutation=m,
    )
    assert 0.0 <= risk <= 1.0
    assert reasons


