from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from code_assist.orchestrator.context_pack import ContextPackCompiler
from code_assist.orchestrator.models import Task


def test_context_pack_rg_timeout_does_not_crash(git_repo: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = git_repo
    artifacts = repo / ".code_assist" / "artifacts"
    profiles = repo / ".code_assist" / "profiles"
    artifacts.mkdir(parents=True, exist_ok=True)
    profiles.mkdir(parents=True, exist_ok=True)
    (profiles / "default.json").write_text("{}", encoding="utf-8")

    # Force the rg_search branch: pretend rg exists, and make rg itself timeout.
    import code_assist.orchestrator.context_pack as cp

    monkeypatch.setattr(cp.shutil, "which", lambda exe: "/usr/bin/rg" if exe == "rg" else None)

    real_run = cp.subprocess.run

    def fake_run(args, **kwargs):  # type: ignore[no-untyped-def]
        if isinstance(args, list) and args and args[0] == "rg":
            raise subprocess.TimeoutExpired(cmd=args, timeout=kwargs.get("timeout", 0))
        return real_run(args, **kwargs)

    monkeypatch.setattr(cp.subprocess, "run", fake_run)

    compiler = ContextPackCompiler(repo=repo, artifacts_dir=artifacts, profiles_dir=profiles)
    task = Task(task_id="T-0001", objective="x", task_type="bugfix", status="INTAKE")

    # Include a primary_error so compile tries rg_search patterns.
    out_path = compiler.compile(
        task=task,
        verify_profile="default",
        failure_bundle={"verdict": {"primary_error": "E   AssertionError: boom", "log_refs": []}},
        worktree=repo,
    )
    assert out_path.exists()


