from __future__ import annotations

import json
import os
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


DEFAULT_DAILY_BUDGET_USD = 10.0


def utc_day_key(ts: datetime | None = None) -> str:
    d = ts or datetime.now(timezone.utc)
    return d.strftime("%Y-%m-%d")


def ensure_schema(db_path: Path) -> None:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS budget_spend (
              id INTEGER PRIMARY KEY AUTOINCREMENT,
              day_utc TEXT NOT NULL,
              ts TEXT NOT NULL,
              provider TEXT NOT NULL,
              model TEXT NOT NULL,
              input_tokens INTEGER,
              output_tokens INTEGER,
              cost_usd REAL NOT NULL
            )
            """
        )
        conn.execute("CREATE INDEX IF NOT EXISTS idx_budget_day ON budget_spend(day_utc)")
        conn.commit()
    finally:
        conn.close()


def spent_usd_today(*, db_path: Path) -> float:
    ensure_schema(db_path)
    day = utc_day_key()
    conn = sqlite3.connect(str(db_path))
    try:
        row = conn.execute("SELECT COALESCE(SUM(cost_usd), 0) FROM budget_spend WHERE day_utc=?", (day,)).fetchone()
        return float(row[0] or 0.0)
    finally:
        conn.close()


def record_spend(
    *,
    db_path: Path,
    provider: str,
    model: str,
    input_tokens: int | None,
    output_tokens: int | None,
    cost_usd: float,
    ts: datetime | None = None,
) -> None:
    ensure_schema(db_path)
    ts2 = ts or datetime.now(timezone.utc)
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute(
            "INSERT INTO budget_spend (day_utc, ts, provider, model, input_tokens, output_tokens, cost_usd) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (utc_day_key(ts2), ts2.isoformat(), provider, model, input_tokens, output_tokens, float(cost_usd)),
        )
        conn.commit()
    finally:
        conn.close()


@dataclass(frozen=True)
class Price:
    input_per_1m: float
    output_per_1m: float


def _default_price_table() -> dict[str, Price]:
    # Defaults are best-effort; override with CODE_ASSIST_OPENAI_PRICE_TABLE_JSON for correctness.
    return {
        "gpt-4o-mini": Price(input_per_1m=0.15, output_per_1m=0.60),
    }


def load_price_table() -> dict[str, Price]:
    raw = os.environ.get("CODE_ASSIST_OPENAI_PRICE_TABLE_JSON", "").strip()
    if not raw:
        return _default_price_table()
    try:
        obj = json.loads(raw)
        out: dict[str, Price] = {}
        if isinstance(obj, dict):
            for k, v in obj.items():
                if not isinstance(k, str) or not isinstance(v, dict):
                    continue
                ip = float(v.get("input_per_1m") or 0.0)
                op = float(v.get("output_per_1m") or 0.0)
                out[k] = Price(input_per_1m=ip, output_per_1m=op)
        return out or _default_price_table()
    except Exception:
        return _default_price_table()


def estimate_tokens_from_text(text: str) -> int:
    # Rough heuristic: ~4 chars/token for English-ish text.
    return max(0, int(len(text) / 4))


def estimate_cost_usd(*, model: str, input_tokens: int, output_tokens: int) -> float:
    table = load_price_table()
    p = table.get(model)
    if p is None:
        # Unknown model: conservatively assume 0 (user should provide a price table).
        return 0.0
    return (input_tokens * (p.input_per_1m / 1_000_000.0)) + (output_tokens * (p.output_per_1m / 1_000_000.0))


def daily_budget_usd() -> float:
    try:
        return float(os.environ.get("CODE_ASSIST_DAILY_BUDGET_USD", str(DEFAULT_DAILY_BUDGET_USD)))
    except Exception:
        return DEFAULT_DAILY_BUDGET_USD


class BudgetExceeded(RuntimeError):
    pass


def assert_within_daily_budget(*, db_path: Path, additional_usd_estimate: float) -> None:
    limit = daily_budget_usd()
    spent = spent_usd_today(db_path=db_path)
    if spent + float(additional_usd_estimate) > limit:
        raise BudgetExceeded(f"Daily budget exceeded: spent=${spent:.2f}, estimate=${additional_usd_estimate:.2f}, limit=${limit:.2f}")


