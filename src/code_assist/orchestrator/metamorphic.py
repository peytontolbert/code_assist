from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any


@dataclass(frozen=True)
class MetaCmd:
    cmd: list[str]
    cwd: str | None = None
    env: dict[str, str] | None = None

    def model_dump(self) -> dict[str, Any]:
        return {"cmd": list(self.cmd), "cwd": self.cwd, "env": dict(self.env or {})}


@dataclass(frozen=True)
class MetamorphicVariant:
    variant_id: str
    run: MetaCmd

    def model_dump(self) -> dict[str, Any]:
        return {"id": self.variant_id, "run": self.run.model_dump()}


@dataclass(frozen=True)
class MetamorphicCase:
    case_id: str
    baseline: MetaCmd
    variants: list[MetamorphicVariant]

    def model_dump(self) -> dict[str, Any]:
        return {
            "id": self.case_id,
            "baseline": self.baseline.model_dump(),
            "variants": [v.model_dump() for v in self.variants],
        }


def iter_metamorphic_files(*, repo_root: Path, trace_paths: list[str]) -> list[Path]:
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


def load_metamorphic_cases(*, trace_file: Path) -> list[MetamorphicCase]:
    cases: list[MetamorphicCase] = []
    raw = trace_file.read_text(encoding="utf-8", errors="replace")
    for idx, ln in enumerate(raw.splitlines(), start=1):
        if not ln.strip():
            continue
        obj = json.loads(ln)
        if not isinstance(obj, dict):
            raise ValueError(f"{trace_file}:{idx}: expected object")

        cid = str(obj.get("id") or f"{trace_file.name}:{idx}")

        base_obj = obj.get("baseline")
        if not isinstance(base_obj, dict):
            raise ValueError(f"{trace_file}:{idx}: missing baseline")
        base_cmd = base_obj.get("cmd")
        if not isinstance(base_cmd, list) or not all(isinstance(x, str) and x for x in base_cmd):
            raise ValueError(f"{trace_file}:{idx}: invalid baseline.cmd")
        base_cwd = base_obj.get("cwd")
        base_cwd_s = str(base_cwd) if isinstance(base_cwd, str) and base_cwd else None
        base_env = base_obj.get("env")
        base_env_d: dict[str, str] | None = None
        if isinstance(base_env, dict):
            base_env_d = {str(k): str(v) for k, v in base_env.items()}

        variants_obj = obj.get("variants")
        if not isinstance(variants_obj, list) or not variants_obj:
            raise ValueError(f"{trace_file}:{idx}: missing variants")
        variants: list[MetamorphicVariant] = []
        for j, v in enumerate(variants_obj, start=1):
            if not isinstance(v, dict):
                raise ValueError(f"{trace_file}:{idx}: invalid variant[{j}]")
            vid = str(v.get("id") or f"v{j}")
            vcmd = v.get("cmd")
            if not isinstance(vcmd, list) or not all(isinstance(x, str) and x for x in vcmd):
                raise ValueError(f"{trace_file}:{idx}: invalid variants[{j}].cmd")
            vcwd = v.get("cwd")
            vcwd_s = str(vcwd) if isinstance(vcwd, str) and vcwd else None
            venv = v.get("env")
            venv_d: dict[str, str] | None = None
            if isinstance(venv, dict):
                venv_d = {str(k): str(vv) for k, vv in venv.items()}
            variants.append(MetamorphicVariant(variant_id=vid, run=MetaCmd(cmd=[str(x) for x in vcmd], cwd=vcwd_s, env=venv_d)))

        cases.append(
            MetamorphicCase(
                case_id=cid,
                baseline=MetaCmd(cmd=[str(x) for x in base_cmd], cwd=base_cwd_s, env=base_env_d),
                variants=variants,
            )
        )
    return cases


