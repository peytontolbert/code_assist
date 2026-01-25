from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from code_assist.orchestrator.oracle_confidence import safe_key


@dataclass(frozen=True)
class OracleQualityActual:
    """
    Aggregated quality metrics derived from generated oracle tests (docs_as_tests/properties).
    These are deliberately simple and deterministic.
    """

    total_files: int = 0
    total_asserts: int = 0
    trivial_asserts: int = 0
    grep_based_checks: int = 0

    def model_dump(self) -> dict[str, Any]:
        return {
            "total_files": int(self.total_files),
            "total_asserts": int(self.total_asserts),
            "trivial_asserts": int(self.trivial_asserts),
            "grep_based_checks": int(self.grep_based_checks),
        }

    @property
    def trivial_assert_ratio(self) -> float | None:
        if self.total_asserts <= 0:
            return None
        return float(self.trivial_asserts) / float(max(1, self.total_asserts))


@dataclass(frozen=True)
class MutationScoreActual:
    total: int = 0
    killed: int = 0
    survived: int = 0

    def model_dump(self) -> dict[str, Any]:
        return {"total": int(self.total), "killed": int(self.killed), "survived": int(self.survived), "score": self.score}

    @property
    def score(self) -> float | None:
        if self.total <= 0:
            return None
        return float(self.killed) / float(max(1, self.total))


def _read_json(path: Path) -> dict[str, Any] | None:
    try:
        if not path.exists():
            return None
        obj = json.loads(path.read_text(encoding="utf-8"))
        return obj if isinstance(obj, dict) else None
    except Exception:
        return None


def compute_quality_actual(*, artifacts_dir: Path, task_id: str, run_key: str) -> OracleQualityActual:
    """
    Aggregate `quality.json` emitted by docs_as_tests/properties gates for a given run.
    """
    _ = safe_key(run_key)
    root = (artifacts_dir / task_id / "oracle").resolve()
    if not root.exists():
        return OracleQualityActual()

    total_files = 0
    total_asserts = 0
    trivial = 0
    grep_checks = 0

    # Scan all gate dirs for quality.json (docs_as_tests + properties).
    for tp in ["docs_as_tests", "properties"]:
        tp_root = (root / tp).resolve()
        if not tp_root.exists():
            continue
        for gate_dir in tp_root.glob("*"):
            q = _read_json(gate_dir / "quality.json")
            if not q:
                continue
            try:
                total_files += int(q.get("total_files") or 0)
                total_asserts += int(q.get("total_asserts") or 0)
                trivial += int(q.get("trivial_asserts") or 0)
                grep_checks += int(q.get("grep_based_checks") or 0)
            except Exception:
                continue

    return OracleQualityActual(total_files=total_files, total_asserts=total_asserts, trivial_asserts=trivial, grep_based_checks=grep_checks)


def compute_mutation_score_actual(*, artifacts_dir: Path, task_id: str, run_key: str) -> MutationScoreActual:
    """
    Read mutation score from the mutation gate oracle_run artifact (best-effort).
    """
    run = safe_key(run_key)
    root = (artifacts_dir / task_id / "oracle" / "mutation").resolve()
    if not root.exists():
        return MutationScoreActual()
    # Prefer per-run oracle_run.<run>.json if present; otherwise oracle_run.json.
    best: dict[str, Any] | None = None
    for gate_dir in root.glob("*"):
        obj = _read_json(gate_dir / f"oracle_run.{run}.json") or _read_json(gate_dir / "oracle_run.json")
        if not obj:
            continue
        best = obj
        break
    if not best:
        return MutationScoreActual()
    try:
        total = int(best.get("mutations_total") or 0)
        killed = int(best.get("mutations_killed") or 0)
        survived = int(best.get("mutations_survived") or 0)
        return MutationScoreActual(total=total, killed=killed, survived=survived)
    except Exception:
        return MutationScoreActual()


def compute_overfit_risk(
    *,
    verdict_status: str,
    coverage_actual: dict[str, Any] | None,
    operational_invariants_actual: dict[str, Any] | None,
    quality: OracleQualityActual,
    mutation: MutationScoreActual,
) -> tuple[float, list[str]]:
    """
    Deterministic heuristic overfit-risk score in [0,1].
    This is intentionally small: it's used as a production guardrail, not a research metric.
    """
    reasons: list[str] = []

    cov = coverage_actual if isinstance(coverage_actual, dict) else {}
    opi = operational_invariants_actual if isinstance(operational_invariants_actual, dict) else {}

    acc = int(cov.get("acceptance_blocks") or 0)
    inv = int(cov.get("invariant_blocks") or 0)
    gt = int(cov.get("golden_trace_cases") or 0)
    diff = int(cov.get("differential_cases") or 0)
    fuzz = int(cov.get("fuzz_iterations") or 0)
    canary_total = int(opi.get("canary_gates_total") or 0)

    strong_signals = 0
    if inv > 0:
        strong_signals += 1
    if gt > 0 or diff > 0:
        strong_signals += 1
    if fuzz > 0:
        strong_signals += 1
    if canary_total > 0:
        strong_signals += 1
    if mutation.score is not None and mutation.score >= 0.3:
        strong_signals += 1

    risk = 0.50
    reasons.append("base=0.50")

    if str(verdict_status) != "PASS":
        # Only used for PASS-enforcement; for FAIL, risk isn't meaningful.
        risk = 1.0
        reasons.append("verdict_fail=>risk=1.0")
        return 1.0, reasons

    # Lack of explicit acceptance is a major risk for "we think we solved it".
    if acc <= 0:
        risk += 0.20
        reasons.append("no_acceptance_blocks=+0.20")
    else:
        risk -= 0.05
        reasons.append("has_acceptance_blocks=-0.05")

    # Trivial tests are a red flag.
    tar = quality.trivial_assert_ratio
    if tar is None:
        risk += 0.15
        reasons.append("no_generated_asserts=+0.15")
    else:
        if tar >= 0.50:
            risk += 0.20
            reasons.append(f"trivial_assert_ratio>=0.50=+0.20 ({tar:.2f})")
        elif tar <= 0.10:
            risk -= 0.10
            reasons.append(f"trivial_assert_ratio<=0.10=-0.10 ({tar:.2f})")

    if quality.grep_based_checks > 0:
        risk += 0.15
        reasons.append(f"grep_based_checks=+0.15 ({quality.grep_based_checks})")

    # Strong, repo-grounded signals reduce risk.
    if strong_signals > 0:
        delta = min(0.25, 0.08 * float(strong_signals))
        risk -= delta
        reasons.append(f"strong_signals=-{delta:.2f} (n={strong_signals})")

    risk = float(max(0.0, min(1.0, risk)))
    return risk, reasons


