from __future__ import annotations

import math
from pathlib import PurePosixPath
from dataclasses import dataclass
from typing import Any

from code_assist.orchestrator.knowledge import SQLiteKnowledgeStore
from code_assist.retrieval.tokenize import token_counts


@dataclass(frozen=True)
class RetrievalHit:
    path: str
    start_line: int
    end_line: int
    score: float
    excerpt: str


class RepoRetriever:
    def __init__(self, *, store: SQLiteKnowledgeStore):
        self.store = store

    def _matches_any_glob(self, path: str, globs: list[str]) -> bool:
        """
        Match git-tracked, POSIX-style relative paths against glob patterns.

        Uses PurePosixPath.match() so patterns like `docs/spec/**/*.md` match both:
        - docs/spec/math.md
        - docs/spec/v1/math.md
        """
        p = PurePosixPath(path)
        for g in globs:
            gg = (g or "").strip()
            if not gg:
                continue
            try:
                if p.match(gg):
                    return True
            except Exception:
                continue
        return False

    def search(
        self,
        *,
        query_text: str,
        top_k: int = 8,
        path_allow_globs: list[str] | None = None,
    ) -> list[RetrievalHit]:
        qtoks = token_counts(query_text or "", max_terms=64)
        if not qtoks:
            return []
        terms = list(qtoks.keys())
        df = self.store.get_index_term_df(terms)
        n_chunks = self.store.get_chunk_count()
        if n_chunks <= 0:
            return []

        def idf(term: str) -> float:
            return math.log((n_chunks + 1) / (df.get(term, 0) + 1)) + 1.0

        candidate_ids = self.store.candidate_chunks_for_terms(terms, limit=2500)
        chunks = self.store.fetch_chunks(candidate_ids)
        scored: list[tuple[float, dict[str, Any]]] = []
        for ch in chunks:
            if path_allow_globs:
                p = str(ch.get("path") or "")
                if not self._matches_any_glob(p, path_allow_globs):
                    continue
            ctoks = ch.get("token_counts") or {}
            s = 0.0
            for t, qv in qtoks.items():
                tv = ctoks.get(t)
                if not tv:
                    continue
                s += float(qv) * float(tv) * idf(t)
            if s > 0:
                scored.append((s, ch))
        scored.sort(key=lambda x: (-x[0], x[1]["path"], x[1]["start_line"]))

        out: list[RetrievalHit] = []
        seen: set[tuple[str, int, int]] = set()
        for score, ch in scored:
            key = (ch["path"], int(ch["start_line"]), int(ch["end_line"]))
            if key in seen:
                continue
            seen.add(key)
            excerpt = ch["text"]
            if len(excerpt) > 8000:
                excerpt = excerpt[:8000] + "\n... (truncated)\n"
            out.append(
                RetrievalHit(
                    path=ch["path"],
                    start_line=int(ch["start_line"]),
                    end_line=int(ch["end_line"]),
                    score=float(score),
                    excerpt=excerpt,
                )
            )
            if len(out) >= max(0, top_k):
                break
        return out


