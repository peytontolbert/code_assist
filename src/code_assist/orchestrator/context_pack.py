from __future__ import annotations

import json
import re
import shutil
import subprocess
import hashlib
from pathlib import PurePosixPath
from pathlib import Path
from typing import Any, Optional

from code_assist.orchestrator.git_ops import git
from code_assist.orchestrator.knowledge import SQLiteKnowledgeStore
from code_assist.orchestrator.models import PlanNode, Task, TaskPlan
from code_assist.orchestrator.redaction import redact_json
from code_assist.orchestrator.node_contract_compiler import NodeContract
from code_assist.orchestrator.config import DomainKnowledgeSettings, OrchestratorDocsSettings, WorldModelSettings
from code_assist.orchestrator.adr_rfc import build_adr_index
from code_assist.orchestrator.world_model import WorldModelBuilder
from code_assist.retrieval.indexer import RepoIndexer
from code_assist.retrieval.retriever import RepoRetriever
from code_assist.orchestrator.blackboard_store import SQLiteBlackboardStore
from code_assist.orchestrator.blackboard_models import ArtifactType, KnowledgeSource


class ContextPackCompiler:
    def __init__(
        self,
        repo: Path,
        artifacts_dir: Path,
        profiles_dir: Path,
        *,
        knowledge: SQLiteKnowledgeStore | None = None,
        blackboard: SQLiteBlackboardStore | None = None,
        domain_knowledge: DomainKnowledgeSettings | None = None,
        orchestrator_docs: OrchestratorDocsSettings | None = None,
        world_model: WorldModelSettings | None = None,
    ):
        self.repo = repo
        self.artifacts_dir = artifacts_dir
        self.profiles_dir = profiles_dir
        self.knowledge = knowledge
        self.blackboard = blackboard
        self.domain_knowledge = domain_knowledge or DomainKnowledgeSettings()
        self.orchestrator_docs = orchestrator_docs or OrchestratorDocsSettings()
        self.world_model = world_model or WorldModelSettings()
        self._indexer = RepoIndexer(store=knowledge) if knowledge is not None else None
        self._retriever = RepoRetriever(store=knowledge) if knowledge is not None else None

    def _compute_context_pack_cache_key(
        self,
        *,
        task_id: str,
        verify_profile: str,
        node_id: str | None,
        worktree: Path | None,
        pack_kind: str,
    ) -> str:
        """Compute cache key for context pack (Priority 2.1: Context Pack Caching)."""
        import hashlib
        key_parts = [
            f"task_id:{task_id}",
            f"verify_profile:{verify_profile}",
            f"node_id:{node_id or 'none'}",
            f"pack_kind:{pack_kind}",
        ]
        if worktree:
            try:
                head = git(self.repo, ["rev-parse", "HEAD"], cwd=worktree).strip()
                key_parts.append(f"head:{head}")
            except Exception:
                pass
        key_str = "|".join(key_parts)
        return hashlib.sha256(key_str.encode("utf-8")).hexdigest()[:32]

    def compile(
        self,
        *,
        task: Task,
        verify_profile: str,
        failure_bundle: dict[str, Any] | None,
        chat_history: list[dict[str, Any] | None] = None,
        worktree: Optional[Path] = None,
        plan: TaskPlan | None = None,
        node: PlanNode | None = None,
        node_contract: NodeContract | None = None,
        pack_kind: str = "execution",
        out_name: str = "context_pack.json",
        planner_search: dict[str, Any] | None = None,
    ) -> Path:
        """
        Deterministic 'context pack' artifact.

        MVP: task spec + small repo map + verify profile + last failure bundle.
        
        Priority 2.1: Context Pack Caching - caches compiled context packs to avoid redundant computation.
        """
        # Priority 2.1: Context Pack Caching
        cache_key = self._compute_context_pack_cache_key(
            task_id=task.task_id,
            verify_profile=verify_profile,
            node_id=node.node_id if node else None,
            worktree=worktree,
            pack_kind=pack_kind,
        )
        
        # Check cache (only if we have a knowledge store and clean worktree)
        if self.knowledge is not None and worktree:
            try:
                head = git(self.repo, ["rev-parse", "HEAD"], cwd=worktree).strip()
                dirty = False
                try:
                    s = git(self.repo, ["status", "--porcelain"], cwd=worktree)
                    dirty = bool((s or "").strip())
                except Exception:
                    dirty = True
                
                # Only use cache for clean worktrees
                if head and not dirty:
                    cached_path = self.knowledge.get_task_kv(task_id=task.task_id, key=f"context_pack_cache:{cache_key}")
                    if cached_path and isinstance(cached_path, str):
                        cached_file = Path(cached_path)
                        if cached_file.exists() and cached_file.is_file():
                            # Verify the cached file is still valid (check HEAD matches)
                            try:
                                cached_data = json.loads(cached_file.read_text(encoding="utf-8"))
                                cached_head = cached_data.get("worktree", {}).get("head", "") if isinstance(cached_data, dict) else ""
                                if cached_head == head:
                                    return cached_file
                            except Exception:
                                pass
            except Exception:
                pass  # Cache miss - continue with compilation
        
        repo_files = git(self.repo, ["ls-files"]).splitlines()
        repo_map = {
            "repo_root": str(self.repo),
            "tracked_files_count": len(repo_files),
            "tracked_files_sample": repo_files[:200],
        }

        profile_path = self.profiles_dir / f"{verify_profile}.json"
        profile_json = json.loads(profile_path.read_text(encoding="utf-8")) if profile_path.exists() else None

        worktree_meta: dict[str, Any] | None = None
        snippets: list[dict[str, Any]] = []
        failure_log_tails: list[dict[str, Any]] = []
        if worktree is not None:
            try:
                head = git(worktree, ["rev-parse", "HEAD"], cwd=worktree)
                diff = git(worktree, ["diff", "--stat"], cwd=worktree)
                diff_full = git(worktree, ["diff"], cwd=worktree)
                if len(diff_full) > 50_000:
                    diff_full = diff_full[:50_000] + "\n... (truncated)\n"
                worktree_meta = {
                    "path": str(worktree),
                    "head": head,
                    "diff_stat": diff,
                    "diff": diff_full,
                }
            except Exception:
                worktree_meta = {"path": str(worktree)}

        # Extract useful excerpts from the failure bundle.
        primary_error = None
        log_refs: list[str] = []
        if failure_bundle is not None:
            verdict = failure_bundle.get("verdict") if isinstance(failure_bundle, dict) else None
            if isinstance(verdict, dict):
                primary_error = verdict.get("primary_error")
                log_refs = list(verdict.get("log_refs") or [])

        def tail_text(p: Path, limit_chars: int = 8000) -> str:
            try:
                txt = p.read_text(encoding="utf-8", errors="replace")
            except Exception:
                return ""
            if len(txt) <= limit_chars:
                return txt
            return txt[-limit_chars:]

        for ref in log_refs[:5]:
            # Security: only read log tails from within the artifacts directory (defense-in-depth).
            try:
                p = Path(ref).resolve(strict=False)
                p.relative_to(self.artifacts_dir.resolve())
            except Exception:
                continue
            if p.exists():
                failure_log_tails.append({"path": str(p), "tail": tail_text(p)})

        def _read_excerpt(*, abs_path: Path, max_chars: int) -> str:
            try:
                txt = abs_path.read_text(encoding="utf-8", errors="replace")
            except Exception:
                return ""
            if len(txt) > max_chars:
                return txt[:max_chars] + "\n... (truncated)\n"
            return txt

        def _select_tracked_by_globs(*, tracked: list[str], globs: list[str]) -> list[str]:
            out: list[str] = []
            seen: set[str] = set()
            def _match(rel: str, g: str) -> bool:
                """
                pathlib's PurePath.match does NOT treat `**` like typical globstar in all cases
                (e.g. 'spec/**/*.md' does not match 'spec/x.md').
                We support a practical subset by also trying a "collapsed" glob where '/**/' becomes '/'.
                """
                gg = (g or "").strip()
                if not gg:
                    return False
                p = PurePosixPath(rel)
                try:
                    if p.match(gg):
                        return True
                except Exception:
                    pass
                if "/**/" in gg:
                    try:
                        if p.match(gg.replace("/**/", "/")):
                            return True
                    except Exception:
                        return False
                return False

            for rel in tracked:
                if rel in seen:
                    continue
                if any(_match(rel, g) for g in globs):
                    seen.add(rel)
                    out.append(rel)
            return out

        # --- Domain knowledge (repo-authored; opt-in) ---
        dk = self.domain_knowledge
        is_planning = str(pack_kind).strip().lower() == "planning"
        is_docs_profile = "docs" in str(verify_profile).strip().lower()
        # Planning packs must stay compact; they feed the planner agent which is sensitive to
        # prompt prefill cost. For docs-focused verification profiles, keep packs compact too
        # (both planning + execution) to avoid huge prefill/attention memory spikes.
        # We keep this deterministic by applying caps here (without mutating the underlying config object).
        dk_max_files = max(0, int(getattr(dk, "max_files", 25) or 0))
        dk_max_excerpt_chars = max(0, int(getattr(dk, "max_excerpt_chars", 4000) or 0))
        dk_top_k_snippets = max(0, int(getattr(dk, "top_k_snippets", 8) or 0))
        if is_docs_profile:
            dk_max_files = min(dk_max_files, 15)
            dk_max_excerpt_chars = min(dk_max_excerpt_chars, 2000)
            dk_top_k_snippets = min(dk_top_k_snippets, 8)
        if is_planning:
            dk_max_files = min(dk_max_files, 10)
            dk_max_excerpt_chars = min(dk_max_excerpt_chars, 1200)
            dk_top_k_snippets = min(dk_top_k_snippets, 5)
        dk_artifacts: dict[str, Any] = {
            "enabled": bool(getattr(dk, "enabled", False)),
            "config": dk.model_dump(mode="json"),
            "effective_config": {
                **dk.model_dump(mode="json"),
                "max_files": dk_max_files,
                "max_excerpt_chars": dk_max_excerpt_chars,
                "top_k_snippets": dk_top_k_snippets,
            },
            "pinned_docs": [],
            "dependency_manifests": [],
            "retrieval_snippets": [],
            "adr_rfc": None,
            "errors": [],
        }

        def rg_search(pattern: str) -> list[dict[str, Any]]:
            if worktree is None:
                return []
            if shutil.which("rg") is None:
                return []
            # Keep it deterministic and small.
            try:
                proc = subprocess.run(
                    ["rg", "-n", "--no-heading", "--max-count", "50", pattern, "."],
                    cwd=str(worktree),
                    capture_output=True,
                    text=True,
                    timeout=8,
                )
            except subprocess.TimeoutExpired:
                return []
            if proc.returncode not in (0, 1):  # 1 = no matches
                return []
            hits: list[dict[str, Any]] = []
            for line in proc.stdout.splitlines()[:50]:
                # path:line:content
                parts = line.split(":", 2)
                if len(parts) != 3:
                    continue
                hits.append({"path": parts[0], "line": int(parts[1]), "text": parts[2]})
            return hits

        rg_queries: list[dict[str, Any]] = []
        if isinstance(primary_error, str) and primary_error.strip():
            # Try the exception type or assertion line as a query.
            first_line = primary_error.strip().splitlines()[0][:200]
            rg_queries.append({"pattern": first_line, "hits": rg_search(first_line)})
            # Also search for "E   ..." pytest lines if present.
            m = re.search(r"^E\\s+(.+)$", primary_error, flags=re.MULTILINE)
            if m:
                pat = m.group(1)[:200]
                rg_queries.append({"pattern": pat, "hits": rg_search(pat)})

        # Attempt to extract file:line references from primary_error and embed snippets.
        if worktree is not None and isinstance(primary_error, str):
            # Patterns: "path.py:123:" and 'File "path.py", line 123'
            fl_pairs: set[tuple[str, int]] = set()
            for m in re.finditer(r"([A-Za-z0-9_./-]+\.py):(\d+)", primary_error):
                fl_pairs.add((m.group(1), int(m.group(2))))
            for m in re.finditer(r'File "([^"]+\.py)", line (\d+)', primary_error):
                fl_pairs.add((m.group(1), int(m.group(2))))

            for file_path, line in sorted(fl_pairs)[:8]:
                rel = file_path
                # Normalize common pytest prefixes like worktree absolute paths.
                try:
                    rel_path = Path(rel)
                    if rel_path.is_absolute():
                        try:
                            rel = str(rel_path.relative_to(worktree))
                        except Exception:
                            rel = rel_path.name
                except Exception:
                    pass
                candidate = (worktree / rel).resolve()
                # Security: only read snippets from files within the worktree.
                try:
                    candidate.relative_to(worktree.resolve())
                except Exception:
                    continue
                if not candidate.exists() or not candidate.is_file():
                    continue
                lines = candidate.read_text(encoding="utf-8", errors="replace").splitlines()
                start = max(1, line - 20)
                end = min(len(lines), line + 20)
                excerpt = "\n".join(f"{i+1}: {lines[i]}" for i in range(start - 1, end))
                snippets.append(
                    {
                        "path": rel,
                        "start_line": start,
                        "end_line": end,
                        "focus_line": line,
                        "excerpt": excerpt,
                    }
                )

        retrieval_snippets: list[dict[str, Any]] = []
        episodic_memory: list[dict[str, Any]] = []
        skill_artifacts: list[dict[str, Any]] = []
        index_stats: dict[str, Any] | None = None
        if worktree is not None and self.knowledge is not None and self._indexer is not None and self._retriever is not None:
            try:
                st = self._indexer.refresh(worktree=worktree)
                index_stats = {
                    "files_seen": st.files_seen,
                    "files_indexed": st.files_indexed,
                    "files_updated": st.files_updated,
                    "files_deleted": st.files_deleted,
                    "chunks_written": st.chunks_written,
                }
                query_text = "\n".join([task.objective or "", primary_error or ""]).strip()
                
                # Use contract-derived action space to filter search results (ASI-aligned)
                # This ensures search respects contract-derived constraints (Component #1)
                path_allow_globs: list[str] | None = None
                if node_contract and node_contract.action_space:
                    # If action space has allowed_prefixes, use them to filter search
                    allowed = node_contract.action_space.allowed_prefixes
                    if allowed:
                        # Convert prefixes to glob patterns for retriever
                        path_allow_globs = [p if p.endswith("/") or p.endswith("*") else f"{p}*" for p in allowed]
                
                hits = self._retriever.search(query_text=query_text, top_k=8, path_allow_globs=path_allow_globs)
                retrieval_snippets = [
                    {
                        "path": h.path,
                        "start_line": h.start_line,
                        "end_line": h.end_line,
                        "score": h.score,
                        "excerpt": h.excerpt,
                    }
                    for h in hits
                ]
                episodic_memory = self.knowledge.retrieve_episodic_memory(
                    task_type=task.task_type, query_text=query_text, limit=3
                )
                skill_artifacts = self.knowledge.retrieve_skill_artifacts(
                    task_type=task.task_type, query_text=query_text, limit=3
                )

                if dk.enabled:
                    # Pinned docs (always include).
                    tracked = git(worktree, ["ls-files"], cwd=worktree).splitlines()
                    tracked = [p for p in tracked if p and not p.startswith(".code_assist/")]
                    pinned = _select_tracked_by_globs(tracked=tracked, globs=list(dk.always_include_globs or []))
                    pinned = pinned[:dk_max_files]
                    for rel in pinned:
                        abs_path = (worktree / rel).resolve()
                        try:
                            if not abs_path.is_file():
                                continue
                            if int(abs_path.stat().st_size) > int(dk.max_file_bytes):
                                continue
                            dk_artifacts["pinned_docs"].append(
                                {"path": rel, "excerpt": _read_excerpt(abs_path=abs_path, max_chars=dk_max_excerpt_chars)}
                            )
                        except Exception:
                            continue

                    # Dependency manifests (small, deterministic set).
                    if dk.include_dependency_manifests:
                        manifest_candidates = [
                            "pyproject.toml",
                            "requirements.txt",
                            "requirements-dev.txt",
                            "requirements-dev.in",
                            "requirements.in",
                            "setup.cfg",
                            "setup.py",
                            "Pipfile",
                            "Pipfile.lock",
                            "poetry.lock",
                            "package.json",
                            "package-lock.json",
                            "pnpm-lock.yaml",
                            "yarn.lock",
                            "Cargo.toml",
                            "Cargo.lock",
                            "go.mod",
                            "go.sum",
                        ]
                        for rel in manifest_candidates:
                            abs_path = (worktree / rel).resolve()
                            if not abs_path.exists() or not abs_path.is_file():
                                continue
                            try:
                                if int(abs_path.stat().st_size) > int(dk.max_file_bytes):
                                    continue
                                dk_artifacts["dependency_manifests"].append(
                                    {"path": rel, "excerpt": _read_excerpt(abs_path=abs_path, max_chars=dk_max_excerpt_chars)}
                                )
                            except Exception:
                                continue

                    # Doc-only retrieval (scoped to include_globs).
                    # Note: include_globs covers both:
                    # - docs/ = Repository documentation (user-facing)
                    # - spec/ = Orchestrator/task metadata (contracts, objective contracts)
                    allow_globs = list(dk.include_globs or [])
                    # Use same query_text, but cap results separately.
                    doc_hits = self._retriever.search(
                        query_text=query_text,
                        top_k=dk_top_k_snippets,
                        path_allow_globs=allow_globs if allow_globs else None,
                    )
                    dk_artifacts["retrieval_snippets"] = [
                        {
                            "path": h.path,
                            "start_line": h.start_line,
                            "end_line": h.end_line,
                            "score": h.score,
                            "excerpt": h.excerpt,
                        }
                        for h in doc_hits
                    ]

                    # ADR/RFC tag index (small, structured constraints).
                    try:
                        dk_artifacts["adr_rfc"] = build_adr_index(
                            repo_root=worktree,
                            doc_globs=[
                                "adr/**/*.md",
                                "adrs/**/*.md",
                                "docs/adr/**/*.md",
                                "rfc/**/*.md",
                                "docs/rfc/**/*.md",
                            ],
                            max_files=max(1, min(25, dk_max_files)),
                        )
                    except Exception:
                        dk_artifacts["adr_rfc"] = None
            except Exception:
                # Best-effort; keep pack compilation resilient.
                retrieval_snippets = []
                episodic_memory = []
                skill_artifacts = []
                index_stats = None
                if dk.enabled:
                    dk_artifacts["errors"].append("domain_knowledge_failed")

        # --- Orchestrator-generated specs (AI-produced; not git-tracked) ---
        od = self.orchestrator_docs
        orch_docs: dict[str, Any] = {
            "enabled": bool(getattr(od, "enabled", False)),
            "config": od.model_dump(mode="json"),
            "docs": [],
            "errors": [],
        }
        if bool(getattr(od, "enabled", False)):
            try:
                root = Path(str(getattr(od, "root_dir", ".code_assist/orchestrator_docs")))
                if not root.is_absolute():
                    root = (self.repo / root).resolve()
                if root.exists() and root.is_dir():
                    include_globs = list(getattr(od, "include_globs", []) or [])
                    max_files = int(getattr(od, "max_files", 15))
                    max_file_bytes = int(getattr(od, "max_file_bytes", 120_000))
                    max_excerpt = int(getattr(od, "max_excerpt_chars", 4000))
                    if is_docs_profile:
                        max_files = min(max_files, 12)
                        max_excerpt = min(max_excerpt, 2000)
                    if is_planning:
                        max_files = min(max_files, 8)
                        max_excerpt = min(max_excerpt, 1200)

                    # Deterministic enumeration: sort by relative path.
                    files: list[Path] = sorted([p for p in root.rglob("*") if p.is_file()], key=lambda p: str(p))

                    def _glob_match(abs_path: Path) -> bool:
                        if not include_globs:
                            return True
                        try:
                            rel = str(abs_path.relative_to(root).as_posix())
                        except Exception:
                            rel = abs_path.name
                        pos = PurePosixPath(rel)
                        for g in include_globs:
                            gg = (g or "").strip()
                            if not gg:
                                continue
                            try:
                                if pos.match(gg):
                                    return True
                            except Exception:
                                continue
                        return False

                    picked: list[Path] = []
                    for p in files:
                        if not _glob_match(p):
                            continue
                        try:
                            if int(p.stat().st_size) > max_file_bytes:
                                continue
                        except Exception:
                            continue
                        picked.append(p)
                        if len(picked) >= max_files:
                            break

                    for p in picked:
                        try:
                            rel = str(p.relative_to(self.repo).as_posix())
                        except Exception:
                            rel = str(p)
                        orch_docs["docs"].append({"path": rel, "excerpt": _read_excerpt(abs_path=p, max_chars=max_excerpt)})
            except Exception:
                orch_docs["errors"].append("orchestrator_docs_failed")

        # --- Incident lifecycle artifacts (always-on incident loop) ---
        incident: dict[str, Any] | None = None
        try:
            base = (self.artifacts_dir / task.task_id / "incident").resolve()
            if base.exists() and base.is_dir():
                items: list[dict[str, Any]] = []
                for p in sorted([x for x in base.rglob("*.json") if x.is_file()], key=lambda x: (x.parent.name, x.name)):
                    try:
                        txt = p.read_text(encoding="utf-8", errors="replace")
                        if len(txt) > 8000:
                            txt = txt[:8000] + "\n... (truncated)\n"
                        rel = str(p.relative_to(self.artifacts_dir / task.task_id))
                        # Keep as JSON when possible for easy agent consumption.
                        try:
                            obj = json.loads(txt)
                        except Exception:
                            obj = txt
                        items.append({"path": rel, "data": obj})
                    except Exception:
                        continue
                    if len(items) >= 20:
                        break
                incident = {"artifacts": items, "artifacts_count": len(items)}
        except Exception:
            incident = None

        # --- World model (persistent, cached by HEAD) ---
        world_model_obj: dict[str, Any] | None = None
        # Planning packs: omit world_model by default (it can be very large and pushes planner prompts
        # into 100k+ tokens even with chunk wrappers).
        # Docs-focused profiles: omit world_model in execution packs too; it isn't needed for docs gates
        # and it commonly dominates token/memory budgets.
        if (not is_planning) and (not is_docs_profile) and worktree is not None and bool(getattr(self.world_model, "enabled", True)):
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
            # Cache key must include HEAD so concurrent tasks on different commits don't overwrite each other.
            # We also include dirty bit; but we only *persist/reuse* when clean (dirty worktrees can change without HEAD changing).
            cache_key = f"head:{head}:dirty:{1 if dirty else 0}"
            can_persist = bool(self.knowledge is not None and head and (not dirty))
            if can_persist:
                try:
                    cached = self.knowledge.get_world_model(key=cache_key)
                except Exception:
                    cached = None
                cache_invalid = False
                if isinstance(cached, dict) and cached:
                    # Defensive validation: ensure cached entry matches this worktree's HEAD/dirty.
                    try:
                        git_meta = cached.get("git") if isinstance(cached.get("git"), dict) else {}
                        cached_head = str((git_meta or {}).get("head") or "").strip()
                        cached_dirty = bool((git_meta or {}).get("dirty"))
                    except Exception:
                        cached_head = ""
                        cached_dirty = True
                    if cached_head == head and (not cached_dirty):
                        world_model_obj = cached
                    else:
                        # Treat invalid cached objects as a cache miss.
                        cached = None
                        cache_invalid = True

                if world_model_obj is None:
                    try:
                        b = WorldModelBuilder(
                            max_python_files=int(getattr(self.world_model, "max_python_files", 500)),
                            max_file_bytes=int(getattr(self.world_model, "max_file_bytes", 200_000)),
                            max_import_edges=int(getattr(self.world_model, "max_import_edges", 5000)),
                            max_test_files=int(getattr(self.world_model, "max_test_files", 500)),
                            max_spec_files=int(getattr(self.world_model, "max_spec_files", 200)),
                            max_spec_blocks=int(getattr(self.world_model, "max_spec_blocks", 500)),
                            max_python_modules=int(getattr(self.world_model, "max_python_modules", 800)),
                            max_internal_edges=int(getattr(self.world_model, "max_internal_edges", 5000)),
                            max_repo_graph_nodes=int(getattr(self.world_model, "max_repo_graph_nodes", 800)),
                            max_spec_index_items=int(getattr(self.world_model, "max_spec_index_items", 400)),
                            max_impact_items=int(getattr(self.world_model, "max_impact_items", 800)),
                        )
                        # Priority 2.3: Try incremental build first
                        try:
                            previous_wm = None
                            if not cache_invalid:
                                previous_wm = self.knowledge.get_world_model(key="latest") if self.knowledge else None
                            wm = b.build_incremental(worktree=worktree, previous_world_model=previous_wm)
                        except Exception:
                            # Fallback to full build if incremental fails
                            wm = b.build(worktree=worktree)
                        # Persist only if the built model still matches the clean HEAD we keyed on.
                        try:
                            git_meta = wm.get("git") if isinstance(wm.get("git"), dict) else {}
                            built_head = str((git_meta or {}).get("head") or "").strip()
                            built_dirty = bool((git_meta or {}).get("dirty"))
                        except Exception:
                            built_head = ""
                            built_dirty = True
                        if built_head == head and (not built_dirty):
                            self.knowledge.set_world_model(value=wm, key=cache_key)
                            # Best-effort convenience alias for debugging/ops.
                            try:
                                self.knowledge.set_world_model(value=wm, key="latest")
                            except Exception:
                                pass
                        world_model_obj = wm
                    except Exception:
                        world_model_obj = None
            else:
                # Dirty/unknown HEAD or no knowledge store: build best-effort but don't persist.
                try:
                    b = WorldModelBuilder(
                        max_python_files=int(getattr(self.world_model, "max_python_files", 500)),
                        max_file_bytes=int(getattr(self.world_model, "max_file_bytes", 200_000)),
                        max_import_edges=int(getattr(self.world_model, "max_import_edges", 5000)),
                        max_test_files=int(getattr(self.world_model, "max_test_files", 500)),
                        max_spec_files=int(getattr(self.world_model, "max_spec_files", 200)),
                        max_spec_blocks=int(getattr(self.world_model, "max_spec_blocks", 500)),
                        max_python_modules=int(getattr(self.world_model, "max_python_modules", 800)),
                        max_internal_edges=int(getattr(self.world_model, "max_internal_edges", 5000)),
                        max_repo_graph_nodes=int(getattr(self.world_model, "max_repo_graph_nodes", 800)),
                        max_spec_index_items=int(getattr(self.world_model, "max_spec_index_items", 400)),
                        max_impact_items=int(getattr(self.world_model, "max_impact_items", 800)),
                    )
                    world_model_obj = b.build(worktree=worktree)
                except Exception:
                    world_model_obj = None

        # --- File hashes (evidence support) ---
        # Keep this small and deterministic: hash only files we already excerpt/include in the pack.
        file_hashes: dict[str, str] = {}

        def _sha256_text(txt: str) -> str:
            return hashlib.sha256(txt.encode("utf-8", errors="ignore")).hexdigest()

        try:
            if worktree is not None:
                # Snippet source files.
                for s in snippets:
                    p = str(s.get("path") or "").strip()
                    if not p or p in file_hashes:
                        continue
                    abs_p = (worktree / p).resolve()
                    try:
                        abs_p.relative_to(worktree.resolve())
                    except Exception:
                        continue
                    if abs_p.exists() and abs_p.is_file():
                        file_hashes[p] = _sha256_text(abs_p.read_text(encoding="utf-8", errors="replace"))
        except Exception:
            file_hashes = dict(file_hashes)

        try:
            # Orchestrator docs excerpts (repo-relative absolute paths).
            for d in list((orch_docs or {}).get("docs") or []):
                p = str(d.get("path") or "").strip()
                if not p or p in file_hashes:
                    continue
                abs_p = (self.repo / p).resolve()
                try:
                    abs_p.relative_to(self.repo.resolve())
                except Exception:
                    continue
                if abs_p.exists() and abs_p.is_file():
                    file_hashes[p] = _sha256_text(abs_p.read_text(encoding="utf-8", errors="replace"))
        except Exception:
            file_hashes = dict(file_hashes)

        # Include contract-derived action space if available (ASI-aligned)
        node_action_space: dict[str, Any] | None = None
        if node_contract and node_contract.action_space:
            node_action_space = {
                "allowed_prefixes": node_contract.action_space.allowed_prefixes,
                "can_modify_files": node_contract.action_space.can_modify_files,
                "derivation_reason": node_contract.action_space.derivation_reason,
            }

        pack = {
            "kind": str(pack_kind),
            "task": task.model_dump(mode="json"),
            "verify_profile": verify_profile,
            "verify_profile_json": profile_json,
            "plan": plan.model_dump(mode="json") if plan is not None else None,
            "plan_node": node.model_dump(mode="json") if node is not None else None,
            "node_action_space": node_action_space,  # Contract-derived action space (ASI-aligned)
            "repo_map": repo_map,
            "worktree": worktree_meta,
            "failure_bundle": failure_bundle,
            "chat_history": chat_history or [],
            "failure_log_tails": failure_log_tails,
            "snippets": snippets,
            "file_hashes": file_hashes,
            "rg_queries": rg_queries,
            "retrieval_snippets": retrieval_snippets,
            "episodic_memory": episodic_memory,
            "skill_artifacts": skill_artifacts,
            "index_stats": index_stats,
            "domain_knowledge": dk_artifacts,
            "orchestrator_docs": orch_docs,
            "planner_search": planner_search,
            "incident": incident,
            "world_model": world_model_obj,
        }

        out_path = self.artifacts_dir / task.task_id / str(out_name)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(redact_json(pack), indent=2), encoding="utf-8")

        # Blackboard dual-write (best-effort; never fail compilation).
        if self.blackboard is not None:
            try:
                # Keep payload minimal; file remains the source-of-truth.
                artifact_key = f"{out_name}:{pack_kind}:{verify_profile}:{node.node_id if node else 'task'}"
                self.blackboard.upsert(
                    artifact_type=ArtifactType.context_pack,
                    task_id=task.task_id,
                    node_id=node.node_id if node else None,
                    artifact_key=artifact_key,
                    knowledge_source=KnowledgeSource.executive,
                    status="complete",
                    path=str(out_path),
                    tags=[f"kind:{pack_kind}", f"profile:{verify_profile}"],
                    searchable_text=str(primary_error or "")[:2000] if primary_error else None,
                    indexed_fields={
                        "kind": str(pack_kind),
                        "verify_profile": str(verify_profile),
                        "out_name": str(out_name),
                    },
                    metadata={
                        "worktree": worktree_meta,
                    },
                    content={
                        "pack_kind": str(pack_kind),
                        "verify_profile": str(verify_profile),
                        "node_id": node.node_id if node else None,
                        "plan_node_title": (node.title if node else None),
                    },
                )
            except Exception:
                pass
        
        # Priority 2.1: Cache the compiled context pack
        if self.knowledge is not None and worktree:
            try:
                head = git(self.repo, ["rev-parse", "HEAD"], cwd=worktree).strip()
                dirty = False
                try:
                    s = git(self.repo, ["status", "--porcelain"], cwd=worktree)
                    dirty = bool((s or "").strip())
                except Exception:
                    dirty = True
                
                # Only cache for clean worktrees
                if head and not dirty:
                    self.knowledge.set_task_kv(
                        task_id=task.task_id,
                        key=f"context_pack_cache:{cache_key}",
                        value=str(out_path),
                    )
            except Exception:
                pass  # Cache write failure - non-fatal
        
        return out_path

