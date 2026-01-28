from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from xml.etree import ElementTree as ET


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
    # Optional code coverage (line coverage in [0,1]) when a coverage report is available.
    line_coverage: float | None = None
    # Optional coverage for configured "critical modules" (line coverage in [0,1]).
    critical_line_coverage: float | None = None
    # Debug metadata for coverage parsing (best-effort).
    coverage_report_path: str | None = None
    critical_files_matched: int = 0

    def model_dump(self) -> dict[str, Any]:
        return {
            "acceptance_blocks": int(self.acceptance_blocks),
            "invariant_blocks": int(self.invariant_blocks),
            "golden_trace_cases": int(self.golden_trace_cases),
            "differential_cases": int(self.differential_cases),
            "fuzz_iterations": int(self.fuzz_iterations),
            "line_coverage": (float(self.line_coverage) if self.line_coverage is not None else None),
            "critical_line_coverage": (float(self.critical_line_coverage) if self.critical_line_coverage is not None else None),
            "coverage_report_path": (str(self.coverage_report_path) if self.coverage_report_path else None),
            "critical_files_matched": int(self.critical_files_matched),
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


def _parse_coverage_xml(*, xml_path: Path, critical_globs: list[str] | None = None) -> tuple[float | None, float | None, int]:
    """
    Parse a Cobertura-style coverage XML (as produced by coverage.py / pytest-cov).

    Returns:
      (overall_line_coverage, critical_line_coverage, critical_files_matched)
    where line coverage values are in [0,1] or None if unavailable.
    """
    try:
        if not xml_path.exists() or not xml_path.is_file():
            return None, None, 0
        root = ET.fromstring(xml_path.read_text(encoding="utf-8", errors="replace"))
    except Exception:
        return None, None, 0

    overall: float | None = None
    try:
        # coverage.py writes <coverage line-rate="0.76" ...>
        lr = root.attrib.get("line-rate")
        if lr is not None:
            overall = float(lr)
    except Exception:
        overall = None

    globs = [str(g).strip() for g in (critical_globs or []) if str(g).strip()]
    if not globs:
        return overall, None, 0

    # Compute critical coverage by summing covered/valid lines for matching files.
    import fnmatch

    total_valid = 0
    total_covered = 0
    matched_files: set[str] = set()
    # coverage.py structure: packages/package/classes/class filename="..."
    for cls in root.findall(".//class"):
        try:
            filename = str(cls.attrib.get("filename") or "").replace("\\", "/")
        except Exception:
            filename = ""
        if not filename:
            continue
        if not any(fnmatch.fnmatch(filename, g) for g in globs):
            continue
        matched_files.add(filename)
        # Lines are under <lines><line number=".." hits=".."/></lines>
        for ln in cls.findall(".//lines/line"):
            try:
                hits = int(ln.attrib.get("hits") or 0)
            except Exception:
                hits = 0
            total_valid += 1
            if hits > 0:
                total_covered += 1

    if total_valid <= 0:
        return overall, None, len(matched_files)
    return overall, float(total_covered) / float(total_valid), len(matched_files)


def compute_coverage_actual(
    *,
    artifacts_dir: Path,
    task_id: str,
    run_key: str,
    critical_module_globs: list[str] | None = None,
) -> OracleCoverageActual:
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

    # Optional code coverage: look for coverage.xml generated under artifacts.
    cov_xml = (artifacts_dir / task_id / "coverage" / run / "coverage.xml").resolve()
    overall_cov, critical_cov, critical_files = _parse_coverage_xml(xml_path=cov_xml, critical_globs=critical_module_globs)
    report_path = str(cov_xml) if cov_xml.exists() else None

    return OracleCoverageActual(
        acceptance_blocks=acc,
        invariant_blocks=inv,
        golden_trace_cases=gt_cases,
        differential_cases=diff_cases,
        fuzz_iterations=fuzz_iters,
        line_coverage=overall_cov,
        critical_line_coverage=critical_cov,
        coverage_report_path=report_path,
        critical_files_matched=int(critical_files),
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


