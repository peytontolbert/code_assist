from __future__ import annotations

import subprocess
from pathlib import Path

from code_assist.orchestrator.git_ops import GitError, branch_exists, current_branch, git


class WorkspaceManager:
    def __init__(self, repo: Path, state_dir: Path):
        self.repo = repo
        self.state_dir = state_dir
        self.worktrees_dir = self.state_dir / "worktrees"

    def ensure_dirs(self) -> None:
        self.worktrees_dir.mkdir(parents=True, exist_ok=True)

    def worktree_path(self, task_id: str) -> Path:
        return self.worktrees_dir / task_id

    def task_branch(self, task_id: str) -> str:
        return f"task/{task_id}"

    def ensure_worktree(self, task_id: str, base_branch: str) -> Path:
        self.ensure_dirs()
        wt_path = self.worktree_path(task_id)
        branch = self.task_branch(task_id)

        if wt_path.exists():
            # Already created.
            return wt_path

        if not branch_exists(self.repo, base_branch):
            # Fall back to current branch if caller passed something that doesn't exist.
            base_branch = current_branch(self.repo)

        def _is_ancestor(ancestor_ref: str, descendant_ref: str) -> bool:
            try:
                proc = subprocess.run(
                    ["git", "merge-base", "--is-ancestor", str(ancestor_ref), str(descendant_ref)],
                    cwd=str(self.repo),
                    capture_output=True,
                    text=True,
                )
                return proc.returncode == 0
            except Exception:
                return False

        # Create/attach worktree.
        #
        # IMPORTANT: task branches can exist even when artifacts/worktrees were pruned or a prior run
        # was interrupted. In that case, `git worktree add -b <branch> ...` fails with:
        #   "fatal: a branch named '<branch>' already exists"
        #
        # If the branch already exists, add the worktree from that branch (no -b).
        if branch_exists(self.repo, branch):
            # If the existing task branch is NOT based on base_branch, it is almost certainly a stale
            # branch from a prior DB reset / copied repo state. Recreate it from base_branch to keep
            # promotion discipline consistent.
            if not _is_ancestor(base_branch, branch):
                git(self.repo, ["branch", "-D", branch])
                git(self.repo, ["worktree", "add", "-b", branch, str(wt_path), base_branch])
            else:
                git(self.repo, ["worktree", "add", str(wt_path), branch])
        else:
            # Create new branch from base branch and add worktree.
            git(self.repo, ["worktree", "add", "-b", branch, str(wt_path), base_branch])
        return wt_path

    def remove_worktree(self, task_id: str) -> None:
        wt_path = self.worktree_path(task_id)
        if wt_path.exists():
            # Force removal; keeps branch around unless explicitly deleted.
            git(self.repo, ["worktree", "remove", "--force", str(wt_path)])

    def delete_task_branch(self, task_id: str) -> None:
        branch = self.task_branch(task_id)
        if branch_exists(self.repo, branch):
            git(self.repo, ["branch", "-D", branch])

    def merge_to_target(self, task_id: str, target_branch: str, *, message: str) -> str:
        branch = self.task_branch(task_id)
        if not branch_exists(self.repo, target_branch):
            raise GitError(f"Target branch {target_branch!r} does not exist")
        if not branch_exists(self.repo, branch):
            raise GitError(f"Task branch {branch!r} does not exist")
        # Safety: don't disrupt a dirty working tree. Ignore untracked files (e.g. .code_assist/)
        # and only block if there are tracked/staged changes.
        for diff_cmd in (["git", "diff", "--quiet"], ["git", "diff", "--cached", "--quiet"]):
            proc = subprocess.run(diff_cmd, cwd=str(self.repo), capture_output=True, text=True)
            if proc.returncode == 0:
                continue
            if proc.returncode == 1:
                raise GitError("Refusing to promote: repo has tracked/staged modifications")
            raise GitError(f"{' '.join(diff_cmd)} failed (code {proc.returncode})\nSTDERR:\n{proc.stderr}")
        prev = current_branch(self.repo)
        try:
            git(self.repo, ["checkout", target_branch])
            git(self.repo, ["merge", "--no-ff", branch, "-m", message])
            return git(self.repo, ["rev-parse", "HEAD"])
        finally:
            # Restore previous branch to reduce surprise for users running locally.
            try:
                git(self.repo, ["checkout", prev])
            except Exception:
                pass


