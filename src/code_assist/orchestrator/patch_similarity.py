"""
Patch similarity computation for semantic deduplication.

This module implements Priority 2.4 (Proposal Deduplication) from ARCHITECTURAL_IMPROVEMENTS.md.
"""

from __future__ import annotations

import difflib
from typing import Any

from code_assist.orchestrator.patch_utils import normalize_patch_text


def compute_patch_similarity(patch1: str, patch2: str) -> float:
    """
    Compute similarity between two patches (0.0-1.0).
    
    Uses normalized edit distance (Levenshtein-like) on normalized patches.
    """
    # Normalize patches
    norm1 = normalize_patch(patch1)
    norm2 = normalize_patch(patch2)
    
    if not norm1 and not norm2:
        return 1.0
    if not norm1 or not norm2:
        return 0.0
    
    # Use SequenceMatcher for similarity
    matcher = difflib.SequenceMatcher(None, norm1, norm2)
    similarity = matcher.ratio()
    
    return float(similarity)


def is_semantically_duplicate(
    *,
    proposal1: Any,
    proposal2: Any,
    patch_text1: str,
    patch_text2: str,
    similarity_threshold: float = 0.95,
) -> bool:
    """
    Check if two proposals are semantically similar.
    
    Args:
        proposal1: First proposal object
        proposal2: Second proposal object
        patch_text1: First proposal's patch text
        patch_text2: Second proposal's patch text
        similarity_threshold: Similarity threshold (0.0-1.0)
    
    Returns:
        True if proposals are semantically duplicate
    """
    # Compare patch content (normalized)
    similarity = compute_patch_similarity(patch_text1, patch_text2)
    
    return similarity >= similarity_threshold
