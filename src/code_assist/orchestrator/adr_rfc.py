from __future__ import annotations

import re
import glob
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable


ADR_TAGS = ("DECISION", "RATIONALE", "NON_GOALS")


@dataclass(frozen=True)
class AdrTagBlock:
    tag: str
    source_path: str
    text: str

    def model_dump(self) -> dict[str, Any]:
        return {"tag": self.tag, "source_path": self.source_path, "text": self.text}


def _read_text(p: Path) -> str:
    return p.read_text(encoding="utf-8", errors="replace")


def parse_adr_rfc_tags(*, md_path: Path, rel: str) -> list[AdrTagBlock]:
    """
    Minimal tag-block parser:
    - Blocks start at lines like `DECISION:` / `RATIONALE:` / `NON_GOALS:`
    - Block text continues until the next tag line or EOF
    """
    raw = _read_text(md_path)
    lines = raw.splitlines()
    tag_re = re.compile(r"^\s*(DECISION|RATIONALE|NON_GOALS)\s*:\s*(.*)\s*$")

    out: list[AdrTagBlock] = []
    cur_tag: str | None = None
    cur_lines: list[str] = []

    def flush() -> None:
        nonlocal cur_tag, cur_lines
        if cur_tag is not None:
            txt = "\n".join(cur_lines).strip()
            if txt:
                out.append(AdrTagBlock(tag=cur_tag, source_path=rel, text=txt))
        cur_tag = None
        cur_lines = []

    for ln in lines:
        m = tag_re.match(ln)
        if m:
            flush()
            cur_tag = m.group(1)
            rest = (m.group(2) or "").strip()
            if rest:
                cur_lines.append(rest)
            continue
        if cur_tag is not None:
            cur_lines.append(ln)
    flush()
    return out


def infer_forbidden_terms_from_decisions(decision_texts: Iterable[str]) -> list[str]:
    """
    Heuristic: from decisions like:
      - "no Redis"
      - "avoid Kafka"
      - "don't use eval"
    infer forbidden terms: ["redis"], ["kafka"], ["eval"].
    """
    out: list[str] = []
    rx = re.compile(r"\b(no|avoid|do\s*not\s*use|don't\s*use)\s+([a-z0-9_.-]+)\b")
    for txt in decision_texts:
        raw = (txt or "").strip()
        if not raw:
            continue
        # Scan all lines (not just the first): ADRs often use lists/multi-line decisions.
        for ln in raw.splitlines():
            s = ln.strip().lstrip("-* ").strip().lower()
            m = rx.search(s)
            if not m:
                continue
            term = (m.group(2) or "").strip().lower()
            if term and term not in out:
                out.append(term)
    return out


def iter_md_by_globs(*, repo_root: Path, globs: list[str], max_files: int = 50) -> list[Path]:
    """
    Expand repo-relative globs (POSIX-ish). Best-effort and deterministic.
    """
    out: list[Path] = []
    seen: set[str] = set()

    def _safe_rel(pat: str) -> str | None:
        s = (pat or "").strip()
        if not s:
            return None
        if s.startswith(("/", "\\")):
            return None
        parts = [x for x in s.split("/") if x]
        if any(x == ".." for x in parts):
            return None
        return s

    for g in globs or []:
        gg = _safe_rel(g)
        if gg is None:
            continue

        # If no glob metachars, just include the file if present.
        if "*" not in gg and "?" not in gg and "[" not in gg:
            p = (repo_root / gg).resolve()
            if p.exists() and p.is_file() and p.suffix.lower() == ".md":
                k = str(p)
                if k not in seen:
                    seen.add(k)
                    out.append(p)
            continue

        # Use python globstar semantics (recursive=True): ** matches zero or more directories.
        hits = sorted(glob.glob(str((repo_root / gg).as_posix()), recursive=True))
        for h in hits:
            p = Path(h)
            if not p.exists() or not p.is_file() or p.suffix.lower() != ".md":
                continue
            try:
                p.resolve().relative_to(repo_root.resolve())
            except Exception:
                continue
            k = str(p)
            if k in seen:
                continue
            seen.add(k)
            out.append(p)
            if len(out) >= max(0, int(max_files)):
                return out

    return out[: max(0, int(max_files))]


def build_adr_index(*, repo_root: Path, doc_globs: list[str], max_files: int = 50) -> dict[str, Any]:
    files = iter_md_by_globs(repo_root=repo_root, globs=doc_globs, max_files=max_files)
    blocks: list[AdrTagBlock] = []
    for f in files:
        rel = str(f.relative_to(repo_root)).replace("\\", "/")
        blocks.extend(parse_adr_rfc_tags(md_path=f, rel=rel))

    decisions = [b for b in blocks if b.tag == "DECISION"]
    forbidden = infer_forbidden_terms_from_decisions([b.text for b in decisions])

    return {
        "files": [str(f.relative_to(repo_root)).replace("\\", "/") for f in files],
        "blocks": [b.model_dump() for b in blocks],
        "inferred_forbidden_terms": forbidden,
    }


