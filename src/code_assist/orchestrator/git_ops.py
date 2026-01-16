from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Optional


class GitError(RuntimeError):
    pass


def git(repo: Path, args: list[str], *, cwd: Optional[Path] = None) -> str:
    """Run git in a repo and return stdout (stripped)."""
    proc = subprocess.run(
        ["git", *args],
        cwd=str(cwd or repo),
        check=False,
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0:
        raise GitError(
            f"git {' '.join(args)} failed (code {proc.returncode})\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
        )
    return proc.stdout.strip()


def is_git_repo(path: Path) -> bool:
    try:
        _ = git(path, ["rev-parse", "--git-dir"])
        return True
    except Exception:
        return False


def current_branch(repo: Path) -> str:
    return git(repo, ["rev-parse", "--abbrev-ref", "HEAD"])


def branch_exists(repo: Path, branch: str) -> bool:
    try:
        _ = git(repo, ["show-ref", "--verify", f"refs/heads/{branch}"])
        return True
    except GitError:
        return False



