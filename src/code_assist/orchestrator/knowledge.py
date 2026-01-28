from __future__ import annotations

import json
import math
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

from code_assist.orchestrator.models import utc_now
from code_assist.retrieval.tokenize import token_counts


INDEX_SCHEMA_VERSION = 1
MEMORY_SCHEMA_VERSION = 1
SKILL_SCHEMA_VERSION = 2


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
                CREATE TABLE IF NOT EXISTS skill_artifacts (
                  id TEXT PRIMARY KEY,
                  task_type TEXT NOT NULL,
                  objective TEXT NOT NULL,
                  failure_text TEXT NOT NULL,
                  query_tokens_json TEXT NOT NULL,
                  patch_text TEXT NOT NULL,
                  verifier_profile TEXT,
                  verifier_summary_json TEXT NOT NULL,
                  contract_json TEXT NOT NULL,
                  preconditions_json TEXT NOT NULL,
                  replay_json TEXT NOT NULL,
                  template_json TEXT NOT NULL,
                  regression_json TEXT NOT NULL,
                  proof_json TEXT NOT NULL,
                  created_at TEXT NOT NULL
                )
                """
            )
            conn.execute("CREATE INDEX IF NOT EXISTS idx_skill_task_type ON skill_artifacts(task_type)")

            # Skill transfer verification runs (explicit transfer gates).
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS skill_transfer_runs (
                  id INTEGER PRIMARY KEY AUTOINCREMENT,
                  skill_id TEXT NOT NULL,
                  repo_head TEXT,
                  repo_dirty INTEGER NOT NULL,
                  lockfile_hashes_json TEXT NOT NULL,
                  verify_profile TEXT,
                  verdict_status TEXT NOT NULL,
                  failed_gates_json TEXT NOT NULL,
                  primary_error TEXT,
                  envcapsule_path TEXT,
                  replay_path TEXT,
                  created_at TEXT NOT NULL
                )
                """
            )
            conn.execute("CREATE INDEX IF NOT EXISTS idx_skill_transfer_skill_id ON skill_transfer_runs(skill_id)")

            # Transfer groups (matrix runs): one logical transfer can have multiple profile runs.
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS skill_transfer_groups (
                  group_id TEXT PRIMARY KEY,
                  skill_id TEXT NOT NULL,
                  profiles_json TEXT NOT NULL,
                  overall_status TEXT NOT NULL,
                  created_at TEXT NOT NULL
                )
                """
            )
            conn.execute("CREATE INDEX IF NOT EXISTS idx_skill_transfer_groups_skill_id ON skill_transfer_groups(skill_id)")

            # Best-effort schema evolution for older DBs: add columns if missing.
            # (SQLite has no IF NOT EXISTS for ALTER COLUMN; we introspect and then ALTER.)
            try:
                cols = [str(r[1]) for r in conn.execute("PRAGMA table_info(skill_transfer_runs)").fetchall()]
                def _add(col: str, decl: str) -> None:
                    if col not in cols:
                        conn.execute(f"ALTER TABLE skill_transfer_runs ADD COLUMN {decl}")
                        cols.append(col)
                _add("group_id", "group_id TEXT")
                _add("label", "label TEXT")
                _add("transfer_task_id", "transfer_task_id TEXT")
                _add("run_key", "run_key TEXT")
            except Exception:
                pass

            # Best-effort schema evolution for skill_artifacts as well.
            try:
                cols2 = [str(r[1]) for r in conn.execute("PRAGMA table_info(skill_artifacts)").fetchall()]
                def _add2(col: str, decl: str) -> None:
                    if col not in cols2:
                        conn.execute(f"ALTER TABLE skill_artifacts ADD COLUMN {decl}")
                        cols2.append(col)
                # Defaults keep existing rows readable even if code assumes dict JSON.
                _add2("template_json", "template_json TEXT NOT NULL DEFAULT '{}'")
                _add2("regression_json", "regression_json TEXT NOT NULL DEFAULT '{}'")
                _add2("proof_json", "proof_json TEXT NOT NULL DEFAULT '{}'")
            except Exception:
                pass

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

            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS repo_world_model (
                  key TEXT PRIMARY KEY,
                  value_json TEXT NOT NULL,
                  updated_at TEXT NOT NULL
                )
                """
            )

            # ---------- Meta learning / CAAM L3 ----------
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS playbooks (
                  playbook_id TEXT PRIMARY KEY,
                  task_type TEXT NOT NULL,
                  failure_sig TEXT NOT NULL,
                  failure_pattern_json TEXT NOT NULL,
                  repair_sequence_json TEXT NOT NULL,
                  success_count INTEGER NOT NULL,
                  failure_count INTEGER NOT NULL,
                  avg_duration_ms REAL,
                  created_at TEXT NOT NULL,
                  updated_at TEXT NOT NULL
                )
                """
            )
            conn.execute("CREATE INDEX IF NOT EXISTS idx_playbooks_task_type ON playbooks(task_type)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_playbooks_failure_sig ON playbooks(failure_sig)")

            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS playbook_applications (
                  id INTEGER PRIMARY KEY AUTOINCREMENT,
                  playbook_id TEXT NOT NULL,
                  task_id TEXT NOT NULL,
                  matched_failure_sig TEXT NOT NULL,
                  outcome TEXT NOT NULL,
                  created_at TEXT NOT NULL
                )
                """
            )
            conn.execute("CREATE INDEX IF NOT EXISTS idx_playbook_apps_playbook ON playbook_applications(playbook_id)")

            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS discovery_meta (
                  task_id TEXT NOT NULL,
                  node_id TEXT,
                  c REAL NOT NULL,
                  total_expansions INTEGER NOT NULL,
                  updated_at TEXT NOT NULL,
                  PRIMARY KEY (task_id, node_id)
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS discovery_states (
                  task_id TEXT NOT NULL,
                  node_id TEXT,
                  proposal_key TEXT NOT NULL,
                  max_reward REAL NOT NULL,
                  visits INTEGER NOT NULL,
                  last_reward REAL NOT NULL,
                  updated_at TEXT NOT NULL,
                  PRIMARY KEY (task_id, node_id, proposal_key)
                )
                """
            )
            conn.execute("CREATE INDEX IF NOT EXISTS idx_discovery_states_task ON discovery_states(task_id)")

            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS gate_pass_probabilities (
                  task_type TEXT NOT NULL,
                  gate_name TEXT NOT NULL,
                  pass_count INTEGER NOT NULL,
                  fail_count INTEGER NOT NULL,
                  skip_count INTEGER NOT NULL,
                  updated_at TEXT NOT NULL,
                  PRIMARY KEY (task_type, gate_name)
                )
                """
            )
            conn.execute("CREATE INDEX IF NOT EXISTS idx_gate_probs_task_type ON gate_pass_probabilities(task_type)")

            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS meta_feedback (
                  id INTEGER PRIMARY KEY AUTOINCREMENT,
                  task_id TEXT NOT NULL,
                  kind TEXT NOT NULL,
                  predicted_value REAL,
                  actual_value REAL,
                  context_json TEXT NOT NULL,
                  created_at TEXT NOT NULL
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
            conn.execute(
                "INSERT OR IGNORE INTO repo_index_meta (key, value) VALUES (?, ?)",
                ("skill_schema_version", str(SKILL_SCHEMA_VERSION)),
            )

    # ---------- World model ----------

    def set_world_model(self, *, value: dict[str, Any], key: str = "latest") -> None:
        with self._conn() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO repo_world_model (key, value_json, updated_at)
                VALUES (?, ?, ?)
                """,
                (str(key), json.dumps(value, separators=(",", ":"), ensure_ascii=False), utc_now().isoformat()),
            )

    def get_world_model(self, *, key: str = "latest") -> dict[str, Any] | None:
        with self._conn() as conn:
            row = conn.execute("SELECT value_json FROM repo_world_model WHERE key=?", (str(key),)).fetchone()
        if not row:
            return None
        try:
            obj = json.loads(row[0])
        except Exception:
            return None
        return obj if isinstance(obj, dict) else None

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

    # ---------- Skill artifacts ----------

    def add_skill_artifact(
        self,
        *,
        skill_id: str,
        task_type: str,
        objective: str,
        failure_text: str,
        patch_text: str,
        verifier_profile: str | None,
        verifier_summary: dict[str, Any],
        contract: dict[str, Any],
        preconditions: dict[str, Any],
        replay: dict[str, Any],
        template: dict[str, Any] | None = None,
        regression: dict[str, Any] | None = None,
        proof: dict[str, Any] | None = None,
    ) -> None:
        """
        Store a "proof-carrying" skill artifact.
        """
        # Query tokens are used for retrieval (objective + failure text is a good proxy).
        q = "\n".join([objective or "", failure_text or ""]).strip()
        qtoks = token_counts(q, max_terms=256)
        with self._conn() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO skill_artifacts
                  (id, task_type, objective, failure_text, query_tokens_json, patch_text,
                   verifier_profile, verifier_summary_json, contract_json, preconditions_json, replay_json,
                   template_json, regression_json, proof_json, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    str(skill_id),
                    str(task_type),
                    str(objective or ""),
                    str(failure_text or ""),
                    json.dumps(qtoks, separators=(",", ":"), ensure_ascii=False),
                    str(patch_text or ""),
                    (str(verifier_profile) if verifier_profile else None),
                    json.dumps(verifier_summary or {}, separators=(",", ":"), ensure_ascii=False),
                    json.dumps(contract or {}, separators=(",", ":"), ensure_ascii=False),
                    json.dumps(preconditions or {}, separators=(",", ":"), ensure_ascii=False),
                    json.dumps(replay or {}, separators=(",", ":"), ensure_ascii=False),
                    json.dumps(template or {}, separators=(",", ":"), ensure_ascii=False),
                    json.dumps(regression or {}, separators=(",", ":"), ensure_ascii=False),
                    json.dumps(proof or {}, separators=(",", ":"), ensure_ascii=False),
                    utc_now().isoformat(),
                ),
            )

    def retrieve_skill_artifacts(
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
                SELECT id, objective, failure_text, query_tokens_json, patch_text, verifier_profile,
                       verifier_summary_json, contract_json, preconditions_json, replay_json,
                       template_json, regression_json, proof_json, created_at
                FROM skill_artifacts
                WHERE task_type=?
                ORDER BY created_at DESC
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
            try:
                toks = json.loads(r[3]) if r[3] else {}
            except Exception:
                toks = {}
            if not isinstance(toks, dict):
                toks = {}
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
                    "score": float(score),
                    "skill_id": r[0],
                    "objective": r[1],
                    "failure_text": (r[2] or "")[:4000],
                    "patch_text": (r[4] or "")[:12000],
                    "verifier_profile": r[5],
                    "verifier_summary": json.loads(r[6]) if r[6] else {},
                    "contract": json.loads(r[7]) if r[7] else {},
                    "preconditions": json.loads(r[8]) if r[8] else {},
                    "replay": json.loads(r[9]) if r[9] else {},
                    "template": json.loads(r[10]) if r[10] else {},
                    "regression": json.loads(r[11]) if r[11] else {},
                    "proof": json.loads(r[12]) if r[12] else {},
                    "created_at": r[13],
                }
            )
        return out

    def get_skill_artifact(self, *, skill_id: str) -> dict[str, Any] | None:
        with self._conn() as conn:
            row = conn.execute(
                """
                SELECT id, task_type, objective, failure_text, patch_text, verifier_profile,
                       verifier_summary_json, contract_json, preconditions_json, replay_json,
                       template_json, regression_json, proof_json, created_at
                FROM skill_artifacts
                WHERE id=?
                """,
                (str(skill_id),),
            ).fetchone()
        if not row:
            return None
        try:
            return {
                "skill_id": row[0],
                "task_type": row[1],
                "objective": row[2],
                "failure_text": row[3],
                "patch_text": row[4],
                "verifier_profile": row[5],
                "verifier_summary": json.loads(row[6]) if row[6] else {},
                "contract": json.loads(row[7]) if row[7] else {},
                "preconditions": json.loads(row[8]) if row[8] else {},
                "replay": json.loads(row[9]) if row[9] else {},
                "template": json.loads(row[10]) if row[10] else {},
                "regression": json.loads(row[11]) if row[11] else {},
                "proof": json.loads(row[12]) if row[12] else {},
                "created_at": row[13],
            }
        except Exception:
            return None

    def add_skill_transfer_run(
        self,
        *,
        skill_id: str,
        group_id: str | None = None,
        label: str | None = None,
        transfer_task_id: str | None = None,
        run_key: str | None = None,
        repo_head: str | None,
        repo_dirty: bool,
        lockfile_hashes: dict[str, str],
        verify_profile: str | None,
        verdict_status: str,
        failed_gates: list[str],
        primary_error: str | None,
        envcapsule_path: str | None,
        replay_path: str | None,
    ) -> int:
        with self._conn() as conn:
            cur = conn.execute(
                """
                INSERT INTO skill_transfer_runs
                  (skill_id, group_id, label, transfer_task_id, run_key,
                   repo_head, repo_dirty, lockfile_hashes_json, verify_profile,
                   verdict_status, failed_gates_json, primary_error, envcapsule_path, replay_path, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    str(skill_id),
                    (str(group_id) if group_id else None),
                    (str(label) if label else None),
                    (str(transfer_task_id) if transfer_task_id else None),
                    (str(run_key) if run_key else None),
                    (str(repo_head) if repo_head else None),
                    1 if bool(repo_dirty) else 0,
                    json.dumps(lockfile_hashes or {}, separators=(",", ":"), ensure_ascii=False),
                    (str(verify_profile) if verify_profile else None),
                    str(verdict_status),
                    json.dumps(list(failed_gates or []), separators=(",", ":"), ensure_ascii=False),
                    (str(primary_error) if primary_error else None),
                    (str(envcapsule_path) if envcapsule_path else None),
                    (str(replay_path) if replay_path else None),
                    utc_now().isoformat(),
                ),
            )
            return int(cur.lastrowid or 0)

    def add_skill_transfer_group(self, *, group_id: str, skill_id: str, profiles: list[str], overall_status: str) -> None:
        with self._conn() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO skill_transfer_groups
                  (group_id, skill_id, profiles_json, overall_status, created_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (
                    str(group_id),
                    str(skill_id),
                    json.dumps(list(profiles or []), separators=(",", ":"), ensure_ascii=False),
                    str(overall_status),
                    utc_now().isoformat(),
                ),
            )

    def list_skill_transfer_groups(self, *, skill_id: str, limit: int = 50) -> list[dict[str, Any]]:
        with self._conn() as conn:
            rows = conn.execute(
                """
                SELECT group_id, profiles_json, overall_status, created_at
                FROM skill_transfer_groups
                WHERE skill_id=?
                ORDER BY created_at DESC
                LIMIT ?
                """,
                (str(skill_id), int(limit)),
            ).fetchall()
        out: list[dict[str, Any]] = []
        for gid, prof_json, st, created in rows:
            try:
                out.append(
                    {
                        "group_id": str(gid),
                        "profiles": json.loads(prof_json) if prof_json else [],
                        "overall_status": str(st),
                        "created_at": created,
                    }
                )
            except Exception:
                continue
        return out

    def list_skill_transfer_runs(self, *, skill_id: str, limit: int = 50) -> list[dict[str, Any]]:
        with self._conn() as conn:
            rows = conn.execute(
                """
                SELECT id, group_id, label, transfer_task_id, run_key,
                       repo_head, repo_dirty, lockfile_hashes_json, verify_profile,
                       verdict_status, failed_gates_json, primary_error, envcapsule_path, replay_path, created_at
                FROM skill_transfer_runs
                WHERE skill_id=?
                ORDER BY id DESC
                LIMIT ?
                """,
                (str(skill_id), int(limit)),
            ).fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            try:
                out.append(
                    {
                        "id": int(r[0]),
                        "group_id": r[1],
                        "label": r[2],
                        "transfer_task_id": r[3],
                        "run_key": r[4],
                        "repo_head": r[5],
                        "repo_dirty": bool(int(r[6] or 0)),
                        "lockfile_hashes": json.loads(r[7]) if r[7] else {},
                        "verify_profile": r[8],
                        "verdict_status": r[9],
                        "failed_gates": json.loads(r[10]) if r[10] else [],
                        "primary_error": r[11],
                        "envcapsule_path": r[12],
                        "replay_path": r[13],
                        "created_at": r[14],
                    }
                )
            except Exception:
                continue
        return out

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
            try:
                toks = json.loads(r[3]) if r[3] else {}
            except Exception:
                toks = {}
            if not isinstance(toks, dict):
                toks = {}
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

    # ---------- Meta learning / CAAM L3 ----------

    def upsert_playbook(
        self,
        *,
        playbook_id: str,
        task_type: str,
        failure_sig: str,
        failure_pattern: dict[str, Any],
        repair_sequence: dict[str, Any],
        success_delta: int = 1,
        failure_delta: int = 0,
        avg_duration_ms: float | None = None,
    ) -> None:
        now = utc_now().isoformat()
        with self._conn() as conn:
            row = conn.execute(
                "SELECT success_count, failure_count FROM playbooks WHERE playbook_id=?",
                (str(playbook_id),),
            ).fetchone()
            if row is None:
                conn.execute(
                    """
                    INSERT INTO playbooks (
                      playbook_id, task_type, failure_sig, failure_pattern_json, repair_sequence_json,
                      success_count, failure_count, avg_duration_ms, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        str(playbook_id),
                        str(task_type),
                        str(failure_sig),
                        json.dumps(failure_pattern or {}, separators=(",", ":"), ensure_ascii=False),
                        json.dumps(repair_sequence or {}, separators=(",", ":"), ensure_ascii=False),
                        int(max(0, int(success_delta))),
                        int(max(0, int(failure_delta))),
                        (float(avg_duration_ms) if avg_duration_ms is not None else None),
                        now,
                        now,
                    ),
                )
            else:
                sc = int(row[0] or 0) + int(success_delta)
                fc = int(row[1] or 0) + int(failure_delta)
                conn.execute(
                    """
                    UPDATE playbooks
                    SET failure_pattern_json=?,
                        repair_sequence_json=?,
                        success_count=?,
                        failure_count=?,
                        avg_duration_ms=?,
                        updated_at=?
                    WHERE playbook_id=?
                    """,
                    (
                        json.dumps(failure_pattern or {}, separators=(",", ":"), ensure_ascii=False),
                        json.dumps(repair_sequence or {}, separators=(",", ":"), ensure_ascii=False),
                        int(max(0, sc)),
                        int(max(0, fc)),
                        (float(avg_duration_ms) if avg_duration_ms is not None else None),
                        now,
                        str(playbook_id),
                    ),
                )

    def match_playbooks(self, *, task_type: str, failure_sig: str, limit: int = 3) -> list[dict[str, Any]]:
        lim = max(0, min(50, int(limit)))
        if lim <= 0:
            return []
        with self._conn() as conn:
            rows = conn.execute(
                """
                SELECT playbook_id, task_type, failure_sig, failure_pattern_json, repair_sequence_json,
                       success_count, failure_count, avg_duration_ms, created_at, updated_at
                FROM playbooks
                WHERE task_type=? AND failure_sig=?
                ORDER BY success_count DESC, updated_at DESC
                LIMIT ?
                """,
                (str(task_type), str(failure_sig), int(lim)),
            ).fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            try:
                out.append(
                    {
                        "playbook_id": str(r[0]),
                        "task_type": str(r[1]),
                        "failure_sig": str(r[2]),
                        "failure_pattern": json.loads(r[3] or "{}"),
                        "repair_sequence": json.loads(r[4] or "{}"),
                        "success_count": int(r[5] or 0),
                        "failure_count": int(r[6] or 0),
                        "avg_duration_ms": (float(r[7]) if r[7] is not None else None),
                        "created_at": str(r[8]),
                        "updated_at": str(r[9]),
                    }
                )
            except Exception:
                continue
        return out

    def record_playbook_application(self, *, playbook_id: str, task_id: str, matched_failure_sig: str, outcome: str) -> None:
        now = utc_now().isoformat()
        with self._conn() as conn:
            conn.execute(
                """
                INSERT INTO playbook_applications (playbook_id, task_id, matched_failure_sig, outcome, created_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (str(playbook_id), str(task_id), str(matched_failure_sig), str(outcome), now),
            )

    def save_discovery_buffer_dict(self, *, buf: dict[str, Any]) -> None:
        """
        Persist DiscoveryBuffer.to_dict() output for cross-run reuse.
        """
        try:
            task_id = str(buf.get("task_id") or "")
            node_id = buf.get("node_id")
            node_id_s = str(node_id) if node_id is not None else None
            c = float(buf.get("c") or 1.0)
            total_exp = int(buf.get("total_expansions") or 0)
            states = buf.get("states") if isinstance(buf.get("states"), dict) else {}
        except Exception:
            return
        if not task_id:
            return
        now = utc_now().isoformat()
        with self._conn() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO discovery_meta (task_id, node_id, c, total_expansions, updated_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (task_id, node_id_s, float(c), int(total_exp), now),
            )
            if isinstance(states, dict):
                for k, v in states.items():
                    if not k or not isinstance(v, dict):
                        continue
                    try:
                        conn.execute(
                            """
                            INSERT OR REPLACE INTO discovery_states
                              (task_id, node_id, proposal_key, max_reward, visits, last_reward, updated_at)
                            VALUES (?, ?, ?, ?, ?, ?, ?)
                            """,
                            (
                                task_id,
                                node_id_s,
                                str(k),
                                float(v.get("max_reward") or 0.0),
                                int(v.get("visits") or 0),
                                float(v.get("last_reward") or 0.0),
                                now,
                            ),
                        )
                    except Exception:
                        continue

    def load_discovery_buffer_dict(self, *, task_id: str, node_id: str | None) -> dict[str, Any] | None:
        tid = str(task_id or "")
        if not tid:
            return None
        node_id_s = str(node_id) if node_id is not None else None
        with self._conn() as conn:
            meta = conn.execute(
                "SELECT c, total_expansions FROM discovery_meta WHERE task_id=? AND node_id IS ?",
                (tid, node_id_s),
            ).fetchone()
            rows = conn.execute(
                "SELECT proposal_key, max_reward, visits, last_reward FROM discovery_states WHERE task_id=? AND node_id IS ?",
                (tid, node_id_s),
            ).fetchall()
        if meta is None and not rows:
            return None
        c = float(meta[0]) if meta is not None else 1.0
        total_exp = int(meta[1]) if meta is not None else 0
        states: dict[str, Any] = {}
        for r in rows:
            try:
                states[str(r[0])] = {"max_reward": float(r[1]), "visits": int(r[2]), "last_reward": float(r[3])}
            except Exception:
                continue
        return {"task_id": tid, "node_id": node_id_s, "c": c, "total_expansions": total_exp, "states": states}

    def record_gate_result(self, *, task_type: str, gate_name: str, status: str) -> None:
        """
        Maintain lightweight per-gate pass/fail counts to support calibration/scheduling.
        """
        tt = str(task_type or "").strip().lower() or "unknown"
        gn = str(gate_name or "").strip()
        st = str(status or "").strip().upper()
        if not gn:
            return
        now = utc_now().isoformat()
        with self._conn() as conn:
            row = conn.execute(
                "SELECT pass_count, fail_count, skip_count FROM gate_pass_probabilities WHERE task_type=? AND gate_name=?",
                (tt, gn),
            ).fetchone()
            p = int(row[0] or 0) if row is not None else 0
            f = int(row[1] or 0) if row is not None else 0
            s = int(row[2] or 0) if row is not None else 0
            if st == "PASS":
                p += 1
            elif st == "FAIL":
                f += 1
            else:
                s += 1
            conn.execute(
                """
                INSERT OR REPLACE INTO gate_pass_probabilities (task_type, gate_name, pass_count, fail_count, skip_count, updated_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (tt, gn, int(p), int(f), int(s), now),
            )



