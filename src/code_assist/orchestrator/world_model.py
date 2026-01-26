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
                # Include base module plus common "from X import Y" resolved candidates.
                base = str(node.module)
                out.append(base)
                for a in list(node.names or []):
                    nm = str(getattr(a, "name", "") or "").strip()
                    if not nm or nm == "*":
                        continue
                    # Candidate module path: X.Y (helps resolve internal imports more accurately).
                    out.append(f"{base}.{nm}")
    return out


def _scan_spec_blocks(
    *,
    repo_root: Path,
    spec_dirs: list[str],
    max_files: int,
    max_blocks: int,
    max_bytes: int,
    max_index_items: int,
) -> dict[str, Any]:
    spec_files: list[str] = []
    blocks_total = 0
    acceptance = 0
    invariants = 0
    blocks_sample: list[dict[str, Any]] = []
    blocks_index: dict[str, dict[str, Any]] = {}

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
            lines = txt.splitlines()
            for i, ln in enumerate(lines):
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
                if len(blocks_index) < max(0, int(max_index_items)) and bid not in blocks_index:
                    # Grab a tiny, human-readable summary from the next few non-empty, non-fence lines.
                    summary: list[str] = []
                    for j in range(i + 1, min(i + 8, len(lines))):
                        cand = (lines[j] or "").strip()
                        if not cand:
                            continue
                        if cand.startswith("```"):
                            continue
                        summary.append(cand)
                        if len(summary) >= 3:
                            break
                    blocks_index[bid] = {
                        "tag": tag,
                        "file": rel,
                        "line": int(i + 1),
                        "summary": " ".join(summary)[:240],
                    }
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
        "blocks_index_count": int(len(blocks_index)),
        "blocks_index": blocks_index,
        "truncated": bool(blocks_total >= max(0, int(max_blocks)) or len(spec_files) >= max(0, int(max_files))),
    }


def _top_level_dir(p: str) -> str:
    if not p:
        return ""
    if "/" not in p:
        return "."
    return p.split("/", 1)[0] or "."


def _is_valid_module_seg(seg: str) -> bool:
    if not seg or seg == ".":
        return False
    if not re.match(r"^[A-Za-z_][A-Za-z0-9_]*$", seg):
        return False
    return True


def _discover_python_packages(*, root: Path, tracked: list[str], max_nodes: int) -> tuple[list[str], set[str]]:
    """
    Returns (package_dirs, package_dir_set) where package_dirs are repo-relative dirs that are python packages.
    """
    pkg_dirs: set[str] = set()
    for rel in tracked:
        if not rel.endswith("/__init__.py"):
            continue
        d = rel[: -len("/__init__.py")]
        if not d:
            continue
        pkg_dirs.add(d)
        if len(pkg_dirs) >= max(0, int(max_nodes)):
            break
    out = sorted(pkg_dirs)
    return out, set(out)


def _module_name_for_file(*, rel_py: str, package_dirs: set[str]) -> str | None:
    """
    Best-effort mapping from repo-relative python file path to an importable module name.
    Heuristics:
    - If under src/, drop src/
    - Drop trailing __init__.py
    - Convert path segments to dotted name if segments look like valid identifiers
    """
    if not rel_py.endswith(".py"):
        return None
    p = rel_py.replace("\\", "/")
    if p.startswith("src/"):
        p = p[len("src/") :]
    if p.endswith("/__init__.py"):
        p = p[: -len("/__init__.py")]
    else:
        p = p[: -len(".py")]
    segs = [s for s in p.split("/") if s]
    if not segs:
        return None

    # If the file is inside a package hierarchy, allow; otherwise still allow if path is identifier-ish.
    # Validate all segs as module identifiers.
    if not all(_is_valid_module_seg(s) for s in segs):
        return None
    mod = ".".join(segs)
    return mod or None


def _resolve_internal_module(import_name: str, module_to_file: dict[str, str]) -> str | None:
    if not import_name:
        return None
    s = str(import_name).strip()
    if not s:
        return None
    # Prefer longest match (handles candidates like "pkg.mod.symbol").
    cur = s
    while cur:
        if cur in module_to_file:
            return module_to_file[cur]
        if "." not in cur:
            break
        cur = cur.rsplit(".", 1)[0]
    return None


