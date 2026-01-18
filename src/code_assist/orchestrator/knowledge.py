from __future__ import annotations

import json
import math
import sqlite3
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, Iterator

from code_assist.orchestrator.models import utc_now
from code_assist.retrieval.tokenize import token_counts


INDEX_SCHEMA_VERSION = 1
MEMORY_SCHEMA_VERSION = 1


class SQLiteKnowledgeStore:
    """
    SQLite-backed retrieval + memory storage.

    Stored in the same per-repo db as the event log (.code_assist/db.sqlite3).
    """

    def __init__(self, db_path: Path):
        self.db_path = db_path

    @contextmanager
    def _conn(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(str(self.db_path))
        try:
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute("PRAGMA foreign_keys=ON;")
            yield conn
            conn.commit()
        finally:
            conn.close()

    def ensure_schema(self) -> None:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        with self._conn() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS repo_index_meta (
                  key TEXT PRIMARY KEY,
                  value TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS repo_index_files (
                  path TEXT PRIMARY KEY,
                  mtime_ns INTEGER NOT NULL,
                  size INTEGER NOT NULL,
                  sha256 TEXT NOT NULL,
                  updated_at TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS repo_index_chunks (
                  chunk_id TEXT PRIMARY KEY,
                  path TEXT NOT NULL,
                  start_line INTEGER NOT NULL,
                  end_line INTEGER NOT NULL,
                  text TEXT NOT NULL,
                  token_counts_json TEXT NOT NULL,
                  terms_json TEXT NOT NULL,
                  updated_at TEXT NOT NULL
                )
                """
            )
            conn.execute("CREATE INDEX IF NOT EXISTS idx_repo_chunks_path ON repo_index_chunks(path)")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS repo_index_terms (
                  term TEXT PRIMARY KEY,
                  df INTEGER NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS repo_index_chunk_terms (
                  term TEXT NOT NULL,
                  chunk_id TEXT NOT NULL,
                  PRIMARY KEY (term, chunk_id)
                )
                """
            )
            conn.execute("CREATE INDEX IF NOT EXISTS idx_chunk_terms_term ON repo_index_chunk_terms(term)")

            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS episodic_memory (
                  id INTEGER PRIMARY KEY AUTOINCREMENT,
                  task_type TEXT NOT NULL,
                  objective TEXT NOT NULL,
                  failure_text TEXT NOT NULL,
                  failure_tokens_json TEXT NOT NULL,
                  fix_summary TEXT NOT NULL,
                  patch_text TEXT NOT NULL,
                  files_changed_json TEXT NOT NULL,
                  agent_name TEXT,
                  agent_kernel_version TEXT,
                  created_at TEXT NOT NULL
                )
                """
            )
            conn.execute("CREATE INDEX IF NOT EXISTS idx_epi_task_type ON episodic_memory(task_type)")

            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS proposal_runs (
                  task_id TEXT NOT NULL,
                  proposal_key TEXT NOT NULL,
                  agent_name TEXT,
                  agent_kernel_version TEXT,
                  prompt_hash TEXT,
                  context_pack_path TEXT,
                  created_at TEXT NOT NULL,
                  PRIMARY KEY (task_id, proposal_key)
                )
                """
            )

            # Meta defaults (idempotent).
            conn.execute(
                "INSERT OR IGNORE INTO repo_index_meta (key, value) VALUES (?, ?)",
                ("index_schema_version", str(INDEX_SCHEMA_VERSION)),
            )
            conn.execute(
                "INSERT OR IGNORE INTO repo_index_meta (key, value) VALUES (?, ?)",
                ("memory_schema_version", str(MEMORY_SCHEMA_VERSION)),
            )

    # ---------- Proposal run metadata ----------

    def record_proposal_run(
        self,
        *,
        task_id: str,
        proposal_key: str,
        agent_name: str | None,
        agent_kernel_version: str | None,
        prompt_hash: str | None,
        context_pack_path: str | None,
    ) -> None:
        with self._conn() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO proposal_runs
                  (task_id, proposal_key, agent_name, agent_kernel_version, prompt_hash, context_pack_path, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (task_id, proposal_key, agent_name, agent_kernel_version, prompt_hash, context_pack_path, utc_now().isoformat()),
            )

    # ---------- Episodic memory ----------

    def add_episodic_memory(
        self,
        *,
        task_type: str,
        objective: str,
        failure_text: str,
        fix_summary: str,
        patch_text: str,
        files_changed: list[str],
        agent_name: str | None,
        agent_kernel_version: str | None,
    ) -> None:
        ftoks = token_counts(failure_text or "", max_terms=256)
        with self._conn() as conn:
            conn.execute(
                """
                INSERT INTO episodic_memory
                  (task_type, objective, failure_text, failure_tokens_json, fix_summary, patch_text, files_changed_json,
                   agent_name, agent_kernel_version, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    task_type,
                    objective,
                    failure_text,
                    json.dumps(ftoks, separators=(",", ":"), ensure_ascii=False),
                    fix_summary,
                    patch_text,
                    json.dumps(files_changed, separators=(",", ":"), ensure_ascii=False),
                    agent_name,
                    agent_kernel_version,
                    utc_now().isoformat(),
                ),
            )

    def retrieve_episodic_memory(
        self,
        *,
        task_type: str,
        query_text: str,
        limit: int = 3,
    ) -> list[dict[str, Any]]:
        """
        Small-N retrieval; scans only matching task_type rows.
        """
        qtoks = token_counts(query_text or "", max_terms=128)
        if not qtoks:
            return []
        with self._conn() as conn:
            rows = conn.execute(
                """
                SELECT id, objective, failure_text, failure_tokens_json, fix_summary, patch_text, files_changed_json,
                       agent_name, agent_kernel_version, created_at
                FROM episodic_memory
                WHERE task_type=?
                ORDER BY id DESC
                LIMIT 500
                """,
                (task_type,),
            ).fetchall()
        if not rows:
            return []

        # Compute IDF over this slice (good enough; deterministic).
        df: dict[str, int] = {}
        mem_tokens: list[dict[str, int]] = []
        for r in rows:
            toks = json.loads(r[3]) if r[3] else {}
            mem_tokens.append(toks)
            for term in toks.keys():
                df[term] = df.get(term, 0) + 1
        n = len(rows)

        def idf(term: str) -> float:
            return math.log((n + 1) / (df.get(term, 0) + 1)) + 1.0

        scored: list[tuple[float, int]] = []
        for i, toks in enumerate(mem_tokens):
            s = 0.0
            for term, qv in qtoks.items():
                tv = toks.get(term)
                if not tv:
                    continue
                s += float(qv) * float(tv) * idf(term)
            if s > 0:
                scored.append((s, i))
        scored.sort(key=lambda x: (-x[0], x[1]))
        out: list[dict[str, Any]] = []
        for score, i in scored[: max(0, limit)]:
            r = rows[i]
            out.append(
                {
                    "score": score,
                    "objective": r[1],
                    "failure_text": r[2][:4000],
                    "fix_summary": r[4],
                    "patch_text": r[5][:12000],
                    "files_changed": json.loads(r[6]) if r[6] else [],
                    "agent_name": r[7],
                    "agent_kernel_version": r[8],
                    "created_at": r[9],
                }
            )
        return out

    # ---------- Repo index: helpers used by indexer/retriever ----------

    def get_index_term_df(self, terms: list[str]) -> dict[str, int]:
        if not terms:
            return {}
        with self._conn() as conn:
            q = f"SELECT term, df FROM repo_index_terms WHERE term IN ({','.join(['?'] * len(terms))})"
            rows = conn.execute(q, tuple(terms)).fetchall()
        return {str(t): int(df) for t, df in rows}

    def get_chunk_count(self) -> int:
        with self._conn() as conn:
            row = conn.execute("SELECT COUNT(1) FROM repo_index_chunks").fetchone()
        return int(row[0] or 0)

    def candidate_chunks_for_terms(self, terms: list[str], *, limit: int = 2000) -> list[str]:
        if not terms:
            return []
        with self._conn() as conn:
            q = f"""
                SELECT DISTINCT chunk_id
                FROM repo_index_chunk_terms
                WHERE term IN ({','.join(['?'] * len(terms))})
                LIMIT ?
            """
            rows = conn.execute(q, (*terms, int(limit))).fetchall()
        return [str(r[0]) for r in rows]

    def fetch_chunks(self, chunk_ids: list[str]) -> list[dict[str, Any]]:
        if not chunk_ids:
            return []
        with self._conn() as conn:
            q = f"""
                SELECT chunk_id, path, start_line, end_line, text, token_counts_json
                FROM repo_index_chunks
                WHERE chunk_id IN ({','.join(['?'] * len(chunk_ids))})
            """
            rows = conn.execute(q, tuple(chunk_ids)).fetchall()
        out: list[dict[str, Any]] = []
        for cid, path, s, e, text, tok_json in rows:
            out.append(
                {
                    "chunk_id": str(cid),
                    "path": str(path),
                    "start_line": int(s),
                    "end_line": int(e),
                    "text": str(text),
                    "token_counts": json.loads(tok_json) if tok_json else {},
                }
            )
        return out

    def list_indexed_files(self) -> dict[str, tuple[int, int, str]]:
        with self._conn() as conn:
            rows = conn.execute("SELECT path, mtime_ns, size, sha256 FROM repo_index_files").fetchall()
        return {str(p): (int(m), int(sz), str(h)) for p, m, sz, h in rows}

    def load_chunks_for_path(self, path: str) -> list[tuple[str, list[str]]]:
        with self._conn() as conn:
            rows = conn.execute("SELECT chunk_id, terms_json FROM repo_index_chunks WHERE path=?", (path,)).fetchall()
        out: list[tuple[str, list[str]]] = []
        for cid, terms_json in rows:
            out.append((str(cid), list(json.loads(terms_json) if terms_json else [])))
        return out

    def delete_chunks_for_path(self, path: str) -> None:
        with self._conn() as conn:
            # Delete chunk->term mappings first (best-effort).
            cids = [r[0] for r in conn.execute("SELECT chunk_id FROM repo_index_chunks WHERE path=?", (path,)).fetchall()]
            if cids:
                q = f"DELETE FROM repo_index_chunk_terms WHERE chunk_id IN ({','.join(['?'] * len(cids))})"
                conn.execute(q, tuple(cids))
            conn.execute("DELETE FROM repo_index_chunks WHERE path=?", (path,))

    def upsert_file(self, *, path: str, mtime_ns: int, size: int, sha256: str) -> None:
        with self._conn() as conn:
            conn.execute(
                """
                INSERT INTO repo_index_files (path, mtime_ns, size, sha256, updated_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(path) DO UPDATE SET
                  mtime_ns=excluded.mtime_ns,
                  size=excluded.size,
                  sha256=excluded.sha256,
                  updated_at=excluded.updated_at
                """,
                (path, int(mtime_ns), int(size), sha256, utc_now().isoformat()),
            )

    def delete_file(self, path: str) -> None:
        with self._conn() as conn:
            conn.execute("DELETE FROM repo_index_files WHERE path=?", (path,))

    def add_chunk(
        self,
        *,
        chunk_id: str,
        path: str,
        start_line: int,
        end_line: int,
        text: str,
        token_counts_dict: dict[str, int],
        terms: list[str],
    ) -> None:
        now = utc_now().isoformat()
        with self._conn() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO repo_index_chunks
                  (chunk_id, path, start_line, end_line, text, token_counts_json, terms_json, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    chunk_id,
                    path,
                    int(start_line),
                    int(end_line),
                    text,
                    json.dumps(token_counts_dict, separators=(",", ":"), ensure_ascii=False),
                    json.dumps(terms, separators=(",", ":"), ensure_ascii=False),
                    now,
                ),
            )
            if terms:
                conn.executemany(
                    "INSERT OR IGNORE INTO repo_index_chunk_terms (term, chunk_id) VALUES (?, ?)",
                    [(t, chunk_id) for t in terms],
                )

    def bump_terms_df(self, *, terms: list[str], delta: int) -> None:
        if not terms or delta == 0:
            return
        with self._conn() as conn:
            for t in terms:
                row = conn.execute("SELECT df FROM repo_index_terms WHERE term=?", (t,)).fetchone()
                if row is None:
                    if delta > 0:
                        conn.execute("INSERT INTO repo_index_terms (term, df) VALUES (?, ?)", (t, int(delta)))
                    continue
                new_df = int(row[0]) + int(delta)
                if new_df <= 0:
                    conn.execute("DELETE FROM repo_index_terms WHERE term=?", (t,))
                else:
                    conn.execute("UPDATE repo_index_terms SET df=? WHERE term=?", (int(new_df), t))


