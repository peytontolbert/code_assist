from __future__ import annotations

from typing import Any

from code_assist.orchestrator.models import Task, VerifyProfile, Verdict

_GATE_TYPE_TO_SET = {
    "cmd": "G0",
    "docs_as_tests": "G1",
    "golden_traces": "G1",
    "differential_traces": "G1",
    "properties": "G1",
    "metamorphic": "G1",
    "contract_tests": "G1",
    "spec_lint": "G2",
    "mutation": "G2",
    "dependency_audit": "G2",
    "adr_compliance": "G2",
    "regulatory_evidence": "G2",
    "perf": "G3",
    "soak": "G3",
    "fuzz": "G4",
    "dast": "G4",
    "chaos": "G4",
    "red_team_swarm": "G4",
}

_SECURITY_GATE_TYPES = {"dependency_audit", "dast", "red_team_swarm", "regulatory_evidence"}
_PERF_GATE_TYPES = {"perf", "soak"}

_K_MULT = {
    "K_fix": 1,
    "K_feat": 1,
    "K_ref": 2,
    "K_mig": 3,
    "K_perf": 2,
    "K_sec": 4,
}

_R_MULT = {
    "R0": 1,
    "R1": 2,
    "R2": 3,
    "R3": 4,
    "R_unknown": 3,
}


def compute_cpm_v2_report(
    *,
    verdict: Verdict,
    report: dict[str, Any],
    profile: VerifyProfile | None,
    task: Task | None,
    touched_paths: list[str] | None,
    path_risk_hits: list[dict[str, Any]] | None = None,
    risk_tier: str | None = None,
) -> dict[str, Any]:
    gate_stats = _gate_pass_stats(profile=profile, verdict=verdict)
    gate_set = _required_gate_set(profile=profile, verdict=verdict)
    change_kind = _change_kind(task=task)
    blast_radius = _blast_radius(
        touched_paths=touched_paths,
        path_risk_hits=path_risk_hits,
        risk_tier=risk_tier,
    )
    deficits = _deficits(
        report=report,
        profile=profile,
        verdict=verdict,
        change_kind=change_kind,
        touched_paths=touched_paths,
    )

    e = gate_stats["gate_pass_fraction"]
    u = len(deficits)
    r = _R_MULT.get(blast_radius, 3)
    k = _K_MULT.get(change_kind, 2)
    merge_score = float(e) - (0.1 * float(u)) - (0.05 * float(r) * float(k))

    out = {
        "gate_set_required": sorted(set(gate_set)),
        "gate_pass_fraction": float(e),
        "required_gate_count": int(gate_stats["required_gate_count"]),
        "passed_gate_count": int(gate_stats["passed_gate_count"]),
        "passed_gates": list(gate_stats["passed_gates"]),
        "missing_gates": list(gate_stats["missing_gates"]),
        "deficits": list(deficits),
        "blast_radius": blast_radius,
        "change_kind": change_kind,
        "merge_score": float(merge_score),
        "merge_score_components": {"E": float(e), "U": int(u), "R": int(r), "K": int(k)},
    }
    if path_risk_hits:
        out["path_risk_hits"] = list(path_risk_hits)
    if risk_tier:
        out["risk_tier"] = str(risk_tier)
    return out


def _gate_pass_stats(*, profile: VerifyProfile | None, verdict: Verdict) -> dict[str, Any]:
    results = {str(gr.name): str(gr.status) for gr in (verdict.gate_results or []) if isinstance(gr, object)}
    if profile is not None and list(profile.gates or []):
        required = [str(g.name) for g in list(profile.gates or []) if str(g.name)]
        passed = [n for n in required if results.get(n) == "PASS"]
        missing = [n for n in required if results.get(n) != "PASS"]
        total = len(required)
    else:
        required = [str(gr.name) for gr in (verdict.gate_results or []) if str(gr.name)]
        passed = [str(gr.name) for gr in (verdict.gate_results or []) if str(gr.status) == "PASS"]
        missing = [n for n in required if n not in set(passed)]
        total = len(required)
    frac = float(len(passed)) / float(total) if total > 0 else 0.0
    return {
        "required_gate_count": int(total),
        "passed_gate_count": int(len(passed)),
        "gate_pass_fraction": float(frac),
        "passed_gates": passed,
        "missing_gates": missing,
    }


def _required_gate_set(*, profile: VerifyProfile | None, verdict: Verdict) -> list[str]:
    if profile is not None and list(profile.gates or []):
        gate_types = [str(getattr(g, "type", "") or "") for g in list(profile.gates or [])]
    else:
        gate_types = [_infer_gate_type_from_name(str(gr.name)) for gr in (verdict.gate_results or [])]
    out = []
    for gt in gate_types:
        gset = _GATE_TYPE_TO_SET.get(gt, "G0")
        out.append(gset)
    return out


