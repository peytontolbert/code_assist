from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any


def safe_key(s: str) -> str:
    out = []
    for ch in (s or "").strip():
        if ch.isalnum() or ch in {"-", "_", "."}:
            out.append(ch)
        else:
            out.append("_")
    safe = "".join(out).strip("._-") or "x"
    return safe[:80]


@dataclass(frozen=True)
class OracleCoverageActual:
    acceptance_blocks: int = 0
    invariant_blocks: int = 0
    golden_trace_cases: int = 0
    differential_cases: int = 0
    fuzz_iterations: int = 0

    def model_dump(self) -> dict[str, Any]:
        return {
            "acceptance_blocks": int(self.acceptance_blocks),
            "invariant_blocks": int(self.invariant_blocks),
            "golden_trace_cases": int(self.golden_trace_cases),
            "differential_cases": int(self.differential_cases),
            "fuzz_iterations": int(self.fuzz_iterations),
        }


@dataclass(frozen=True)
class OperationalInvariantsActual:
    """
    Operational invariants evidence (MVP): derived from canary gate oracle runs.
    """

    canary_gates_total: int = 0
    canary_gates_failed: int = 0
    canary_missing_metrics: int = 0

    def model_dump(self) -> dict[str, Any]:
        return {
            "canary_gates_total": int(self.canary_gates_total),
            "canary_gates_failed": int(self.canary_gates_failed),
            "canary_missing_metrics": int(self.canary_missing_metrics),
        }


def _read_json(path: Path) -> dict[str, Any] | None:
    try:
        if not path.exists():
            return None
        obj = json.loads(path.read_text(encoding="utf-8"))
        return obj if isinstance(obj, dict) else None
    except Exception:
        return None


def _oracle_dir(*, artifacts_dir: Path, task_id: str, oracle_type: str, gate_name: str) -> Path:
    return (artifacts_dir / task_id / "oracle" / oracle_type / gate_name).resolve()


def compute_coverage_actual(*, artifacts_dir: Path, task_id: str, run_key: str) -> OracleCoverageActual:
    run = safe_key(run_key)

    acc = 0
    inv = 0
    for gate_dir in (_oracle_dir(artifacts_dir=artifacts_dir, task_id=task_id, oracle_type="docs_as_tests", gate_name="x").parent).glob("*"):
        # compile_result.json always reflects generated blocks for that gate run (best-effort stable).
        cr = _read_json(gate_dir / "compile_result.json")
        if not cr:
            continue
        blocks = cr.get("blocks") if isinstance(cr.get("blocks"), list) else []
        for b in blocks:
            if not isinstance(b, dict):
                continue
            tag = (b.get("tag") or "").upper()
            if tag == "ACCEPTANCE":
                acc += 1
            if tag == "INVARIANT":
                inv += 1

    # properties gate: count invariants from compile_result.json too (INVARIANT blocks compiled)
    props_root = (_oracle_dir(artifacts_dir=artifacts_dir, task_id=task_id, oracle_type="properties", gate_name="x").parent)
    for gate_dir in props_root.glob("*"):
        cr = _read_json(gate_dir / "compile_result.json")
        if not cr:
            continue
        blocks = cr.get("blocks") if isinstance(cr.get("blocks"), list) else []
        for b in blocks:
            if not isinstance(b, dict):
                continue
            tag = (b.get("tag") or "").upper()
            if tag == "INVARIANT":
                inv += 1

    gt_cases = 0
    gt_root = (_oracle_dir(artifacts_dir=artifacts_dir, task_id=task_id, oracle_type="golden_traces", gate_name="x").parent)
    for gate_dir in gt_root.glob("*"):
        run_obj = _read_json(gate_dir / f"oracle_run.{run}.json") or _read_json(gate_dir / "oracle_run.json")
        if not run_obj:
            continue
        gt_cases += int(run_obj.get("cases_total") or 0)

    diff_cases = 0
    diff_root = (_oracle_dir(artifacts_dir=artifacts_dir, task_id=task_id, oracle_type="differential_traces", gate_name="x").parent)
    for gate_dir in diff_root.glob("*"):
        run_obj = _read_json(gate_dir / f"oracle_run.{run}.json") or _read_json(gate_dir / "oracle_run.json")
        if not run_obj:
            continue
        diff_cases += int(run_obj.get("cases_total") or 0)

    fuzz_iters = 0
    fuzz_root = (_oracle_dir(artifacts_dir=artifacts_dir, task_id=task_id, oracle_type="fuzz", gate_name="x").parent)
    for gate_dir in fuzz_root.glob("*"):
        run_obj = _read_json(gate_dir / f"oracle_run.{run}.json") or _read_json(gate_dir / "oracle_run.json")
        if not run_obj:
            continue
        fuzz_iters += int(run_obj.get("iterations") or 0)

    return OracleCoverageActual(
        acceptance_blocks=acc,
        invariant_blocks=inv,
        golden_trace_cases=gt_cases,
        differential_cases=diff_cases,
        fuzz_iterations=fuzz_iters,
    )


