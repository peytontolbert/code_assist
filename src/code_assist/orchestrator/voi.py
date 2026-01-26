"""
Value of Information (VOI) computation for candidate prioritization.

This module implements Priority 1.3 (Rich VOI Models) from ARCHITECTURAL_IMPROVEMENTS.md.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from code_assist.orchestrator.models import Proposal
from code_assist.orchestrator.patch_utils import read_and_normalize_patch
from code_assist.orchestrator.stuckness import patch_loc_delta


def estimate_candidate_cost(candidate: Proposal, patch_path: str | Path | None = None) -> float:
    """
    Estimate the cost (compute/time) of evaluating a candidate.
    
    Cost factors:
    - Patch size (LOC delta)
    - Number of files changed
    - Risk level
    """
    cost = 1.0  # Base cost
    
    # Factor in patch size
    if patch_path:
        try:
            patch_text = read_and_normalize_patch(patch_path)
            loc_delta = abs(patch_loc_delta(patch_text))
            # Larger patches take longer to verify
            cost += loc_delta * 0.01
        except Exception:
            pass
    
    # Factor in number of files changed
    files_changed = len(candidate.files_changed or [])
    cost += files_changed * 0.1
    
    # Factor in risk level
    risk_multiplier = {
        "low": 0.8,
        "medium": 1.0,
        "high": 1.5,
    }.get(candidate.risk_level or "medium", 1.0)
    cost *= risk_multiplier
    
    return max(0.1, cost)


def estimate_pass_probability(
    candidate: Proposal,
    historical_stats: dict[str, Any],
    source: str,
) -> float:
    """
    Estimate the probability that a candidate will pass verification.
    
    Uses historical statistics about similar candidates.
    """
    # Default probability
    base_prob = 0.3
    
    # Use bucket stats if available
    bucket_stats = historical_stats.get("bucket_stats", {})
    
    # Try to find stats for this source
    source_bucket = f"cand.{source}"
    if source_bucket in bucket_stats:
        stats = bucket_stats[source_bucket]
        successes = stats.get("successes", 0)
        failures = stats.get("failures", 0)
        total = successes + failures
        if total > 0:
            base_prob = successes / total
    
    # Adjust based on risk level
    risk_adjustment = {
        "low": 0.1,
        "medium": 0.0,
        "high": -0.1,
    }.get(candidate.risk_level or "medium", 0.0)
    
    return max(0.0, min(1.0, base_prob + risk_adjustment))


def estimate_coverage_gain(
    candidate: Proposal,
    task_context: dict[str, Any],
) -> float:
    """
    Estimate the coverage gain from this candidate.
    
    Returns a score 0.0-1.0 indicating expected coverage improvement.
    """
    # Check if this is an evidence patch (tests/specs)
    files_changed = candidate.files_changed or []
    is_evidence = any(
        "test" in f.lower() or "spec" in f.lower() or f.endswith(".md")
        for f in files_changed
    )
    
    if is_evidence:
        return 0.5  # Evidence patches provide good coverage
    
    # Check if this touches uncovered areas
    # (Simplified: assume code changes provide some coverage)
    return 0.2


def estimate_confidence_gain(
    candidate: Proposal,
    task_context: dict[str, Any],
) -> float:
    """
    Estimate the confidence gain from this candidate.
    
    Returns a score 0.0-1.0 indicating expected confidence improvement.
    """
    # Evidence patches increase confidence more
    files_changed = candidate.files_changed or []
    is_evidence = any(
        "test" in f.lower() or "spec" in f.lower()
        for f in files_changed
    )
    
    if is_evidence:
        return 0.4
    
    return 0.1


def classify_risk_tier(candidate: Proposal) -> str:
    """
    Classify the risk tier of a candidate.
    
    Returns "low", "medium", or "high".
    """
    risk_level = candidate.risk_level or "medium"
    
    # Additional heuristics
    files_changed = candidate.files_changed or []
    if any("test" in f.lower() for f in files_changed):
        return "low"  # Test changes are low risk
    
    return risk_level


def compute_candidate_voi(
    *,
    candidate: Proposal,
    patch_path: str | Path | None,
    source: str,
    task_context: dict[str, Any],
    historical_stats: dict[str, Any],
) -> float:
    """
    Compute Value of Information for a candidate.
    
    VOI = (Expected Pass Probability * (Coverage Gain + Confidence Gain) * Risk Multiplier) / Estimated Cost
    
    Higher VOI = higher priority for evaluation.
    """
    cost = estimate_candidate_cost(candidate, patch_path)
    pass_prob = estimate_pass_probability(candidate, historical_stats, source)
    coverage_gain = estimate_coverage_gain(candidate, task_context)
    confidence_gain = estimate_confidence_gain(candidate, task_context)
    
    # Risk adjustment
    risk_tier = classify_risk_tier(candidate)
    risk_multiplier = 1.0 if risk_tier == "low" else (0.7 if risk_tier == "medium" else 0.5)
    
    # Avoid division by zero
    if cost <= 0:
        cost = 0.1
    
    voi = (pass_prob * (coverage_gain + confidence_gain) * risk_multiplier) / cost
    
    return max(0.0, voi)
