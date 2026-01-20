from __future__ import annotations

from pathlib import Path

from code_assist.orchestrator.models import DocsAsTestsGateSpec, GateSpec, VerifyProfile
from code_assist.orchestrator.verification import VerificationRunner


def test_lvs_prefers_cheaper_gate_by_timeout_over_fifo(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    artifacts = tmp_path / "artifacts"
    runner = VerificationRunner(artifacts)

    # Declared order: slow first, fast second.
    profile = VerifyProfile(
        name="p",
        gates=[
            GateSpec(name="slow", type="cmd", cmd=["python", "-c", "print('slow')"], timeout_seconds=900),
            GateSpec(name="fast", type="cmd", cmd=["python", "-c", "print('fast')"], timeout_seconds=1),
        ],
    )
    v = runner.run(
        task_id="T-2201",
        profile=profile,
        cwd=repo,
        lvs={"enabled": True},
    )
    assert v.status == "PASS"
    assert [g.name for g in v.gate_results] == ["fast", "slow"]


def test_lvs_defers_soak_like_gates_until_stable(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    artifacts = tmp_path / "artifacts"
    runner = VerificationRunner(artifacts)

    profile = VerifyProfile(
        name="p",
        gates=[
            GateSpec(name="soak_first", type="soak", cmd=["python", "-c", "print('soak')"], timeout_seconds=5),
            GateSpec(name="unit", type="cmd", cmd=["python", "-c", "print('unit')"], timeout_seconds=5),
        ],
    )
    v = runner.run(
        task_id="T-2202",
        profile=profile,
        cwd=repo,
        lvs={"enabled": True, "stable_passes": 0, "stable_passes_before_soak": 1},
    )
    assert v.status == "PASS"
    assert [g.name for g in v.gate_results] == ["unit", "soak_first"]


def test_lvs_prioritizes_docs_as_tests_when_acceptance_coverage_required(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    # Minimal docs-as-tests spec with one ACCEPTANCE block.
    docs = repo / "docs" / "spec"
    docs.mkdir(parents=True, exist_ok=True)
    (docs / "a.md").write_text(
        "\n".join(
            [
                "# Spec",
                "",
                "ACCEPTANCE: hello_world",
                "```python",
                "def test_hello_world():",
                "    assert 1 + 1 == 2",
                "```",
                "",
            ]
        ),
        encoding="utf-8",
    )

    artifacts = tmp_path / "artifacts"
    runner = VerificationRunner(artifacts)

    # Declared order: slow cmd first, docs-as-tests second.
    # With coverage budget requiring acceptance_blocks, LVS should run docs-as-tests first.
    profile = VerifyProfile(
        name="p",
        gates=[
            GateSpec(name="slow_cmd", type="cmd", cmd=["python", "-c", "print('x')"], timeout_seconds=900),
            GateSpec(
                name="docs",
                type="docs_as_tests",
                cmd=[],
                docs_as_tests=DocsAsTestsGateSpec(spec_dirs=["docs/spec"], tags=["ACCEPTANCE"], language="python", out_dir=".code_assist/oracle/docs_as_tests/generated"),
                timeout_seconds=60,
            ),
        ],
    )
    v = runner.run(
        task_id="T-2203",
        profile=profile,
        cwd=repo,
        lvs={
            "enabled": True,
            "oracle_coverage_budget": {"min_acceptance_blocks": 1},
            "oracle_confidence_minimum_required": 0.0,
        },
    )
    assert v.status == "PASS"
    assert [g.name for g in v.gate_results][0] == "docs"


