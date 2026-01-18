from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable


@dataclass(frozen=True)
class SpecBlock:
    tag: str  # ACCEPTANCE | INVARIANT
    block_id: str
    source_path: str
    text: str
    has_code_fence: bool


def _iter_md_files(repo_root: Path, spec_dirs: list[str]) -> list[Path]:
    out: list[Path] = []
    for d in spec_dirs:
        p = (repo_root / d).resolve()
        if not p.exists() or not p.is_dir():
            continue
        for f in sorted(p.rglob("*.md")):
            if f.is_file():
                out.append(f)
    return out


def _parse_blocks_from_markdown(*, md_path: Path, rel: str) -> list[SpecBlock]:
    """
    Very small parser:
    - Blocks start at lines like `ACCEPTANCE: <id>` or `INVARIANT: <id>`
    - Block text continues until the next tag line or EOF.
    """
    raw = md_path.read_text(encoding="utf-8", errors="replace")
    lines = raw.splitlines()

    tag_re = re.compile(r"^\s*(ACCEPTANCE|INVARIANT)\s*:\s*([A-Za-z0-9_.-]+)\s*$")
    blocks: list[SpecBlock] = []
    cur_tag: str | None = None
    cur_id: str | None = None
    cur_lines: list[str] = []
    cur_has_fence = False

    def flush() -> None:
        nonlocal cur_tag, cur_id, cur_lines, cur_has_fence
        if cur_tag and cur_id:
            txt = "\n".join(cur_lines).strip()
            blocks.append(
                SpecBlock(
                    tag=cur_tag,
                    block_id=cur_id,
                    source_path=rel,
                    text=txt,
                    has_code_fence=bool(cur_has_fence),
                )
            )
        cur_tag = None
        cur_id = None
        cur_lines = []
        cur_has_fence = False

    for ln in lines:
        m = tag_re.match(ln)
        if m:
            flush()
            cur_tag = m.group(1)
            cur_id = m.group(2)
            continue
        if cur_tag is not None:
            if "```" in ln:
                cur_has_fence = True
            cur_lines.append(ln)
    flush()
    return blocks


def _scan_public_api_names(repo_root: Path) -> dict[str, int]:
    """
    Best-effort heuristic for "exported API":
    - Python: top-level `def Foo(` / `class Foo` not starting with underscore
    - JS/TS: `export function Foo` / `export class Foo` / `export const Foo`
    """
    counts: dict[str, int] = {"python": 0, "js_ts": 0}
    py_re_def = re.compile(r"^\s*def\s+([A-Za-z]\w*)\s*\(", re.MULTILINE)
    py_re_cls = re.compile(r"^\s*class\s+([A-Za-z]\w*)\b", re.MULTILINE)
    js_re = re.compile(r"^\s*export\s+(?:async\s+)?(?:function|class|const|let|var)\s+([A-Za-z]\w*)\b", re.MULTILINE)

    for base in ["src", "app", "lib"]:
        p = (repo_root / base).resolve()
        if not p.exists() or not p.is_dir():
            continue
        for f in p.rglob("*"):
            if not f.is_file():
                continue
            if f.suffix == ".py":
                txt = f.read_text(encoding="utf-8", errors="replace")
                for name in py_re_def.findall(txt) + py_re_cls.findall(txt):
                    if not name.startswith("_"):
                        counts["python"] += 1
            elif f.suffix in {".js", ".ts", ".tsx"}:
                txt = f.read_text(encoding="utf-8", errors="replace")
                for name in js_re.findall(txt):
                    if not name.startswith("_"):
                        counts["js_ts"] += 1
    return counts


def _has_markdown_table(text: str) -> bool:
    lines = text.splitlines()
    for i in range(len(lines) - 1):
        if "|" in lines[i] and "|" in lines[i + 1] and re.search(r"\|\s*[-:]{3,}", lines[i + 1]):
            return True
    return False


