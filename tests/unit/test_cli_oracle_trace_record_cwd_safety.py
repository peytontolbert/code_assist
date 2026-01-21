from __future__ import annotations

import subprocess
from pathlib import Path

import pytest


def _run(cmd: list[str], cwd: Path) -> None:
    subprocess.run(cmd, cwd=str(cwd), check=True, capture_output=True, text=True)


def test_oracle_trace_record_rejects_cwd_outside_repo(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir(parents=True, exist_ok=True)
    _run(["git", "init", "-b", "main"], repo)
    _run(["git", "config", "user.email", "test@example.com"], repo)
    _run(["git", "config", "user.name", "Test User"], repo)
    (repo / "README.md").write_text("x\n", encoding="utf-8")
    _run(["git", "add", "-A"], repo)
    _run(["git", "commit", "-m", "init"], repo)

    # Invoke the CLI entrypoint directly as a module to avoid dependency on installed console scripts.
    cmd = [
        "python",
        "-m",
        "code_assist.cli",
        "oracle-trace-record",
        "--repo",
        str(repo),
        "--cwd",
        "..",
        "--",
        "python",
        "-c",
        "print('hi')",
    ]
    p = subprocess.run(cmd, cwd=str(tmp_path), capture_output=True, text=True)
    assert p.returncode != 0
    assert "cwd must be within repo" in (p.stdout + p.stderr)


