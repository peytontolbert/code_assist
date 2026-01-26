from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Iterable

from code_assist.orchestrator.failure import classify_failure


_DIGITS_RX = re.compile(r"\d+")
_WS_RX = re.compile(r"\s+")


def _normalize_error(s: str | None, *, limit: int = 160) -> str:
    """
    Create a stable-ish fingerprint from a (possibly noisy) primary_error string.
    """
    txt = (s or "").strip().lower()
    txt = _DIGITS_RX.sub("#", txt)
    txt = _WS_RX.sub(" ", txt)
    return txt[:limit]


def failure_signature(*, primary_error: str | None, failed_gates: Iterable[str] | None = None) -> str:
    fc = classify_failure(primary_error)
    gates = sorted({g for g in (failed_gates or []) if isinstance(g, str) and g})
    return "|".join(
        [
            f"kind={fc.kind}",
            f"gates={','.join(gates)}",
            f"err={_normalize_error(primary_error)}",
        ]
    )


def is_evidence_patch(touched_paths: list[str]) -> bool:
    """
    Evidence = tests or spec/docs updates that plausibly create new oracle coverage.
    
    Note: 
    - `spec/` = orchestrator/task metadata (contracts, objective contracts)
    - `docs/` = repository documentation (user-facing docs)
    Both can provide evidence of progress.
    """
    for p in touched_paths or []:
        p = str(p)
        if p.startswith("tests/"):
            return True
        if p.startswith("spec/"):  # Orchestrator/task metadata
            return True
        if p.endswith(".md") and (p.startswith("docs/") or p.startswith("spec/")):
            # docs/ = repo docs, spec/ = orchestrator metadata
            return True
    return False


def patch_loc_delta(patch_text: str) -> int:
    """
    Best-effort LOC churn: count added + removed lines (excluding diff headers).
    Mirrors PolicyEngine semantics but without importing private helpers.
    """
    adds = 0
    dels = 0
    for line in (patch_text or "").splitlines():
        if line.startswith("+++ ") or line.startswith("--- "):
            continue
        if line.startswith("+"):
            adds += 1
        elif line.startswith("-"):
            dels += 1
    return int(adds + dels)


@dataclass(frozen=True)
class AttemptSignals:
    attempt: int
    failure_sig: str
    confidence_score: float | None
    evidence_count: int | None
    flakey_gates: int | None
    patch_touched_paths: list[str]
    failed_gates_count: int | None = None


@dataclass(frozen=True)
class StucknessDecision:
    stuck: bool
    reasons: list[str]


class StucknessGovernor:
    """
    Deterministic stuckness detector + escalation ladder.
    """

    def __init__(self, *, settings: dict[str, Any]):
        self.settings = dict(settings or {})

    def decision(self, history: list[AttemptSignals]) -> StucknessDecision:
        if not bool(self.settings.get("enabled", True)):
            return StucknessDecision(stuck=False, reasons=[])
        if not history:
            return StucknessDecision(stuck=False, reasons=[])

        same_fail_n = int(self.settings.get("same_failure_signature_attempts", 3) or 3)
        plateau_n = int(self.settings.get("confidence_plateau_attempts", 3) or 3)
        eps = float(self.settings.get("confidence_epsilon", 0.01) or 0.01)
        no_ev_n = int(self.settings.get("no_new_evidence_attempts", 3) or 3)
        flake_n = int(self.settings.get("flake_streak_attempts", 3) or 3)
        no_fail_reduce_n = int(self.settings.get("no_failed_gate_reduction_attempts", 3) or 3)

        stuck_events_human = int(self.settings.get("ask_human_after_stuck_events", 2) or 2)
        stuck_events_escalate = int(self.settings.get("escalate_model_after_stuck_events", 1) or 1)

        # Compute consecutive streaks at the tail.
        reasons: list[str] = []
        tail = list(history)

        # 1) Same failure signature
        if same_fail_n > 1 and len(tail) >= same_fail_n:
            last = tail[-1].failure_sig
            if all(x.failure_sig == last for x in tail[-same_fail_n:]):
                reasons.append(f"same_failure_signature_streak>={same_fail_n}")

        # 2) Confidence not increasing (plateau)
        conf_vals = [x.confidence_score for x in tail if x.confidence_score is not None]
        if plateau_n > 1 and len(conf_vals) >= plateau_n:
            # Use only last plateau_n values (aligned by occurrence).
            recent = conf_vals[-plateau_n:]
            base = max(recent[:-1]) if len(recent) > 1 else recent[0]
            if recent[-1] <= (base + eps):
                reasons.append(f"confidence_plateau>={plateau_n}")

        # 3) Churn without new evidence
        ev_vals = [x.evidence_count for x in tail if x.evidence_count is not None]
        if no_ev_n > 1 and len(ev_vals) >= no_ev_n:
            recent = ev_vals[-no_ev_n:]
            if all(v == recent[0] for v in recent):
                # Only count as churn if patches were not evidence patches.
                recent_attempts = tail[-no_ev_n:]
                if all(not is_evidence_patch(a.patch_touched_paths) for a in recent_attempts):
                    reasons.append(f"no_new_evidence_streak>={no_ev_n}")

        # 4) Repeated flake classifications
        fl_vals = [x.flakey_gates for x in tail if x.flakey_gates is not None]
        if flake_n > 1 and len(fl_vals) >= flake_n:
            recent = fl_vals[-flake_n:]
            if all(int(v) > 0 for v in recent):
                reasons.append(f"flake_streak>={flake_n}")

        # 5) Monotonic progress guardrail: failing gate count should decrease across attempts.
        fg_vals = [x.failed_gates_count for x in tail if x.failed_gates_count is not None]
        if no_fail_reduce_n > 1 and len(fg_vals) >= no_fail_reduce_n:
            recent_counts = [int(x.failed_gates_count) for x in tail[-no_fail_reduce_n:] if x.failed_gates_count is not None]  # type: ignore[arg-type]
            if len(recent_counts) >= no_fail_reduce_n:
                non_decreasing = all(recent_counts[i] >= recent_counts[i - 1] for i in range(1, len(recent_counts)))
                recent_attempts = tail[-no_fail_reduce_n:]
                if non_decreasing and all(not is_evidence_patch(a.patch_touched_paths) for a in recent_attempts):
                    reasons.append(f"no_failed_gate_reduction_streak>={no_fail_reduce_n}")

        stuck = len(reasons) > 0
        if not stuck:
            return StucknessDecision(stuck=False, reasons=[])
        return StucknessDecision(stuck=True, reasons=reasons)


