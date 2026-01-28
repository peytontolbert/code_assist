from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, Iterator, Optional

from code_assist.orchestrator.models import Event, Task, utc_now
from code_assist.orchestrator.redaction import redact_json


class SQLiteEventLog:
    def __init__(self, db_path: Path, *, jsonl_dir: Path | None = None):
        self.db_path = db_path
        # Optional artifact root for structured JSONL logs.
        # If set, events are also appended to: <jsonl_dir>/<task_id>/events.jsonl
        self.jsonl_dir = jsonl_dir

    def __iter__(self) -> Iterator[Event]:
        """
        Iterate all events in insertion order.
        """
        with self._conn() as conn:
            rows = conn.execute("SELECT ts, task_id, type, payload_json FROM events ORDER BY id ASC").fetchall()
        for ts, tid, typ, payload_json in rows:
            yield Event(ts=datetime.fromisoformat(ts), task_id=tid, type=typ, payload=json.loads(payload_json))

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
                CREATE TABLE IF NOT EXISTS tasks (
                  task_id TEXT PRIMARY KEY,
                  objective TEXT NOT NULL,
                  task_type TEXT NOT NULL,
                  status TEXT NOT NULL,
                  created_at TEXT NOT NULL,
                  updated_at TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS events (
                  id INTEGER PRIMARY KEY AUTOINCREMENT,
                  ts TEXT NOT NULL,
                  task_id TEXT NOT NULL,
                  type TEXT NOT NULL,
                  payload_json TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS consumed_proposals (
                  task_id TEXT NOT NULL,
                  proposal_key TEXT NOT NULL,
                  consumed_at TEXT NOT NULL,
                  PRIMARY KEY (task_id, proposal_key)
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS proposal_sources (
                  task_id TEXT NOT NULL,
                  proposal_key TEXT NOT NULL,
                  source_type TEXT NOT NULL, -- "agent" | "inbox"
                  source_name TEXT,          -- agent name when source_type="agent"
                  created_at TEXT NOT NULL,
                  PRIMARY KEY (task_id, proposal_key)
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS agent_stats (
                  task_type TEXT NOT NULL,
                  agent_name TEXT NOT NULL,
                  successes INTEGER NOT NULL,
                  failures INTEGER NOT NULL,
                  updated_at TEXT NOT NULL,
                  PRIMARY KEY (task_type, agent_name)
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS proposal_bucket_stats (
                  task_type TEXT NOT NULL,
                  bucket TEXT NOT NULL,
                  successes INTEGER NOT NULL,
                  failures INTEGER NOT NULL,
                  updated_at TEXT NOT NULL,
                  PRIMARY KEY (task_type, bucket)
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS task_kv (
                  task_id TEXT NOT NULL,
                  key TEXT NOT NULL,
                  value_json TEXT NOT NULL,
                  updated_at TEXT NOT NULL,
                  PRIMARY KEY (task_id, key)
                )
                """
            )

    def set_task_kv(self, *, task_id: str, key: str, value: Any) -> None:
        with self._conn() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO task_kv (task_id, key, value_json, updated_at)
                VALUES (?, ?, ?, ?)
                """,
                (task_id, key, json.dumps(value, separators=(",", ":"), ensure_ascii=False), utc_now().isoformat()),
            )

    def get_task_kv(self, *, task_id: str, key: str) -> Any | None:
        with self._conn() as conn:
            row = conn.execute("SELECT value_json FROM task_kv WHERE task_id=? AND key=?", (task_id, key)).fetchone()
        if not row:
            return None
        return json.loads(row[0])

    def list_task_kv_keys(self, *, task_id: str, prefix: str | None = None) -> list[str]:
        q = "SELECT key FROM task_kv WHERE task_id=?"
        params: list[object] = [task_id]
        if prefix is not None:
            q += " AND key LIKE ?"
            params.append(f"{prefix}%")
        q += " ORDER BY key ASC"
        with self._conn() as conn:
            rows = conn.execute(q, tuple(params)).fetchall()
        return [str(r[0]) for r in rows]

    def append(self, event: Event) -> None:
        safe_payload = redact_json(event.payload)
        with self._conn() as conn:
            cur = conn.execute(
                "INSERT INTO events (ts, task_id, type, payload_json) VALUES (?, ?, ?, ?)",
                (
                    event.ts.isoformat(),
                    event.task_id,
                    event.type,
                    json.dumps(safe_payload, separators=(",", ":"), ensure_ascii=False),
                ),
            )
            event_id = int(cur.lastrowid or 0)

        # Best-effort JSONL append for streaming/ops. Never fail the primary path.
        if self.jsonl_dir is not None:
            try:
                out_dir = self.jsonl_dir / event.task_id
                out_dir.mkdir(parents=True, exist_ok=True)
                out_path = out_dir / "events.jsonl"

                corr: dict[str, object] = {"task_id": event.task_id}
                if isinstance(safe_payload, dict):
                    for k in ["attempt", "proposal_key", "node_id", "kind", "gate"]:
                        if k in safe_payload and safe_payload[k] is not None:
                            corr[k] = safe_payload[k]

                line_obj = {
                    "event_id": event_id,
                    "ts": event.ts.isoformat(),
                    "task_id": event.task_id,
                    "type": event.type,
                    "correlation": corr,
                    "payload": safe_payload,
                }
                with out_path.open("a", encoding="utf-8") as f:
                    f.write(json.dumps(line_obj, ensure_ascii=False) + "\n")
            except Exception:
                pass

    def list_event_types(self, task_id: str) -> list[str]:
        with self._conn() as conn:
            rows = conn.execute("SELECT type FROM events WHERE task_id=? ORDER BY id ASC", (task_id,)).fetchall()
        return [r[0] for r in rows]

    def list_events(self, task_id: str, *, limit: int | None = None) -> list[Event]:
        q = "SELECT ts, task_id, type, payload_json FROM events WHERE task_id=? ORDER BY id ASC"
        params: list[object] = [task_id]
        if limit is not None:
            q += " LIMIT ?"
            params.append(limit)
        with self._conn() as conn:
            rows = conn.execute(q, tuple(params)).fetchall()
        out: list[Event] = []
        for ts, tid, typ, payload_json in rows:
            out.append(Event(ts=datetime.fromisoformat(ts), task_id=tid, type=typ, payload=json.loads(payload_json)))
        return out

    def last_event_id(self, task_id: str) -> int:
        with self._conn() as conn:
            row = conn.execute("SELECT MAX(id) FROM events WHERE task_id=?", (task_id,)).fetchone()
        return int(row[0] or 0)

    def list_events_since(self, task_id: str, *, after_id: int, limit: int | None = None) -> list[tuple[int, Event]]:
        q = "SELECT id, ts, task_id, type, payload_json FROM events WHERE task_id=? AND id>? ORDER BY id ASC"
        params: list[object] = [task_id, int(after_id)]
        if limit is not None:
            q += " LIMIT ?"
            params.append(limit)
        with self._conn() as conn:
            rows = conn.execute(q, tuple(params)).fetchall()
        out: list[tuple[int, Event]] = []
        for eid, ts, tid, typ, payload_json in rows:
            out.append((int(eid), Event(ts=datetime.fromisoformat(ts), task_id=tid, type=typ, payload=json.loads(payload_json))))
        return out

    def list_tasks(self) -> list[Task]:
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT task_id, objective, task_type, status, created_at, updated_at FROM tasks ORDER BY created_at DESC"
            ).fetchall()
        return [
            Task(
                task_id=r[0],
                objective=r[1],
                task_type=r[2],
                status=r[3],
                created_at=datetime.fromisoformat(r[4]),
                updated_at=datetime.fromisoformat(r[5]),
            )
            for r in rows
        ]

    def upsert_task(self, task: Task) -> None:
        now = utc_now().isoformat()
        with self._conn() as conn:
            conn.execute(
                """
                INSERT INTO tasks (task_id, objective, task_type, status, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(task_id) DO UPDATE SET
                  objective=excluded.objective,
                  task_type=excluded.task_type,
                  status=excluded.status,
                  updated_at=excluded.updated_at
                """,
                (
                    task.task_id,
                    task.objective,
                    task.task_type,
                    task.status,
                    task.created_at.isoformat(),
                    now,
                ),
            )

    def get_task(self, task_id: str) -> Optional[Task]:
        with self._conn() as conn:
            row = conn.execute(
                "SELECT task_id, objective, task_type, status, created_at, updated_at FROM tasks WHERE task_id=?",
                (task_id,),
            ).fetchone()
        if not row:
            return None
        return Task(
            task_id=row[0],
            objective=row[1],
            task_type=row[2],
            status=row[3],
            created_at=datetime.fromisoformat(row[4]),
            updated_at=datetime.fromisoformat(row[5]),
        )

    def mark_proposal_consumed(self, task_id: str, proposal_key: str) -> None:
        with self._conn() as conn:
            conn.execute(
                "INSERT OR IGNORE INTO consumed_proposals (task_id, proposal_key, consumed_at) VALUES (?, ?, ?)",
                (task_id, proposal_key, utc_now().isoformat()),
            )

    def is_proposal_consumed(self, task_id: str, proposal_key: str) -> bool:
        with self._conn() as conn:
            row = conn.execute(
                "SELECT 1 FROM consumed_proposals WHERE task_id=? AND proposal_key=?",
                (task_id, proposal_key),
            ).fetchone()
        return row is not None

    def set_proposal_source(self, *, task_id: str, proposal_key: str, source_type: str, source_name: str | None) -> None:
        with self._conn() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO proposal_sources (task_id, proposal_key, source_type, source_name, created_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (task_id, proposal_key, source_type, source_name, utc_now().isoformat()),
            )

    def get_proposal_source(self, *, task_id: str, proposal_key: str) -> tuple[str, str | None] | None:
        with self._conn() as conn:
            row = conn.execute(
                "SELECT source_type, source_name FROM proposal_sources WHERE task_id=? AND proposal_key=?",
                (task_id, proposal_key),
            ).fetchone()
        if not row:
            return None
        return row[0], row[1]

    def record_agent_outcome(self, *, task_type: str, agent_name: str, status: str) -> None:
        if status not in {"PASS", "FAIL"}:
            raise ValueError("status must be PASS or FAIL")
        with self._conn() as conn:
            row = conn.execute(
                "SELECT successes, failures FROM agent_stats WHERE task_type=? AND agent_name=?",
                (task_type, agent_name),
            ).fetchone()
            if row is None:
                successes = 1 if status == "PASS" else 0
                failures = 1 if status == "FAIL" else 0
                conn.execute(
                    "INSERT INTO agent_stats (task_type, agent_name, successes, failures, updated_at) VALUES (?, ?, ?, ?, ?)",
                    (task_type, agent_name, successes, failures, utc_now().isoformat()),
                )
            else:
                successes, failures = int(row[0]), int(row[1])
                if status == "PASS":
                    successes += 1
                else:
                    failures += 1
                conn.execute(
                    "UPDATE agent_stats SET successes=?, failures=?, updated_at=? WHERE task_type=? AND agent_name=?",
                    (successes, failures, utc_now().isoformat(), task_type, agent_name),
                )

    def record_bucket_outcome(self, *, task_type: str, bucket: str, status: str) -> None:
        """
        Record an outcome for a scheduler bucket (e.g. agent vs enumerator) for adaptive allocation.
        """
        if status not in {"PASS", "FAIL"}:
            raise ValueError("status must be PASS or FAIL")
        b = (bucket or "").strip() or "unknown"
        with self._conn() as conn:
            row = conn.execute(
                "SELECT successes, failures FROM proposal_bucket_stats WHERE task_type=? AND bucket=?",
                (task_type, b),
            ).fetchone()
            if row is None:
                successes = 1 if status == "PASS" else 0
                failures = 1 if status == "FAIL" else 0
                conn.execute(
                    "INSERT INTO proposal_bucket_stats (task_type, bucket, successes, failures, updated_at) VALUES (?, ?, ?, ?, ?)",
                    (task_type, b, successes, failures, utc_now().isoformat()),
                )
            else:
                successes, failures = int(row[0]), int(row[1])
                if status == "PASS":
                    successes += 1
                else:
                    failures += 1
                conn.execute(
                    "UPDATE proposal_bucket_stats SET successes=?, failures=?, updated_at=? WHERE task_type=? AND bucket=?",
                    (successes, failures, utc_now().isoformat(), task_type, b),
                )

    def bucket_stats_for_task_type(self, *, task_type: str) -> dict[str, dict[str, int]]:
        """
        Return {bucket: {successes, failures}} for a task_type.
        """
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT bucket, successes, failures FROM proposal_bucket_stats WHERE task_type=? ORDER BY bucket ASC",
                (task_type,),
            ).fetchall()
        out: dict[str, dict[str, int]] = {}
        for b, s, f in rows:
            out[str(b)] = {"successes": int(s or 0), "failures": int(f or 0)}
        return out

    def list_agent_stats(self) -> list[dict[str, object]]:
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT task_type, agent_name, successes, failures, updated_at FROM agent_stats ORDER BY task_type, agent_name"
            ).fetchall()
        out: list[dict[str, object]] = []
        for task_type, agent_name, succ, fail, updated_at in rows:
            total = int(succ) + int(fail)
            rate = (int(succ) / total) if total else 0.0
            out.append(
                {
                    "task_type": task_type,
                    "agent_name": agent_name,
                    "successes": int(succ),
                    "failures": int(fail),
                    "success_rate": rate,
                    "updated_at": updated_at,
                }
            )
        return out

    def best_agent_for_task_type(self, *, task_type: str, min_trials: int = 3) -> str | None:
        with self._conn() as conn:
            rows = conn.execute(
                """
                SELECT agent_name, successes, failures
                FROM agent_stats
                WHERE task_type=?
                """,
                (task_type,),
            ).fetchall()
        best_name: str | None = None
        best_rate = -1.0
        for agent_name, succ, fail in rows:
            total = int(succ) + int(fail)
            if total < min_trials:
                continue
            rate = int(succ) / total
            if rate > best_rate:
                best_rate = rate
                best_name = str(agent_name)
        return best_name

