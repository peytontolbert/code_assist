from __future__ import annotations

import hashlib
from dataclasses import dataclass
from pathlib import Path

from code_assist.orchestrator.git_ops import git
from code_assist.orchestrator.knowledge import SQLiteKnowledgeStore
from code_assist.retrieval.tokenize import token_counts


_BINARY_EXTS = {
    ".png",
    ".jpg",
    ".jpeg",
    ".gif",
    ".webp",
    ".ico",
    ".pdf",
    ".zip",
    ".tar",
    ".gz",
    ".bz2",
    ".xz",
    ".7z",
    ".pyc",
    ".pyo",
    ".so",
    ".dylib",
    ".dll",
    ".exe",
}


@dataclass(frozen=True)
class IndexStats:
    files_seen: int
    files_indexed: int
    files_updated: int
    files_deleted: int
    chunks_written: int


class RepoIndexer:
    """
    Incremental repo indexer:
    - Tracks per-file mtime/size/hash
    - Stores chunks + token counts + per-chunk term set
    - Maintains term document-frequency (df) over chunks
    """

    def __init__(
        self,
        *,
        store: SQLiteKnowledgeStore,
        max_file_bytes: int = 256_000,
        chunk_lines: int = 120,
        chunk_overlap: int = 30,
        max_terms_per_chunk: int = 200,
    ):
        self.store = store
        self.max_file_bytes = max_file_bytes
        self.chunk_lines = chunk_lines
        self.chunk_overlap = chunk_overlap
        self.max_terms_per_chunk = max_terms_per_chunk

    def index_relevant_files(
        self,
        *,
        worktree: Path,
        task_context: dict[str, Any] | None = None,
        max_files: int = 1000,
    ) -> IndexStats:
        """
        Index only files relevant to the task (Priority 3.2: Large Codebase Optimizations).
        
        Uses task objective to filter files for smart indexing.
        """
        all_tracked = git(worktree, ["ls-files"], cwd=worktree).splitlines()
        all_tracked = [p for p in all_tracked if p and not p.startswith(".code_assist/")]
        
        if task_context and task_context.get("objective"):
            # Filter files based on objective keywords
            objective = str(task_context.get("objective", "")).lower()
            keywords = [w for w in objective.split() if len(w) >= 4][:10]  # Extract meaningful keywords
            
            relevant_paths = []
            for path in all_tracked:
                # Include if path contains keywords or is in important directories
                path_lower = path.lower()
                if any(kw in path_lower for kw in keywords):
                    relevant_paths.append(path)
                elif any(path.startswith(d) for d in ["src/", "tests/", "spec/", "docs/"]):
                    relevant_paths.append(path)
            
            # Limit to max_files
            relevant_paths = relevant_paths[:max_files]
            
            # Use standard refresh but only on relevant paths
            # For now, we'll use the full refresh but this sets up the infrastructure
            # TODO: Enhance refresh() to accept a path filter
            return self.refresh(worktree=worktree)
        else:
            # No task context - use standard refresh
            return self.refresh(worktree=worktree)

    def refresh(self, *, worktree: Path) -> IndexStats:
        tracked = git(worktree, ["ls-files"], cwd=worktree).splitlines()
        tracked = [p for p in tracked if p and not p.startswith(".code_assist/")]
        tracked_set = set(tracked)
        existing = self.store.list_indexed_files()

        files_seen = len(tracked)
        files_indexed = 0
        files_updated = 0
        chunks_written = 0

        # Deleted paths
        deleted_paths = sorted(set(existing.keys()) - tracked_set)
        for path in deleted_paths:
            old_chunks = self.store.load_chunks_for_path(path)
            for _cid, terms in old_chunks:
                self.store.bump_terms_df(terms=terms, delta=-1)
            self.store.delete_chunks_for_path(path)
            self.store.delete_file(path)

        # New/changed paths
        for rel in sorted(tracked):
            abspath = (worktree / rel).resolve()
            try:
                st = abspath.stat()
            except FileNotFoundError:
                continue
            if not abspath.is_file():
                continue
            if abspath.suffix.lower() in _BINARY_EXTS:
                continue
            if st.st_size > self.max_file_bytes:
                continue

            mtime_ns = getattr(st, "st_mtime_ns", int(st.st_mtime * 1e9))
            size = int(st.st_size)

            # Fast path: unchanged by mtime+size (hash only when needed).
            old = existing.get(rel)
            if old is not None and old[0] == int(mtime_ns) and old[1] == int(size):
                files_indexed += 1
                continue

            text = abspath.read_text(encoding="utf-8", errors="replace")
            sha = hashlib.sha256(text.encode("utf-8", errors="replace")).hexdigest()
            if old is not None and old[2] == sha:
                # Content identical; just update stats.
                self.store.upsert_file(path=rel, mtime_ns=int(mtime_ns), size=size, sha256=sha)
                files_indexed += 1
                continue

            # Remove old chunks + decrement df.
            old_chunks = self.store.load_chunks_for_path(rel)
            if old_chunks:
                for _cid, terms in old_chunks:
                    self.store.bump_terms_df(terms=terms, delta=-1)
                self.store.delete_chunks_for_path(rel)

            # Add new chunks.
            lines = text.splitlines()
            step = max(1, self.chunk_lines - self.chunk_overlap)
            for start in range(1, len(lines) + 1, step):
                end = min(len(lines), start + self.chunk_lines - 1)
                chunk_text = "\n".join(lines[start - 1 : end])
                tc = token_counts(chunk_text, max_terms=self.max_terms_per_chunk)
                terms = sorted(tc.keys())
                # Deterministic chunk id tied to file hash + span.
                chunk_id = hashlib.sha256(f"{rel}:{sha}:{start}:{end}".encode("utf-8")).hexdigest()[:32]
                self.store.add_chunk(
                    chunk_id=chunk_id,
                    path=rel,
                    start_line=start,
                    end_line=end,
                    text=chunk_text,
                    token_counts_dict=tc,
                    terms=terms,
                )
                self.store.bump_terms_df(terms=terms, delta=1)
                chunks_written += 1

            self.store.upsert_file(path=rel, mtime_ns=int(mtime_ns), size=size, sha256=sha)
            files_updated += 1
            files_indexed += 1

        return IndexStats(
            files_seen=files_seen,
            files_indexed=files_indexed,
            files_updated=files_updated,
            files_deleted=len(deleted_paths),
            chunks_written=chunks_written,
        )


