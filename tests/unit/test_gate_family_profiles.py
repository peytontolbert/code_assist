from __future__ import annotations

import json
from pathlib import Path

from code_assist.orchestrator.orchestrator import Orchestrator


def test_caam_full_profile_includes_g0_to_g4_representatives(git_repo: Path) -> None:
    repo = git_repo
    orch = Orchestrator.for_repo(repo)
    orch.init_repo_state()

    prof_path = repo / ".code_assist" / "profiles" / "caam_full.json"
    assert prof_path.exists()
    prof = json.loads(prof_path.read_text(encoding="utf-8"))
    gates = prof.get("gates") or []
    types = {str(g.get("type") or "cmd") for g in gates if isinstance(g, dict)}

    # Representative coverage for each family:
    # - G0: cmd
    # - G1: docs_as_tests/properties
    # - G2: spec_lint
    # - G3: perf
    # - G4: fuzz
    assert "cmd" in types
    assert "docs_as_tests" in types
    assert "properties" in types
    assert "spec_lint" in types
    assert "perf" in types
    assert "fuzz" in types

