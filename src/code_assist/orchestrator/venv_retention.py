from __future__ import annotations

import re
import shutil
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any


_VENV_NAME_RE = re.compile(r"^(py\d+\.\d+)-([0-9a-f]{16})$")


@dataclass(frozen=True)
class VenvRetentionResult:
    venvs_seen: int
    venvs_deleted: int

    def model_dump(self) -> dict[str, Any]:
        return {"venvs_seen": self.venvs_seen, "venvs_deleted": self.venvs_deleted}


def _iter_venv_dirs(venv_root: Path) -> list[Path]:
    if not venv_root.exists():
        return []
    out: list[Path] = []
    for p in venv_root.iterdir():
        try:
            if not p.is_dir():
                continue
            if _VENV_NAME_RE.match(p.name) is None:
                continue
            out.append(p)
        except Exception:
            continue
    return out


def prune_venvs(
    *,
    venv_root: Path,
    keep_last_per_python: int = 8,
    max_age_days: int | None = None,
) -> VenvRetentionResult:
    """
    Prune cached venvs under venv_root.

    Selection policy (conservative + deterministic):
    - Group by py tag (e.g. py3.11)
    - Keep the newest N per py tag (by mtime)
    - Additionally delete any venv whose mtime is older than max_age_days (even if within keep set),
      matching the existing artifact retention semantics.
    """
    venv_dirs = _iter_venv_dirs(venv_root)
    venvs_seen = len(venv_dirs)
    if not venv_dirs:
        return VenvRetentionResult(venvs_seen=0, venvs_deleted=0)

    cutoff_ts = None
    if max_age_days is not None:
        cutoff_ts = time.time() - (float(max_age_days) * 86400.0)

    by_py: dict[str, list[Path]] = {}
    for p in venv_dirs:
        m = _VENV_NAME_RE.match(p.name)
        if m is None:
            continue
        by_py.setdefault(m.group(1), []).append(p)

    keep: set[Path] = set()
    for _py, paths in by_py.items():
        paths.sort(key=lambda x: x.stat().st_mtime, reverse=True)
        for p in paths[: max(0, int(keep_last_per_python))]:
            keep.add(p)

    delete: list[Path] = []
    for p in venv_dirs:
        if p not in keep:
            delete.append(p)

    if cutoff_ts is not None:
        for p in venv_dirs:
            try:
                if p.stat().st_mtime < cutoff_ts and p not in delete:
                    delete.append(p)
            except Exception:
                continue

    deleted = 0
    for p in delete:
        try:
            shutil.rmtree(p)
            deleted += 1
        except Exception:
            continue

    return VenvRetentionResult(venvs_seen=venvs_seen, venvs_deleted=deleted)


