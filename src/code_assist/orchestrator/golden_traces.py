from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any


@dataclass(frozen=True)
class TraceExpect:
    return_code: int | None = None
    stdout: str | None = None
    stderr: str | None = None


@dataclass(frozen=True)
class TraceCase:
    case_id: str
    cmd: list[str]
    cwd: str | None = None
    env: dict[str, str] | None = None
    expect: TraceExpect = TraceExpect()

    def model_dump(self) -> dict[str, Any]:
        return {
            "id": self.case_id,
            "cmd": list(self.cmd),
            "cwd": self.cwd,
            "env": dict(self.env or {}),
            "expect": {"return_code": self.expect.return_code, "stdout": self.expect.stdout, "stderr": self.expect.stderr},
        }


def iter_trace_files(*, repo_root: Path, trace_paths: list[str]) -> list[Path]:
    out: list[Path] = []
    for p in trace_paths:
        base = (repo_root / p).resolve()
        if base.is_file():
            if base.suffix == ".jsonl":
                out.append(base)
            continue
        if base.is_dir():
            out.extend(sorted([x for x in base.rglob("*.jsonl") if x.is_file()]))
    # de-dupe deterministically
    dedup: dict[str, Path] = {str(p): p for p in out}
    return [dedup[k] for k in sorted(dedup.keys())]


def load_trace_cases(*, trace_file: Path) -> list[TraceCase]:
    cases: list[TraceCase] = []
    raw = trace_file.read_text(encoding="utf-8", errors="replace")
    for idx, ln in enumerate(raw.splitlines(), start=1):
        if not ln.strip():
            continue
        obj = json.loads(ln)
        if not isinstance(obj, dict):
            raise ValueError(f"{trace_file}:{idx}: expected object")
        cmd = obj.get("cmd")
        if not isinstance(cmd, list) or not all(isinstance(x, str) and x for x in cmd):
            raise ValueError(f"{trace_file}:{idx}: invalid cmd")
        cid = str(obj.get("id") or f"{trace_file.name}:{idx}")
        expect_obj = obj.get("expect") if isinstance(obj.get("expect"), dict) else {}
        exp = TraceExpect(
            return_code=int(expect_obj["return_code"]) if "return_code" in expect_obj and expect_obj["return_code"] is not None else None,
            stdout=str(expect_obj["stdout"]) if "stdout" in expect_obj and expect_obj["stdout"] is not None else None,
            stderr=str(expect_obj["stderr"]) if "stderr" in expect_obj and expect_obj["stderr"] is not None else None,
        )
        cwd = obj.get("cwd")
        cwd_s = str(cwd) if isinstance(cwd, str) and cwd else None
        env = obj.get("env")
        env_d: dict[str, str] | None = None
        if isinstance(env, dict):
            env_d = {str(k): str(v) for k, v in env.items()}
        cases.append(TraceCase(case_id=cid, cmd=[str(x) for x in cmd], cwd=cwd_s, env=env_d, expect=exp))
    return cases


