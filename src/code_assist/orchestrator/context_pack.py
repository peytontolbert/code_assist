from __future__ import annotations

import json
import re
import shutil
import subprocess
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
        snippets: list[dict[str, Any]] = []
        failure_log_tails: list[dict[str, Any]] = []
        if worktree is not None:
            try:
                head = git(worktree, ["rev-parse", "HEAD"], cwd=worktree)
                diff = git(worktree, ["diff", "--stat"], cwd=worktree)
                diff_full = git(worktree, ["diff"], cwd=worktree)
                if len(diff_full) > 50_000:
                    diff_full = diff_full[:50_000] + "\n... (truncated)\n"
                worktree_meta = {
                    "path": str(worktree),
                    "head": head,
                    "diff_stat": diff,
                    "diff": diff_full,
                }
            except Exception:
                worktree_meta = {"path": str(worktree)}

        # Extract useful excerpts from the failure bundle.
        primary_error = None
        log_refs: list[str] = []
        if failure_bundle is not None:
            verdict = failure_bundle.get("verdict") if isinstance(failure_bundle, dict) else None
            if isinstance(verdict, dict):
                primary_error = verdict.get("primary_error")
                log_refs = list(verdict.get("log_refs") or [])

        def tail_text(p: Path, limit_chars: int = 8000) -> str:
            try:
                txt = p.read_text(encoding="utf-8", errors="replace")
            except Exception:
                return ""
            if len(txt) <= limit_chars:
                return txt
            return txt[-limit_chars:]

        for ref in log_refs[:5]:
            p = Path(ref)
            if p.exists():
                failure_log_tails.append({"path": str(p), "tail": tail_text(p)})

        def rg_search(pattern: str) -> list[dict[str, Any]]:
            if worktree is None:
                return []
            if shutil.which("rg") is None:
                return []
            # Keep it deterministic and small.
            proc = subprocess.run(
                ["rg", "-n", "--no-heading", "--max-count", "50", pattern, "."],
                cwd=str(worktree),
                capture_output=True,
                text=True,
                timeout=8,
            )
            if proc.returncode not in (0, 1):  # 1 = no matches
                return []
            hits: list[dict[str, Any]] = []
            for line in proc.stdout.splitlines()[:50]:
                # path:line:content
                parts = line.split(":", 2)
                if len(parts) != 3:
                    continue
                hits.append({"path": parts[0], "line": int(parts[1]), "text": parts[2]})
            return hits

        rg_queries: list[dict[str, Any]] = []
        if isinstance(primary_error, str) and primary_error.strip():
            # Try the exception type or assertion line as a query.
            first_line = primary_error.strip().splitlines()[0][:200]
            rg_queries.append({"pattern": first_line, "hits": rg_search(first_line)})
            # Also search for "E   ..." pytest lines if present.
            m = re.search(r"^E\\s+(.+)$", primary_error, flags=re.MULTILINE)
            if m:
                pat = m.group(1)[:200]
                rg_queries.append({"pattern": pat, "hits": rg_search(pat)})

        # Attempt to extract file:line references from primary_error and embed snippets.
        if worktree is not None and isinstance(primary_error, str):
            # Patterns: "path.py:123:" and 'File "path.py", line 123'
            fl_pairs: set[tuple[str, int]] = set()
            for m in re.finditer(r"([A-Za-z0-9_./-]+\.py):(\d+)", primary_error):
                fl_pairs.add((m.group(1), int(m.group(2))))
            for m in re.finditer(r'File "([^"]+\.py)", line (\d+)', primary_error):
                fl_pairs.add((m.group(1), int(m.group(2))))

            for file_path, line in sorted(fl_pairs)[:8]:
                rel = file_path
                # Normalize common pytest prefixes like worktree absolute paths.
                try:
                    rel_path = Path(rel)
                    if rel_path.is_absolute():
                        try:
                            rel = str(rel_path.relative_to(worktree))
                        except Exception:
                            rel = rel_path.name
                except Exception:
                    pass
                candidate = (worktree / rel).resolve()
                if not candidate.exists() or not candidate.is_file():
                    continue
                lines = candidate.read_text(encoding="utf-8", errors="replace").splitlines()
                start = max(1, line - 20)
                end = min(len(lines), line + 20)
                excerpt = "\n".join(f"{i+1}: {lines[i]}" for i in range(start - 1, end))
                snippets.append(
                    {
                        "path": rel,
                        "start_line": start,
                        "end_line": end,
                        "focus_line": line,
                        "excerpt": excerpt,
                    }
                )

        pack = {
            "task": task.model_dump(mode="json"),
            "verify_profile": verify_profile,
            "verify_profile_json": profile_json,
            "repo_map": repo_map,
            "worktree": worktree_meta,
            "failure_bundle": failure_bundle,
            "failure_log_tails": failure_log_tails,
            "snippets": snippets,
            "rg_queries": rg_queries,
        }

        out_path = self.artifacts_dir / task.task_id / "context_pack.json"
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(pack, indent=2), encoding="utf-8")
        return out_path


