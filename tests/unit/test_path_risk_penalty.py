from __future__ import annotations

import json
import subprocess
from pathlib import Path

from code_assist.orchestrator.orchestrator import Orchestrator


def _init_repo(repo: Path) -> None:
    subprocess.run(["git", "init", "-b", "main"], cwd=str(repo), check=True, capture_output=True, text=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=str(repo), check=True, capture_output=True, text=True)
    subprocess.run(["git", "config", "user.name", "Test User"], cwd=str(repo), check=True, capture_output=True, text=True)
    (repo / "README.md").write_text("x", encoding="utf-8")
    subprocess.run(["git", "add", "-A"], cwd=str(repo), check=True, capture_output=True, text=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=str(repo), check=True, capture_output=True, text=True)


def test_path_risk_penalty_matches_globs(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _init_repo(repo)

    cfg = {
        "path_risk": [
            {"glob": "security/**", "penalty": 0.2},
            {"glob": ".github/**", "penalty": 0.1},
        ]
    }
    cfg_path = repo / ".code_assist" / "config.json"
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    cfg_path.write_text(json.dumps(cfg), encoding="utf-8")

    orch = Orchestrator.for_repo(repo)
    penalty, hits = orch._path_risk_penalty(touched_paths=["security/a.txt", ".github/workflows/ci.yml"])  # type: ignore[attr-defined]
    assert penalty >= 0.3
    assert len(hits) == 2