def _infer_gate_type_from_name(name: str) -> str:
    n = str(name or "").lower()
    if "fuzz" in n:
        return "fuzz"
    if "dast" in n:
        return "dast"
    if "perf" in n or "benchmark" in n:
        return "perf"
    if "dependency" in n or "audit" in n:
        return "dependency_audit"
    if "spec_lint" in n or "spec-lint" in n:
        return "spec_lint"
    if "trace" in n or "golden" in n:
        return "golden_traces"
    if "property" in n or "metamorphic" in n:
        return "properties"
    return "cmd"


def _change_kind(*, task: Task | None) -> str:
    tt = str(getattr(task, "task_type", "") or "").lower()
    if tt in {"bugfix", "fix", "bug"}:
        return "K_fix"
    if tt in {"feature", "feat"}:
        return "K_feat"
    if tt in {"refactor"}:
        return "K_ref"
    if tt in {"migration", "migrate", "upgrade"}:
        return "K_mig"
    if tt in {"performance", "perf"}:
        return "K_perf"
    if tt in {"security", "sec"}:
        return "K_sec"
    return "K_fix"


def _blast_radius(
    *,
    touched_paths: list[str] | None,
    path_risk_hits: list[dict[str, Any]] | None,
    risk_tier: str | None,
) -> str:
    tier = str(risk_tier or "").lower().strip()
    if tier in {"critical"}:
        return "R3"
    if tier in {"high"}:
        return "R3"
    if tier in {"med", "medium"}:
        return "R2"
    if path_risk_hits:
        max_pen = 0.0
        for hit in path_risk_hits:
            try:
                max_pen = max(max_pen, float(hit.get("penalty") or 0.0))
            except Exception:
                pass
        if max_pen >= 0.2:
            return "R3"
        if max_pen >= 0.1:
            return "R2"
    if not touched_paths:
        return "R_unknown"
    paths = [str(p).lstrip("/") for p in touched_paths if str(p)]
    if any(p.startswith((".github/", "infra/", "deploy/", "k8s/", "security/")) for p in paths):
        return "R3"
    n = len(paths)
    if n <= 1:
        return "R0"
    if n <= 5:
        return "R1"
    if n <= 20:
        return "R2"
    return "R3"


def _deficits(
    *,
    report: dict[str, Any],
    profile: VerifyProfile | None,
    verdict: Verdict,
    change_kind: str,
    touched_paths: list[str] | None,
) -> list[str]:
    deficits: list[str] = []
    unanswered = int(report.get("unanswered_blocking_questions") or 0)
    cov = report.get("coverage_actual") if isinstance(report.get("coverage_actual"), dict) else {}
    acc = int(cov.get("acceptance_blocks") or 0)
    inv = int(cov.get("invariant_blocks") or 0)
    gt = int(cov.get("golden_trace_cases") or 0)
    diff = int(cov.get("differential_cases") or 0)
    fuzz = int(cov.get("fuzz_iterations") or 0)
    evidence_total = acc + inv + gt + diff + fuzz

    if unanswered > 0 or (acc + inv) == 0:
        deficits.append("D_spec")
    if report.get("coverage_pass") is False or evidence_total == 0:
        deficits.append("D_tests")
    if int(report.get("flakey_gates") or 0) > 0:
        deficits.append("D_repro")
    if not touched_paths:
        deficits.append("D_scope")

    sec_missing = _gate_type_missing(
        profile=profile,
        verdict=verdict,
        gate_types=_SECURITY_GATE_TYPES,
    )
    if change_kind == "K_sec" or sec_missing:
        deficits.append("D_sec")

    perf_missing = _gate_type_missing(
        profile=profile,
        verdict=verdict,
        gate_types=_PERF_GATE_TYPES,
    )
    if change_kind == "K_perf" or perf_missing:
        deficits.append("D_perf")

    return deficits


def _gate_type_missing(
    *,
    profile: VerifyProfile | None,
    verdict: Verdict,
    gate_types: set[str],
) -> bool:
    if profile is not None and list(profile.gates or []):
        candidates = [g for g in list(profile.gates or []) if str(getattr(g, "type", "")) in gate_types]
        if not candidates:
            return False
        results = {str(gr.name): str(gr.status) for gr in (verdict.gate_results or [])}
        return any(results.get(str(g.name)) != "PASS" for g in candidates)
    # Fallback: infer from names only.
    names = [str(gr.name).lower() for gr in (verdict.gate_results or [])]
    if not names:
        return False
    inferred = {_infer_gate_type_from_name(n) for n in names}
    if not (inferred & gate_types):
        return False
    return any(str(gr.status) != "PASS" for gr in (verdict.gate_results or []))
