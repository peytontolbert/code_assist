from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Optional

from code_assist.orchestrator.git_ops import git
from code_assist.orchestrator.models import Task


class ContextPackCompiler:
    def __init__(self, repo: Path, artifacts_dir: Path, profiles_dir: Path):
        self.repo = repo
        self.artifacts_dir = artifacts_dir
        self.profiles_dir = profiles_dir

    def compile(
        self,
        *,
        task: Task,
        verify_profile: str,
        failure_bundle: dict[str, Any] | None,
        worktree: Optional[Path] = None,
    ) -> Path:
        """
        Deterministic 'context pack' artifact.

        MVP: task spec + small repo map + verify profile + last failure bundle.
        """
        repo_files = git(self.repo, ["ls-files"]).splitlines()
        repo_map = {
            "repo_root": str(self.repo),
            "tracked_files_count": len(repo_files),
            "tracked_files_sample": repo_files[:200],
        }

        profile_path = self.profiles_dir / f"{verify_profile}.json"
        profile_json = json.loads(profile_path.read_text(encoding="utf-8")) if profile_path.exists() else None

        worktree_meta: dict[str, Any] | None = None
        if worktree is not None:
            try:
                head = git(worktree, ["rev-parse", "HEAD"], cwd=worktree)
                diff = git(worktree, ["diff", "--stat"], cwd=worktree)
                worktree_meta = {
                    "path": str(worktree),
                    "head": head,
                    "diff_stat": diff,
                }
            except Exception:
                worktree_meta = {"path": str(worktree)}

        pack = {
            "task": task.model_dump(mode="json"),
            "verify_profile": verify_profile,
            "verify_profile_json": profile_json,
            "repo_map": repo_map,
            "worktree": worktree_meta,
            "failure_bundle": failure_bundle,
        }

        out_path = self.artifacts_dir / task.task_id / "context_pack.json"
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(pack, indent=2), encoding="utf-8")
        return out_path


