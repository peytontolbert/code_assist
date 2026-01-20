from __future__ import annotations

import hashlib
from pathlib import Path


def normalize_patch_text(patch_text: str) -> str:
    """
    Minimal patch normalization:
    - Normalize CRLF to LF
    - Ensure trailing newline
    """
    txt = patch_text.replace("\r\n", "\n").replace("\r", "\n")
    if not txt.endswith("\n"):
        txt += "\n"
    return txt


def read_and_normalize_patch(path: Path) -> str:
    return normalize_patch_text(path.read_text(encoding="utf-8", errors="replace"))


def patch_sha256(patch_text: str) -> str:
    """
    Stable hash for patch identity. Intended for decision records / audit trails.
    """
    norm = normalize_patch_text(patch_text)
    return hashlib.sha256(norm.encode("utf-8", errors="replace")).hexdigest()


