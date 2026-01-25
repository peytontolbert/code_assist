from __future__ import annotations

import json
import subprocess
from pathlib import Path

from code_assist.orchestrator.orchestrator import Orchestrator


def _run(cmd: list[str], cwd: Path) -> None:
    subprocess.run(cmd, cwd=str(cwd), check=True, capture_output=True, text=True)


def test_init_repo_state_writes_modern_docs_strict_profile(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir(parents=True, exist_ok=True)
    _run(["git", "init", "-b", "main"], repo)
    _run(["git", "config", "user.email", "test@example.com"], repo)
    _run(["git", "config", "user.name", "Test User"], repo)
    (repo / "README.md").write_text("x\n", encoding="utf-8")
    _run(["git", "add", "-A"], repo)
    _run(["git", "commit", "-m", "init"], repo)

    orch = Orchestrator.for_repo(repo)
    orch.init_repo_state()

    p = repo / ".code_assist" / "profiles" / "docs_strict.json"
    obj = json.loads(p.read_text(encoding="utf-8"))
    gates = {g.get("name"): g for g in (obj.get("gates") or []) if isinstance(g, dict)}

    spec = gates["spec_lint"]["spec_lint"]
    assert spec["missing_policy"] == "skip"

    dat = gates["docs_as_tests"]["docs_as_tests"]
    assert dat["missing_policy"] == "skip"

    # Hygiene gates should be conditional on python file changes and safe to skip if ruff missing.
    assert gates["ruff"]["skip_if_no_changed_match"] is True
    assert gates["ruff"]["skip_if_missing"] is True
    assert "**/*.py" in gates["ruff"]["only_if_changed_globs"]