def compute_operational_invariants_actual(*, artifacts_dir: Path, task_id: str, run_key: str) -> OperationalInvariantsActual:
    """
    Best-effort scan of canary oracle runs for this task/run_key.
    """
    run = safe_key(run_key)
    root = (_oracle_dir(artifacts_dir=artifacts_dir, task_id=task_id, oracle_type="canary", gate_name="x").parent)
    total = 0
    failed = 0
    missing = 0
    for gate_dir in root.glob("*"):
        run_obj = _read_json(gate_dir / f"oracle_run.{run}.json") or _read_json(gate_dir / "oracle_run.json")
        if not run_obj:
            continue
        total += 1
        status = str(run_obj.get("status") or "")
        if status == "FAIL":
            failed += 1
        checks = run_obj.get("checks")
        if isinstance(checks, list):
            for c in checks:
                if isinstance(c, dict) and bool(c.get("missing")):
                    missing += 1
    return OperationalInvariantsActual(canary_gates_total=total, canary_gates_failed=failed, canary_missing_metrics=missing)


def compute_confidence_score(
    *,
    verdict_status: str,
    coverage: OracleCoverageActual,
    unanswered_blocking_questions: int,
    flakey_gates: int,
    operational_invariants: OperationalInvariantsActual | None = None,
) -> tuple[float, list[str], int]:
    """
    Very small, deterministic MVP scoring function.
    """
    reasons: list[str] = []
    unknowns = int(unanswered_blocking_questions)

    score = 0.05
    reasons.append("base=0.05")

    if verdict_status == "PASS":
        score += 0.20
        reasons.append("verdict_pass=+0.20")
    else:
        reasons.append("verdict_fail=+0.00")

    # Evidence-based boosts.
    if coverage.acceptance_blocks > 0:
        score += 0.25
        reasons.append(f"acceptance_blocks>0=+0.25 ({coverage.acceptance_blocks})")
    if coverage.invariant_blocks > 0:
        score += 0.20
        reasons.append(f"invariant_blocks>0=+0.20 ({coverage.invariant_blocks})")
    if coverage.golden_trace_cases > 0:
        score += 0.10
        reasons.append(f"golden_trace_cases>0=+0.10 ({coverage.golden_trace_cases})")
    if coverage.differential_cases > 0:
        score += 0.10
        reasons.append(f"differential_cases>0=+0.10 ({coverage.differential_cases})")
    if coverage.fuzz_iterations > 0:
        score += 0.10
        reasons.append(f"fuzz_iterations>0=+0.10 ({coverage.fuzz_iterations})")

    # Operational invariants (SLO snapshot / canary evidence).
    opi = operational_invariants
    if opi is not None and opi.canary_gates_total > 0:
        if opi.canary_gates_failed == 0:
            score += 0.15
            reasons.append(f"canary_all_pass=+0.15 (total={opi.canary_gates_total})")
        else:
            penalty = min(0.30, 0.10 * float(opi.canary_gates_failed))
            score -= penalty
            reasons.append(f"canary_failed_penalty=-{penalty:.2f} (failed={opi.canary_gates_failed}/{opi.canary_gates_total})")
        if opi.canary_missing_metrics > 0:
            unknowns += int(opi.canary_missing_metrics)
            penalty = min(0.20, 0.05 * float(opi.canary_missing_metrics))
            score -= penalty
            reasons.append(f"canary_missing_metrics_penalty=-{penalty:.2f} (missing={opi.canary_missing_metrics})")

    # Penalties / unknowns.
    if flakey_gates > 0:
        penalty = min(0.15, 0.05 * float(flakey_gates))
        score -= penalty
        reasons.append(f"flake_penalty=-{penalty:.2f} (flakey_gates={flakey_gates})")
    if unanswered_blocking_questions > 0:
        penalty = min(0.30, 0.10 * float(unanswered_blocking_questions))
        score -= penalty
        reasons.append(f"unknowns_penalty=-{penalty:.2f} (unanswered_blocking_questions={unanswered_blocking_questions})")

    score = max(0.0, min(1.0, float(score)))
    return score, reasons, unknowns


