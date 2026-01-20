from __future__ import annotations

from pathlib import Path

from code_assist.orchestrator.orchestrator import Orchestrator


def test_resolve_verify_profile_default_non_docs_is_general_strict(git_repo: Path) -> None:
    orch = Orchestrator.for_repo(git_repo, agent="mock")
    orch.init_repo_state()
    assert orch._resolve_verify_profile(verify_profile="default", objective="Fix failing tests") == "general_strict"


def test_resolve_verify_profile_default_docs_is_docs_strict(git_repo: Path) -> None:
    orch = Orchestrator.for_repo(git_repo, agent="mock")
    orch.init_repo_state()
    assert orch._resolve_verify_profile(verify_profile="default", objective="Update docs and README") == "docs_strict"


def test_resolve_verify_profile_explicit_profile_is_not_overridden(git_repo: Path) -> None:
    orch = Orchestrator.for_repo(git_repo, agent="mock")
    orch.init_repo_state()
    # Explicit selection wins even for docs-ish objectives.
    assert orch._resolve_verify_profile(verify_profile="python_fast", objective="Update docs") == "python_fast"
    # Explicit selection wins even for non-doc objectives.
    assert orch._resolve_verify_profile(verify_profile="docs_strict", objective="Fix failing tests") == "docs_strict"


