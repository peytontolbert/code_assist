from __future__ import annotations

import json
from typing import Any


def _consume_json_block(lines: list[str], start: int) -> tuple[dict[str, Any] | None, int]:
    i = start
    n = len(lines)
    # find opening fence
    while i < n and not lines[i].strip().startswith("```"):
        i += 1
    if i >= n:
        return None, n
    fence = lines[i].strip()
    if fence not in {"```json", "```"}:
        # Accept other fenced blocks? only json.
        return None, i + 1
    i += 1
    buf: list[str] = []
    while i < n and lines[i].strip() != "```":
        buf.append(lines[i])
        i += 1
    if i < n and lines[i].strip() == "```":
        i += 1
    raw = "\n".join(buf).strip()
    if not raw:
        return None, i
    try:
        obj = json.loads(raw)
    except Exception:
        return None, i
    if not isinstance(obj, dict):
        return None, i
    return obj, i


def parse_plan_policy(contract_text: str) -> dict[str, Any] | None:
    lines = (contract_text or "").splitlines()
    i = 0
    while i < len(lines):
        line = lines[i].strip()
        if line.startswith("PLAN_POLICY:"):
            obj, j = _consume_json_block(lines, i + 1)
            if obj is not None:
                return obj
            i = j
            continue
        i += 1
    return None


def parse_plan_nodes(contract_text: str) -> list[tuple[str, dict[str, Any]]]:
    lines = (contract_text or "").splitlines()
    i = 0
    out: list[tuple[str, dict[str, Any]]] = []
    while i < len(lines):
        line = lines[i].strip()
        if line.startswith("PLAN_NODE:"):
            node_id = line.split(":", 1)[1].strip()
            obj, j = _consume_json_block(lines, i + 1)
            if node_id and obj is not None:
                out.append((node_id, obj))
            i = j
            continue
        i += 1
    return out
