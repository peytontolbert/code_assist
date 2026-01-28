from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Iterator, Optional

from code_assist.orchestrator.blackboard_models import (
    ArtifactType,
    BlackboardArtifact,
    KnowledgeSource,
    compute_artifact_id,
)
from code_assist.orchestrator.models import utc_now
from code_assist.orchestrator.redaction import redact_json


@dataclass(frozen=True)
class BlackboardQuery:
    task_id: str
    node_id: str | None = None
    artifact_type: ArtifactType | None = None
    knowledge_source: KnowledgeSource | None = None
    tag: str | None = None
    limit: int = 200


class SQLiteBlackboardStore:
    """
    SQLite-backed blackboard artifact store.

    Design goals:
    - Best-effort / non-fatal: blackboard failures must not break task execution.
    - Deterministic IDs for de-dupe + cross-artifact referencing.
    - Minimal payload by default (we store paths + metadata; large bodies stay in files).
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
                CREATE TABLE IF NOT EXISTS blackboard_artifacts (
                  artifact_id TEXT PRIMARY KEY,
                  artifact_type TEXT NOT NULL,
                  task_id TEXT NOT NULL,
                  node_id TEXT,
                  artifact_key TEXT NOT NULL,
                  knowledge_source TEXT NOT NULL,
                  status TEXT NOT NULL,
                  version INTEGER NOT NULL,
                  created_at TEXT NOT NULL,
                  updated_at TEXT,
                  path TEXT,
                  tags_json TEXT NOT NULL,
                  searchable_text TEXT,
                  indexed_fields_json TEXT NOT NULL,
                  metadata_json TEXT NOT NULL,
                  content_json TEXT NOT NULL
                )
                """
            )
            conn.execute("CREATE INDEX IF NOT EXISTS idx_bb_task ON blackboard_artifacts(task_id)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_bb_task_node ON blackboard_artifacts(task_id, node_id)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_bb_type ON blackboard_artifacts(artifact_type)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_bb_source ON blackboard_artifacts(knowledge_source)")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS blackboard_references (
                  from_artifact_id TEXT NOT NULL,
                  to_artifact_id TEXT NOT NULL,
                  created_at TEXT NOT NULL,
                  PRIMARY KEY (from_artifact_id, to_artifact_id)
                )
                """
            )
            conn.execute("CREATE INDEX IF NOT EXISTS idx_bb_ref_to ON blackboard_references(to_artifact_id)")

    def upsert(
        self,
        *,
        artifact_type: ArtifactType,
        task_id: str,
        node_id: str | None,
        artifact_key: str,
        knowledge_source: KnowledgeSource = KnowledgeSource.unknown,
        status: str = "complete",
        version: int = 1,
        path: str | None = None,
        tags: list[str] | None = None,
        searchable_text: str | None = None,
        indexed_fields: dict[str, Any] | None = None,
        metadata: dict[str, Any] | None = None,
        content: dict[str, Any] | None = None,
        references: list[str] | None = None,
    ) -> str:
        """
        Upsert an artifact by deterministic artifact_id.
        Returns artifact_id.
        """
        safe_content = redact_json(content or {})
        safe_metadata = redact_json(metadata or {})
        safe_indexed = redact_json(indexed_fields or {})
        safe_tags = [str(t) for t in (tags or []) if str(t).strip()]

        artifact_id = compute_artifact_id(
            artifact_type=artifact_type,
            task_id=task_id,
            node_id=node_id,
            artifact_key=artifact_key,
            content=safe_content if isinstance(safe_content, dict) else {},
            path=path,
        )
        now = utc_now().isoformat()
        row = BlackboardArtifact(
            artifact_id=artifact_id,
            artifact_type=artifact_type,
            task_id=task_id,
            node_id=node_id,
            artifact_key=artifact_key,
            knowledge_source=knowledge_source,
            created_at=utc_now(),
            updated_at=utc_now(),
            status=status,  # type: ignore[arg-type]
            version=int(version),
            content=safe_content if isinstance(safe_content, dict) else {},
            metadata=safe_metadata if isinstance(safe_metadata, dict) else {},
            tags=list(safe_tags),
            searchable_text=searchable_text,
            indexed_fields=safe_indexed if isinstance(safe_indexed, dict) else {},
            path=path,
            references=[],
        )

        with self._conn() as conn:
            conn.execute(
                """
                INSERT INTO blackboard_artifacts (
                  artifact_id, artifact_type, task_id, node_id, artifact_key, knowledge_source,
                  status, version, created_at, updated_at, path, tags_json, searchable_text,
                  indexed_fields_json, metadata_json, content_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(artifact_id) DO UPDATE SET
                  status=excluded.status,
                  version=excluded.version,
                  updated_at=excluded.updated_at,
                  path=excluded.path,
                  tags_json=excluded.tags_json,
                  searchable_text=excluded.searchable_text,
                  indexed_fields_json=excluded.indexed_fields_json,
                  metadata_json=excluded.metadata_json,
                  content_json=excluded.content_json
                """,
                (
                    row.artifact_id,
                    row.artifact_type.value,
                    row.task_id,
                    row.node_id,
                    row.artifact_key,
                    row.knowledge_source.value,
                    row.status,
                    int(row.version),
                    now,
                    now,
                    row.path,
                    json.dumps(list(row.tags), separators=(",", ":"), ensure_ascii=False),
                    row.searchable_text,
                    json.dumps(row.indexed_fields, separators=(",", ":"), ensure_ascii=False),
                    json.dumps(row.metadata, separators=(",", ":"), ensure_ascii=False),
                    json.dumps(row.content, separators=(",", ":"), ensure_ascii=False),
                ),
            )
            for rid in list(references or []):
                if not rid:
                    continue
                conn.execute(
                    "INSERT OR IGNORE INTO blackboard_references (from_artifact_id, to_artifact_id, created_at) VALUES (?, ?, ?)",
                    (artifact_id, str(rid), now),
                )
        return artifact_id

    def get(self, *, artifact_id: str) -> BlackboardArtifact | None:
        if not artifact_id:
            return None
        with self._conn() as conn:
            row = conn.execute(
                """
                SELECT artifact_id, artifact_type, task_id, node_id, artifact_key, knowledge_source,
                       status, version, created_at, updated_at, path, tags_json, searchable_text,
                       indexed_fields_json, metadata_json, content_json
                FROM blackboard_artifacts
                WHERE artifact_id=?
                """,
                (str(artifact_id),),
            ).fetchone()
        if not row:
            return None
        try:
            return BlackboardArtifact(
                artifact_id=str(row[0]),
                artifact_type=ArtifactType(str(row[1])),
                task_id=str(row[2]),
                node_id=str(row[3]) if row[3] is not None else None,
                artifact_key=str(row[4]),
                knowledge_source=KnowledgeSource(str(row[5])),
                status=str(row[6]),  # type: ignore[arg-type]
                version=int(row[7]),
                created_at=utc_now() if not row[8] else datetime.fromisoformat(str(row[8])),
                updated_at=None if row[9] is None else datetime.fromisoformat(str(row[9])),
                path=str(row[10]) if row[10] is not None else None,
                tags=list(json.loads(row[11] or "[]")),
                searchable_text=str(row[12]) if row[12] is not None else None,
                indexed_fields=dict(json.loads(row[13] or "{}")),
                metadata=dict(json.loads(row[14] or "{}")),
                content=dict(json.loads(row[15] or "{}")),
                references=[],
            )
        except Exception:
            return None

    def query(self, *, q: BlackboardQuery) -> list[BlackboardArtifact]:
        limit = max(1, min(2000, int(q.limit)))
        sql = """
        SELECT artifact_id, artifact_type, task_id, node_id, artifact_key, knowledge_source,
               status, version, created_at, updated_at, path, tags_json, searchable_text,
               indexed_fields_json, metadata_json, content_json
        FROM blackboard_artifacts
        WHERE task_id=?
        """
        params: list[object] = [str(q.task_id)]
        if q.node_id is not None:
            sql += " AND node_id=?"
            params.append(str(q.node_id))
        if q.artifact_type is not None:
            sql += " AND artifact_type=?"
            params.append(str(q.artifact_type.value))
        if q.knowledge_source is not None:
            sql += " AND knowledge_source=?"
            params.append(str(q.knowledge_source.value))
        if q.tag is not None:
            # Best-effort tag match against JSON-encoded list.
            sql += " AND tags_json LIKE ?"
            # Avoid f-string backslash-escape issues by not using escaped quotes in the expression.
            tag = str(q.tag)
            params.append(f"%{tag}%")
        sql += " ORDER BY created_at DESC LIMIT ?"
        params.append(int(limit))
        with self._conn() as conn:
            rows = conn.execute(sql, tuple(params)).fetchall()
        out: list[BlackboardArtifact] = []
        for row in rows:
            try:
                out.append(
                    BlackboardArtifact(
                        artifact_id=str(row[0]),
                        artifact_type=ArtifactType(str(row[1])),
                        task_id=str(row[2]),
                        node_id=str(row[3]) if row[3] is not None else None,
                        artifact_key=str(row[4]),
                        knowledge_source=KnowledgeSource(str(row[5])),
                        status=str(row[6]),  # type: ignore[arg-type]
                        version=int(row[7]),
                        created_at=utc_now() if not row[8] else datetime.fromisoformat(str(row[8])),
                        updated_at=None if row[9] is None else datetime.fromisoformat(str(row[9])),
                        path=str(row[10]) if row[10] is not None else None,
                        tags=list(json.loads(row[11] or "[]")),
                        searchable_text=str(row[12]) if row[12] is not None else None,
                        indexed_fields=dict(json.loads(row[13] or "{}")),
                        metadata=dict(json.loads(row[14] or "{}")),
                        content=dict(json.loads(row[15] or "{}")),
                        references=[],
                    )
                )
            except Exception:
                continue
        return out

