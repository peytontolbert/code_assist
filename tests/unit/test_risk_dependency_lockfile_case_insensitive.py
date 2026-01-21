from __future__ import annotations

import pytest

from code_assist.orchestrator.risk import compute_risk_decision


pytestmark = pytest.mark.contract


def test_risk_detects_dependency_files_case_insensitive() -> None:
    r = compute_risk_decision(touched_paths=["Pipfile.lock"], patch_text="")
    assert r.dependency_changed is True
    assert r.risk_tier in {"high", "critical"}


