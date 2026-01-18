from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any


@dataclass(frozen=True)
class DiffCase:
    case_id: str
    cmd_a: list[str]
    cmd_b: list[str]
    cwd: str | None = None


def iter_diff_trace_files(*, repo_root: Path, trace_paths: list[str]) -> list[Path]:
    out: list[Path] = []
    for p in trace_paths:
        base = (repo_root / p).resolve()
        if base.is_file():
            if base.suffix == ".jsonl":
                out.append(base)
            continue
        if base.is_dir():
            out.extend(sorted([x for x in base.rglob("*.jsonl") if x.is_file()]))
    dedup: dict[str, Path] = {str(p): p for p in out}
    return [dedup[k] for k in sorted(dedup.keys())]


def load_diff_cases(*, trace_file: Path) -> list[DiffCase]:
    cases: list[DiffCase] = []
    raw = trace_file.read_text(encoding="utf-8", errors="replace")
    for idx, ln in enumerate(raw.splitlines(), start=1):
        if not ln.strip():
            continue
        obj = json.loads(ln)
        if not isinstance(obj, dict):
            raise ValueError(f"{trace_file}:{idx}: expected object")
        cid = str(obj.get("id") or f"{trace_file.name}:{idx}")
        cmd_a = obj.get("cmd_a")
        cmd_b = obj.get("cmd_b")
        if not isinstance(cmd_a, list) or not all(isinstance(x, str) and x for x in cmd_a):
            raise ValueError(f"{trace_file}:{idx}: invalid cmd_a")
        if not isinstance(cmd_b, list) or not all(isinstance(x, str) and x for x in cmd_b):
            raise ValueError(f"{trace_file}:{idx}: invalid cmd_b")
        cwd = obj.get("cwd")
        cwd_s = str(cwd) if isinstance(cwd, str) and cwd else None
        cases.append(DiffCase(case_id=cid, cmd_a=[str(x) for x in cmd_a], cmd_b=[str(x) for x in cmd_b], cwd=cwd_s))
    return cases


def summarize_case(*, case: DiffCase) -> dict[str, Any]:
    return {"id": case.case_id, "cmd_a": list(case.cmd_a), "cmd_b": list(case.cmd_b), "cwd": case.cwd}


