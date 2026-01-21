from __future__ import annotations

import shutil
from dataclasses import dataclass
from pathlib import Path
from typing import Any


@dataclass(frozen=True)
class ExportResult:
    exported: bool
    export_dir: str
    source_dir: str

    def model_dump(self) -> dict[str, Any]:
        return {"exported": self.exported, "export_dir": self.export_dir, "source_dir": self.source_dir}


def export_task_artifacts(*, artifacts_dir: Path, task_id: str, export_dir: Path) -> ExportResult:
    """
    Best-effort artifact export for CI systems.
    Copies `.code_assist/artifacts/<TASK_ID>/` into `<export_dir>/<TASK_ID>/`.
    """
    src = artifacts_dir / task_id
    dst = export_dir / task_id
    export_dir.mkdir(parents=True, exist_ok=True)
    if not src.exists():
        return ExportResult(exported=False, export_dir=str(dst), source_dir=str(src))
    if dst.exists():
        shutil.rmtree(dst, ignore_errors=True)
    # Security hardening: do not dereference symlinks during export. If artifacts contain
    # symlinks (accidental or malicious), dereferencing could copy arbitrary host files.
    shutil.copytree(src, dst, symlinks=True, ignore_dangling_symlinks=True)
    return ExportResult(exported=True, export_dir=str(dst), source_dir=str(src))