@dataclass(frozen=True)
class WorldModelBuilder:
    max_python_files: int = 500
    max_file_bytes: int = 200_000
    max_import_edges: int = 5_000
    max_test_files: int = 500
    max_spec_files: int = 200
    max_spec_blocks: int = 500
    max_python_modules: int = 800
    max_internal_edges: int = 5_000
    max_repo_graph_nodes: int = 800
    max_spec_index_items: int = 400
    max_impact_items: int = 800

    def build_incremental(
        self,
        *,
        worktree: Path,
        previous_world_model: dict[str, Any] | None,
    ) -> dict[str, Any]:
        """
        Incrementally update world model (only changed files).
        
        Priority 2.3: Incremental World Model Updates from ARCHITECTURAL_IMPROVEMENTS.md.
        """
        if previous_world_model is None:
            return self.build(worktree=worktree)
        
        # Compute changed files
        try:
            previous_head = previous_world_model.get("git", {}).get("head", "") if isinstance(previous_world_model.get("git"), dict) else ""
            current_head = git(worktree, ["rev-parse", "HEAD"], cwd=worktree).strip()
            
            if previous_head == current_head:
                # No changes - return cached model
                return previous_world_model
            
            # Get changed files
            try:
                diff_output = git(worktree, ["diff", "--name-only", previous_head, current_head], cwd=worktree)
                changed_files = [f.strip() for f in diff_output.splitlines() if f.strip()]
            except Exception:
                # If diff fails, rebuild from scratch
                return self.build(worktree=worktree)
            
            if not changed_files:
                # No file changes - return cached model
                return previous_world_model
            
        except Exception:
            # If we can't compute changes, rebuild from scratch
            return self.build(worktree=worktree)
        
        # For now, if there are changes, rebuild from scratch
        # TODO: In future, implement true incremental updates (only update changed file entries)
        # This is a conservative approach that maintains correctness
        return self.build(worktree=worktree)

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

        # spec/ = orchestrator/task metadata (contracts, objective contracts), NOT repository docs
        spec_dirs = ["spec"]
        specs = _scan_spec_blocks(
            repo_root=root,
            spec_dirs=spec_dirs,
            max_files=int(self.max_spec_files),
            max_blocks=int(self.max_spec_blocks),
            max_bytes=int(self.max_file_bytes),
            max_index_items=int(self.max_spec_index_items),
        )

        py_files = sorted([p for p in tracked if p.endswith(".py") and not _is_test_path(p)])[: max(0, int(self.max_python_files))]

        # --- Repo graph (lightweight, queryable) ---
        top_dirs: dict[str, int] = {}
        ext_counts: dict[str, int] = {}
        for p in tracked[: max(0, int(self.max_repo_graph_nodes))]:
            d = _top_level_dir(p)
            top_dirs[d] = int(top_dirs.get(d, 0)) + 1
            ext = ""
            if "." in p.rsplit("/", 1)[-1]:
                ext = "." + p.rsplit(".", 1)[-1].lower()
            ext_counts[ext] = int(ext_counts.get(ext, 0)) + 1

        pkg_dirs, pkg_dir_set = _discover_python_packages(root=root, tracked=tracked, max_nodes=int(self.max_repo_graph_nodes))
        module_to_file: dict[str, str] = {}
        file_to_module: dict[str, str] = {}
        for rel in sorted([p for p in tracked if p.endswith(".py") and not _is_test_path(p)])[: max(0, int(self.max_python_modules))]:
            mod = _module_name_for_file(rel_py=rel, package_dirs=pkg_dir_set)
            if not mod:
                continue
            if mod not in module_to_file:
                module_to_file[mod] = rel
            if rel not in file_to_module:
                file_to_module[rel] = mod

        # --- Dependency graph (imports -> resolved internal edges) ---
        import_edges: list[dict[str, Any]] = []
        internal_edges: list[list[str]] = []
        seen_import_edges: set[tuple[str, str]] = set()
        seen_internal_edges: set[tuple[str, str]] = set()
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
                if key in seen_import_edges:
                    continue
                seen_import_edges.add(key)
                resolved = _resolve_internal_module(mod, module_to_file)
                import_edges.append({"from": rel, "import": mod, "resolved_internal": resolved})
                if resolved:
                    ik = (rel, resolved)
                    if ik not in seen_internal_edges:
                        seen_internal_edges.add(ik)
                        internal_edges.append([rel, resolved])
                if len(import_edges) >= max(0, int(self.max_import_edges)):
                    break
            if len(import_edges) >= max(0, int(self.max_import_edges)):
                break
            if len(internal_edges) >= max(0, int(self.max_internal_edges)):
                break

        # Deterministic adjacency lists (bounded).
        internal_deps: dict[str, list[str]] = {p: [] for p in py_files}
        internal_rdeps: dict[str, list[str]] = {p: [] for p in py_files}
        for a, b in internal_edges:
            if a in internal_deps and len(internal_deps[a]) < 50:
                internal_deps[a].append(b)
            if b in internal_rdeps and len(internal_rdeps[b]) < 50:
                internal_rdeps[b].append(a)
        for k in list(internal_deps.keys()):
            internal_deps[k] = sorted(set(internal_deps[k]))
        for k in list(internal_rdeps.keys()):
            internal_rdeps[k] = sorted(set(internal_rdeps[k]))

        # --- Test map (tests -> internal deps) ---
        test_imports: dict[str, list[str]] = {}
        internal_to_tests: dict[str, list[str]] = {p: [] for p in py_files}
        for t in test_files:
            abs_t = (root / t).resolve()
            try:
                abs_t.relative_to(root)
            except Exception:
                continue
            txt = _safe_read_text(abs_t, max_bytes=int(self.max_file_bytes))
            if txt is None:
                continue
            deps: list[str] = []
            for mod in _iter_imports(txt):
                resolved = _resolve_internal_module(mod, module_to_file)
                if resolved and resolved in internal_to_tests:
                    deps.append(resolved)
            deps = sorted(set(deps))[:200]
            test_imports[t] = deps
            for dep in deps:
                if len(internal_to_tests.get(dep, [])) < 50:
                    internal_to_tests[dep].append(t)
        for k in list(internal_to_tests.keys()):
            internal_to_tests[k] = sorted(set(internal_to_tests[k]))

        # --- Change impact map (reverse deps + tests that cover) ---
        impact: dict[str, Any] = {}
        for rel in py_files[: max(0, int(self.max_impact_items))]:
            rdeps = list(internal_rdeps.get(rel, []))
            tests_cov = list(internal_to_tests.get(rel, []))
            impact[rel] = {
                "dependents_count": int(len(rdeps)),
                "dependents_sample": rdeps[:10],
                "tests_count": int(len(tests_cov)),
                "tests_sample": tests_cov[:10],
            }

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
            "version": 2,
            "built_at_ms": int(time.time() * 1000),
            "git": {"head": head, "dirty": bool(dirty)},
            "tracked_files_count": int(len(tracked)),
            "tests": {"count": int(len(test_files)), "files": test_files},
            "specs": specs,
            "python": {
                "files_count": int(len(py_files)),
                "import_edges_count": int(len(import_edges)),
                "import_edges": import_edges,
                "modules_count": int(len(module_to_file)),
                "module_to_file": module_to_file,
            },
            # Richer "world model" sections (as described in ASI.md).
            "repo_graph": {
                "top_level_dirs": {k: int(top_dirs[k]) for k in sorted(top_dirs.keys())},
                "file_extensions": {k: int(ext_counts[k]) for k in sorted(ext_counts.keys())},
                "python_package_dirs": pkg_dirs[: max(0, int(self.max_repo_graph_nodes))],
            },
            "dependency_graph": {
                "internal_edges_count": int(len(internal_edges)),
                "internal_edges": internal_edges[: max(0, int(self.max_internal_edges))],
                "internal_deps": internal_deps,
                "internal_reverse_deps": internal_rdeps,
            },
            "test_map": {
                "tests_count": int(len(test_files)),
                "test_to_internal_deps": test_imports,
            },
            "invariants_map": {
                "specs": {
                    "acceptance_blocks": int((specs or {}).get("acceptance_blocks") or 0),
                    "invariant_blocks": int((specs or {}).get("invariant_blocks") or 0),
                    "blocks_index_count": int((specs or {}).get("blocks_index_count") or 0),
                    "blocks_index": (specs or {}).get("blocks_index") or {},
                }
            },
            "change_impact_map": {
                "python_files_covered": int(len(impact)),
                "impact": impact,
            },
            "adr_rfc": adr,
        }


