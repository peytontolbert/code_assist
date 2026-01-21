from __future__ import annotations

import ast
import re
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from code_assist.orchestrator.adr_rfc import build_adr_index
from code_assist.orchestrator.git_ops import git


_SPEC_TAG_RE = re.compile(r"^\s*(ACCEPTANCE|INVARIANT)\s*:\s*([A-Za-z0-9_.-]+)\s*$")


def _is_test_path(p: str) -> bool:
    if not p:
        return False
    if p.startswith("tests/") and p.endswith(".py"):
        return True
    name = p.rsplit("/", 1)[-1]
    return p.endswith(".py") and (name.startswith("test_") or name.endswith("_test.py"))


def _safe_read_text(path: Path, *, max_bytes: int) -> str | None:
    try:
        if int(path.stat().st_size) > int(max_bytes):
            return None
        return path.read_text(encoding="utf-8", errors="replace")
    except Exception:
        return None


def _iter_imports(py_text: str) -> list[str]:
    try:
        tree = ast.parse(py_text)
    except Exception:
        return []
    out: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for a in node.names:
                if a.name:
                    out.append(str(a.name))
        elif isinstance(node, ast.ImportFrom):
            if node.module:
                out.append(str(node.module))
    return out


def _scan_spec_blocks(*, repo_root: Path, spec_dirs: list[str], max_files: int, max_blocks: int, max_bytes: int) -> dict[str, Any]:
    spec_files: list[str] = []
    blocks_total = 0
    acceptance = 0
    invariants = 0
    blocks_sample: list[dict[str, Any]] = []

    for d in spec_dirs:
        base = (repo_root / d).resolve()
        if not base.exists() or not base.is_dir():
            continue
        for f in sorted(base.rglob("*.md")):
            if not f.is_file():
                continue
            try:
                rel = str(f.relative_to(repo_root)).replace("\\", "/")
            except Exception:
                continue

            # Bound read costs: skip huge markdown files.
            try:
                if int(f.stat().st_size) > int(max_bytes):
                    continue
            except Exception:
                continue

            spec_files.append(rel)
            if len(spec_files) > max(0, int(max_files)):
                spec_files = spec_files[: max(0, int(max_files))]
                break

            txt = f.read_text(encoding="utf-8", errors="replace")
            for ln in txt.splitlines():
                m = _SPEC_TAG_RE.match(ln)
                if not m:
                    continue
                tag = m.group(1)
                bid = m.group(2)
                blocks_total += 1
                if tag == "ACCEPTANCE":
                    acceptance += 1
                elif tag == "INVARIANT":
                    invariants += 1
                if len(blocks_sample) < 25:
                    blocks_sample.append({"tag": tag, "id": bid, "file": rel})
                if blocks_total >= max(0, int(max_blocks)):
                    break
            if blocks_total >= max(0, int(max_blocks)):
                break
        if blocks_total >= max(0, int(max_blocks)):
            break

    return {
        "spec_dirs": list(spec_dirs),
        "files_count": len(spec_files),
        "files": spec_files,
        "blocks_total": int(blocks_total),
        "acceptance_blocks": int(acceptance),
        "invariant_blocks": int(invariants),
        "blocks_sample": blocks_sample,
        "truncated": bool(blocks_total >= max(0, int(max_blocks)) or len(spec_files) >= max(0, int(max_files))),
    }


@dataclass(frozen=True)
class WorldModelBuilder:
    max_python_files: int = 500
    max_file_bytes: int = 200_000
    max_import_edges: int = 5_000
    max_test_files: int = 500
    max_spec_files: int = 200
    max_spec_blocks: int = 500

    def build(self, *, worktree: Path) -> dict[str, Any]:
        # Normalize to an absolute, resolved root for consistent relative-path calculations.
        root = worktree.resolve()
        head = ""
        try:
            head = git(worktree, ["rev-parse", "HEAD"], cwd=worktree).strip()
        except Exception:
            head = ""

        dirty = False
        try:
            s = git(worktree, ["status", "--porcelain"], cwd=worktree)
            dirty = bool((s or "").strip())
        except Exception:
            dirty = False

        tracked: list[str] = []
        try:
            tracked = git(worktree, ["ls-files"], cwd=worktree).splitlines()
        except Exception:
            tracked = []
        tracked = [p for p in tracked if p and not p.startswith(".code_assist/")]

        test_files = sorted([p for p in tracked if _is_test_path(p)])[: max(0, int(self.max_test_files))]

        spec_dirs = ["docs/spec", "spec"]
        specs = _scan_spec_blocks(
            repo_root=root,
            spec_dirs=spec_dirs,
            max_files=int(self.max_spec_files),
            max_blocks=int(self.max_spec_blocks),
            max_bytes=int(self.max_file_bytes),
        )

        py_files = sorted([p for p in tracked if p.endswith(".py") and not _is_test_path(p)])[: max(0, int(self.max_python_files))]

        import_edges: list[list[str]] = []
        seen_edges: set[tuple[str, str]] = set()
        for rel in py_files:
            abs_p = (root / rel).resolve()
            try:
                abs_p.relative_to(root)
            except Exception:
                continue
            txt = _safe_read_text(abs_p, max_bytes=int(self.max_file_bytes))
            if txt is None:
                continue
            for mod in _iter_imports(txt):
                key = (rel, mod)
                if key in seen_edges:
                    continue
                seen_edges.add(key)
                import_edges.append([rel, mod])
                if len(import_edges) >= max(0, int(self.max_import_edges)):
                    break
            if len(import_edges) >= max(0, int(self.max_import_edges)):
                break

        adr = None
        try:
            adr = build_adr_index(
                repo_root=root,
                doc_globs=["adr/**/*.md", "adrs/**/*.md", "docs/adr/**/*.md", "rfc/**/*.md", "docs/rfc/**/*.md"],
                max_files=25,
            )
        except Exception:
            adr = None

        return {
            "version": 1,
            "built_at_ms": int(time.time() * 1000),
            "git": {"head": head, "dirty": bool(dirty)},
            "tracked_files_count": int(len(tracked)),
            "tests": {"count": int(len(test_files)), "files": test_files},
            "specs": specs,
            "python": {
                "files_count": int(len(py_files)),
                "import_edges_count": int(len(import_edges)),
                "import_edges": import_edges,
            },
            "adr_rfc": adr,
        }


