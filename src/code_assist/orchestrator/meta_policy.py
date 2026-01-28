from __future__ import annotations

from typing import Any


def candidate_playbook_boost(*, preferred_source_type: str | None, candidate_source: dict[str, Any] | None) -> float:
    """
    Deterministic meta bias: prefer candidates whose source matches a successful playbook.
    """
    if not preferred_source_type or not isinstance(candidate_source, dict):
        return 0.0
    st = str(candidate_source.get("source_type") or "")
    if st and st == str(preferred_source_type):
        return 0.05
    return 0.0