def run_spec_lint(*, repo_root: Path, spec_dirs: list[str], config: dict[str, Any]) -> dict[str, Any]:
    md_files = _iter_md_files(repo_root, spec_dirs)
    blocks: list[SpecBlock] = []
    for f in md_files:
        rel = str(f.relative_to(repo_root))
        blocks.extend(_parse_blocks_from_markdown(md_path=f, rel=rel))

    acceptance = [b for b in blocks if b.tag == "ACCEPTANCE"]
    invariants = [b for b in blocks if b.tag == "INVARIANT"]

    require_tables = bool(config.get("require_edge_case_tables", True))
    require_threat = bool(config.get("require_threat_model_for_networked", True))
    vague_terms = list(config.get("vague_terms") or [])
    vague_terms = [str(t).lower() for t in vague_terms]

    errors: list[dict[str, Any]] = []
    warnings: list[dict[str, Any]] = []

    # Rule: exported APIs require at least one ACCEPTANCE or INVARIANT block.
    api_counts = _scan_public_api_names(repo_root)
    if (api_counts.get("python", 0) + api_counts.get("js_ts", 0)) > 0 and not (acceptance or invariants):
        errors.append(
            {
                "rule_id": "EXPORTED_APIS_REQUIRE_SPECS",
                "message": "Repo appears to contain exported/public APIs, but no ACCEPTANCE or INVARIANT blocks were found under spec_dirs.",
            }
        )

    # Rule: each spec file should contain at least one tagged block (keeps specs actionable).
    for f in md_files:
        rel = str(f.relative_to(repo_root))
        has_any = any(b.source_path == rel for b in blocks)
        if not has_any:
            errors.append({"rule_id": "SPEC_FILE_MISSING_BLOCKS", "file": rel, "message": "Spec file has no ACCEPTANCE or INVARIANT blocks."})

    # Rule: invariants must be measurable (MVP heuristic: require a code fence or an 'assert'/'expect').
    for b in invariants:
        text = b.text or ""
        measurable = b.has_code_fence or ("assert" in text) or ("expect" in text)
        if not measurable:
            errors.append(
                {
                    "rule_id": "INVARIANT_NOT_MEASURABLE",
                    "file": b.source_path,
                    "block_id": b.block_id,
                    "message": "INVARIANT block does not look measurable (missing code fence / assert / expect).",
                }
            )

    # Rule: vague terms must be tied to metrics (MVP heuristic).
    metric_re = re.compile(r"(\d+\s*(ms|s|sec|seconds|%|x|mb|gb))", re.IGNORECASE)
    for f in md_files:
        rel = str(f.relative_to(repo_root))
        txt = f.read_text(encoding="utf-8", errors="replace")
        low = txt.lower()
        for term in vague_terms:
            if term and term in low:
                if metric_re.search(txt) is None:
                    warnings.append(
                        {
                            "rule_id": "VAGUE_TERM_WITHOUT_METRIC",
                            "file": rel,
                            "message": f"Found vague term {term!r} but no obvious metric (ms/s/%/x/MB/GB) in this spec file.",
                        }
                    )

    # Rule: require edge-case tables (MVP heuristic: at least one markdown table per file that contains blocks).
    if require_tables:
        for f in md_files:
            rel = str(f.relative_to(repo_root))
            has_any = any(b.source_path == rel for b in blocks)
            if not has_any:
                continue
            txt = f.read_text(encoding="utf-8", errors="replace")
            if not _has_markdown_table(txt):
                errors.append({"rule_id": "MISSING_EDGE_CASE_TABLE", "file": rel, "message": "Spec file has blocks but no markdown table (edge cases)."})

    # Rule: threat model required for networked components (MVP heuristic).
    if require_threat:
        net_re = re.compile(r"\b(http|https|api|socket|network|request|server)\b", re.IGNORECASE)
        for f in md_files:
            rel = str(f.relative_to(repo_root))
            txt = f.read_text(encoding="utf-8", errors="replace")
            if net_re.search(txt) and ("threat model" not in txt.lower()):
                errors.append(
                    {
                        "rule_id": "MISSING_THREAT_MODEL",
                        "file": rel,
                        "message": "Spec references networked behavior but is missing a 'Threat model' section.",
                    }
                )

    def mk_questions(items: Iterable[dict[str, Any]], *, blocking: bool) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for it in items:
            rule = str(it.get("rule_id") or "SPEC_LINT")
            file = it.get("file")
            bid = it.get("block_id")
            msg = str(it.get("message") or "")
            parts = [f"SpecLint ({rule}): {msg}"]
            if file:
                parts.append(f"File: {file}")
            if bid:
                parts.append(f"Block: {bid}")
            q = " / ".join(parts)
            out.append({"question": q, "blocking": bool(blocking), "rule_id": rule, "file": file, "block_id": bid})
        return out

    questions: list[dict[str, Any]] = []
    if bool(config.get("auto_questions", True)) and errors:
        questions = mk_questions(errors, blocking=bool(config.get("blocking_questions", True)))

    report = {
        "ok": len(errors) == 0,
        "spec_dirs": list(spec_dirs),
        "stats": {
            "spec_files": len(md_files),
            "blocks_total": len(blocks),
            "acceptance_blocks": len(acceptance),
            "invariant_blocks": len(invariants),
            "api_counts": api_counts,
        },
        "errors": errors,
        "warnings": warnings,
        "questions": questions,
    }
    return report


