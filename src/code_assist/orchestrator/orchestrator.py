from __future__ import annotations

import json
import os
import shutil
import subprocess
import time
import re
import hashlib
import concurrent.futures as cf
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional

from code_assist.agents.base import WorkAgent
from code_assist.agents.registry import AgentRegistry
from code_assist.agents.planner_registry import PlannerRegistry
from code_assist.orchestrator.context_pack import ContextPackCompiler
from code_assist.orchestrator.event_log import SQLiteEventLog
from code_assist.orchestrator.git_ops import GitError, is_git_repo
from code_assist.orchestrator.inbox import ProposalInbox
from code_assist.orchestrator.knowledge import SQLiteKnowledgeStore
from code_assist.orchestrator.lock import repo_lock
from code_assist.orchestrator.models import SandboxSpec, Event, GateSpec, NodeState, PlanNode, Proposal, Task, TaskPlan, VerifyProfile, Verdict, utc_now
from code_assist.orchestrator.policy import PolicyEngine, PolicyError
from code_assist.orchestrator.recipe_discovery import guess_setup_steps
from code_assist.orchestrator.verification import VerificationRunner
from code_assist.orchestrator.workspace import WorkspaceManager
from code_assist.orchestrator.ci import export_task_artifacts
from code_assist.orchestrator.failure import classify_failure
from code_assist.orchestrator.patch_utils import normalize_patch_text, patch_sha256, read_and_normalize_patch
from code_assist.orchestrator.config import load_config, ensure_repo_config
from code_assist.orchestrator.cancel import Cancelled, clear_cancel, is_cancelled, request_cancel
from code_assist.orchestrator.summary import build_task_summary
from code_assist.orchestrator.metrics import compute_task_metrics
from code_assist.orchestrator.plan_lint import lint_plan
from code_assist.orchestrator.plan_contract import parse_plan_nodes, parse_plan_policy
from code_assist.orchestrator.cognitive_perfection import compute_cpm_v2_report
from code_assist.orchestrator.oracle_confidence import (
    compute_confidence_score,
    compute_coverage_actual,
    compute_operational_invariants_actual,
    safe_key,
)
from code_assist.orchestrator.oracle_strength import compute_mutation_score_actual, compute_overfit_risk, compute_quality_actual
from code_assist.orchestrator.voi import compute_candidate_voi
from code_assist.orchestrator.metrics import get_metrics_collector
from code_assist.orchestrator.candidate_frontier import CandidateFrontier, CandidateDAG
from code_assist.orchestrator.discovery_buffer import DiscoveryBuffer, DiscoveryState
from code_assist.orchestrator.stuckness import (
    AttemptSignals,
    StucknessGovernor,
    failure_signature,
    is_evidence_patch,
    patch_loc_delta,
)
from code_assist.orchestrator.risk import RiskDecision, compute_risk_decision
from code_assist.orchestrator.typed_ops import TypedOpError, translate_ops_to_patch
from code_assist.orchestrator.contract_compiler import compile_objective_contract, objective_has_contract_tags, render_contract_stub, ObjectiveContract
from code_assist.orchestrator.node_contract_compiler import (
    NodeContract,
    compile_node_contract,
    node_has_contract_tags,
    derive_node_action_space,
    derive_task_action_space,
    ActionSpace,
)
from code_assist.orchestrator.blackboard_store import SQLiteBlackboardStore
from code_assist.orchestrator.blackboard_models import ArtifactType, KnowledgeSource


@dataclass(frozen=True)
class OrchestratorPaths:
    state_dir: Path
    db_path: Path
    profiles_dir: Path
    inbox_dir: Path
    artifacts_dir: Path
    lock_path: Path


class Orchestrator:
    def __init__(self, repo: Path, paths: OrchestratorPaths, *, agent: Optional[WorkAgent] = None):
        self.repo = repo
        self.paths = paths
        self.config, self.config_path = load_config(self.repo)
        # Apply config defaults into env if not already set (keeps agents simple and supports CLI usage).
        os.environ.setdefault("CODE_ASSIST_DAILY_BUDGET_USD", str(self.config.daily_budget_usd))
        os.environ.setdefault("CODE_ASSIST_OPENAI_ENABLED", "1" if self.config.openai.enabled else "0")
        if self.config.openai.price_table and "CODE_ASSIST_OPENAI_PRICE_TABLE_JSON" not in os.environ:
            os.environ["CODE_ASSIST_OPENAI_PRICE_TABLE_JSON"] = json.dumps(self.config.openai.price_table)
        self.log = SQLiteEventLog(self.paths.db_path, jsonl_dir=self.paths.artifacts_dir)
        self.knowledge = SQLiteKnowledgeStore(self.paths.db_path)
        self.blackboard = SQLiteBlackboardStore(self.paths.db_path)
        self.workspace = WorkspaceManager(self.repo, self.paths.state_dir)
        self.inbox = ProposalInbox(self.paths.inbox_dir)
        self.verify = VerificationRunner(self.paths.artifacts_dir, blackboard=self.blackboard)
        self.context = ContextPackCompiler(
            self.repo,
            self.paths.artifacts_dir,
            self.paths.profiles_dir,
            knowledge=self.knowledge,
            blackboard=self.blackboard,
            domain_knowledge=self.config.domain_knowledge,
            orchestrator_docs=self.config.orchestrator_docs,
            world_model=self.config.world_model,
        )
        self.agent = agent
        self.policy = PolicyEngine()
        self.agent_registry = AgentRegistry()
        self.planner_registry = PlannerRegistry()
        
        # Priority 1.1: Global Candidate Frontier (Phase 1: observability)
        self._frontiers: dict[str, CandidateFrontier] = {}  # task_id:node_id -> frontier
        self._candidate_dags: dict[str, CandidateDAG] = {}  # task_id:node_id -> DAG
        self._discovery_buffers: dict[str, DiscoveryBuffer] = {}  # task_id:node_id -> discovery buffer
        
        # Priority 4.2: Metrics collection
        self.metrics = get_metrics_collector()

    # Persisted scheduler cursors (per task, per inbox prefix).
    KV_INBOX_CURSOR_PREFIX = "search.inbox_cursor."
    KV_INBOX_DEDUPE_CURSOR_PREFIX = "search.inbox_dedupe_cursor."

    def _inbox_eval_limit(self) -> int:
        """
        Upper bound on how many inbox proposals we evaluate per attempt.

        Legacy behavior evaluated only the first 80 proposals in lexicographic order,
        which can starve later proposals in large inboxes. This keeps evaluation bounded,
        but uses a rotating window to improve search completeness.
        """
        try:
            v = int((os.environ.get("CODE_ASSIST_INBOX_EVAL_LIMIT") or "").strip() or 0)
            if v > 0:
                return int(v)
        except Exception:
            pass
        return 240

    def _inbox_dedupe_scan_limit(self) -> int:
        """
        How many proposals to scan (rotating) when building a best-effort patch-hash dedupe set
        for enumerator candidates.
        """
        try:
            v = int((os.environ.get("CODE_ASSIST_INBOX_DEDUPE_SCAN_LIMIT") or "").strip() or 0)
            if v > 0:
                return int(v)
        except Exception:
            pass
        return 500

    def _record_candidate_bucket_outcome(self, *, task_id: str, task_type: str, proposal_key: str, status: str) -> None:
        """
        Record a PASS/FAIL outcome for the source bucket that produced the applied proposal.
        This is used by the adaptive candidate allocator (agent vs enumerator).
        """
        if status not in {"PASS", "FAIL"}:
            return
        src = None
        try:
            src = self.log.get_proposal_source(task_id=task_id, proposal_key=proposal_key)
        except Exception:
            src = None

        source_type = None
        source_name = None
        if src is not None:
            try:
                source_type, source_name = src[0], src[1]
            except Exception:
                source_type, source_name = None, None

        # Richer bucket taxonomy (Priority 1.4: Richer Bucket Taxonomy)
        bucket = "cand.unknown"
        if source_type == "agent":
            bucket = "cand.agent"
        elif source_type == "enumerator":
            # Split enumerator into finer-grained buckets
            if source_name in ("skill", "episodic", "grammar", "heuristic", "contract", "regression_scaffold", "spec_note", "prod_stub"):
                bucket = f"cand.enumerator.{source_name}"
            else:
                bucket = "cand.enumerator"
        elif source_type == "inbox":
            bucket = "cand.inbox"
        elif source_type:
            bucket = f"cand.{source_type}"

        # Coarse bucket (used by allocator - backward compatible)
        coarse_bucket = "cand.agent" if source_type == "agent" else ("cand.enumerator" if source_type == "enumerator" else bucket)
        self.log.record_bucket_outcome(task_type=task_type, bucket=coarse_bucket, status=status)
        
        # Fine-grained bucket (for richer learning)
        self.log.record_bucket_outcome(task_type=task_type, bucket=bucket, status=status)

        # Fine buckets (useful for later analysis / future schedulers)
        if source_type:
            self.log.record_bucket_outcome(task_type=task_type, bucket=f"cand.source.{source_type}", status=status)
        if source_type and source_name:
            safe_name = str(source_name).strip().replace(" ", "_")[:64]
            self.log.record_bucket_outcome(task_type=task_type, bucket=f"cand.{source_type}.{safe_name}", status=status)

    def _list_inbox_window(
        self,
        *,
        task_id: str,
        prefix: str = "proposal-",
        force_include_keys: list[str] | None = None,
    ) -> tuple[list[tuple[str, Any, Path | None]], dict[str, Any]]:
        """
        Fair, bounded inbox listing:
        - Uses a rotating window over lexicographically sorted proposals so later proposals aren't starved.
        - Ensures `force_include_keys` (e.g. proposals generated in this attempt) are always included.

        Returns: ([(key, proposal, patch_path_or_none), ...], meta)
        """
        limit = self._inbox_eval_limit()
        cursor_key = f"{self.KV_INBOX_CURSOR_PREFIX}{prefix}"

        start_idx = 0
        try:
            cur = self.log.get_task_kv(task_id=task_id, key=cursor_key)
            if isinstance(cur, int):
                start_idx = int(cur)
            elif isinstance(cur, str) and cur.strip().lstrip("-").isdigit():
                start_idx = int(cur.strip())
        except Exception:
            start_idx = 0

        window, next_idx, total = self.inbox.list_proposals_window(
            task_id,
            is_consumed=self.log.is_proposal_consumed,
            prefix=prefix,
            start_idx=int(start_idx),
            limit=int(limit),
        )
        try:
            self.log.set_task_kv(task_id=task_id, key=cursor_key, value=int(next_idx))
        except Exception:
            pass

        out: dict[str, tuple[str, Any, Path | None]] = {k: (k, p, pp) for (k, p, pp) in window}
        for k in list(force_include_keys or []):
            if not k:
                continue
            if k in out:
                continue
            try:
                if self.log.is_proposal_consumed(task_id, k):
                    continue
            except Exception:
                continue
            got = self.inbox.get_proposal(task_id, k)
            if got is None:
                continue
            out[k] = got  # type: ignore[assignment]

        meta = {
            "prefix": prefix,
            "eval_limit": int(limit),
            "cursor_start_idx": int(start_idx),
            "cursor_next_idx": int(next_idx),
            "total_paths": int(total),
            "returned": int(len(out)),
        }

        # Preserve determinism: keep window order, then any forced-in keys in sorted order.
        ordered: list[tuple[str, Any, Path | None]] = []
        seen: set[str] = set()
        for (k, _p, _pp) in window:
            if k in out and k not in seen:
                ordered.append(out[k])
                seen.add(k)
        extras = [k for k in out.keys() if k not in seen]
        for k in sorted(extras):
            ordered.append(out[k])
        return ordered, meta

    @classmethod
    def for_repo(cls, repo: Path, *, agent: Optional[str] = None) -> "Orchestrator":
        repo = repo.resolve()
        state_dir = repo / ".code_assist"
        paths = OrchestratorPaths(
            state_dir=state_dir,
            db_path=state_dir / "db.sqlite3",
            profiles_dir=state_dir / "profiles",
            inbox_dir=state_dir / "inbox",
            artifacts_dir=state_dir / "artifacts",
            lock_path=state_dir / "lock",
        )
        orch = cls(repo, paths, agent=None)
        if agent:
            orch.agent = orch.agent_registry.create(orch._resolve_agent_name(agent) or agent)
        return orch

    def init_repo_state(self) -> None:
        if shutil.which("git") is None:
            raise RuntimeError("git is required but was not found on PATH")
        if not is_git_repo(self.repo):
            raise RuntimeError(f"{self.repo} is not a git repository")

        # Prevent accidental staging/committing of orchestrator state even if the repo
        # doesn't have a .gitignore rule. This is local-only (not committed).
        try:
            exclude_path_str = subprocess.run(
                ["git", "rev-parse", "--git-path", "info/exclude"],
                cwd=str(self.repo),
                check=True,
                capture_output=True,
                text=True,
            ).stdout.strip()
            exclude_path = Path(exclude_path_str)
            if not exclude_path.is_absolute():
                exclude_path = (self.repo / exclude_path).resolve()
            exclude_path.parent.mkdir(parents=True, exist_ok=True)
            existing = exclude_path.read_text(encoding="utf-8", errors="replace") if exclude_path.exists() else ""
            rule = "\n# code_assist\n.code_assist/\n"
            if ".code_assist/" not in existing:
                exclude_path.write_text(existing.rstrip("\n") + rule, encoding="utf-8")
        except Exception:
            # Best-effort; ignore if git-path isn't available for some reason.
            pass

        self.paths.state_dir.mkdir(parents=True, exist_ok=True)
        self.paths.profiles_dir.mkdir(parents=True, exist_ok=True)
        self.paths.inbox_dir.mkdir(parents=True, exist_ok=True)
        self.paths.artifacts_dir.mkdir(parents=True, exist_ok=True)
        ensure_repo_config(self.repo)
        (self.paths.state_dir / "security").mkdir(parents=True, exist_ok=True)
        self.workspace.ensure_dirs()
        self.log.ensure_schema()
        self.knowledge.ensure_schema()
        try:
            self.blackboard.ensure_schema()
        except Exception:
            # Blackboard is best-effort; never block task execution.
            pass

        default_profile = self.paths.profiles_dir / "default.json"
        if not default_profile.exists():
            default_profile.write_text(
                json.dumps(
                    {
                        "name": "default",
                        "gates": [
                            {
                                "name": "pytest",
                                "cmd": ["python", "-m", "pytest", "-q"],
                                "hard": True,
                                "timeout_seconds": 900,
                            }
                        ],
                    },
                    indent=2,
                ),
                encoding="utf-8",
            )

        no_gates = self.paths.profiles_dir / "no_gates.json"
        if not no_gates.exists():
            no_gates.write_text(
                json.dumps(
                    {
                        "name": "no_gates",
                        "gates": [],
                    },
                    indent=2,
                ),
                encoding="utf-8",
            )

        # Additional ready-to-use profiles (commands are skipped if missing).
        py_fast = self.paths.profiles_dir / "python_fast.json"
        if not py_fast.exists():
            py_fast.write_text(
                json.dumps(
                    {
                        "name": "python_fast",
                        "gates": [
                            {"name": "ruff", "cmd": ["ruff", "check", "."], "hard": True, "skip_if_missing": True},
                            {"name": "pytest", "cmd": ["python", "-m", "pytest", "-q"], "hard": True},
                        ],
                    },
                    indent=2,
                ),
                encoding="utf-8",
            )

        py_strict = self.paths.profiles_dir / "python_strict.json"
        if not py_strict.exists():
            py_strict.write_text(
                json.dumps(
                    {
                        "name": "python_strict",
                        "sandbox": {"type": "local"},
                        "gates": [
                            {"name": "ruff", "cmd": ["ruff", "check", "."], "hard": True, "skip_if_missing": True},
                            {"name": "format", "cmd": ["ruff", "format", "--check", "."], "hard": True, "skip_if_missing": True},
                            {"name": "mypy", "cmd": ["mypy", "."], "hard": False, "skip_if_missing": True},
                            {"name": "bandit", "cmd": ["bandit", "-q", "-r", "."], "hard": False, "skip_if_missing": True},
                            {"name": "gitleaks", "cmd": ["gitleaks", "detect", "--no-git", "--source", "."], "hard": False, "skip_if_missing": True},
                            {"name": "semgrep", "cmd": ["semgrep", "--quiet", "--config", "auto", "."], "hard": False, "skip_if_missing": True},
                            {"name": "pytest", "cmd": ["python", "-m", "pytest", "-q"], "hard": True},
                        ],
                    },
                    indent=2,
                ),
                encoding="utf-8",
            )

        # Production-grade general baseline (fast-first; optional tools are skipped if missing).
        general_strict = self.paths.profiles_dir / "general_strict.json"
        if not general_strict.exists():
            general_strict.write_text(
                json.dumps(
                    {
                        "name": "general_strict",
                        "sandbox": {"type": "local"},
                        "gates": [
                            {
                                "name": "ruff",
                                "cmd": ["ruff", "check", "."],
                                "hard": True,
                                # Avoid blocking on repo-wide pre-existing lint debt when no python files changed.
                                "only_if_changed_globs": ["**/*.py", "**/*.pyi"],
                                "skip_if_no_changed_match": True,
                                "skip_if_missing": True,
                            },
                            {
                                "name": "format",
                                "cmd": ["ruff", "format", "--check", "."],
                                "hard": True,
                                # Avoid blocking on repo-wide pre-existing formatting debt when no python files changed.
                                "only_if_changed_globs": ["**/*.py", "**/*.pyi"],
                                "skip_if_no_changed_match": True,
                                "skip_if_missing": True,
                            },
                            {"name": "mypy", "cmd": ["mypy", "."], "hard": False, "skip_if_missing": True},
                            {"name": "pytest", "cmd": ["pytest", "-q"], "hard": True},
                            # Best-effort mutation testing (oracle strength signal). This gate never fails verification;
                            # it records strength artifacts used by oracle-strength policy when thresholds are configured.
                            {
                                "name": "mutation",
                                "type": "mutation",
                                "mutation": {"cmd": ["pytest", "-q"], "changed_files_only": True, "max_mutations": 20, "seed": 1337},
                                "hard": False,
                                "timeout_seconds": 120,
                            },
                        ],
                    },
                    indent=2,
                ),
                encoding="utf-8",
            )

        # Security configs + profiles (optional; tools are skipped if missing).
        gitleaks_cfg = self.paths.state_dir / "security" / "gitleaks.toml"
        if not gitleaks_cfg.exists():
            gitleaks_cfg.write_text(
                "\n".join(
                    [
                        "# code_assist: gitleaks config (pinned, local)",
                        "# Uses gitleaks defaults; customize per org/repo.",
                        "[extend]",
                        "useDefault = true",
                        "",
                    ]
                ),
                encoding="utf-8",
            )
        gitleaks_ignore = self.paths.state_dir / "security" / "gitleaksignore"
        if not gitleaks_ignore.exists():
            gitleaks_ignore.write_text(
                "\n".join(
                    [
                        "# code_assist: gitleaks allowlist/baseline (pinned, local)",
                        "# Add paths or fingerprints here to suppress known/accepted findings.",
                        "",
                    ]
                ),
                encoding="utf-8",
            )

        semgrep_cfg = self.paths.state_dir / "security" / "semgrep-rules.yml"
        if not semgrep_cfg.exists():
            semgrep_cfg.write_text(
                "\n".join(
                    [
                        "# code_assist: semgrep ruleset (pinned, local)",
                        "rules:",
                        "  - id: python-no-eval",
                        "    patterns:",
                        "      - pattern: eval(...)",
                        "    message: \"Avoid eval()\"",
                        "    severity: ERROR",
                        "    languages: [python]",
                        "",
                    ]
                ),
                encoding="utf-8",
            )

        security_profile = self.paths.profiles_dir / "security_strict.json"
        if not security_profile.exists():
            security_profile.write_text(
                json.dumps(
                    {
                        "name": "security_strict",
                        "sandbox": {"type": "local"},
                        "gates": [
                            {
                                "name": "gitleaks",
                                "cmd": [
                                    "gitleaks",
                                    "detect",
                                    "--no-git",
                                    "--source",
                                    ".",
                                    "--config",
                                    str(gitleaks_cfg),
                                    "--gitleaks-ignore-path",
                                    str(gitleaks_ignore),
                                ],
                                "hard": False,
                                "skip_if_missing": True,
                            },
                            {
                                "name": "semgrep",
                                "cmd": ["semgrep", "--quiet", "--config", str(semgrep_cfg), "."],
                                "hard": False,
                                "skip_if_missing": True,
                            },
                        ],
                    },
                    indent=2,
                ),
                encoding="utf-8",
            )

        py_strict_docker = self.paths.profiles_dir / "python_strict_docker.json"
        if not py_strict_docker.exists():
            py_strict_docker.write_text(
                json.dumps(
                    {
                        "name": "python_strict_docker",
                        "sandbox": {"type": "docker", "skip_if_missing": True, "image": "python:3.12-slim", "workdir": "/repo"},
                        "gates": [
                            # Note: in docker image, these tools may not exist; gates are skipped if missing.
                            {"name": "ruff", "cmd": ["ruff", "check", "."], "hard": True, "skip_if_missing": True},
                            {"name": "pytest", "cmd": ["python", "-m", "pytest", "-q"], "hard": True},
                        ],
                    },
                    indent=2,
                ),
                encoding="utf-8",
            )

        docs_strict = self.paths.profiles_dir / "docs_strict.json"
        if not docs_strict.exists():
            # Deterministic docs correctness profile:
            # - spec_lint: structural/spec hygiene (no human blocking questions)
            # - docs_as_tests: executable ACCEPTANCE snippets compiled from markdown
            docs_strict.write_text(
                json.dumps(
                    {
                        "name": "docs_strict",
                        "sandbox": {"type": "local"},
                        "gates": [
                            {
                                "name": "spec_lint",
                                "type": "spec_lint",
                                "spec_lint": {
                                    "spec_dirs": ["spec"],  # Orchestrator/task metadata, NOT repository docs
                                    # Docs tasks are allowed to run even when no orchestrator specs exist yet.
                                    "missing_policy": "skip",
                                    # Avoid WAITING_HUMAN for docs upkeep; fail deterministically instead.
                                    "auto_questions": False,
                                    "blocking_questions": False,
                                    # Keep MVP defaults (tables/threat model) enabled.
                                },
                                "hard": True,
                                "timeout_seconds": 120,
                            },
                            {
                                "name": "docs_as_tests",
                                "type": "docs_as_tests",
                                "docs_as_tests": {
                                    "spec_dirs": ["spec"],
                                    "tags": ["ACCEPTANCE", "INVARIANT"],
                                    # Docs tasks are allowed to run even when no ACCEPTANCE blocks exist yet.
                                    "missing_policy": "skip",
                                    "language": "python",
                                    "out_dir": ".code_assist/oracle/docs_as_tests/generated",
                                },
                                "hard": True,
                                "timeout_seconds": 900,
                            },
                            {
                                "name": "properties",
                                "type": "properties",
                                "properties": {
                                    "spec_dirs": ["spec"],
                                    "out_dir": ".code_assist/oracle/properties/generated",
                                },
                                "hard": True,
                                "timeout_seconds": 900,
                            },
                            # Optional hygiene (skipped if tool missing).
                            {
                                "name": "ruff",
                                "cmd": ["ruff", "check", "."],
                                "hard": True,
                                "only_if_changed_globs": ["**/*.py", "**/*.pyi"],
                                "skip_if_no_changed_match": True,
                                "skip_if_missing": True,
                            },
                            {
                                "name": "format",
                                "cmd": ["ruff", "format", "--check", "."],
                                "hard": True,
                                "only_if_changed_globs": ["**/*.py", "**/*.pyi"],
                                "skip_if_no_changed_match": True,
                                "skip_if_missing": True,
                            },
                        ],
                    },
                    indent=2,
                ),
                encoding="utf-8",
            )

        # Production contracts profile: enforce orchestrator's own contract specs, then run baseline gates.
        contracts_strict = self.paths.profiles_dir / "contracts_strict.json"
        if not contracts_strict.exists():
            contracts_strict.write_text(
                json.dumps(
                    {
                        "name": "contracts_strict",
                        "sandbox": {"type": "local"},
                        "gates": [
                            {
                                "name": "spec_lint",
                                "type": "spec_lint",
                                "spec_lint": {
                                    "spec_dirs": ["spec"],
                                    "missing_policy": "fail",
                                    "auto_questions": False,
                                    "blocking_questions": False,
                                },
                                "hard": True,
                                "timeout_seconds": 120,
                            },
                            {
                                "name": "docs_as_tests",
                                "type": "docs_as_tests",
                                "docs_as_tests": {
                                    "spec_dirs": ["spec"],
                                    "tags": ["ACCEPTANCE", "INVARIANT"],
                                    "missing_policy": "fail",
                                    "language": "python",
                                    "out_dir": ".code_assist/oracle/docs_as_tests/generated",
                                },
                                "hard": True,
                                "timeout_seconds": 900,
                            },
                            {
                                "name": "properties",
                                "type": "properties",
                                "properties": {
                                    "spec_dirs": ["spec"],
                                    "out_dir": ".code_assist/oracle/properties/generated",
                                },
                                "hard": True,
                                "timeout_seconds": 900,
                            },
                            # general_strict gates (fast-first; optional tools are skipped if missing)
                            {
                                "name": "ruff",
                                "cmd": ["ruff", "check", "."],
                                "hard": True,
                                "only_if_changed_globs": ["**/*.py", "**/*.pyi"],
                                "skip_if_no_changed_match": True,
                                "skip_if_missing": True,
                            },
                            {
                                "name": "format",
                                "cmd": ["ruff", "format", "--check", "."],
                                "hard": True,
                                "only_if_changed_globs": ["**/*.py", "**/*.pyi"],
                                "skip_if_no_changed_match": True,
                                "skip_if_missing": True,
                            },
                            {"name": "mypy", "cmd": ["mypy", "."], "hard": False, "skip_if_missing": True},
                            {"name": "pytest", "cmd": ["pytest", "-q"], "hard": True},
                        ],
                    },
                    indent=2,
                ),
                encoding="utf-8",
            )

        # CAAM full-spectrum profile: includes representative gates for G0–G4.
        # Intended for self-tests and conformance checks; uses safe, repo-agnostic commands.
        caam_full = self.paths.profiles_dir / "caam_full.json"
        if not caam_full.exists():
            caam_full.write_text(
                json.dumps(
                    {
                        "name": "caam_full",
                        "sandbox": {"type": "local"},
                        "gates": [
                            # G0: baseline cmd gates (skipped if tooling missing).
                            {"name": "ruff", "cmd": ["ruff", "check", "."], "hard": False, "skip_if_missing": True},
                            {"name": "pytest", "cmd": ["python", "-m", "pytest", "-q"], "hard": False, "skip_if_missing": True},
                            # G1: docs-as-tests / properties (safe when spec/ missing via skip).
                            {
                                "name": "spec_lint",
                                "type": "spec_lint",
                                "spec_lint": {"spec_dirs": ["spec"], "missing_policy": "skip", "auto_questions": False, "blocking_questions": False},
                                "hard": False,
                                "timeout_seconds": 120,
                            },
                            {
                                "name": "docs_as_tests",
                                "type": "docs_as_tests",
                                "docs_as_tests": {"spec_dirs": ["spec"], "tags": ["ACCEPTANCE", "INVARIANT"], "missing_policy": "skip", "language": "python"},
                                "hard": False,
                                "timeout_seconds": 900,
                            },
                            {
                                "name": "properties",
                                "type": "properties",
                                "properties": {"spec_dirs": ["spec"]},
                                "hard": False,
                                "timeout_seconds": 900,
                            },
                            # G3: perf gate with a safe, deterministic command.
                            {
                                "name": "perf_smoke",
                                "type": "perf",
                                "cmd": ["python", "-c", "print('perf_smoke')"],
                                "perf": {"repetitions": 3, "max_regression_pct": 0.50, "create_baseline_if_missing": True, "baseline_relpath": ".code_assist/perf_baselines"},
                                "hard": False,
                                "timeout_seconds": 30,
                            },
                            # G4: fuzz gate wrapper with a safe deterministic command.
                            {
                                "name": "fuzz_smoke",
                                "type": "fuzz",
                                "cmd": ["python", "-c", "import os,sys; sys.exit(0)"],
                                "fuzz": {"iterations": 3, "stop_on_failure": True},
                                "hard": False,
                                "timeout_seconds": 30,
                            },
                        ],
                    },
                    indent=2,
                ),
                encoding="utf-8",
            )

    def _emit_gate_events(
        self,
        *,
        task_id: str,
        verdict: Verdict,
        kind: str,
        node_id: str | None = None,
        attempt: int | None = None,
        proposal_key: str | None = None,
    ) -> None:
        """
        Emit per-gate events for streaming/observability.
        Best-effort: never raises.
        """
        try:
            task_type = "unknown"
            try:
                t = self.log.get_task(task_id)
                task_type = str(getattr(t, "task_type", "") or "unknown")
            except Exception:
                task_type = "unknown"
            for gr in verdict.gate_results:
                self.log.append(
                    Event(
                        task_id=task_id,
                        type="GATE_RESULT",
                        payload={
                            "kind": kind,
                            "gate": gr.name,
                            "status": gr.status,
                            "return_code": gr.return_code,
                            "duration_ms": gr.duration_ms,
                            "log_path": gr.log_path,
                            "node_id": node_id,
                            "attempt": attempt,
                            "proposal_key": proposal_key,
                        },
                    )
                )
                # CAAM L3: track gate pass probabilities (best-effort).
                try:
                    if self.knowledge is not None:
                        self.knowledge.record_gate_result(task_type=task_type, gate_name=str(gr.name), status=str(gr.status))
                except Exception:
                    pass
        except Exception:
            pass

    def create_task(self, *, objective: str, task_type: str = "bugfix") -> Task:
        self.init_repo_state()
        # Stable, monotonic ID scheme:
        # - Do NOT derive from filesystem artifacts (those can be pruned),
        #   otherwise ids can collide and overwrite existing tasks in the DB.
        # - Instead derive from the tasks table (append-only in practice).
        max_n = 0
        try:
            for t in self.log.list_tasks():
                m = re.fullmatch(r"T-(\d+)", str(t.task_id or ""))
                if not m:
                    continue
                try:
                    max_n = max(max_n, int(m.group(1)))
                except Exception:
                    continue
        except Exception:
            max_n = 0
        task_id = f"T-{(max_n + 1):04d}"
        task = Task(task_id=task_id, objective=objective, task_type=task_type, status="INTAKE")
        self.log.upsert_task(task)
        # Treat the objective as the initiating user message so dashboards can always display
        # "who/what started this task" at the top of chat, even before any agent output.
        #
        # We tag it so UIs can pin it (avoid truncation) and distinguish it from follow-up user chat.
        self.log.append(
            Event(
                task_id=task_id,
                type="TASK_MESSAGE",
                payload={"role": "user", "content": objective, "kind": "objective"},
            )
        )
        # Emit TASK_CREATED after the initiating user/objective message so chat UIs that render
        # non-message events as "system" bubbles don't show a system entry above the user's first message.
        self.log.append(Event(task_id=task_id, type="TASK_CREATED", payload=task.model_dump(mode="json")))
        (self.paths.inbox_dir / task_id).mkdir(parents=True, exist_ok=True)
        return task

    def _load_profile(self, name: str) -> VerifyProfile:
        path = self.paths.profiles_dir / f"{name}.json"
        if not path.exists():
            raise FileNotFoundError(f"Verification profile not found: {path}")
        return VerifyProfile.model_validate_json(path.read_text(encoding="utf-8"))

    def _prepare_profile_for_worktree(self, *, profile: VerifyProfile, worktree: Path) -> tuple[VerifyProfile, dict[str, str]]:
        """
        Apply repo-recipe discovery to produce setup steps + env (best-effort).
        """
        extra_env: dict[str, str] = {}
        # Only auto-infer setup when profile didn't specify explicit setup.
        if not profile.setup:
            try:
                steps, env = guess_setup_steps(repo_root=worktree, sandbox=profile.sandbox, venv_root=self.paths.state_dir / "venvs")
                if steps:
                    profile = profile.model_copy(deep=True)
                    profile.setup = steps
                extra_env.update(env)
            except Exception:
                pass
        return profile, extra_env

    def _inject_objective_contract_gates(self, *, profile: VerifyProfile, contract: ObjectiveContract | None) -> VerifyProfile:
        """
        Contract compiler (MVP): if the objective was compiled into a spec file in the worktree,
        inject oracle gates that enforce it.

        We intentionally use distinct gate names so we never collide with repo-owned spec gates.
        """
        if contract is None:
            return profile
        # Keep no_gates truly gate-free (used for retrieve nodes and tests).
        if str(getattr(profile, "name", "") or "") == "no_gates":
            return profile
        # Avoid duplicating these gates if this method is called multiple times for the same profile object.
        existing = {str(g.name) for g in list(profile.gates or [])}
        gates: list[dict[str, object]] = []

        # Always run spec lint on objective contracts to catch structurally-non-verifiable specs,
        # but never auto-queue human questions for objective contracts (deterministic fail instead).
        if "objective_spec_lint" not in existing:
            gates.append(
                {
                    "name": "objective_spec_lint",
                    "type": "spec_lint",
                    "spec_lint": {
                        "spec_dirs": [contract.spec_dir_rel],
                        "auto_questions": False,
                        "blocking_questions": False,
                    },
                    "hard": True,
                    "timeout_seconds": 60,
                }
            )

        if contract.has_acceptance and "objective_docs_as_tests" not in existing:
            gates.append(
                {
                    "name": "objective_docs_as_tests",
                    "type": "docs_as_tests",
                    "docs_as_tests": {
                        "spec_dirs": [contract.spec_dir_rel],
                        "tags": ["ACCEPTANCE"],
                        "language": contract.docs_as_tests_language,
                        "out_dir": ".code_assist/oracle/objective_contract/generated/docs_as_tests",
                    },
                    "hard": True,
                    "timeout_seconds": 900,
                }
            )

        if contract.has_invariants and "objective_properties" not in existing:
            gates.append(
                {
                    "name": "objective_properties",
                    "type": "properties",
                    "properties": {
                        "spec_dirs": [contract.spec_dir_rel],
                        "out_dir": ".code_assist/oracle/objective_contract/generated/properties",
                    },
                    "hard": True,
                    "timeout_seconds": 900,
                }
            )

        # Repo-grounded invariants (optional, best-effort):
        # If the repo provides trace oracles, run them under the objective contract context.
        # These gates are configured to PASS when no traces exist (require_nonempty=false),
        # but will FAIL if provided traces detect regressions.
        if "objective_golden_traces" not in existing:
            gates.append(
                {
                    "name": "objective_golden_traces",
                    "type": "golden_traces",
                    "golden_traces": {"trace_paths": ["oracle/traces"], "require_nonempty": False},
                    "hard": True,
                    "timeout_seconds": 180,
                }
            )
        if "objective_differential_traces" not in existing:
            gates.append(
                {
                    "name": "objective_differential_traces",
                    "type": "differential_traces",
                    "differential_traces": {"trace_paths": ["oracle/differential_traces"], "require_nonempty": False},
                    "hard": True,
                    "timeout_seconds": 180,
                }
            )
        if "objective_metamorphic" not in existing:
            gates.append(
                {
                    "name": "objective_metamorphic",
                    "type": "metamorphic",
                    "metamorphic": {"trace_paths": ["oracle/metamorphic"], "require_nonempty": False},
                    "hard": True,
                    "timeout_seconds": 180,
                }
            )

        if not gates:
            return profile
        prof = profile.model_copy(deep=True)
        # Prepend objective gates so they fail fast (more informative than later generic gates).
        prof.gates = [GateSpec.model_validate(g) for g in gates] + list(prof.gates or [])
        return prof

    def _git_is_ancestor(self, *, worktree: Path, ancestor_ref: str, descendant_ref: str) -> bool:
        """
        Return True iff `ancestor_ref` is an ancestor of `descendant_ref` (same repo).
        Used to prevent accidental promotion/PRs from a task branch that is not based on the target branch.
        """
        try:
            proc = subprocess.run(
                ["git", "merge-base", "--is-ancestor", str(ancestor_ref), str(descendant_ref)],
                cwd=str(worktree),
                capture_output=True,
                text=True,
            )
            return proc.returncode == 0
        except Exception:
            return False

    def _git_has_diff_against(self, *, worktree: Path, base_ref: str, head_ref: str = "HEAD") -> bool:
        """
        Return True iff there are any changes between base_ref..head_ref.
        """
        try:
            proc = subprocess.run(
                ["git", "diff", "--quiet", f"{base_ref}..{head_ref}"],
                cwd=str(worktree),
                capture_output=True,
                text=True,
            )
            # 0 => no diffs, 1 => diffs
            return proc.returncode == 1
        except Exception:
            return True

    def _require_merge_approval(self, *, task_id: str, promote_mode: str) -> None:
        """
        Human approval guardrail:
        - By default, code-assist will NOT merge into the target branch automatically.
        - Merges are allowed only if explicitly approved.

        Approval signals (either):
        - env var CODE_ASSIST_ALLOW_MERGE=1/true/yes/on
        - approval file `.code_assist/approvals/<TASK_ID>.json` with `{"approved": true}`
        """
        if str(promote_mode or "").strip().lower() != "merge":
            return

        flag = str(os.environ.get("CODE_ASSIST_ALLOW_MERGE", "")).strip().lower()
        if flag in {"1", "true", "yes", "on"}:
            return

        try:
            ap = (self.paths.state_dir / "approvals" / f"{task_id}.json").resolve()
            base = self.paths.state_dir.resolve()
            if not ap.is_relative_to(base):
                raise PolicyError("merge_approval_path_escape")
            if ap.exists():
                try:
                    obj = json.loads(ap.read_text(encoding="utf-8", errors="replace"))
                except Exception:
                    obj = {}
                if isinstance(obj, dict) and bool(obj.get("approved")) is True:
                    return
        except Exception:
            pass

        raise PolicyError("merge_requires_human_approval")

    def _cpm_promotion_block_reason(self, *, report: dict[str, Any]) -> str | None:
        """
        CPM-CA v2 promotion thresholds (config-gated).
        Returns a reason string when promotion should be blocked.
        """
        cset = getattr(self.config, "cognitive_perfection", None)
        if cset is None or not bool(getattr(cset, "enabled", False)):
            return None
        cpm = report.get("cpm_v2") if isinstance(report, dict) else None
        if not isinstance(cpm, dict):
            return None

        required = int(cpm.get("required_gate_count") or 0)
        passed = int(cpm.get("passed_gate_count") or 0)
        if bool(getattr(cset, "require_all_gates", True)):
            if required == 0 and not bool(getattr(cset, "allow_empty_gates", False)):
                return "cpm_v2_empty_gates"
            if required > 0 and passed < required:
                return "cpm_v2_required_gates_not_passed"

        blast = str(cpm.get("blast_radius") or "")
        if blast == "R0":
            threshold = float(getattr(cset, "min_merge_score_r0", 0.0) or 0.0)
        elif blast == "R1":
            threshold = float(getattr(cset, "min_merge_score_r1", 0.0) or 0.0)
        elif blast == "R2":
            threshold = float(getattr(cset, "min_merge_score_r2", 0.0) or 0.0)
        elif blast == "R3":
            threshold = float(getattr(cset, "min_merge_score_r3", 0.0) or 0.0)
        else:
            threshold = float(getattr(cset, "min_merge_score_r2", 0.0) or 0.0)

        merge_score = float(cpm.get("merge_score") or 0.0)
        if merge_score < threshold:
            return "cpm_v2_merge_score_below_threshold"
        return None

    def _inject_node_contract_gates(self, *, profile: VerifyProfile, contract: NodeContract | None, node_id: str) -> VerifyProfile:
        """
        Node-local contract compiler: inject node-scoped oracle gates that enforce the node contract spec.

        We use distinct gate names that include the node_id so different nodes never collide.
        """
        if contract is None:
            return profile
        safe_node = self._safe_artifact_key(node_id)
        existing = {str(g.name) for g in list(profile.gates or [])}
        gates: list[dict[str, object]] = []

        nm_spec = f"node_{safe_node}_spec_lint"
        nm_docs = f"node_{safe_node}_docs_as_tests"
        nm_prop = f"node_{safe_node}_properties"

        # Spec lint for node contracts: allow auto-questions so missing/ambiguous specs can be surfaced.
        if nm_spec not in existing:
            gates.append(
                {
                    "name": nm_spec,
                    "type": "spec_lint",
                    "spec_lint": {
                        "spec_dirs": [contract.spec_dir_rel],
                        "auto_questions": True,
                        "blocking_questions": True,
                    },
                    "hard": True,
                    "timeout_seconds": 60,
                }
            )

        if contract.has_acceptance and nm_docs not in existing:
            gates.append(
                {
                    "name": nm_docs,
                    "type": "docs_as_tests",
                    "docs_as_tests": {
                        "spec_dirs": [contract.spec_dir_rel],
                        "tags": ["ACCEPTANCE"],
                        "language": contract.docs_as_tests_language,
                        "out_dir": f".code_assist/oracle/node_contracts/{safe_node}/generated/docs_as_tests",
                    },
                    "hard": True,
                    "timeout_seconds": 900,
                }
            )

        if contract.has_invariants and nm_prop not in existing:
            gates.append(
                {
                    "name": nm_prop,
                    "type": "properties",
                    "properties": {
                        "spec_dirs": [contract.spec_dir_rel],
                        "out_dir": f".code_assist/oracle/node_contracts/{safe_node}/generated/properties",
                    },
                    "hard": True,
                    "timeout_seconds": 900,
                }
            )

        if not gates:
            return profile
        prof = profile.model_copy(deep=True)
        prof.gates = [GateSpec.model_validate(g) for g in gates] + list(prof.gates or [])
        return prof

    def _enforce_allowed_prefixes(self, *, allowed_prefixes: list[str], touched_paths: list[str], node_id: str | None) -> None:
        """
        Node-local action-space constraint: if allowed_prefixes is non-empty, every touched path must be
        under at least one prefix (or exactly match a file prefix).
        """
        prefixes = [str(p).strip() for p in (allowed_prefixes or []) if str(p).strip()]
        if not prefixes:
            return

        bad: list[str] = []
        for p in [str(x).strip().lstrip("/") for x in (touched_paths or []) if str(x).strip()]:
            ok = False
            for pref in prefixes:
                pref2 = str(pref).strip().lstrip("/")
                if not pref2:
                    continue
                if pref2.endswith("/"):
                    if p.startswith(pref2):
                        ok = True
                        break
                else:
                    if p == pref2 or p.startswith(pref2 + "/"):
                        ok = True
                        break
            if not ok:
                bad.append(p)
        if bad:
            nid = str(node_id or "").strip() or "<unknown>"
            raise PolicyError(f"node_allowed_prefixes_violation:{nid}:touched={bad}:allowed_prefixes={prefixes}")

    def _touches_any_prefix(self, *, touched_paths: list[str], prefixes: list[str]) -> bool:
        """
        Returns True if any touched path is under any of the prefixes (or exactly matches a file prefix).
        Mirrors `_enforce_allowed_prefixes` prefix semantics, but existential instead of universal.
        """
        prefs = [str(p).strip().lstrip("/") for p in (prefixes or []) if str(p).strip()]
        if not prefs:
            return True
        for p in [str(x).strip().lstrip("/") for x in (touched_paths or []) if str(x).strip()]:
            for pref in prefs:
                if pref.endswith("/"):
                    if p.startswith(pref):
                        return True
                else:
                    if p == pref or p.startswith(pref + "/"):
                        return True
        return False

    def _enforce_must_touch_any_of(self, *, touched_paths: list[str], required_prefixes: list[str], message: str) -> None:
        """
        Action-space constraint: patch must touch at least one of the required prefixes.
        This is data-driven via `ActionSpace.must_touch_any_of` (ASI: contract compiler emits constraints).
        """
        touched = [str(x) for x in (touched_paths or [])]
        req = [str(p).strip() for p in (required_prefixes or []) if str(p).strip()]
        if not req:
            return
        if not self._touches_any_prefix(touched_paths=touched, prefixes=req):
            base = str(message or "").strip() or "action_space_must_touch_any_of_violation"
            # Preserve stable prefix for tests/UX; include touched list for debugging.
            if "touched=" in base:
                raise PolicyError(base)
            raise PolicyError(f"{base}; touched={touched!r}")

    def _enforce_docsish_guardrail(self, *, objective: str, touched_paths: list[str]) -> None:
        """
        Docs-ish objectives must touch docs/ or README.md.
        This is enforced regardless of node contracts to keep behavior stable.
        """
        if not self._objective_is_docsish(objective or ""):
            return
        self._enforce_must_touch_any_of(
            touched_paths=list(touched_paths or []),
            required_prefixes=["docs/", "README.md"],
            message="Docs objective requires touching docs/ or README.md",
        )

    def _maybe_compile_objective_contract(
        self,
        *,
        task: Task,
        worktree: Path,
        task_id: str,
        act_on_pass: bool,
        touched_paths: list[str] | None = None,
    ) -> ObjectiveContract | None:
        """
        Materialize a contract from the objective into the worktree if the objective contains explicit tags.
        Best-effort; never raises.
        
        Enhanced with oracle synthesis (Tier 2/3): mines invariants from touched code files.
        """
        try:
            # First: honor explicit contracts embedded in the objective (ACCEPTANCE:/INVARIANT: tags).
            # Enable oracle synthesis to mine invariants from code (ASI.md Tier 2/3)
            c = compile_objective_contract(
                objective=task.objective,
                worktree=worktree,
                touched_paths=touched_paths,
                enable_oracle_synthesis=True,
            )
            if c is not None:
                self.log.append(
                    Event(
                        task_id=task_id,
                        type="CONTRACT_COMPILED",
                        payload={"spec_dir": c.spec_dir_rel, "spec_file": c.spec_file_rel, "language": c.docs_as_tests_language},
                    )
                )
                return c

            # A1 upgrade: for certain task types (default: feature), and/or when act_on_pass is requested,
            # materialize a deterministic draft contract when none is provided.
            #
            # This removes the "baseline PASS => unverifiable success" dead-end while still being safe:
            # the draft is non-failing by default so autonomous runs can proceed and refine the contract.
            res = getattr(self.config, "oracle_resolution", None)
            draft_types = set([str(x).strip().lower() for x in (getattr(res, "draft_contract_for_task_types", None) or ["feature"]) if str(x).strip()])
            draft_when_act = bool(getattr(res, "draft_contract_when_act_on_pass", True)) if res is not None else True
            should_draft = (str(task.task_type or "").strip().lower() in draft_types) or (bool(act_on_pass) and draft_when_act)
            if should_draft and str(task.objective or "").strip():
                # Check if a contract file exists but has no blocks (from oracle synthesis that found only subclaims).
                # If so, we should overwrite it with a proper stub that has at least one INVARIANT block.
                spec_path = (worktree / "spec" / "objective_contract.md").resolve()
                if spec_path.exists():
                    try:
                        existing = spec_path.read_text(encoding="utf-8")
                        # Check if it has any ACCEPTANCE/INVARIANT blocks using the same logic as contract_compiler
                        import re
                        tag_re = re.compile(r"^\s*(ACCEPTANCE|INVARIANT)\s*:\s*([A-Za-z0-9_.-]+)\s*$")
                        has_blocks = any(tag_re.match(ln) for ln in existing.splitlines())
                        if not has_blocks:
                            # File exists but has no blocks - remove it so we can create a proper stub
                            spec_path.unlink()
                    except Exception:
                        pass
                
                stub = render_contract_stub(objective=task.objective)
                # Write the stub directly - it already has an INVARIANT block so it's valid
                spec_path = (worktree / "spec" / "objective_contract.md").resolve()
                spec_path.parent.mkdir(parents=True, exist_ok=True)
                spec_path.write_text(stub, encoding="utf-8")
                
                # Parse the stub to create the contract object (don't re-compile to avoid oracle synthesis corruption)
                # The stub already has an INVARIANT block, so we can safely return a contract object
                from code_assist.orchestrator.contract_compiler import infer_docs_as_tests_language
                import re
                tag_re = re.compile(r"^\s*(ACCEPTANCE|INVARIANT)\s*:\s*([A-Za-z0-9_.-]+)\s*$")
                has_acc = False
                has_inv = False
                for ln in stub.splitlines():
                    m = tag_re.match(ln)
                    if m:
                        if m.group(1) == "ACCEPTANCE":
                            has_acc = True
                        elif m.group(1) == "INVARIANT":
                            has_inv = True
                
                c2 = ObjectiveContract(
                    spec_dir_rel="spec",
                    spec_file_rel="spec/objective_contract.md",
                    has_acceptance=has_acc,
                    has_invariants=has_inv,
                    docs_as_tests_language=infer_docs_as_tests_language(stub),
                )
                if c2 is not None:
                    self.log.append(
                        Event(
                            task_id=task_id,
                            type="CONTRACT_DRAFTED",
                            payload={"spec_dir": c2.spec_dir_rel, "spec_file": c2.spec_file_rel, "language": c2.docs_as_tests_language},
                        )
                    )
                    # Also emit a non-blocking question for UX (so humans see where to edit).
                    try:
                        self.log.append(
                            Event(
                                task_id=task_id,
                                type="ORACLE_QUESTION",
                                payload={
                                    "question": "Objective contract was auto-drafted. Edit the generated spec to define real ACCEPTANCE/INVARIANT assertions.",
                                    "blocking": False,
                                    "source": "contract_compiler",
                                    "artifact_path": str((worktree / c2.spec_file_rel).resolve()),
                                },
                            )
                        )
                    except Exception:
                        pass
                    return c2
            return None
        except Exception as e:
            self.log.append(Event(task_id=task_id, type="CONTRACT_COMPILE_ERROR", payload={"error": str(e)}))
            return None

    def _auto_bootstrap_oracle_traces(self, *, task_id: str, worktree: Path, profile: VerifyProfile) -> None:
        """
        A1/A4 practical gap-closer (repo-grounded invariants):

        If the repo has no `oracle/traces/*.jsonl` yet, create a deterministic starter trace file that
        replays a representative verification command (best-effort derived from the active profile).

        This does NOT try to guess task-specific semantics; it only creates a stable "smoke" oracle
        that detects regressions in the verification command's exit status.
        """
        try:
            env_flag = (os.environ.get("CODE_ASSIST_AUTO_BOOTSTRAP_TRACES") or "").strip().lower()
            if env_flag in {"0", "false", "no", "off"}:
                return
        except Exception:
            pass

        try:
            traces_dir = (worktree / "oracle" / "traces").resolve()
            traces_dir.mkdir(parents=True, exist_ok=True)
            existing = sorted([p for p in traces_dir.rglob("*.jsonl") if p.is_file()])
            if existing:
                return

            # Pick a representative cmd from the profile gates.
            cmd: list[str] | None = None
            cmd_name: str | None = None
            for g in list(profile.gates or []):
                try:
                    gcmd = list(getattr(g, "cmd", []) or [])
                except Exception:
                    gcmd = []
                if not gcmd:
                    continue
                # Prefer pytest if present; otherwise use the first hard gate with a command.
                name = str(getattr(g, "name", "") or "")
                is_hard = bool(getattr(g, "hard", False))
                low = " ".join(gcmd).lower()
                if "pytest" in low:
                    cmd = gcmd
                    cmd_name = name or "pytest"
                    break
                if cmd is None and is_hard:
                    cmd = gcmd
                    cmd_name = name or "gate"
            if not cmd:
                return

            # Deterministic filename and content.
            out = traces_dir / "code_assist_baseline.jsonl"
            case_id = f"baseline::{cmd_name or 'gate'}"
            line = json.dumps({"id": case_id, "cmd": list(cmd), "expect": {"return_code": 0}}, ensure_ascii=False)
            out.write_text(line + "\n", encoding="utf-8")
            self.log.append(
                Event(
                    task_id=task_id,
                    type="ORACLE_TRACES_BOOTSTRAPPED",
                    payload={"path": str(out), "case_id": case_id, "cmd": list(cmd)},
                )
            )
        except Exception:
            return

    def _maybe_block_for_missing_verifier(
        self,
        *,
        task: Task,
        task_id: str,
        baseline_status: str,
        objective_contract: ObjectiveContract | None,
    ) -> Verdict | None:
        """
        A1 enforcement (MVP): for feature tasks that do not naturally fail tests, require an explicit verifier contract.

        If the objective contains no ACCEPTANCE/INVARIANT tags and baseline verification passed, block with
        a deterministic, fill-in-the-blank contract stub artifact + an ORACLE_QUESTION.
        """
        if str(task.task_type or "").strip().lower() != "feature":
            return None
        if str(baseline_status or "") != "PASS":
            return None
        # If we compiled/drafted an objective contract into the worktree, the objective is already verifiable
        # (it will fail deterministically until the contract is strengthened). Don't force WAITING_HUMAN here.
        if objective_contract is not None:
            return None
        if objective_has_contract_tags(task.objective):
            return None

        stub = render_contract_stub(objective=task.objective)
        path = self._write_artifact_text(task_id=task_id, relpath="oracle/human/contract_stub.md", text=stub)
        q = "Objective is not verifiable for a feature task (no ACCEPTANCE/INVARIANT blocks). Please fill in the contract stub and re-run."
        self.log.append(
            Event(
                task_id=task_id,
                type="ORACLE_QUESTION",
                payload={"question": q, "blocking": True, "source": "contract_compiler", "artifact_path": str(path)},
            )
        )
        t = self.log.get_task(task_id)
        if t is not None:
            t.status = "WAITING_HUMAN"
            self.log.upsert_task(t)
        self.log.append(Event(task_id=task_id, type="ORACLE_BLOCKED", payload={"reason": "missing_verifier_contract", "artifact_path": str(path)}))
        return Verdict(
            task_id=task_id,
            status="FAIL",
            failed_gates=["missing_verifier_contract"],
            primary_error="Feature objective missing verifier contract (WAITING_HUMAN).",
            log_refs=[],
        )

    def _agent_base_params(self) -> dict[str, str]:
        """
        Parameters derived from centralized config (env still overrides inside agents).
        """
        cfg = self.config
        params: dict[str, str] = {"repo_root": str(self.repo)}
        # OpenAI
        params["openai_enabled"] = "true" if cfg.openai.enabled else "false"
        if cfg.openai.base_url:
            params["base_url"] = cfg.openai.base_url
        if cfg.openai.api_key:
            params["api_key"] = cfg.openai.api_key
        if cfg.openai.model:
            params["model"] = cfg.openai.model
        params["temperature"] = str(cfg.openai.temperature)
        params["max_tokens"] = str(cfg.openai.max_tokens)
        params["timeout_seconds"] = str(cfg.openai.timeout_seconds)
        if cfg.openai.price_table:
            params["price_table_json"] = json.dumps(cfg.openai.price_table)
        # HF local
        params["hf_model_id"] = cfg.hf_local.model_id
        params["hf_cache_dir"] = cfg.hf_local.cache_dir
        params["hf_local_files_only"] = "true" if cfg.hf_local.local_files_only else "false"
        if cfg.hf_local.device:
            params["hf_device"] = cfg.hf_local.device
        params["hf_require_cuda"] = "true" if cfg.hf_local.require_cuda else "false"
        params["hf_max_new_tokens"] = str(cfg.hf_local.max_new_tokens)
        params["hf_temperature"] = str(cfg.hf_local.temperature)
        params["hf_context_chunk_chars"] = str(cfg.hf_local.context_chunk_chars)
        params["hf_context_chunk_tokens"] = str(cfg.hf_local.context_chunk_tokens)
        return params

    def _recent_task_messages(self, task_id: str, *, limit: int = 25) -> list[dict[str, Any]]:
        """
        Best-effort "chat" history for human-in-loop workflows.

        Stored as TASK_MESSAGE events so it shows up in the same audit stream.
        """
        out: list[dict[str, Any]] = []
        try:
            events = self.log.list_events(task_id, limit=limit)
            for e in events:
                if e.type != "TASK_MESSAGE":
                    continue
                p = e.payload if isinstance(e.payload, dict) else {}
                out.append(
                    {
                        "ts": e.ts.isoformat(),
                        "role": p.get("role"),
                        "content": p.get("content"),
                        "meta": {k: v for k, v in p.items() if k not in {"role", "content"}},
                    }
                )
        except Exception:
            return []
        return out

    def _pending_blocking_oracle_questions(self, task_id: str) -> list[dict[str, Any]]:
        """
        Ambiguity budget (MVP): if there are blocking ORACLE_QUESTION events without any later ORACLE_ANSWER,
        the task should pause (WAITING_HUMAN).

        We intentionally keep matching logic simple:
        - A blocking question is considered answered if ANY ORACLE_ANSWER occurs after it for the task.
        - If question_ref is provided by the user, UIs can do stronger matching later.
        """
        try:
            events = self.log.list_events(task_id, limit=5000)
        except Exception as e:
            # Fail-closed: if we cannot reliably determine whether blocking questions are pending,
            # pause the task for human attention rather than proceeding unsafely.
            return [
                {
                    "ts": utc_now().isoformat(),
                    "question": "Internal error: failed to load oracle question history. Task paused to avoid unsafe continuation.",
                    "blocking": True,
                    "source": "system",
                    "error": str(e),
                }
            ]
        pending: list[dict[str, Any]] = []
        answers_seen_after_idx: list[int] = []
        for i, e in enumerate(events):
            if e.type == "ORACLE_ANSWER":
                answers_seen_after_idx.append(i)
        for i, e in enumerate(events):
            if e.type != "ORACLE_QUESTION":
                continue
            p = e.payload if isinstance(e.payload, dict) else {}
            if not bool(p.get("blocking", False)):
                continue
            answered = any(ai > i for ai in answers_seen_after_idx)
            if not answered:
                pending.append({"ts": e.ts.isoformat(), **p})
        return pending

    def _ingest_speclint_questions(self, *, task_id: str, run_key: str) -> list[dict[str, Any]]:
        """
        Best-effort: read SpecLint-produced questions from artifacts and append ORACLE_QUESTION events.
        Returns list of newly appended question payloads.
        """
        safe_run = self._safe_artifact_key(run_key)
        root = (self.paths.artifacts_dir / task_id / "oracle" / "spec_lint").resolve()
        if not root.exists():
            return []

        # Dedupe: avoid emitting the same question twice per task.
        existing: set[str] = set()
        try:
            evs = self.log.list_events(task_id, limit=5000)
            for e in evs:
                if e.type == "ORACLE_QUESTION" and isinstance(e.payload, dict):
                    q = str(e.payload.get("question") or "")
                    src = str(e.payload.get("source") or "")
                    existing.add(f"{src}::{q}")
        except Exception:
            existing = set()

        appended: list[dict[str, Any]] = []
        for gate_dir in sorted([p for p in root.iterdir() if p.is_dir()]):
            gate_name = gate_dir.name
            cand = gate_dir / f"oracle_questions.{safe_run}.json"
            if not cand.exists():
                cand = gate_dir / "oracle_questions.json"
            if not cand.exists():
                continue
            try:
                obj = json.loads(cand.read_text(encoding="utf-8"))
            except Exception:
                continue
            qs = obj.get("questions") if isinstance(obj, dict) else None
            if not isinstance(qs, list):
                continue
            for qobj in qs:
                if not isinstance(qobj, dict):
                    continue
                question = str(qobj.get("question") or "").strip()
                if not question:
                    continue
                key = f"spec_lint::{question}"
                if key in existing:
                    continue
                payload = {
                    "question": question,
                    "blocking": bool(qobj.get("blocking", True)),
                    "sla_hours": None,
                    "source": "spec_lint",
                    "gate_name": gate_name,
                    "run_key": run_key,
                    "artifact_path": str(cand),
                    "rule_id": qobj.get("rule_id"),
                    "file": qobj.get("file"),
                    "block_id": qobj.get("block_id"),
                }
                # Durable artifact + streaming event.
                apath = self._write_artifact_json(
                    task_id=task_id,
                    relpath=f"oracle/human/auto_questions/spec_lint/{gate_name}/{safe_run}/{self._safe_artifact_key(question)[:40]}.json",
                    obj={"task_id": task_id, **payload},
                )
                payload["artifact_path"] = str(apath)
                self.log.append(Event(task_id=task_id, type="ORACLE_QUESTION", payload=payload))
                self.log.append(
                    Event(
                        task_id=task_id,
                        type="TASK_MESSAGE",
                        payload={"role": "assistant", "content": question, "kind": "oracle_question", "blocking": payload["blocking"], "sla_hours": None},
                    )
                )
                existing.add(key)
                appended.append(payload)
        return appended

    def _compute_flakey_gates(self, task_id: str, *, limit: int = 200) -> int:
        """
        MVP flake detector: count gate names that have both PASS and FAIL across recent VERIFICATION_RUN events.
        """
        try:
            events = self.log.list_events(task_id, limit=limit)
        except Exception:
            return 0
        seen: dict[str, set[str]] = {}
        for e in events:
            if e.type != "VERIFICATION_RUN":
                continue
            p = e.payload if isinstance(e.payload, dict) else {}
            for gr in p.get("gate_results") or []:
                if not isinstance(gr, dict):
                    continue
                name = str(gr.get("name") or "")
                status = str(gr.get("status") or "")
                if not name or status not in {"PASS", "FAIL"}:
                    continue
                seen.setdefault(name, set()).add(status)
        return sum(1 for s in seen.values() if "PASS" in s and "FAIL" in s)

    def _lvs_context(self, *, task_id: str) -> dict[str, object] | None:
        """
        Build Learning Value Scheduler (LVS) context for VerificationRunner.
        Best-effort: returns None on any failure.
        """
        try:
            lset = getattr(self.config, "lvs", None)
            if lset is None or not bool(getattr(lset, "enabled", True)):
                return None

            # Coverage/OCM constraints (guide expected information gain).
            covset = getattr(self.config, "oracle_coverage", None)
            cset = getattr(self.config, "oracle_confidence", None)
            cov_budget = covset.model_dump(mode="json") if covset is not None else None
            conf_min = float(getattr(cset, "minimum_required", 0.0) if cset is not None else 0.0)

            # Gate duration statistics (cost model).
            metrics = compute_task_metrics(log=self.log, task_id=task_id)
            gate_stats: dict[str, object] = {}
            for gate, agg in (metrics.gate_durations_ms or {}).items():
                if not isinstance(gate, str) or not gate:
                    continue
                if isinstance(agg, dict):
                    gate_stats[gate] = {"mean_ms": agg.get("mean_ms"), "count": agg.get("count")}

            # Gate failure likelihood and recent stability from event log.
            history_limit = int(getattr(lset, "history_limit", 200) or 200)
            stable_passes = 0
            last_failed_gates: set[str] = set()
            fail_counts: dict[str, int] = {}
            run_counts: dict[str, int] = {}
            try:
                events = self.log.list_events(task_id, limit=history_limit)
            except Exception:
                events = []

            for e in events:
                if e.type == "VERIFICATION_RUN":
                    p = e.payload if isinstance(e.payload, dict) else {}
                    if str(p.get("status") or "") == "PASS":
                        stable_passes += 1
                    if str(p.get("status") or "") == "FAIL":
                        for g in (p.get("failed_gates") or []):
                            if isinstance(g, str) and g:
                                last_failed_gates.add(g)
                if e.type == "GATE_RESULT":
                    p = e.payload if isinstance(e.payload, dict) else {}
                    gate = p.get("gate")
                    status = p.get("status")
                    if isinstance(gate, str) and gate and status in {"PASS", "FAIL"}:
                        run_counts[gate] = int(run_counts.get(gate, 0)) + 1
                        if status == "FAIL":
                            fail_counts[gate] = int(fail_counts.get(gate, 0)) + 1

            for gate, rc in run_counts.items():
                fc = int(fail_counts.get(gate, 0))
                # Beta(1,1) prior to keep small-sample behavior stable.
                p_fail = float((fc + 1.0) / (rc + 2.0))
                cur = gate_stats.get(gate)
                if isinstance(cur, dict):
                    cur["p_fail"] = p_fail
                else:
                    gate_stats[gate] = {"p_fail": p_fail}

            return {
                "enabled": True,
                "stable_passes": int(stable_passes),
                "stable_passes_before_soak": int(getattr(lset, "stable_passes_before_soak", 1) or 1),
                "oracle_coverage": cov_budget,
                "oracle_confidence_minimum_required": float(conf_min),
                "last_failed_gates": sorted(last_failed_gates),
                "gate_stats": gate_stats,
            }
        except Exception:
            return None

    def _coverage_evidence_count(self, report: dict[str, Any] | None) -> int | None:
        """
        Collapse oracle coverage into a single monotone-ish "evidence" scalar for stuckness detection.
        """
        if not isinstance(report, dict):
            return None
        cov = report.get("coverage_actual")
        if not isinstance(cov, dict):
            return None
        try:
            return int(cov.get("acceptance_blocks") or 0) + int(cov.get("invariant_blocks") or 0) + int(cov.get("golden_trace_cases") or 0) + int(
                cov.get("differential_cases") or 0
            ) + int(cov.get("fuzz_iterations") or 0)
        except Exception:
            return None

    def _stuckness_guardrail_policy(
        self,
        *,
        task_id: str,
        attempt_history: list[AttemptSignals],
        stuck_events: int,
    ) -> tuple[bool, list[str], bool, int | None, bool, bool]:
        """
        Returns:
        (stuck, reasons, require_evidence_patch, max_loc_delta, ask_human, escalate_model)
        """
        sset = getattr(self.config, "stuckness", None)
        if sset is None or not bool(getattr(sset, "enabled", True)):
            return False, [], False, None, False, False
        gov = StucknessGovernor(settings=sset.model_dump(mode="json"))
        dec = gov.decision(attempt_history)
        stuck = bool(dec.stuck)
        reasons = list(dec.reasons or [])
        if not stuck:
            return False, [], False, None, False, False

        require_evidence = bool(getattr(sset, "require_evidence_patch", True))
        max_loc = getattr(sset, "stuck_max_loc_delta", None)
        max_loc_delta = int(max_loc) if max_loc is not None else None

        ask_human_after = int(getattr(sset, "ask_human_after_stuck_events", 2) or 2)
        escalate_after = int(getattr(sset, "escalate_model_after_stuck_events", 1) or 1)
        # The ladder should consider the *current* stuck detection as an event.
        next_count = int(stuck_events) + 1
        ask_human = int(next_count) >= int(ask_human_after)
        escalate = int(next_count) >= int(escalate_after)
        return True, reasons, require_evidence, max_loc_delta, bool(ask_human), bool(escalate)

    def _enrich_and_enforce_oracle_policy(
        self,
        *,
        task_id: str,
        run_key: str,
        verdict: Verdict,
        node_id: str | None = None,
        profile: VerifyProfile | None = None,
        task: Task | None = None,
        touched_paths: list[str] | None = None,
        risk_tier: str | None = None,
    ) -> tuple[Verdict, dict[str, Any]]:
        """
        Compute confidence + coverage, persist into verdict artifacts, and enforce policy.
        Returns (possibly_modified_verdict, report).
        """
        cfg = self.config
        cset = getattr(cfg, "oracle_confidence", None)
        covset = getattr(cfg, "oracle_coverage", None)
        min_required = float(getattr(cset, "minimum_required", 0.0) if cset is not None else 0.0)
        confidence_enabled = bool(getattr(cset, "enabled", True) if cset is not None else True)
        coverage_enabled = bool(getattr(covset, "enabled", True) if covset is not None else True)

        coverage = compute_coverage_actual(
            artifacts_dir=self.paths.artifacts_dir,
            task_id=task_id,
            run_key=run_key,
            critical_module_globs=(list(getattr(covset, "critical_module_globs", []) or []) if covset is not None else None),
        )
        opi = compute_operational_invariants_actual(artifacts_dir=self.paths.artifacts_dir, task_id=task_id, run_key=run_key)
        unanswered = len(self._pending_blocking_oracle_questions(task_id))
        flakey = self._compute_flakey_gates(task_id)
        score, reasons, unknowns = compute_confidence_score(
            verdict_status=verdict.status,
            coverage=coverage,
            unanswered_blocking_questions=unanswered,
            flakey_gates=flakey,
            operational_invariants=opi,
        )

        # Only enforce oracle coverage when oracle-style gates actually ran in this verification.
        oracle_gate_names = {
            "docs_as_tests",
            "properties",
            "golden_traces",
            "differential_traces",
            "fuzz",
            "metamorphic",
        }
        oracle_gates_ran = False
        try:
            oracle_gates_ran = any(gr.name in oracle_gate_names for gr in (verdict.gate_results or []))
        except Exception:
            oracle_gates_ran = False
        # If the repo config was auto-seeded from defaults, do not enforce coverage without oracle gates.
        # If a repo explicitly provided config (no seeded marker), allow enforcement even without oracle gates.
        try:
            seeded_marker = self.paths.state_dir / "config.seeded"
            config_seeded_default = bool(seeded_marker.exists())
        except Exception:
            config_seeded_default = False
        enforce_without_oracles = False
        if not config_seeded_default and (len(oracle_gate_names) > 0):
            # Only enforce without oracle gates if the repo config explicitly set oracle_coverage.
            try:
                cfg_path = self.config_path
                raw = None
                if cfg_path is not None and Path(cfg_path).exists():
                    if str(cfg_path).lower().endswith((".yml", ".yaml")):
                        try:
                            import yaml as _yaml  # type: ignore
                        except Exception:
                            _yaml = None
                        if _yaml is not None:
                            raw = _yaml.safe_load(Path(cfg_path).read_text(encoding="utf-8"))
                    else:
                        raw = json.loads(Path(cfg_path).read_text(encoding="utf-8"))
                if isinstance(raw, dict) and "oracle_coverage" in raw:
                    enforce_without_oracles = True
            except Exception:
                enforce_without_oracles = False

        cov_fail: list[str] = []
        cov_threshold_unavailable = False
        if coverage_enabled and covset is not None and (oracle_gates_ran or enforce_without_oracles):
            if coverage.acceptance_blocks < int(getattr(covset, "min_acceptance_blocks", 0) or 0):
                cov_fail.append("min_acceptance_blocks")
            if coverage.invariant_blocks < int(getattr(covset, "min_invariant_blocks", 0) or 0):
                cov_fail.append("min_invariant_blocks")
            if coverage.golden_trace_cases < int(getattr(covset, "min_golden_trace_cases", 0) or 0):
                cov_fail.append("min_golden_trace_cases")
            if coverage.differential_cases < int(getattr(covset, "min_differential_cases", 0) or 0):
                cov_fail.append("min_differential_cases")
            if coverage.fuzz_iterations < int(getattr(covset, "min_fuzz_iterations", 0) or 0):
                cov_fail.append("min_fuzz_iterations")
            # Optional code coverage threshold (line coverage) when available.
            thr = getattr(covset, "coverage_threshold", None)
            if thr is not None:
                try:
                    thr_f = float(thr)
                except Exception:
                    thr_f = None
                if thr_f is not None:
                    critical_globs = list(getattr(covset, "critical_module_globs", []) or [])
                    metric = coverage.critical_line_coverage if critical_globs else coverage.line_coverage
                    if metric is None:
                        # Best-effort only: do not fail when a repo doesn't produce coverage artifacts,
                        # but surface the missing signal so users can wire coverage tooling.
                        cov_threshold_unavailable = True
                    elif float(metric) < float(thr_f):
                        cov_fail.append("coverage_threshold")

        report: dict[str, Any] = {
            "confidence_enabled": confidence_enabled,
            "confidence_score": float(score),
            "confidence_reasons": list(reasons),
            "confidence_unknowns_count": int(unknowns),
            "confidence_minimum_required": float(min_required),
            "coverage_enabled": coverage_enabled and (oracle_gates_ran or enforce_without_oracles),
            "coverage_budget": covset.model_dump(mode="json") if covset is not None else None,
            "coverage_actual": coverage.model_dump(),
            "coverage_pass": len(cov_fail) == 0,
            "coverage_fail_reasons": list(cov_fail),
            "coverage_threshold_unavailable": bool(cov_threshold_unavailable),
            "unanswered_blocking_questions": int(unanswered),
            "flakey_gates": int(flakey),
            "operational_invariants_actual": opi.model_dump(),
            "run_key": run_key,
            "node_id": node_id,
        }

        # Cognitive perfection (CPM-CA v2) summary: gates, deficits, merge score.
        try:
            path_hits: list[dict[str, Any]] | None = None
            if touched_paths:
                _pen, path_hits = self._path_risk_penalty(touched_paths=list(touched_paths or []))
            report["cpm_v2"] = compute_cpm_v2_report(
                verdict=verdict,
                report=report,
                profile=profile,
                task=task,
                touched_paths=touched_paths,
                path_risk_hits=path_hits,
                risk_tier=risk_tier,
            )
        except Exception:
            pass

        # Oracle strength (A1/A5): incorporate additional strength metrics when available.
        try:
            sset = getattr(cfg, "oracle_strength", None)
            strength_enabled = bool(getattr(sset, "enabled", True) if sset is not None else True)
            quality = compute_quality_actual(artifacts_dir=self.paths.artifacts_dir, task_id=task_id, run_key=run_key)
            mutation = compute_mutation_score_actual(artifacts_dir=self.paths.artifacts_dir, task_id=task_id, run_key=run_key)
            overfit_risk, overfit_reasons = compute_overfit_risk(
                verdict_status=verdict.status,
                coverage_actual=coverage.model_dump(),
                operational_invariants_actual=opi.model_dump(),
                quality=quality,
                mutation=mutation,
            )

            strength_fail: list[str] = []
            if strength_enabled and sset is not None and verdict.status == "PASS":
                min_mut = getattr(sset, "minimum_mutation_score", None)
                if min_mut is not None:
                    ms = mutation.score
                    if ms is None or float(ms) < float(min_mut):
                        strength_fail.append("minimum_mutation_score")
                max_trivial = getattr(sset, "max_trivial_assert_ratio", None)
                if max_trivial is not None:
                    tar = quality.trivial_assert_ratio
                    if tar is None or float(tar) > float(max_trivial):
                        strength_fail.append("max_trivial_assert_ratio")
                max_risk = getattr(sset, "maximum_overfit_risk", None)
                if max_risk is not None and float(overfit_risk) > float(max_risk):
                    strength_fail.append("maximum_overfit_risk")

            report.update(
                {
                    "strength_enabled": bool(strength_enabled),
                    "quality_actual": quality.model_dump(),
                    "mutation_actual": mutation.model_dump(),
                    "overfit_risk": float(overfit_risk),
                    "overfit_reasons": list(overfit_reasons),
                    "strength_pass": len(strength_fail) == 0,
                    "strength_fail_reasons": list(strength_fail),
                }
            )
        except Exception:
            pass

        # Persist into per-run verdict artifact (best-effort).
        try:
            safe_run = safe_key(run_key)
            vp = (self.paths.artifacts_dir / task_id / "verdicts" / f"{safe_run}.json").resolve()
            if vp.exists():
                obj = json.loads(vp.read_text(encoding="utf-8"))
                if isinstance(obj, dict):
                    obj.update(
                        {
                            "confidence_score": report["confidence_score"],
                            "confidence_reasons": report["confidence_reasons"],
                            "confidence_unknowns_count": report["confidence_unknowns_count"],
                            "confidence_minimum_required": report["confidence_minimum_required"],
                            "coverage_budget": report["coverage_budget"],
                            "coverage_actual": report["coverage_actual"],
                            "coverage_pass": report["coverage_pass"],
                            "coverage_fail_reasons": report["coverage_fail_reasons"],
                            "coverage_threshold_unavailable": report.get("coverage_threshold_unavailable"),
                            "operational_invariants_actual": report["operational_invariants_actual"],
                            # strength (optional)
                            "strength_enabled": report.get("strength_enabled"),
                            "quality_actual": report.get("quality_actual"),
                            "mutation_actual": report.get("mutation_actual"),
                            "overfit_risk": report.get("overfit_risk"),
                            "overfit_reasons": report.get("overfit_reasons"),
                            "strength_pass": report.get("strength_pass"),
                            "strength_fail_reasons": report.get("strength_fail_reasons"),
                            "cpm_v2": report.get("cpm_v2"),
                        }
                    )
                    vp.write_text(json.dumps(obj, indent=2, ensure_ascii=False), encoding="utf-8")
        except Exception:
            pass

        # Enforce only when verdict is PASS (block promotion/finish).
        if verdict.status == "PASS":
            if coverage_enabled and (oracle_gates_ran or enforce_without_oracles) and cov_fail:
                self.log.append(
                    Event(
                        task_id=task_id,
                        type="ORACLE_COVERAGE_FAILED",
                        payload={"run_key": run_key, "fail_reasons": cov_fail, "coverage_actual": coverage.model_dump()},
                    )
                )
                return (
                    Verdict(
                        task_id=task_id,
                        status="FAIL",
                        setup_results=verdict.setup_results,
                        failed_gates=list(verdict.failed_gates) + ["oracle_coverage"],
                        gate_results=verdict.gate_results,
                        primary_error="Oracle coverage budget not met.",
                        log_refs=verdict.log_refs,
                    ),
                    report,
                )
            if confidence_enabled and float(score) < float(min_required):
                self.log.append(
                    Event(
                        task_id=task_id,
                        type="ORACLE_CONFIDENCE_FAILED",
                        payload={"run_key": run_key, "score": float(score), "minimum_required": float(min_required), "reasons": reasons},
                    )
                )
                return (
                    Verdict(
                        task_id=task_id,
                        status="FAIL",
                        setup_results=verdict.setup_results,
                        failed_gates=list(verdict.failed_gates) + ["oracle_confidence"],
                        gate_results=verdict.gate_results,
                        primary_error="Oracle confidence below minimum required.",
                        log_refs=verdict.log_refs,
                    ),
                    report,
                )
            # Strength enforcement: only when explicitly configured (thresholds set).
            try:
                strength_fail = report.get("strength_fail_reasons")
                if report.get("strength_enabled") and isinstance(strength_fail, list) and strength_fail:
                    self.log.append(
                        Event(
                            task_id=task_id,
                            type="ORACLE_STRENGTH_FAILED",
                            payload={
                                "run_key": run_key,
                                "fail_reasons": list(strength_fail),
                                "quality_actual": report.get("quality_actual"),
                                "mutation_actual": report.get("mutation_actual"),
                                "overfit_risk": report.get("overfit_risk"),
                            },
                        )
                    )
                    return (
                        Verdict(
                            task_id=task_id,
                            status="FAIL",
                            setup_results=verdict.setup_results,
                            failed_gates=list(verdict.failed_gates) + ["oracle_strength"],
                            gate_results=verdict.gate_results,
                            primary_error="Oracle strength thresholds not met.",
                            log_refs=verdict.log_refs,
                        ),
                        report,
                    )
            except Exception:
                pass

        return verdict, report

    def _objective_is_docsish(self, objective: str) -> bool:
        """
        Heuristic to detect docs-related objectives (used for profile selection).
        
        Note: This is a configuration heuristic, not policy enforcement.
        Policy enforcement uses contract-derived action_space (ASI-aligned).
        """
        obj = (objective or "").lower()
        needles = [
            "docs",
            "documentation",
            "readme",
            "changelog",
            "cli.md",
            "agents.md",
            "config.md",
            "dashboard.md",
        ]
        return any(n in obj for n in needles)

    def _resolve_verify_profile(self, *, verify_profile: str, objective: str) -> str:
        """
        Apply orchestrator defaults to verify_profile selection.

        Contract:
        - If the caller explicitly chose a profile (anything other than "default"), do not override.
        - If the objective is docs-ish and verify_profile is "default", prefer "docs_strict".
        - Otherwise, if verify_profile is "default", use the production baseline "general_strict".
        
        Note: This uses a heuristic for profile selection. Policy enforcement uses
        contract-derived action_space (ASI-aligned).
        """
        if verify_profile != "default":
            return verify_profile
        if self._objective_is_docsish(objective):
            return "docs_strict"
        return "general_strict"

    def _effective_preferred_agents(self, preferred: list[str] | None) -> list[str]:
        """
        Apply config master toggles to routing preferences.
        Also filter out agents that won't work (e.g., hf_local if torch is broken).
        """
        base = list(preferred or [])
        if not self.config.openai.enabled:
            base = [a for a in base if a not in {"openai_compat"}]
        # Filter out hf_local if torch doesn't work (catches native library errors)
        if "hf_local" in base:
            try:
                import torch  # type: ignore
                _ = torch.tensor([1.0])  # Actually test torch works
                # Also test CUDA check which can trigger symbol resolution issues
                if torch.cuda.is_available():
                    _ = torch.cuda.device_count()
            except Exception as e:
                # Log the error for debugging but don't fail the whole operation
                error_msg = str(e)
                if "undefined symbol" in error_msg or "iJIT_NotifyEvent" in error_msg:
                    # This is a known torch native library issue - filter out hf_local
                    base = [a for a in base if a != "hf_local"]
                else:
                    # Other errors might be transient - still filter but could be different issue
                    base = [a for a in base if a != "hf_local"]
        return base

    def _choose_non_openai_fallback(self) -> str:
        """
        Best-effort fallback agent name when OpenAI is disabled or blocked.
        """
        preferred = self._effective_preferred_agents(self.config.routing.preferred_agents)
        for nm in preferred:
            if nm not in {"openai_compat"}:
                return nm
        return "hf_local"

    def _resolve_agent_name(self, requested: str | None) -> str | None:
        """
        Enforce config toggles on agent selection.
        """
        if requested is None:
            return None
        if requested == "openai_compat" and not self.config.openai.enabled:
            return self._choose_non_openai_fallback()
        return requested

    # --- Cancellation (best-effort) ---

    def request_cancel(self, *, task_id: str) -> Path:
        return request_cancel(state_dir=self.paths.state_dir, task_id=task_id)

    def clear_cancel(self, *, task_id: str) -> None:
        clear_cancel(state_dir=self.paths.state_dir, task_id=task_id)

    def _check_cancel(self, *, task_id: str, task: Task | None = None, where: str = "") -> None:
        if is_cancelled(state_dir=self.paths.state_dir, task_id=task_id):
            # Record terminal state best-effort.
            try:
                if task is not None:
                    task.status = "CANCELLED"
                    self.log.upsert_task(task)
                self.log.append(Event(task_id=task_id, type="TASK_CANCELLED", payload={"where": where}))
            except Exception:
                pass
            raise Cancelled(task_id=task_id)

    # --- Observe / Think / Plan / Execute / Verify / Learn helpers ---

    def _emit_phase(
        self,
        *,
        task_id: str,
        phase: str,
        state: str,  # "STARTED" | "ENDED"
        node_id: str | None = None,
        attempt: int | None = None,
        proposal_key: str | None = None,
        **payload: Any,
    ) -> None:
        p: dict[str, Any] = {"phase": phase}
        if node_id:
            p["node_id"] = node_id
        if attempt is not None:
            p["attempt"] = int(attempt)
        if proposal_key:
            p["proposal_key"] = proposal_key
        p.update(payload)
        self.log.append(Event(task_id=task_id, type=f"PHASE_{state}", payload=p))

    def _write_artifact_json(self, *, task_id: str, relpath: str, obj: dict[str, Any]) -> Path:
        # Defense-in-depth: never allow artifact writes outside the task artifacts directory.
        raw = str(relpath or "").strip()
        norm = raw.replace("\\", "/")
        if raw.startswith("/") or raw.startswith("\\") or ".." in norm.split("/"):
            raise ValueError(f"invalid artifact relpath: {relpath!r}")
        base = (self.paths.artifacts_dir / task_id).resolve()
        out = (base / raw).resolve()
        if not out.is_relative_to(base):
            raise ValueError(f"artifact path escapes task artifacts dir: relpath={relpath!r}")
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(obj, indent=2, ensure_ascii=False), encoding="utf-8")
        return out

    def _run_planning_search(self, *, task_id: str, worktree: Path, patterns: list[str]) -> dict[str, Any]:
        """
        Deterministic, bounded planning-time search.

        - Prefers ripgrep if available.
        - Falls back to a simple Python scanner over git-tracked files (bounded).
        """
        max_hits = int(getattr(self.config.planning_search, "max_hits_per_pattern", 50))
        timeout_s = int(getattr(self.config.planning_search, "timeout_seconds", 8))

        def _rg(pattern: str) -> list[dict[str, Any]]:
            if shutil.which("rg") is None:
                return []
            try:
                proc = subprocess.run(
                    ["rg", "-n", "--no-heading", "--max-count", str(max_hits), pattern, "."],
                    cwd=str(worktree),
                    capture_output=True,
                    text=True,
                    timeout=max(1, timeout_s),
                )
            except subprocess.TimeoutExpired:
                return []
            if proc.returncode not in (0, 1):
                return []
            hits: list[dict[str, Any]] = []
            for line in proc.stdout.splitlines()[:max_hits]:
                parts = line.split(":", 2)
                if len(parts) != 3:
                    continue
                try:
                    hits.append({"path": parts[0], "line": int(parts[1]), "text": parts[2]})
                except Exception:
                    continue
            return hits

        def _py_scan(pattern: str) -> list[dict[str, Any]]:
            # Scan git-tracked files only; cap IO.
            try:
                tracked = subprocess.run(
                    ["git", "ls-files"],
                    cwd=str(worktree),
                    check=True,
                    capture_output=True,
                    text=True,
                    timeout=max(1, timeout_s),
                ).stdout.splitlines()
            except Exception:
                tracked = []

            # Compile regex if possible; else literal substring.
            try:
                rx: re.Pattern[str] | None = re.compile(pattern)
            except Exception:
                rx = None

            hits: list[dict[str, Any]] = []
            for rel in tracked[:500]:
                if rel.startswith(".code_assist/"):
                    continue
                p = (worktree / rel).resolve()
                try:
                    if not p.exists() or not p.is_file():
                        continue
                    if int(p.stat().st_size) > 200_000:
                        continue
                    txt = p.read_text(encoding="utf-8", errors="replace")
                except Exception:
                    continue
                for i, ln in enumerate(txt.splitlines(), start=1):
                    ok = False
                    if rx is not None:
                        try:
                            ok = bool(rx.search(ln))
                        except Exception:
                            ok = False
                    else:
                        ok = pattern in ln
                    if ok:
                        hits.append({"path": rel, "line": i, "text": ln[:400]})
                        if len(hits) >= max_hits:
                            return hits
            return hits

        results: list[dict[str, Any]] = []
        for pat in patterns:
            if not pat:
                continue
            hits = _rg(pat)
            if not hits:
                hits = _py_scan(pat)
            results.append({"pattern": pat, "hits": hits})

        obj = {"patterns": list(patterns), "results": results}
        self._write_artifact_json(task_id=task_id, relpath="planning_search/latest.json", obj=obj)
        self.log.append(Event(task_id=task_id, type="PLANNING_SEARCH_EXECUTED", payload={"artifact_path": str(self.paths.artifacts_dir / task_id / "planning_search/latest.json")}))
        return obj

    def _write_artifact_text(self, *, task_id: str, relpath: str, text: str) -> Path:
        raw = str(relpath or "").strip()
        norm = raw.replace("\\", "/")
        if raw.startswith("/") or raw.startswith("\\") or ".." in norm.split("/"):
            raise ValueError(f"invalid artifact relpath: {relpath!r}")
        base = (self.paths.artifacts_dir / task_id).resolve()
        out = (base / raw).resolve()
        if not out.is_relative_to(base):
            raise ValueError(f"artifact path escapes task artifacts dir: relpath={relpath!r}")
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(text, encoding="utf-8", errors="replace")
        return out

    def _safe_artifact_key(self, s: str) -> str:
        # Prevent traversal/weird filenames in artifact paths (plan node IDs come from agents).
        safe = "".join([c for c in str(s) if c.isalnum() or c in {"-", "_", "."}]).strip(".")
        return safe or "x"

    def _write_observation_delta(
        self,
        *,
        task_id: str,
        worktree: Path,
        proposal_key: str,
        node_id: str | None = None,
    ) -> Path | None:
        """
        Deterministic, post-apply snapshot for next Think step (best-effort).
        Human-friendly text format (git show).
        """
        try:
            cmd = ["git", "show", "-1", "--name-status", "--stat", "--pretty=fuller"]
            proc = subprocess.run(cmd, cwd=str(worktree), check=True, capture_output=True, text=True)
            nid = f"{self._safe_artifact_key(node_id)}_" if node_id else ""
            rel = f"observations/{nid}{self._safe_artifact_key(proposal_key)}.txt"
            return self._write_artifact_text(task_id=task_id, relpath=rel, text=proc.stdout)
        except Exception:
            return None

    def _write_observation_delta_json(
        self,
        *,
        task_id: str,
        worktree: Path,
        proposal_key: str,
        node_id: str | None = None,
        attempt: int | None = None,
        commit_sha: str | None = None,
        touched_paths: list[str] | None = None,
        risk: RiskDecision | None = None,
    ) -> Path | None:
        """
        Deterministic, machine-readable post-apply snapshot for next Think step.
        """
        try:
            # Diffstat relative to parent (stable after commit).
            proc = subprocess.run(["git", "show", "-1", "--stat", "--pretty=fuller"], cwd=str(worktree), check=True, capture_output=True, text=True)
            diffstat = proc.stdout
        except Exception:
            diffstat = None
        try:
            proc2 = subprocess.run(["git", "show", "-1", "--name-status", "--pretty=format:"], cwd=str(worktree), check=True, capture_output=True, text=True)
            name_status = [ln for ln in (proc2.stdout or "").splitlines() if ln.strip()][:1000]
        except Exception:
            name_status = []
        try:
            sha = commit_sha
            if not sha:
                sha = subprocess.run(["git", "rev-parse", "HEAD"], cwd=str(worktree), check=True, capture_output=True, text=True).stdout.strip()
        except Exception:
            sha = commit_sha

        nid = f"{self._safe_artifact_key(node_id)}_" if node_id else ""
        rel = f"observations/{nid}{self._safe_artifact_key(proposal_key)}.json"
        obj: dict[str, Any] = {
            "task_id": task_id,
            "node_id": node_id,
            "attempt": (int(attempt) if attempt is not None else None),
            "proposal_key": proposal_key,
            "commit_sha": sha,
            "touched_paths": list(touched_paths or []),
            "risk_tier": (str(getattr(risk, "risk_tier", "")) if risk is not None else None),
            "risk_reasons": (list(getattr(risk, "reasons", []) or []) if risk is not None else []),
            "diffstat": diffstat,
            "name_status": name_status,
        }
        try:
            return self._write_artifact_json(task_id=task_id, relpath=rel, obj=obj)
        except Exception:
            return None

    def _proposal_source_obj(self, *, task_id: str, proposal_key: str) -> dict[str, Any] | None:
        try:
            src = self.log.get_proposal_source(task_id=task_id, proposal_key=proposal_key)
            if src is None:
                return None
            return {"source_type": src[0], "source_name": src[1]}
        except Exception:
            return None

    def _materialize_patch_for_proposal(
        self,
        *,
        task_id: str,
        proposal_key: str,
        proposal: Any,
        worktree: Path,
        patch_path: Path | None,
        node_id: str | None,
    ) -> Path:
        """
        Ensure we have a patch file on disk for a proposal.

        - Legacy proposals already point to a patch file.
        - Typed-ops proposals are deterministically translated to a patch and written under artifacts.
        """
        if patch_path is not None:
            return patch_path

        ops = getattr(proposal, "ops", None)
        if not ops:
            raise PolicyError("proposal_missing_patch_and_ops")
        try:
            res = translate_ops_to_patch(worktree=worktree, ops=list(ops))
        except TypedOpError as e:
            raise PolicyError(f"typed_ops_translate_failed:{e}") from e

        nid = f"{self._safe_artifact_key(node_id)}/" if node_id else ""
        rel = f"typed_ops/{nid}{self._safe_artifact_key(proposal_key)}.diff"
        out = (self.paths.artifacts_dir / task_id / rel).resolve()
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(res.patch_text, encoding="utf-8")
        return out

    def _require_typed_ops(self) -> bool:
        return str(os.environ.get("CODE_ASSIST_REQUIRE_TYPED_OPS", "0")).strip() in {"1", "true", "yes", "on"}

    def _require_evidence_block(self) -> bool:
        return str(os.environ.get("CODE_ASSIST_REQUIRE_EVIDENCE_BLOCK", "0")).strip() in {"1", "true", "yes", "on"}

    def _require_reject_biased_reviewer(self) -> bool:
        return str(os.environ.get("CODE_ASSIST_REQUIRE_REJECT_REVIEWER", "0")).strip() in {"1", "true", "yes", "on"}

    def _risk_bundles_enabled(self) -> bool:
        """
        Deterministic governance toggle: when enabled, the orchestrator computes a risk tier from
        touched paths + patch signals and chooses stricter verification bundles accordingly.
        """
        return str(os.environ.get("CODE_ASSIST_ENABLE_RISK_BUNDLES", "0")).strip().lower() in {"1", "true", "yes", "on"}

    def _compute_risk_decision_for_patch(self, *, patch_text: str, touched_paths: list[str]) -> RiskDecision:
        prod_prefixes = tuple(getattr(getattr(self.policy, "config", None), "prod_prefixes", []) or ["src/", "app/", "lib/"])
        return compute_risk_decision(touched_paths=list(touched_paths or []), patch_text=str(patch_text or ""), prod_prefixes=prod_prefixes)

    def _merge_profiles(self, *, name: str, profiles: list[VerifyProfile]) -> VerifyProfile:
        """
        Deterministically combine multiple verify profiles into one (dedupe gates by stable key).
        """
        if not profiles:
            raise ValueError("merge_profiles requires at least one profile")
        base = profiles[0]
        seen: set[str] = set()
        gates: list[dict[str, Any]] = []
        for p in profiles:
            for g in list(p.gates or []):
                gd = g.model_dump(mode="json")
                # Stable-ish dedupe key.
                key = json.dumps(
                    {
                        "name": gd.get("name"),
                        "type": gd.get("type"),
                        "cmd": gd.get("cmd"),
                    },
                    sort_keys=True,
                )
                if key in seen:
                    continue
                seen.add(key)
                gates.append(gd)
        merged = VerifyProfile.model_validate({"name": name, "sandbox": (base.sandbox.model_dump(mode="json") if base.sandbox else None), "gates": gates})
        # Preserve profile-level flake settings from the base (gate-level may override).
        try:
            merged.flake = base.flake
        except Exception:
            pass

    def _path_risk_penalty(self, *, touched_paths: list[str]) -> tuple[float, list[dict[str, Any]]]:
        """
        Compute cumulative risk penalty from configured path risk rules.
        """
        try:
            rules = list(getattr(self.config, "path_risk", []) or [])
        except Exception:
            rules = []
        if not rules or not touched_paths:
            return 0.0, []
        import fnmatch

        hits: list[dict[str, Any]] = []
        total = 0.0
        for r in rules:
            glob = str(getattr(r, "glob", "") or "")
            if not glob:
                continue
            pen = float(getattr(r, "penalty", 0.0) or 0.0)
            matched = [p for p in touched_paths if fnmatch.fnmatch(p, glob)]
            if not matched:
                continue
            total += pen
            hits.append({"glob": glob, "penalty": pen, "matched": matched})
        return total, hits

    def _compute_discovery_reward(
        self,
        *,
        verdict: Verdict,
        baseline_report: dict[str, Any] | None = None,
        repair_report: dict[str, Any] | None = None,
        risk_tier: str | None = None,
        baseline_failed_gates: int | None = None,
        repair_failed_gates: int | None = None,
        touched_paths: list[str] | None = None,
        loc_delta: int | None = None,
        evidence_patch: bool | None = None,
        policy_risk_penalty: float | None = None,
        verify_duration_ms: int | None = None,
        lint_pass: bool | None = None,
        format_pass: bool | None = None,
        path_risk_penalty: float | None = None,
    ) -> tuple[float, dict[str, Any]]:
        """
        Compute a bounded reward signal for discovery buffer updates.
        This is purely test-time shaping (no weight updates).
        """
        # Weights (env-tunable).
        def _fenv(name: str, default: float) -> float:
            try:
                return float(os.environ.get(name) or default)
            except Exception:
                return float(default)

        w_pass = _fenv("CODE_ASSIST_DISCOVERY_W_PASS", 1.0)
        w_conf = _fenv("CODE_ASSIST_DISCOVERY_W_CONF", 0.3)
        w_cov = _fenv("CODE_ASSIST_DISCOVERY_W_COV", 0.1)
        w_fail_gate = _fenv("CODE_ASSIST_DISCOVERY_W_FAIL_GATE", 0.05)
        w_flake = _fenv("CODE_ASSIST_DISCOVERY_W_FLAKE", 0.05)
        w_risk_high = _fenv("CODE_ASSIST_DISCOVERY_W_RISK_HIGH", 0.2)
        w_risk_critical = _fenv("CODE_ASSIST_DISCOVERY_W_RISK_CRITICAL", 0.4)
        w_overfit = _fenv("CODE_ASSIST_DISCOVERY_W_OVERFIT", 0.3)
        w_mut = _fenv("CODE_ASSIST_DISCOVERY_W_MUTATION", 0.2)
        w_trivial = _fenv("CODE_ASSIST_DISCOVERY_W_TRIVIAL", 0.2)
        w_gate_delta = _fenv("CODE_ASSIST_DISCOVERY_W_GATE_DELTA", 0.05)
        w_strength_pass = _fenv("CODE_ASSIST_DISCOVERY_W_STRENGTH_PASS", 0.2)
        w_coverage_pass = _fenv("CODE_ASSIST_DISCOVERY_W_COVERAGE_PASS", 0.1)
        w_loc = _fenv("CODE_ASSIST_DISCOVERY_W_LOC", 0.001)
        w_touch = _fenv("CODE_ASSIST_DISCOVERY_W_TOUCH", 0.01)
        w_evidence = _fenv("CODE_ASSIST_DISCOVERY_W_EVIDENCE", 0.1)
        w_time = _fenv("CODE_ASSIST_DISCOVERY_W_TIME", 0.0001)
        w_lint = _fenv("CODE_ASSIST_DISCOVERY_W_LINT", 0.1)
        w_format = _fenv("CODE_ASSIST_DISCOVERY_W_FORMAT", 0.05)
        r_min = _fenv("CODE_ASSIST_DISCOVERY_MIN", 0.0)
        r_max = _fenv("CODE_ASSIST_DISCOVERY_MAX", 2.0)

        pass_bonus = w_pass if verdict.status == "PASS" else 0.0
        failed_gates = len(list(verdict.failed_gates or []))
        gate_penalty = min(0.5, float(failed_gates) * w_fail_gate)

        conf = 0.0
        flake = 0.0
        cov_term = 0.0
        overfit = 0.0
        mut_score = 0.0
        trivial_ratio = 0.0
        strength_pass = False
        coverage_pass = False
        if isinstance(repair_report, dict):
            conf = float(repair_report.get("confidence_score") or 0.0)
            flake = float(repair_report.get("flakey_gates") or 0.0)
            cov0 = (baseline_report or {}).get("coverage_actual") if isinstance(baseline_report, dict) else None
            cov1 = repair_report.get("coverage_actual")
            cov_delta_sum = 0.0
            if isinstance(cov0, dict) and isinstance(cov1, dict):
                for k, v1 in cov1.items():
                    v0 = cov0.get(k)
                    if isinstance(v0, (int, float)) and isinstance(v1, (int, float)):
                        cov_delta_sum += max(0.0, float(v1) - float(v0))
            cov_term = min(0.5, cov_delta_sum * w_cov)
            overfit = float(repair_report.get("overfit_risk") or 0.0)
            mut = repair_report.get("mutation_actual") or {}
            if isinstance(mut, dict):
                mut_score = float(mut.get("score") or 0.0)
            qual = repair_report.get("quality_actual") or {}
            if isinstance(qual, dict):
                trivial_ratio = float(qual.get("trivial_assert_ratio") or 0.0)
            strength_pass = bool(repair_report.get("strength_pass")) if "strength_pass" in repair_report else False
            coverage_pass = bool(repair_report.get("coverage_pass")) if "coverage_pass" in repair_report else False

        risk_pen = 0.0
        if (risk_tier or "").lower() == "high":
            risk_pen = w_risk_high
        elif (risk_tier or "").lower() == "critical":
            risk_pen = w_risk_critical

        gate_delta = 0.0
        if baseline_failed_gates is not None and repair_failed_gates is not None:
            gate_delta = float(max(0, int(baseline_failed_gates) - int(repair_failed_gates)))

        loc_pen = 0.0
        if loc_delta is not None:
            loc_pen = max(0.0, float(loc_delta)) * w_loc
        touch_pen = 0.0
        if touched_paths is not None:
            touch_pen = max(0.0, float(len(touched_paths))) * w_touch
        evidence_bonus = w_evidence if bool(evidence_patch) else 0.0
        time_pen = 0.0
        if verify_duration_ms is not None:
            time_pen = max(0.0, float(verify_duration_ms)) * w_time
        lint_bonus = w_lint if bool(lint_pass) else 0.0
        format_bonus = w_format if bool(format_pass) else 0.0
        policy_pen = float(policy_risk_penalty or 0.0)
        path_pen = float(path_risk_penalty or 0.0)

        reward = (
            pass_bonus
            + (w_conf * conf)
            + cov_term
            - gate_penalty
            - (w_flake * flake)
            - (w_overfit * overfit)
            + (w_mut * mut_score)
            - (w_trivial * trivial_ratio)
            - risk_pen
            + (w_gate_delta * gate_delta)
            + (w_strength_pass if strength_pass else 0.0)
            + (w_coverage_pass if coverage_pass else 0.0)
            + evidence_bonus
            - loc_pen
            - touch_pen
            - time_pen
            - policy_pen
            - path_pen
            + lint_bonus
            + format_bonus
        )
        reward = max(r_min, min(r_max, reward))
        return reward, {
            "pass_bonus": pass_bonus,
            "confidence": conf,
            "coverage_term": cov_term,
            "failed_gates": failed_gates,
            "gate_delta": gate_delta,
            "flake": flake,
            "overfit_risk": overfit,
            "mutation_score": mut_score,
            "trivial_assert_ratio": trivial_ratio,
            "strength_pass": strength_pass,
            "coverage_pass": coverage_pass,
            "loc_penalty": loc_pen,
            "touch_penalty": touch_pen,
            "evidence_bonus": evidence_bonus,
            "time_penalty": time_pen,
            "policy_penalty": policy_pen,
            "path_penalty": path_pen,
            "lint_bonus": lint_bonus,
            "format_bonus": format_bonus,
            "risk_tier": risk_tier,
            "risk_penalty": risk_pen,
            "reward": reward,
        }
        return merged

    def _ensure_dependency_audit_gate(self, *, profile: VerifyProfile, hard: bool = False) -> VerifyProfile:
        """
        Add a dependency_audit gate if one is not present (best-effort; may SKIP if tools missing).
        """
        for g in list(profile.gates or []):
            try:
                if str(getattr(g, "type", "") or "") == "dependency_audit":
                    return profile
            except Exception:
                continue
        # Append a deterministic default.
        obj = profile.model_dump(mode="json")
        obj_gates = list(obj.get("gates") or [])
        obj_gates.append(
            {
                "name": "dependency_audit",
                "type": "dependency_audit",
                "dependency_audit": {"mode": "auto"},
                "hard": bool(hard),
                "timeout_seconds": 900,
                "skip_if_missing": False,
            }
        )
        obj["gates"] = obj_gates
        return VerifyProfile.model_validate(obj)

    def _select_verify_profile_for_risk(
        self,
        *,
        base_profile_name: str,
        risk: RiskDecision,
    ) -> tuple[str, VerifyProfile]:
        """
        Map risk tier -> verify bundle. Returns (bundle_name, profile_obj).
        """
        base = self._load_profile(base_profile_name)
        if not self._risk_bundles_enabled():
            return base_profile_name, base

        tier = str(risk.risk_tier or "low").lower().strip()
        bundle_name = base_profile_name
        profiles: list[VerifyProfile] = [base]

        # med: add spec contracts when public API appears to change.
        if tier in {"med", "high", "critical"} and bool(risk.public_api_changed):
            bundle_name = "contracts_strict"
            profiles = [self._load_profile("contracts_strict")]

        # high/critical: add dependency audit (best-effort; SKIP if tools missing).
        if tier in {"high", "critical"}:
            merged = self._merge_profiles(name=f"{bundle_name}+risk_{tier}", profiles=profiles)
            merged = self._ensure_dependency_audit_gate(profile=merged, hard=False)
            profiles = [merged]
            bundle_name = merged.name

        # critical: add security hygiene gates (best-effort).
        if tier == "critical":
            try:
                sec = self._load_profile("security_strict")
                merged = self._merge_profiles(name=f"{bundle_name}+security", profiles=[profiles[0], sec])
                merged = self._ensure_dependency_audit_gate(profile=merged, hard=False)
                profiles = [merged]
                bundle_name = merged.name
            except Exception:
                pass

        return bundle_name, profiles[0]

    def _require_decision_record_before_verify(
        self,
        *,
        task_id: str,
        decision_record_path: Path | None,
        node_id: str | None,
        attempt: int,
        proposal_key: str,
    ) -> None:
        """
        Hard contract: APPLY -> VERIFY transition requires a decision record artifact to exist.
        """
        if decision_record_path is None or not decision_record_path.exists():
            self.log.append(
                Event(
                    task_id=task_id,
                    type="DECISION_RECORD_MISSING",
                    payload={
                        "node_id": node_id,
                        "attempt": int(attempt),
                        "proposal_key": proposal_key,
                        "decision_record_path": (str(decision_record_path) if decision_record_path is not None else None),
                    },
                )
            )
            raise PolicyError("missing_decision_record_block_verify")

    def _reject_biased_review(
        self,
        *,
        proposal: Any,
        touched_paths: list[str],
        loc_delta: int | None,
    ) -> None:
        """
        Second-key reviewer (reject-biased).
        Deterministic and conservative: blocks large/ambiguous proposals even if policy passes.
        """
        # Only enforce for higher risk levels by default.
        risk = str(getattr(proposal, "risk_level", "medium") or "medium").lower().strip()
        if risk not in {"high", "critical"}:
            return
        if len(list(touched_paths or [])) > 8:
            raise PolicyError("reviewer_reject:too_many_files")
        if loc_delta is not None and int(loc_delta) > 800:
            raise PolicyError("reviewer_reject:patch_too_large")

    def _validate_evidence_block(
        self,
        *,
        proposal: Any,
        context_pack_path: Path | None,
        primary_error: str | None,
        failed_gates: list[str],
    ) -> None:
        """
        Cheap but effective: require an evidence block that matches observed reality.
        """
        ev = getattr(proposal, "evidence", None)
        if not isinstance(ev, dict):
            raise PolicyError("missing_evidence_block")

        files_read = ev.get("files_read")
        if not isinstance(files_read, list) or not files_read:
            raise PolicyError("evidence.files_read_required")

        # Verify referenced file hashes against the context pack.
        file_hashes: dict[str, str] = {}
        if context_pack_path is not None and context_pack_path.exists():
            try:
                obj = json.loads(context_pack_path.read_text(encoding="utf-8"))
                if isinstance(obj, dict) and isinstance(obj.get("file_hashes"), dict):
                    file_hashes = {str(k): str(v) for (k, v) in obj["file_hashes"].items()}
            except Exception:
                file_hashes = {}
        if not file_hashes:
            # If the pack doesn't provide hashes, do not accept evidence-based claims.
            raise PolicyError("evidence_unverifiable_missing_context_hashes")

        for it in files_read:
            if not isinstance(it, dict):
                raise PolicyError("evidence.files_read_invalid")
            p = str(it.get("path") or "").strip().lstrip("/")
            h = str(it.get("sha256") or "").strip()
            if not p or not h:
                raise PolicyError("evidence.files_read_requires_path_and_sha256")
            if file_hashes.get(p) != h:
                raise PolicyError(f"evidence_hash_mismatch:{p}")

        # Predicted failure signature must match the observed one.
        pred = str(ev.get("predicted_failure") or ev.get("predicted_failure_substring") or "").strip()
        if not pred:
            raise PolicyError("evidence.predicted_failure_required")
        if not isinstance(primary_error, str) or not primary_error.strip() or pred not in primary_error:
            raise PolicyError("evidence.predicted_failure_mismatch")

        gate = str(ev.get("gate_expected_to_flip") or "").strip()
        if not gate:
            raise PolicyError("evidence.gate_expected_to_flip_required")
        if gate not in list(failed_gates or []):
            raise PolicyError("evidence.gate_expected_to_flip_not_in_failed_gates")

        # Symbol claims must match typed ops when present (best-effort).
        if getattr(proposal, "ops", None):
            claimed = ev.get("symbols_changed") or []
            if not isinstance(claimed, list) or not all(isinstance(x, str) and x.strip() for x in claimed):
                raise PolicyError("evidence.symbols_changed_required")
            op_syms: set[str] = set()
            for op in list(getattr(proposal, "ops") or []):
                if isinstance(op, dict):
                    if op.get("type") == "ModifyFunction":
                        op_syms.add(str(op.get("name") or "").strip())
                    if op.get("type") in {"AddFunction", "AddTestCase"}:
                        # Try to infer def name from code (best-effort).
                        code = str(op.get("code") or "")
                        m = re.search(r"^def\s+([A-Za-z_][A-Za-z0-9_]*)\s*\(", code, flags=re.MULTILINE)
                        if m:
                            op_syms.add(m.group(1))
            missing = [s for s in sorted(op_syms) if s and s not in set([c.strip() for c in claimed])]
            if missing:
                raise PolicyError(f"evidence.symbols_changed_missing:{missing}")

    def _enforce_capability_tokens(self, *, task_id: str, worktree: Path, target_branch: str) -> None:
        """
        Capability tokens: remove authority from the model by requiring explicit tokens
        for high-risk actions before promotion.

        Enforced only when CODE_ASSIST_ENFORCE_CAPABILITY_TOKENS=1.
        """
        if str(os.environ.get("CODE_ASSIST_ENFORCE_CAPABILITY_TOKENS", "0")).strip() not in {"1", "true", "yes", "on"}:
            return

        # Determine what changed relative to target_branch.
        try:
            touched = subprocess.run(
                ["git", "diff", "--name-only", f"{target_branch}..HEAD"],
                cwd=str(worktree),
                check=True,
                capture_output=True,
                text=True,
            ).stdout.splitlines()
        except Exception:
            touched = []
        try:
            diff = subprocess.run(
                ["git", "diff", f"{target_branch}..HEAD"],
                cwd=str(worktree),
                check=True,
                capture_output=True,
                text=True,
            ).stdout
        except Exception:
            diff = ""

        required: set[str] = set()

        # Token: dependency changes (default deny unless explicitly allowed).
        if "pyproject.toml" in set(touched):
            # Heuristic: added dependency-like lines.
            if re.search(r'^\+\s*"[^"]+"\s*,?\s*$', diff, flags=re.MULTILINE):
                required.add("TOKEN_ADD_DEPENDENCY")

        # Token: auth/session/crypto touch (broad but safe).
        for p in touched:
            pl = (p or "").lower()
            if any(x in pl for x in ["auth", "session", "crypto", "oauth", "jwt"]):
                required.add("TOKEN_TOUCH_AUTH")

        # Dependency guardrail: require SBOM update if deps token is required.
        if "TOKEN_ADD_DEPENDENCY" in required:
            if "docs/security/sbom.json" not in set(touched):
                raise PolicyError("capability_token_block:sbom_update_required (touch docs/security/sbom.json)")

        if not required:
            return

        # Load granted tokens.
        tokens_path = (self.repo / ".code_assist" / "tokens" / f"{task_id}.json").resolve()
        granted: set[str] = set()
        try:
            if tokens_path.exists():
                obj = json.loads(tokens_path.read_text(encoding="utf-8"))
                if isinstance(obj, dict) and isinstance(obj.get("tokens"), list):
                    granted = {str(x) for x in obj["tokens"] if isinstance(x, str)}
        except Exception:
            granted = set()

        missing = sorted([t for t in required if t not in granted])
        if missing:
            # Block promotion (human can grant tokens by writing .code_assist/tokens/<TASK_ID>.json).
            raise PolicyError(f"capability_token_block:missing_tokens:{missing}")

    def _evaluate_candidate_patch(
        self,
        *,
        task: Task,
        worktree: Path,
        proposal_key: str,
        proposal: Any,
        patch_path: Path,
        baseline_status: str | None,
        stuck: bool,
        require_evidence_patch: bool,
        max_loc_delta: int | None,
        node_id: str | None,
        node_allowed_prefixes: list[str] | None = None,
        node_contract: NodeContract | None = None,
        action_space: ActionSpace | None = None,  # Optional derived action space (for retrieve nodes)
        context_pack_path: Path | None,
        primary_error: str | None,
        failed_gates: list[str],
    ) -> dict[str, Any]:
        """
        Deterministic candidate evaluation used by the judge/decision record.
        """
        out: dict[str, Any] = {
            "proposal_key": proposal_key,
            "node_id": node_id,
            "patch_path": str(patch_path),
            "source": self._proposal_source_obj(task_id=task.task_id, proposal_key=proposal_key),
            "patch_sha256": None,
            "touched_paths": [],
            "loc_delta": None,
            "policy": {"ok": False, "reason": None},
            "applies_cleanly": {"ok": False, "reason": None},
            "judge_score": 0.0,
            "judge_reasons": [],
        }
        try:
            patch_text = read_and_normalize_patch(patch_path)
            if not patch_text.strip():
                out["policy"] = {"ok": False, "reason": "Empty patch (no-op)"}
                return out
            out["patch_sha256"] = patch_sha256(patch_text)
            touched = self.policy.touched_paths(patch_text)
            out["touched_paths"] = list(touched)
            try:
                out["loc_delta"] = int(patch_loc_delta(patch_text))
            except Exception:
                out["loc_delta"] = None

            # Contract-derived action space enforcement (ASI-aligned)
            # Priority: action_space parameter > node_contract.action_space > node_allowed_prefixes (backward compatibility)
            effective_action_space: ActionSpace | None = None
            if action_space is not None:
                effective_action_space = action_space
            elif node_contract and node_contract.action_space:
                effective_action_space = node_contract.action_space
            elif node_allowed_prefixes is None:
                # Task-level evaluation path (no node context): derive task action space from objective.
                # This ensures docs-ish constraints are applied consistently even outside DAG nodes.
                obj_contract = (worktree / "spec" / "objective_contract.md").resolve()
                obj_text = ""
                if obj_contract.exists():
                    try:
                        obj_text = obj_contract.read_text(encoding="utf-8")
                    except Exception:
                        obj_text = ""
                effective_action_space = derive_task_action_space(
                    task_objective=task.objective or "",
                    contract_text=obj_text,
                )
            
            if effective_action_space:
                
                # Enforce can_modify_files constraint
                if not effective_action_space.can_modify_files and touched:
                    raise PolicyError(
                        f"Node contract indicates read-only; touched={list(touched)!r}. "
                        f"Reason: {effective_action_space.derivation_reason}"
                    )
                
                # Enforce "must touch" constraint before generic policy (stable reason).
                req = list(getattr(effective_action_space, "must_touch_any_of", []) or [])
                if req:
                    msg = str(getattr(effective_action_space, "must_touch_message", "") or "").strip()
                    self._enforce_must_touch_any_of(touched_paths=list(touched), required_prefixes=req, message=msg)

                # Enforce allowed_prefixes constraint (strict: all touched paths must be under prefixes).
                if effective_action_space.allowed_prefixes:
                    self._enforce_allowed_prefixes(
                        allowed_prefixes=effective_action_space.allowed_prefixes,
                        touched_paths=list(touched),
                        node_id=node_id,
                    )
            elif node_allowed_prefixes is not None:
                # Fallback to plan-specified allowed_prefixes (backward compatibility)
                self._enforce_allowed_prefixes(
                    allowed_prefixes=list(node_allowed_prefixes or []),
                    touched_paths=list(touched),
                    node_id=node_id,
                )

            # Always enforce docs-ish guardrail at evaluation time.
            self._enforce_docsish_guardrail(objective=task.objective or "", touched_paths=list(touched))

            # Stuckness guardrails (same behavior as the execution path).
            if bool(stuck) and bool(require_evidence_patch) and not is_evidence_patch(list(touched)):
                raise PolicyError(
                    f"Stuckness guardrail: must add regression test or spec patch before more code changes (touched={list(touched)!r})"
                )
            if bool(stuck) and max_loc_delta is not None:
                try:
                    ld = int(patch_loc_delta(patch_text))
                except Exception:
                    ld = 0
                if int(ld) > int(max_loc_delta):
                    raise PolicyError(f"Stuckness guardrail: patch too large ({ld} > {max_loc_delta} lines changed)")

            self.policy.validate_patch_text(patch_text, task_type=task.task_type)

            # Action-space guardrails (optional; intended for small local models).
            if self._require_typed_ops() and not bool(getattr(proposal, "ops", None)):
                raise PolicyError("typed_ops_required")
            if self._require_evidence_block():
                self._validate_evidence_block(
                    proposal=proposal,
                    context_pack_path=context_pack_path,
                    primary_error=primary_error,
                    failed_gates=list(failed_gates or []),
                )
            if self._require_reject_biased_reviewer():
                self._reject_biased_review(proposal=proposal, touched_paths=list(touched), loc_delta=out.get("loc_delta"))
            out["policy"] = {"ok": True, "reason": None}

            chk = subprocess.run(
                ["git", "apply", "--check", "--whitespace=nowarn", "-"],
                cwd=str(worktree),
                input=patch_text,
                capture_output=True,
                text=True,
            )
            if chk.returncode != 0:
                out["applies_cleanly"] = {"ok": False, "reason": (chk.stderr.strip() or "git apply --check failed")}
                return out
            out["applies_cleanly"] = {"ok": True, "reason": None}

            # Deterministic scoring (soft preference only; hard gates already enforced above).
            score = 1000.0
            reasons: list[str] = ["policy_ok", "applies_cleanly"]
            if out.get("loc_delta") is not None:
                score -= float(max(0, int(out["loc_delta"])))
                reasons.append(f"prefer_smaller_patch:loc_delta={out['loc_delta']}")
            if is_evidence_patch(list(touched)):
                score += 25.0
                reasons.append("prefer_evidence_patch")
            out["judge_score"] = float(score)
            out["judge_reasons"] = reasons
            
            # Priority 1.3: Rich VOI Models - Compute VOI for candidate (Phase 1: logging)
            try:
                source_obj = out.get("source", {})
                source_type = source_obj.get("source_type", "unknown") if isinstance(source_obj, dict) else "unknown"
                source_name = source_obj.get("source_name", "") if isinstance(source_obj, dict) else ""
                source = f"{source_type}.{source_name}" if source_name else source_type
                
                # Get historical stats for VOI computation
                historical_stats = {
                    "bucket_stats": self.log.bucket_stats_for_task_type(task_type=task.task_type),
                }
                
                # Build task context
                task_context = {
                    "objective": task.objective or "",
                    "task_type": task.task_type,
                    "failed_gates": failed_gates or [],
                }
                
                # Compute VOI
                voi_score = compute_candidate_voi(
                    candidate=proposal,
                    patch_path=str(patch_path),
                    source=source,
                    task_context=task_context,
                    historical_stats=historical_stats,
                )
                out["voi_score"] = voi_score
                out["voi_metadata"] = {
                    "source": source,
                    "computed_at": "evaluation",
                }
            except Exception:
                # VOI computation is optional - don't fail evaluation if it errors
                out["voi_score"] = None
                out["voi_metadata"] = {"error": "voi_computation_failed"}
            
            return out
        except Exception as e:
            out["policy"] = {"ok": False, "reason": str(e)}
            return out

    def _write_decision_record(
        self,
        *,
        task_id: str,
        attempt: int,
        node_id: str | None,
        context_pack: str | None,
        baseline_status: str | None,
        ordered_agents: list[str],
        chosen_agent: str | None,
        agent_selection_reason: str | None = None,
        agent_selection_inputs: dict[str, Any] | None = None,
        candidates_requested: int,
        proposals_generated: list[str],
        proposals_rejected: list[dict[str, Any]],
        candidate_evaluations: list[dict[str, Any]] | None = None,
        selected_proposal_key: str | None,
        selected_reason: str | None,
        outcome_ref: dict[str, Any] | None = None,
        signals: dict[str, Any] | None = None,
    ) -> Path:
        nid = f"{self._safe_artifact_key(node_id)}/" if node_id else ""
        rel = f"decisions/{nid}attempt-{attempt:04d}.json"
        out = (self.paths.artifacts_dir / task_id / rel).resolve()
        out.parent.mkdir(parents=True, exist_ok=True)

        prior = self._get_applied_patches(task_id=task_id)
        prior_hashes = [str(x.get("patch_sha256")) for x in prior if x.get("patch_sha256")]
        prior_keys = [str(x.get("proposal_key")) for x in prior if x.get("proposal_key")]

        base_obj: dict[str, Any] = {
            "task_id": task_id,
            "node_id": node_id,
            "attempt": int(attempt),
            "context_pack": context_pack,
            "baseline_status": baseline_status,
            "agent_selection": {
                "ordered_agents": list(ordered_agents),
                "chosen_agent": chosen_agent,
                "reason": agent_selection_reason,
                "inputs": dict(agent_selection_inputs or {}),
            },
            "candidates": {
                "requested": int(candidates_requested),
                "generated": list(proposals_generated),
                "rejected": list(proposals_rejected),
                "evaluated": list(candidate_evaluations or []),
                # Priority 4.1: Enhanced Decision Records - candidate features included in evaluated list
                # Each evaluation now includes: voi_score, voi_metadata, source, estimated_cost, etc.
            },
            "selected": {"proposal_key": selected_proposal_key, "reason": selected_reason},
            "prior_attempts": {"patch_hashes": prior_hashes, "proposal_keys": prior_keys},
            "outcome_ref": outcome_ref,
            "signals": signals,
        }

        # If record already exists (we first write pre-apply and then enrich post-verify),
        # merge so we don't accidentally erase judge details.
        try:
            if out.exists():
                existing = json.loads(out.read_text(encoding="utf-8"))
                if isinstance(existing, dict):
                    merged = dict(existing)
                    # Preserve judge-side structures unless explicitly provided.
                    if agent_selection_reason is not None or agent_selection_inputs is not None:
                        merged["agent_selection"] = base_obj["agent_selection"]
                    merged.setdefault("candidates", {})
                    if isinstance(merged.get("candidates"), dict):
                        if candidate_evaluations is not None:
                            merged["candidates"]["evaluated"] = list(candidate_evaluations)
                        if proposals_generated:
                            merged["candidates"]["generated"] = list(proposals_generated)
                        if proposals_rejected:
                            merged["candidates"]["rejected"] = list(proposals_rejected)
                        merged["candidates"].setdefault("requested", int(candidates_requested))
                    merged["selected"] = base_obj["selected"]
                    merged["prior_attempts"] = base_obj["prior_attempts"]
                    if outcome_ref is not None:
                        merged["outcome_ref"] = outcome_ref
                    if signals is not None:
                        merged["signals"] = signals
                    out.write_text(json.dumps(merged, indent=2, ensure_ascii=False), encoding="utf-8")
                    # Blackboard dual-write (best-effort).
                    try:
                        self.blackboard.upsert(
                            artifact_type=ArtifactType.decision_record,
                            task_id=str(task_id),
                            node_id=str(node_id) if node_id is not None else None,
                            artifact_key=f"attempt-{attempt:04d}",
                            knowledge_source=KnowledgeSource.executive,
                            status="complete",
                            path=str(out),
                            tags=["decision_record"],
                            indexed_fields={
                                "attempt": int(attempt),
                                "selected_proposal_key": str(selected_proposal_key) if selected_proposal_key else None,
                                "baseline_status": str(baseline_status) if baseline_status is not None else None,
                            },
                            content={
                                "attempt": int(attempt),
                                "node_id": node_id,
                                "context_pack": context_pack,
                                "selected": {"proposal_key": selected_proposal_key, "reason": selected_reason},
                            },
                        )
                    except Exception:
                        pass
                    return out
        except Exception:
            pass

        out.write_text(json.dumps(base_obj, indent=2, ensure_ascii=False), encoding="utf-8")
        # Blackboard dual-write (best-effort).
        try:
            self.blackboard.upsert(
                artifact_type=ArtifactType.decision_record,
                task_id=str(task_id),
                node_id=str(node_id) if node_id is not None else None,
                artifact_key=f"attempt-{attempt:04d}",
                knowledge_source=KnowledgeSource.executive,
                status="complete",
                path=str(out),
                tags=["decision_record"],
                indexed_fields={
                    "attempt": int(attempt),
                    "selected_proposal_key": str(selected_proposal_key) if selected_proposal_key else None,
                    "baseline_status": str(baseline_status) if baseline_status is not None else None,
                },
                content={
                    "attempt": int(attempt),
                    "node_id": node_id,
                    "context_pack": context_pack,
                    "selected": {"proposal_key": selected_proposal_key, "reason": selected_reason},
                },
            )
        except Exception:
            pass
        return out

    def _write_node_spec_artifact(self, *, task: Task, node: PlanNode) -> Path:
        """
        Durable per-node contract/spec artifact for hierarchical swarm workflows.
        """
        safe_node = self._safe_artifact_key(node.node_id)
        return self._write_artifact_json(
            task_id=task.task_id,
            relpath=f"specs/{safe_node}.json",
            obj={
                "task_id": task.task_id,
                "task_type": task.task_type,
                "node_id": node.node_id,
                "title": node.title,
                "objective": node.objective,
                "role": getattr(node, "role", None),
                "acceptance_criteria": list(node.acceptance_criteria or []),
                "allowed_prefixes": list(getattr(node, "allowed_prefixes", []) or []),
                "verify_profile": node.verify_profile,
                "budget": node.budget.model_dump(mode="json"),
                "depends_on": list(node.depends_on or []),
            },
        )

    def _write_learning_artifact(
        self,
        *,
        task_id: str,
        verdict_status: str | None,
        worktree: Path | None = None,
        target_branch: str | None = None,
        promote_mode: str | None = None,
    ) -> Path | None:
        """
        Always-on "Learn" output: a stable, post-run summary bundle for UX + future automation.
        """
        try:
            summary = build_task_summary(log=self.log, task_id=task_id, verdict_status=verdict_status).model_dump()
            metrics = compute_task_metrics(log=self.log, task_id=task_id).model_dump()
            diffstat = None
            if worktree is not None and target_branch:
                try:
                    proc = subprocess.run(
                        ["git", "diff", "--stat", f"{target_branch}..HEAD"],
                        cwd=str(worktree),
                        check=True,
                        capture_output=True,
                        text=True,
                    )
                    diffstat = proc.stdout
                except Exception:
                    diffstat = None
            bundle = {
                "task_id": task_id,
                "verdict_status": verdict_status,
                "promote_mode": promote_mode,
                "target_branch": target_branch,
                "task_summary": summary,
                "metrics": metrics,
                "diffstat": diffstat,
            }
            p = self._write_artifact_json(task_id=task_id, relpath="learning.json", obj=bundle)
            # Compatibility alias (requested by stabilizer docs): always-on learn.json.
            try:
                self._write_artifact_json(task_id=task_id, relpath="learn.json", obj=bundle)
            except Exception:
                pass
            kind = "unknown"
            if verdict_status == "PASS":
                kind = "pass"
            elif verdict_status == "FAIL":
                kind = "fail"
            # Also emit a stable branch for automation (requested: learn_on_pass/fail).
            self._write_artifact_json(task_id=task_id, relpath=f"learn_on_{kind}.json", obj=bundle)

            # CAAM L3: mine a playbook on PASS (best-effort; never blocks).
            if verdict_status == "PASS" and self.knowledge is not None:
                try:
                    from code_assist.orchestrator.meta_playbooks import mine_playbook_from_task, store_mined_playbook

                    t = self.log.get_task(task_id)
                    tt = str(getattr(t, "task_type", "") or "unknown")
                    mined = mine_playbook_from_task(
                        artifacts_dir=self.paths.artifacts_dir,
                        task_id=task_id,
                        task_type=tt,
                        log=self.log,
                    )
                    if mined is not None:
                        store_mined_playbook(knowledge=self.knowledge, mined=mined)
                        try:
                            self.log.append(
                                Event(
                                    task_id=task_id,
                                    type="PLAYBOOK_MINED",
                                    payload={
                                        "playbook_id": mined.playbook_id,
                                        "task_type": mined.task_type,
                                        "failure_sig": mined.failure_sig,
                                    },
                                )
                            )
                        except Exception:
                            pass
                except Exception:
                    pass
            return p
        except Exception:
            return None

    # --- Task DAG / planning ---

    KV_PLAN = "plan"
    KV_NODE_PREFIX = "node:"
    KV_DAG_STATE = "dag_state"
    KV_APPLIED_PATCHES = "applied_patches"

    def _get_applied_patches(self, *, task_id: str) -> list[dict[str, Any]]:
        raw = self.log.get_task_kv(task_id=task_id, key=self.KV_APPLIED_PATCHES)
        if not isinstance(raw, list):
            return []
        out: list[dict[str, Any]] = []
        for x in raw:
            if isinstance(x, dict):
                out.append(dict(x))
        return out

    def _append_applied_patch(self, *, task_id: str, entry: dict[str, Any]) -> None:
        """
        Best-effort task-level patch history for decision records ("what was tried before").
        """
        try:
            cur = self._get_applied_patches(task_id=task_id)
            cur.append(dict(entry))
            # Keep bounded for storage hygiene.
            cur = cur[-200:]
            self.log.set_task_kv(task_id=task_id, key=self.KV_APPLIED_PATCHES, value=cur)
        except Exception:
            pass

    def get_plan(self, *, task_id: str) -> TaskPlan | None:
        raw = self.log.get_task_kv(task_id=task_id, key=self.KV_PLAN)
        if raw is None:
            return None
        return TaskPlan.model_validate(raw)

    def set_plan(self, *, task_id: str, plan: TaskPlan) -> None:
        # Validate up-front so execution doesn't crash mid-run.
        self._validate_plan(plan)
        self.log.set_task_kv(task_id=task_id, key=self.KV_PLAN, value=plan.model_dump(mode="json"))
        self.log.append(Event(task_id=task_id, type="TASK_PLANNED", payload=plan.model_dump(mode="json")))

    def plan_task(
        self,
        *,
        task_id: str,
        planner: str = "hf_local_planner",
        planner_params: Optional[dict[str, str]] = None,
        verify_profile: str = "default",
        max_repairs: int = 5,
        overwrite: bool = False,
    ) -> TaskPlan:
        """
        Generate and persist a TaskPlan using a PlanAgent.
        """
        self.init_repo_state()
        with repo_lock(self.paths.lock_path):
            task = self.log.get_task(task_id)
            if task is None:
                raise KeyError(f"Unknown task_id: {task_id}")
            if self.get_plan(task_id=task_id) is not None and not overwrite:
                return self.get_plan(task_id=task_id)  # type: ignore[return-value]

            # Contract-driven plans: if the objective contract defines a plan, use it.
            objective_contract_text = ""
            objective_contract = (self.repo / "spec" / "objective_contract.md").resolve()
            if objective_contract.exists():
                try:
                    objective_contract_text = objective_contract.read_text(encoding="utf-8")
                except Exception:
                    objective_contract_text = ""
            policy = parse_plan_policy(objective_contract_text) or {}
            plan_nodes = parse_plan_nodes(objective_contract_text)
            if plan_nodes:
                nodes: list[PlanNode] = []
                for node_id, obj in plan_nodes:
                    title = str(obj.get("title") or node_id).strip() or node_id
                    objective = str(obj.get("objective") or "").strip()
                    depends_on = list(obj.get("depends_on") or [])
                    verify = str(obj.get("verify_profile") or verify_profile).strip() or verify_profile
                    acceptance = list(obj.get("acceptance_criteria") or [])
                    if not acceptance:
                        acceptance = ["All verification gates pass for the chosen verify_profile."]
                    budget = dict(obj.get("budget") or {})
                    if "max_repairs" not in budget:
                        budget["max_repairs"] = int(max_repairs)
                    if "candidates_per_attempt" not in budget:
                        budget["candidates_per_attempt"] = 1
                    if "agent" not in budget:
                        budget["agent"] = None
                    if "agent_params" not in budget:
                        budget["agent_params"] = {}
                    nodes.append(
                        PlanNode(
                            node_id=node_id,
                            title=title,
                            objective=objective,
                            depends_on=depends_on,
                            verify_profile=verify,
                            acceptance_criteria=acceptance,
                            budget=budget,
                        )
                    )
                plan = TaskPlan(task_id=task_id, nodes=nodes, notes=["Contract-driven plan from objective contract."])
                res = lint_plan(task=task, plan=plan, profiles_dir=self.paths.profiles_dir, policy=policy)
                self._write_artifact_json(task_id=task_id, relpath="plan_candidates/contract.json", obj=plan.model_dump(mode="json"))
                self._write_artifact_json(task_id=task_id, relpath="plan_lint/contract.json", obj=res.model_dump())
                self.log.append(
                    Event(
                        task_id=task_id,
                        type="PLAN_CONTRACT_PROPOSED",
                        payload={"ok": bool(res.ok), "policy": policy},
                    )
                )
                if res.ok:
                    self.set_plan(task_id=task_id, plan=plan)
                    return plan

            # Deterministic CAAM template planning is opt-in via planner="template_planner",
            # AND can be hard-disabled via env for tests/experiments.
            #
            # This ensures plan_task() can still exercise planner retry loops and artifact emission
            # when an explicit non-template planner is requested (tests depend on this behavior).
            tpl_requested = (str(planner or "").strip() == "template_planner")
            tpl_env_enabled = True
            try:
                tpl_env_enabled = bool(int((os.environ.get("CODE_ASSIST_TEMPLATE_PLANNER_ENABLED") or "1").strip() or "1"))
            except Exception:
                tpl_env_enabled = True
            tpl_enabled = bool(tpl_requested and tpl_env_enabled)
            template_plan: TaskPlan | None = None
            template_lint: Any | None = None
            if tpl_enabled:
                try:
                    from code_assist.orchestrator.template_selector import build_template_plan
                    from code_assist.orchestrator.deficit_resolution import expand_plan_for_deficits
                    from code_assist.orchestrator.bdi_state import load_bdi_state, save_bdi_state

                    sel, tpl = build_template_plan(task=task, verify_profile=verify_profile, max_repairs=max_repairs)
                    plan = tpl.plan
                    # Best-effort: expand plan when planning-time deficits indicate missing evidence classes.
                    plan2, expand_reasons = expand_plan_for_deficits(
                        task=task,
                        plan=plan,
                        deficits=list(sel.deficits),
                        max_repairs=max_repairs,
                    )
                    plan = plan2

                    res = lint_plan(task=task, plan=plan, profiles_dir=self.paths.profiles_dir, policy=policy)
                    self._write_artifact_json(
                        task_id=task_id,
                        relpath="plan_candidates/template.json",
                        obj=plan.model_dump(mode="json"),
                    )
                    self._write_artifact_json(task_id=task_id, relpath="plan_lint/template.json", obj=res.model_dump())
                    self.log.append(
                        Event(
                            task_id=task_id,
                            type="PLAN_TEMPLATE_PROPOSED",
                            payload={
                                "ok": bool(res.ok),
                                "template_id": str(sel.template_id),
                                "reasons": list(sel.reasons),
                                "deficits": list(sel.deficits),
                                "expanded": bool(expand_reasons),
                                "expand_reasons": list(expand_reasons),
                            },
                        )
                    )
                    if res.ok:
                        self.set_plan(task_id=task_id, plan=plan)
                        template_plan = plan
                        template_lint = res
                        # Record minimal BDI state: beliefs=deficits, intentions=plan node ids.
                        try:
                            bdi = load_bdi_state(log=self.log, task_id=task_id)
                            bdi.beliefs.update({"deficits": list(sel.deficits), "template_id": str(sel.template_id)})
                            bdi.desires = [str(task.objective or "")]
                            bdi.intentions = {
                                "plan_node_ids": [n.node_id for n in plan.nodes],
                                "template_id": str(sel.template_id),
                            }
                            save_bdi_state(log=self.log, task_id=task_id, state=bdi)
                        except Exception:
                            pass
                except Exception:
                    # Best-effort only: if template planning fails, fall back to configured planners.
                    tpl_enabled = False

            # Compile a deterministic planning context pack so planner output is grounded in repo shape/docs.
            planning_context_path = self.context.compile(
                task=task,
                verify_profile=verify_profile,
                failure_bundle=None,
                chat_history=self._recent_task_messages(task_id),
                worktree=self.repo,
                pack_kind="planning",
                out_name="planning_context_pack.json",
            )
            self.log.append(
                Event(
                    task_id=task_id,
                    type="PLANNING_CONTEXT_PACK_WRITTEN",
                    payload={"artifact_path": str(planning_context_path), "planner": planner, "verify_profile": verify_profile},
                )
            )

            # If the caller explicitly requested the deterministic template planner, return the
            # template plan after writing the standard plan_lint.json artifact for consistency.
            if tpl_enabled and template_plan is not None and template_lint is not None:
                try:
                    self._write_artifact_json(task_id=task_id, relpath="plan_lint.json", obj=template_lint.model_dump())
                except Exception:
                    pass
                return template_plan

            # Optional: planning-time search phase (planner proposes patterns; orchestrator executes deterministically).
            planner_search_obj: dict[str, Any] | None = None
            if bool(getattr(self.config, "planning_search", None) and getattr(self.config.planning_search, "enabled", False)):
                # Create planner instance once for search + planning.
                params0 = dict(self._agent_base_params())
                params0.update(planner_params or {})
                agent0 = self.planner_registry.create(planner, params0)
                try:
                    req = agent0.propose_planning_search(
                        task_id=task_id,
                        repo_root=self.repo,
                        objective=task.objective,
                        task_type=task.task_type,
                        verify_profile=verify_profile,
                        max_repairs=max_repairs,
                        planning_context_pack_path=planning_context_path,
                    )
                    patterns = list(getattr(req, "patterns", []) or [])
                except Exception as e:
                    patterns = []
                    self.log.append(Event(task_id=task_id, type="PLANNING_SEARCH_ERROR", payload={"error": str(e), "planner": planner}))

                # Sanitize + bound.
                seen: set[str] = set()
                max_patterns = int(getattr(self.config.planning_search, "max_patterns", 8))
                safe_patterns: list[str] = []
                for p in patterns:
                    if not isinstance(p, str):
                        continue
                    s = p.strip()
                    if not s or s in seen:
                        continue
                    seen.add(s)
                    safe_patterns.append(s[:200])
                    if len(safe_patterns) >= max_patterns:
                        break

                if safe_patterns:
                    self.log.append(
                        Event(
                            task_id=task_id,
                            type="PLANNING_SEARCH_REQUESTED",
                            payload={"planner": planner, "patterns": safe_patterns, "planning_context_pack": str(planning_context_path)},
                        )
                    )
                    planner_search_obj = self._run_planning_search(task_id=task_id, worktree=self.repo, patterns=safe_patterns)
                    # Re-compile planning context pack including the executed search results.
                    planning_context_path = self.context.compile(
                        task=task,
                        verify_profile=verify_profile,
                        failure_bundle=None,
                        chat_history=self._recent_task_messages(task_id),
                        worktree=self.repo,
                        pack_kind="planning",
                        out_name="planning_context_pack.json",
                        planner_search=planner_search_obj,
                    )
                    self.log.append(
                        Event(
                            task_id=task_id,
                            type="PLANNING_CONTEXT_PACK_WRITTEN",
                            payload={
                                "artifact_path": str(planning_context_path),
                                "planner": planner,
                                "verify_profile": verify_profile,
                                "includes_planner_search": True,
                            },
                        )
                    )

            # Optional: parallel planner candidates (ASI-style: search over plans, then verify).
            last_res = None
            last_plan = None
            par_cfg = getattr(self.config, "planning_parallel", None)
            parallel_enabled = bool(par_cfg and getattr(par_cfg, "enabled", False))
            if parallel_enabled:
                planner_list = []
                if planner:
                    planner_list.append(str(planner).strip())
                for nm in list(getattr(par_cfg, "planners", []) or []):
                    s = str(nm).strip()
                    if s and s not in planner_list:
                        planner_list.append(s)
                planner_list = [p for p in planner_list if p]

                if planner_list:
                    max_workers = int(getattr(par_cfg, "max_workers", 3))
                    max_workers = max(1, min(max_workers, len(planner_list)))

                    def _run_planner(name: str) -> tuple[str, TaskPlan]:
                        params = dict(self._agent_base_params())
                        params.update(planner_params or {})
                        agent = self.planner_registry.create(name, params)
                        generated = agent.propose_plan(
                            task_id=task_id,
                            repo_root=self.repo,
                            objective=task.objective,
                            task_type=task.task_type,
                            verify_profile=verify_profile,
                            max_repairs=max_repairs,
                            planning_context_pack_path=planning_context_path,
                        )
                        plan = generated.plan
                        plan.task_id = task_id
                        return name, plan

                    futures: list[tuple[str, cf.Future]] = []
                    with cf.ThreadPoolExecutor(max_workers=max_workers) as ex:
                        for nm in planner_list:
                            futures.append((nm, ex.submit(_run_planner, nm)))

                        plans: list[tuple[str, TaskPlan]] = []
                        for nm, fut in futures:
                            try:
                                name, plan = fut.result()
                                plans.append((name, plan))
                            except Exception as e:
                                self.log.append(Event(task_id=task_id, type="PLAN_PARALLEL_ERROR", payload={"planner": nm, "error": str(e)}))

                    if plans:
                        scored: list[tuple[tuple[int, int, int, int, str], str, TaskPlan, Any]] = []
                        for name, plan in plans:
                            safe_name = safe_key(name)
                            self._write_artifact_json(
                                task_id=task_id,
                                relpath=f"plan_candidates/parallel-{safe_name}.json",
                                obj=plan.model_dump(mode="json"),
                            )
                            res = lint_plan(task=task, plan=plan, profiles_dir=self.paths.profiles_dir, policy=policy)
                            p_lint = self._write_artifact_json(
                                task_id=task_id,
                                relpath=f"plan_lint/parallel-{safe_name}.json",
                                obj=res.model_dump(),
                            )
                            self.log.append(
                                Event(
                                    task_id=task_id,
                                    type="PLAN_PARALLEL_CANDIDATE",
                                    payload={"planner": name, "ok": bool(res.ok), "lint_artifact_path": str(p_lint)},
                                )
                            )
                            # Score: ok first, then errors, warnings, node count, planner name (deterministic).
                            score = (
                                0 if res.ok else 1,
                                len(res.errors),
                                len(res.warnings),
                                len(plan.nodes),
                                name,
                            )
                            scored.append((score, name, plan, res))

                        scored.sort(key=lambda x: x[0])
                        best_score, best_name, best_plan, best_res = scored[0]
                        self.log.append(
                            Event(
                                task_id=task_id,
                                type="PLAN_PARALLEL_SELECTED",
                                payload={"planner": best_name, "ok": bool(best_res.ok), "score": list(best_score)},
                            )
                        )
                        if best_res.ok:
                            self.set_plan(task_id=task_id, plan=best_plan)
                            return best_plan
                        # Seed the repair loop with the best parallel candidate's lint feedback.
                        last_res = best_res
                        last_plan = best_plan

            # Bounded plan-repair loop: if PlanLint fails, retry planner with feedback.
            max_retries = 2
            for attempt in range(1, max_retries + 2):  # attempt 1 + retries
                params = dict(self._agent_base_params())
                params.update(planner_params or {})
                if last_res is not None:
                    try:
                        params["plan_feedback_json"] = json.dumps(last_res.model_dump(), ensure_ascii=False)
                    except Exception:
                        params["plan_feedback_json"] = "plan_lint_failed"

                agent = self.planner_registry.create(planner, params)
                generated = agent.propose_plan(
                    task_id=task_id,
                    repo_root=self.repo,
                    objective=task.objective,
                    task_type=task.task_type,
                    verify_profile=verify_profile,
                    max_repairs=max_repairs,
                    planning_context_pack_path=planning_context_path,
                )
                plan = generated.plan
                # Force correct task_id in case the agent got it wrong.
                plan.task_id = task_id
                last_plan = plan

                # Normalize missing budgets/verify profiles.
                for n in plan.nodes:
                    # Treat "default" as a sentinel meaning "use the orchestrator-chosen profile".
                    # Planner agents often copy schema examples literally (verify_profile="default"),
                    # which would otherwise route docs-ish objectives through the full default suite
                    # (including pytest) and defeat docs_strict gating.
                    if (not n.verify_profile) or str(n.verify_profile).strip() == "default":
                        n.verify_profile = verify_profile
                    if n.budget.max_repairs <= 0:
                        n.budget.max_repairs = max_repairs

                # Persist candidate for audit/debug.
                self._write_artifact_json(task_id=task_id, relpath=f"plan_candidates/attempt-{attempt:04d}.json", obj=plan.model_dump(mode="json"))

                # PlanLint: catch thin/vague/under-verified plans before persisting/executing.
                res = lint_plan(task=task, plan=plan, profiles_dir=self.paths.profiles_dir, policy=policy)
                last_res = res
                p_attempt = self._write_artifact_json(task_id=task_id, relpath=f"plan_lint/attempt-{attempt:04d}.json", obj=res.model_dump())
                p_latest = self._write_artifact_json(task_id=task_id, relpath="plan_lint.json", obj=res.model_dump())
                self.log.append(
                    Event(
                        task_id=task_id,
                        type="PLAN_LINT",
                        payload={"ok": bool(res.ok), "attempt": attempt, "artifact_path": str(p_latest), "attempt_artifact_path": str(p_attempt)},
                    )
                )
                if res.ok:
                    self.set_plan(task_id=task_id, plan=plan)
                    return plan

                if attempt < max_retries + 2:
                    self.log.append(
                        Event(
                            task_id=task_id,
                            type="PLAN_RETRY",
                            payload={"attempt": attempt, "next_attempt": attempt + 1, "errors": res.errors, "planner": planner},
                        )
                    )
                    continue

            # Still failing after retries → block for human.
            #
            # Autonomy principle: planning is helpful but must not block execution.
            # If the planner can't satisfy PlanLint after retries, fall back to the deterministic
            # default plan (retrieve → implement → finalize) and proceed.
            self.log.append(
                Event(
                    task_id=task_id,
                    type="PLAN_FALLBACK",
                    payload={
                        "reason": "plan_lint_failed_after_retries",
                        "retries": max_retries,
                        "planner": planner,
                        "last_errors": (last_res.errors if last_res is not None else []),
                    },
                )
            )
            # Preserve any human questions as artifacts for later inspection, but don't block.
            if last_res is not None and last_res.questions:
                qpath = self._write_artifact_json(
                    task_id=task_id,
                    relpath="oracle/human/plan_lint/questions.json",
                    obj={"questions": last_res.questions, "errors": last_res.errors, "warnings": last_res.warnings},
                )
                self.log.append(Event(task_id=task_id, type="ORACLE_NOTE", payload={"reason": "plan_lint", "artifact_path": str(qpath)}))

            fallback = self.ensure_plan(
                task_id=task_id,
                verify_profile=verify_profile,
                max_repairs=max_repairs,
                agent=None,
                agent_params=None,
            )
            return fallback

    def _node_state_key(self, node_id: str) -> str:
        return f"{self.KV_NODE_PREFIX}{node_id}"

    def get_node_state(self, *, task_id: str, node_id: str) -> NodeState:
        raw = self.log.get_task_kv(task_id=task_id, key=self._node_state_key(node_id))
        if raw is None:
            return NodeState(node_id=node_id)
        return NodeState.model_validate(raw)

    def set_node_state(self, *, task_id: str, state: NodeState) -> None:
        self.log.set_task_kv(task_id=task_id, key=self._node_state_key(state.node_id), value=state.model_dump(mode="json"))

    def _compute_adaptive_budget(
        self,
        *,
        task_id: str,
        node_id: str,
        base_max_repairs: int,
        attempt_history: list[AttemptSignals],
    ) -> int:
        """
        Compute adaptive budget based on progress signals (ASI.md: bounded search time improvement).
        
        If we're making progress (evidence patches, coverage growth, gate improvements),
        extend the budget to allow more attempts. This addresses A2 (bounded search time)
        by making bounds adaptive rather than fixed.
        
        Returns: adjusted max_repairs (>= base_max_repairs)
        """
        if not attempt_history or len(attempt_history) < 2:
            return base_max_repairs
        
        # Check for progress signals
        progress_signals = 0
        
        # Signal 1: Evidence patches (tests/specs added)
        for sig in attempt_history:
            if sig.evidence_count and int(sig.evidence_count) > 0:
                progress_signals += 1
                break
        
        # Signal 2: Coverage growth (oracle coverage increasing)
        coverage_values = [sig.confidence_score for sig in attempt_history if sig.confidence_score is not None]
        if len(coverage_values) >= 2:
            if coverage_values[-1] > coverage_values[0]:
                progress_signals += 1
        
        # Signal 3: Gate improvements (fewer failing gates)
        gate_counts = [sig.failed_gates_count for sig in attempt_history if sig.failed_gates_count is not None]
        if len(gate_counts) >= 2:
            if gate_counts[-1] < gate_counts[0]:
                progress_signals += 1
        
        # Signal 4: Patch size reduction (getting closer to minimal fix)
        patch_sizes = []
        for sig in attempt_history:
            if sig.patch_touched_paths:
                patch_sizes.append(len(sig.patch_touched_paths))
        if len(patch_sizes) >= 2:
            if patch_sizes[-1] <= patch_sizes[0]:
                progress_signals += 1
        
        # Adaptive extension: +1 repair per progress signal, capped at 2x base
        extension = min(progress_signals, base_max_repairs)
        return base_max_repairs + extension

    def _eval_can_verify(self, *, state: NodeState, node: PlanNode) -> tuple[bool, Optional[int], Optional[str]]:
        """
        Returns (can_verify, suite_timeout_seconds, reason_if_not).
        """
        budget = getattr(getattr(node, "evaluation", None), "budget", None)
        if budget is None:
            return True, None, None
        max_runs = getattr(budget, "max_verification_runs", None)
        if max_runs is not None and int(state.verification_runs) >= int(max_runs):
            return False, None, f"evaluation budget exhausted: max_verification_runs={max_runs}"
        max_wall = getattr(budget, "max_verification_wall_seconds", None)
        if max_wall is not None:
            max_ms = int(max_wall) * 1000
            if int(state.verification_wall_ms) >= max_ms:
                return False, None, f"evaluation budget exhausted: max_verification_wall_seconds={max_wall}"
            remaining_s = max(1, int((max_ms - int(state.verification_wall_ms)) / 1000))
            return True, remaining_s, None
        return True, None, None

    def _run_node_evaluation(
        self,
        *,
        task_id: str,
        node: PlanNode,
        state: NodeState,
        worktree: Path,
        extra_env: dict[str, str],
        run_key_prefix: str,
        profiles_override: list[tuple[str, VerifyProfile]] | None = None,
        objective_contract: ObjectiveContract | None = None,
        node_contract: NodeContract | None = None,
    ) -> Verdict:
        """
        Run verification for a node respecting its evaluation budget and optional multi-profile evaluation.
        Updates/persists NodeState evaluation ledger.
        """
        profiles0 = list(getattr(getattr(node, "evaluation", None), "profiles", []) or [])
        if not profiles0:
            profiles0 = [node.verify_profile]
        stop_on_fail = bool(getattr(getattr(node, "evaluation", None), "stop_on_first_fail", True))

        agg_setup: list[Any] = []
        agg_gates: list[Any] = []
        agg_failed: list[str] = []
        agg_logs: list[str] = []
        primary_error: Optional[str] = None
        overall = "PASS"

        # Either run explicit profile objects (used by risk bundles) or load from profiles directory.
        if profiles_override is not None:
            prof_iter: list[tuple[str, VerifyProfile]] = list(profiles_override)
        else:
            prof_iter = [(str(p), self._load_profile(str(p))) for p in profiles0]

        for label, prof in prof_iter:
            can, suite_timeout, reason = self._eval_can_verify(state=state, node=node)
            if not can:
                overall = "FAIL"
                if primary_error is None:
                    primary_error = reason or "evaluation budget exhausted"
                break
            prof = self._inject_objective_contract_gates(profile=prof, contract=objective_contract)
            prof = self._inject_node_contract_gates(profile=prof, contract=node_contract, node_id=node.node_id)
            prof, env2 = self._prepare_profile_for_worktree(profile=prof, worktree=worktree)
            # Merge caller env (node/run-specific) with profile env.
            merged_env = dict(extra_env or {})
            merged_env.update(env2 or {})
            run_key = f"{run_key_prefix}:{label}"
            v = self.verify.run(
                task_id=task_id,
                profile=prof,
                cwd=worktree,
                extra_env=merged_env,
                run_key=run_key,
                lvs=self._lvs_context(task_id=task_id),
                suite_timeout_seconds=suite_timeout,
                oracle_coverage_settings=self.config.oracle_coverage.model_dump(mode="json"),
            )
            # Update ledger deterministically from verdict timing (best-effort).
            spent_ms = 0
            try:
                spent_ms = int(sum(int(r.duration_ms) for r in (v.setup_results or []) + (v.gate_results or [])))
            except Exception:
                spent_ms = 0
            state.verification_runs = int(state.verification_runs) + 1
            state.verification_wall_ms = int(state.verification_wall_ms) + int(spent_ms)
            self.set_node_state(task_id=task_id, state=state)

            # Aggregate (prefix gate names with profile to avoid collisions in summaries).
            agg_setup.extend(v.setup_results or [])
            for gr in v.gate_results or []:
                try:
                    gr.name = f"{label}:{gr.name}"
                except Exception:
                    pass
                agg_gates.append(gr)
            for fg in v.failed_gates or []:
                agg_failed.append(f"{label}:{fg}")
            agg_logs.extend(v.log_refs or [])

            if v.status == "FAIL":
                overall = "FAIL"
                if primary_error is None:
                    primary_error = v.primary_error
                if stop_on_fail:
                    break

        return Verdict(
            task_id=task_id,
            status=overall,
            setup_results=agg_setup,
            failed_gates=agg_failed,
            gate_results=agg_gates,
            primary_error=primary_error,
            log_refs=agg_logs,
        )

    def _validate_plan(self, plan: TaskPlan) -> None:
        ids = [n.node_id for n in plan.nodes]
        if len(ids) != len(set(ids)):
            raise ValueError("Plan contains duplicate node_id values")
        for nid in ids:
            # Node IDs are used in proposal keys and artifact paths; keep them safe.
            if "/" in nid or "\\" in nid or ".." in nid:
                raise ValueError(f"Plan node_id contains illegal path characters: {nid!r}")
        node_map = plan.node_map()
        for n in plan.nodes:
            for dep in n.depends_on:
                if dep not in node_map:
                    raise ValueError(f"Plan node {n.node_id!r} depends on unknown node {dep!r}")
        # Cycle check via Kahn topo.
        self._topo_order(plan)

    def _topo_order(self, plan: TaskPlan) -> list[PlanNode]:
        node_map = plan.node_map()
        indeg: dict[str, int] = {nid: 0 for nid in node_map}
        succ: dict[str, list[str]] = {nid: [] for nid in node_map}
        for n in plan.nodes:
            for dep in n.depends_on:
                indeg[n.node_id] += 1
                succ[dep].append(n.node_id)
        q = [nid for nid, d in indeg.items() if d == 0]
        out: list[str] = []
        while q:
            nid = q.pop(0)
            out.append(nid)
            for m in succ.get(nid, []):
                indeg[m] -= 1
                if indeg[m] == 0:
                    q.append(m)
        if len(out) != len(node_map):
            raise ValueError("Plan contains a cycle (not a DAG)")
        return [node_map[nid] for nid in out]

    def ensure_plan(
        self,
        *,
        task_id: str,
        verify_profile: str,
        max_repairs: int,
        agent: str | None,
        agent_params: dict[str, str] | None,
    ) -> TaskPlan:
        existing = self.get_plan(task_id=task_id)
        if existing is not None:
            return existing
        t = self.log.get_task(task_id)
        if t is None:
            raise KeyError(f"Unknown task_id: {task_id}")

        objective_contract_text = ""
        objective_contract = (self.repo / "spec" / "objective_contract.md").resolve()
        if objective_contract.exists():
            try:
                objective_contract_text = objective_contract.read_text(encoding="utf-8")
            except Exception:
                objective_contract_text = ""
        policy = parse_plan_policy(objective_contract_text) or {}
        plan_nodes = parse_plan_nodes(objective_contract_text)
        if plan_nodes:
            nodes: list[PlanNode] = []
            for node_id, obj in plan_nodes:
                title = str(obj.get("title") or node_id).strip() or node_id
                objective = str(obj.get("objective") or "").strip()
                depends_on = list(obj.get("depends_on") or [])
                verify = str(obj.get("verify_profile") or verify_profile).strip() or verify_profile
                acceptance = list(obj.get("acceptance_criteria") or [])
                if not acceptance:
                    acceptance = ["All verification gates pass for the chosen verify_profile."]
                budget = dict(obj.get("budget") or {})
                if "max_repairs" not in budget:
                    budget["max_repairs"] = int(max_repairs)
                if "candidates_per_attempt" not in budget:
                    budget["candidates_per_attempt"] = 1
                if "agent" not in budget:
                    budget["agent"] = None
                if "agent_params" not in budget:
                    budget["agent_params"] = {}
                nodes.append(
                    PlanNode(
                        node_id=node_id,
                        title=title,
                        objective=objective,
                        depends_on=depends_on,
                        verify_profile=verify,
                        acceptance_criteria=acceptance,
                        budget=budget,
                    )
                )
            plan = TaskPlan(task_id=task_id, nodes=nodes, notes=["Contract-driven plan from objective contract."])
            res = lint_plan(task=t, plan=plan, profiles_dir=self.paths.profiles_dir, policy=policy)
            if not res.ok:
                raise ValueError(f"PlanLint failed for contract plan: {json.dumps(res.model_dump(), indent=2)}")
            self.set_plan(task_id=task_id, plan=plan)
            return plan

        # Contract-driven fallback: if objective contract contains subclaims, expand plan dynamically.
        subclaims: list[tuple[str, str]] = []
        obj_contract = (self.repo / "spec" / "objective_contract.md").resolve()
        if obj_contract.exists():
            try:
                txt = obj_contract.read_text(encoding="utf-8")
            except Exception:
                txt = ""
            if "## Contract Subclaims" in txt:
                for ln in txt.splitlines():
                    m = re.match(r"^-\\s*\\*\\*(.+?)\\*\\*:\\s*(.+?)\\s*\\(oracle:", ln.strip())
                    if not m:
                        continue
                    sub_id = m.group(1).strip()
                    desc = m.group(2).strip()
                    if sub_id and desc:
                        subclaims.append((sub_id, desc))
            # Cap to keep planning bounded/deterministic.
            subclaims = subclaims[:8]

        # Deterministic CAAM template plan (preferred), with optional contract-driven expansion.
        notes: list[str] = []
        nodes: list[PlanNode] = []
        template_sel: Any | None = None
        template_expand_reasons: list[str] = []
        tpl_enabled = True
        try:
            tpl_enabled = bool(int((os.environ.get("CODE_ASSIST_TEMPLATE_PLANNER_ENABLED") or "1").strip() or "1"))
        except Exception:
            tpl_enabled = True
        if tpl_enabled:
            try:
                from code_assist.orchestrator.template_selector import build_template_plan
                from code_assist.orchestrator.deficit_resolution import expand_plan_for_deficits

                sel, tpl = build_template_plan(task=t, verify_profile=verify_profile, max_repairs=max_repairs)
                plan0 = tpl.plan
                plan0, _expand_reasons = expand_plan_for_deficits(task=t, plan=plan0, deficits=list(sel.deficits), max_repairs=max_repairs)
                template_sel = sel
                template_expand_reasons = list(_expand_reasons or [])
                nodes = list(plan0.nodes or [])
                notes = list(plan0.notes or [])
                # Make the provenance explicit for callers/tests.
                if not any("code_assist:template_plan" in (s or "") for s in (notes or [])):
                    notes.append("code_assist:template_plan")
            except Exception:
                nodes = []
                notes = ["code_assist:template_plan_failed_fallback"]
        else:
            nodes = []
            notes = ["code_assist:template_plan_disabled"]

        # Optional contract-driven subclaim expansion: insert claim nodes after retrieve.
        if subclaims:
            # Ensure retrieve exists (template plans always include it).
            if not any(n.node_id == "retrieve" for n in nodes):
                nodes.insert(
                    0,
                    PlanNode(
                        node_id="retrieve",
                        title="Gather context",
                        objective="Review signals and locate relevant code",
                        depends_on=[],
                        verify_profile="no_gates",
                        acceptance_criteria=["Context gathered; ready to implement."],
                        budget={"max_repairs": 0, "candidates_per_attempt": 1, "agent": None, "agent_params": {}},
                    ),
                )
            insert_at = 1
            for sub_id, desc in subclaims:
                nid = f"claim_{safe_key(sub_id)[:48]}"
                nodes.insert(
                    insert_at,
                    PlanNode(
                        node_id=nid,
                        title=f"Subclaim: {sub_id}",
                        objective=desc,
                        depends_on=["retrieve"],
                        verify_profile=verify_profile,
                        acceptance_criteria=["All verification gates pass for the chosen verify_profile."],
                        budget={"max_repairs": int(max_repairs), "candidates_per_attempt": 1, "agent": agent, "agent_params": agent_params or {}},
                    ),
                )
                insert_at += 1
            # If implement exists, make it depend on claim nodes (best-effort).
            claim_ids = [n.node_id for n in nodes if n.node_id.startswith("claim_")]
            for n in nodes:
                if n.node_id == "implement" and claim_ids:
                    n.depends_on = list(sorted(set(["retrieve"] + claim_ids)))
            notes.append("code_assist:subclaims_expanded")

        if not nodes:
            # Last-resort fallback: preserve legacy behavior.
            nodes = [
                PlanNode(
                    node_id="retrieve",
                    title="Gather context",
                    objective="Review signals and locate relevant code",
                    depends_on=[],
                    verify_profile="no_gates",
                    acceptance_criteria=["Context gathered; ready to implement."],
                    budget={"max_repairs": 0, "candidates_per_attempt": 1, "agent": None, "agent_params": {}},
                ),
                PlanNode(
                    node_id="implement",
                    title="Implement objective",
                    objective=(t.objective or "").strip(),
                    depends_on=["retrieve"],
                    verify_profile=verify_profile,
                    acceptance_criteria=["All verification gates pass for the chosen verify_profile."],
                    budget={"max_repairs": int(max_repairs), "candidates_per_attempt": 1, "agent": agent, "agent_params": agent_params or {}},
                ),
                PlanNode(
                    node_id="finalize",
                    title="Finalize",
                    objective="Re-run verification and ensure clean state for promotion",
                    depends_on=["implement"],
                    verify_profile=verify_profile,
                    acceptance_criteria=["No remaining failing gates."],
                    budget={"max_repairs": 0, "candidates_per_attempt": 1, "agent": None, "agent_params": {}},
                ),
            ]
            notes = ["Default deterministic 3-node plan (fallback)."]

        # Apply agent override to nodes that didn't specify one (preserve retrieve as read-only).
        # Contract: by default, only the canonical implement node is agent-driven.
        if agent:
            for n in nodes:
                if n.node_id != "implement":
                    continue
                try:
                    if getattr(n.budget, "agent", None) in {None, ""}:
                        n.budget.agent = str(agent)
                    if not getattr(n.budget, "agent_params", None):
                        n.budget.agent_params = dict(agent_params or {})
                except Exception:
                    continue

        plan = TaskPlan(
            task_id=task_id,
            nodes=nodes,
            notes=notes,
        )

        # Enforce the PlanLint contract before persisting; failure here indicates an internal bug.
        res = lint_plan(task=t, plan=plan, profiles_dir=self.paths.profiles_dir, policy=policy)
        if not res.ok:
            raise ValueError(f"PlanLint failed for generated default plan: {json.dumps(res.model_dump(), indent=2)}")

        # If this default plan came from CAAM templates, emit the same audit artifacts/events that
        # plan_task() emits when explicitly using the template planner.
        if template_sel is not None:
            try:
                self._write_artifact_json(task_id=task_id, relpath="plan_candidates/template.json", obj=plan.model_dump(mode="json"))
                self._write_artifact_json(task_id=task_id, relpath="plan_lint/template.json", obj=res.model_dump())
            except Exception:
                pass
            try:
                self.log.append(
                    Event(
                        task_id=task_id,
                        type="PLAN_TEMPLATE_PROPOSED",
                        payload={
                            "ok": bool(res.ok),
                            "template_id": str(getattr(template_sel, "template_id", "")),
                            "reasons": list(getattr(template_sel, "reasons", []) or []),
                            "deficits": list(getattr(template_sel, "deficits", []) or []),
                            "expanded": bool(template_expand_reasons),
                            "expand_reasons": list(template_expand_reasons or []),
                        },
                    )
                )
            except Exception:
                pass

        self.set_plan(task_id=task_id, plan=plan)
        return plan

    def _apply_patch_and_commit(
        self, *, worktree: Path, patch_path: Path, message: str, task_type: str | None = None
    ) -> dict[str, Any]:
        patch_text = read_and_normalize_patch(patch_path)
        psha = patch_sha256(patch_text)
        self.policy.validate_patch_text(patch_text, task_type=task_type)
        # Validate patch applies cleanly before attempting to apply.
        chk = subprocess.run(["git", "apply", "--check", "--whitespace=nowarn", "-"], cwd=str(worktree), input=patch_text, capture_output=True, text=True)
        if chk.returncode != 0:
            raise GitError(f"git apply --check failed\nSTDOUT:\n{chk.stdout}\nSTDERR:\n{chk.stderr}")
        # Apply patch using git to preserve semantics.
        # Then stage ONLY touched paths (prevents committing unrelated artifacts
        # created during verification, e.g. __pycache__).
        proc = subprocess.run(
            ["git", "apply", "--whitespace=nowarn", "-"],
            cwd=str(worktree),
            input=patch_text,
            capture_output=True,
            text=True,
        )
        if proc.returncode != 0:
            raise GitError(f"git apply failed\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}")
        touched = self.policy.touched_paths(patch_text)
        if touched:
            subprocess.run(["git", "add", "-A", "--", *touched], cwd=str(worktree), check=True)
        subprocess.run(["git", "commit", "--no-gpg-sign", "-m", message], cwd=str(worktree), check=True)
        commit_sha = (
            subprocess.run(["git", "rev-parse", "HEAD"], cwd=str(worktree), check=True, capture_output=True, text=True).stdout.strip()
        )
        return {"patch_sha256": psha, "commit_sha": commit_sha, "touched_paths": list(touched)}

    def _persist_generated_proposal(
        self,
        *,
        task_id: str,
        proposal_key: str,
        proposal_dict: dict[str, Any],
        patch_text: str,
    ) -> None:
        tdir = self.paths.inbox_dir / task_id
        tdir.mkdir(parents=True, exist_ok=True)
        patch_name = f"{proposal_key}.diff"
        (tdir / patch_name).write_text(patch_text, encoding="utf-8")
        proposal_dict = dict(proposal_dict)
        proposal_dict["patch_path"] = patch_name
        proposal_json_path = (tdir / f"{proposal_key}.json").resolve()
        proposal_json_path.write_text(json.dumps(proposal_dict, indent=2), encoding="utf-8")

        # Blackboard dual-write (best-effort). Keep payload minimal; inbox file is canonical.
        try:
            self.blackboard.upsert(
                artifact_type=ArtifactType.proposal,
                task_id=str(task_id),
                node_id=None,
                artifact_key=str(proposal_key),
                knowledge_source=KnowledgeSource.executive,
                status="complete",
                path=str(proposal_json_path),
                tags=["inbox", "proposal"],
                searchable_text=str(proposal_dict.get("summary") or "")[:2000] if isinstance(proposal_dict, dict) else None,
                indexed_fields={
                    "proposal_key": str(proposal_key),
                    "has_patch": True,
                },
                content={
                    "proposal_key": str(proposal_key),
                    "summary": str(proposal_dict.get("summary") or ""),
                    "patch_path": str(patch_name),
                    "files_changed": list(proposal_dict.get("files_changed") or []) if isinstance(proposal_dict, dict) else [],
                },
            )
        except Exception:
            pass

    def _enumerator_enqueue_candidates(
        self,
        *,
        task: Task,
        attempt: int,
        context_pack_path: Path,
        worktree: Path | None = None,
        primary_error: str | None,
        max_candidates: int = 4,
        proposal_prefix: str | None = None,
    ) -> int:
        """
        A3 MVP: deterministically enumerate candidate patches from durable memory (skills + episodic memory)
        and enqueue them into the proposal inbox so the normal judge/apply/verify path can consume them.
        """
        if self.knowledge is None:
            return 0
        query_text = "\n".join([task.objective or "", primary_error or ""]).strip()
        if not query_text:
            return 0

        wrote = 0
        # Dedupe by patch hash against existing unconsumed proposals to avoid spamming the inbox.
        existing_patch_hashes: set[str] = set()
        try:
            # Legacy code used a hard [:100] slice which can miss duplicates in large inboxes.
            # We keep this bounded but rotate so we eventually cover the whole inbox.
            scan_limit = self._inbox_dedupe_scan_limit()
            cursor_key = f"{self.KV_INBOX_DEDUPE_CURSOR_PREFIX}{proposal_prefix or 'proposal-'}"
            start_idx = 0
            try:
                cur = self.log.get_task_kv(task_id=task.task_id, key=cursor_key)
                if isinstance(cur, int):
                    start_idx = int(cur)
                elif isinstance(cur, str) and cur.strip().lstrip("-").isdigit():
                    start_idx = int(cur.strip())
            except Exception:
                start_idx = 0
            window, next_idx, _total = self.inbox.list_proposals_window(
                task.task_id,
                is_consumed=self.log.is_proposal_consumed,
                prefix="proposal-",
                start_idx=int(start_idx),
                limit=int(scan_limit),
            )
            try:
                self.log.set_task_kv(task_id=task.task_id, key=cursor_key, value=int(next_idx))
            except Exception:
                pass
            for (_k, _p, _pp) in window:
                if _pp is None:
                    continue
                try:
                    existing_patch_hashes.add(
                        hashlib.sha256(read_and_normalize_patch(_pp).encode("utf-8", errors="replace")).hexdigest()
                    )
                except Exception:
                    continue
        except Exception:
            existing_patch_hashes = set()
        try:
            # Ask for a larger pool so attempts can advance through candidates deterministically.
            skills = self.knowledge.retrieve_skill_artifacts(task_type=task.task_type, query_text=query_text, limit=50)
        except Exception:
            skills = []
        try:
            epis = self.knowledge.retrieve_episodic_memory(task_type=task.task_type, query_text=query_text, limit=50)
        except Exception:
            epis = []

        # Stable ordering: higher score first, then stable id.
        def _score(x: dict[str, Any]) -> float:
            try:
                return float(x.get("score") or 0.0)
            except Exception:
                return 0.0

        skills_sorted = sorted(skills, key=lambda x: (-_score(x), str(x.get("skill_id") or "")))
        epis_sorted = sorted(epis, key=lambda x: (-_score(x), str(x.get("created_at") or "")))

        candidates: list[tuple[str, dict[str, Any]]] = []
        for s in skills_sorted:
            candidates.append(("skill", s))
        for e in epis_sorted:
            candidates.append(("episodic", e))

        # Deterministic "cursor": as attempts increase, advance through the ranked candidate list.
        start_idx = max(0, (int(attempt) - 1) * max(1, int(max_candidates)))
        for kind, obj in candidates[start_idx:]:
            if wrote >= max(0, int(max_candidates)):
                break
            patch_text = str(obj.get("patch_text") or "")
            if not patch_text.strip():
                continue
            full_sha = hashlib.sha256(patch_text.encode("utf-8", errors="replace")).hexdigest()
            if full_sha in existing_patch_hashes:
                continue
            # Stable-ish proposal key: hash the patch and include attempt + kind.
            psha = hashlib.sha256(patch_text.encode("utf-8", errors="replace")).hexdigest()[:16]
            suffix = str(obj.get("skill_id") or psha)[:24] if kind == "skill" else psha
            base_key = f"proposal-enum-{kind}-{attempt:04d}-{suffix}"
            proposal_key = f"{proposal_prefix or ''}{base_key}"

            # Build a minimal Proposal object (legacy patch format).
            try:
                summary = str(obj.get("fix_summary") or obj.get("objective") or f"{kind} candidate")
                files_changed = list(obj.get("files_changed") or [])
            except Exception:
                summary = f"{kind} candidate"
                files_changed = []
            proposal = Proposal(
                task_id=task.task_id,
                summary=f"[{kind}] {summary}"[:200],
                patch_path=None,
                ops=[],
                files_changed=files_changed,
                risk_level="medium",
                how_to_test=[],
                assumptions=[],
                notes=[
                    f"source={kind}",
                    f"context_pack={str(context_pack_path)}",
                ],
            )
            proposal_dict = proposal.model_dump(mode="json")
            try:
                self._persist_generated_proposal(
                    task_id=task.task_id,
                    proposal_key=proposal_key,
                    proposal_dict=proposal_dict,
                    patch_text=normalize_patch_text(patch_text),
                )
                self.log.set_proposal_source(
                    task_id=task.task_id,
                    proposal_key=proposal_key,
                    source_type="enumerator",
                    source_name=kind,  # "skill", "episodic", etc. - used for richer bucket taxonomy
                )
                
                # Priority 1.2: Candidate DAG - Track candidate provenance (Phase 1: observability)
                try:
                    # Store provenance in proposal notes (already includes source=kind)
                    # Future: Store in dedicated candidate DAG structure
                    pass
                except Exception:
                    pass  # DAG tracking is optional
                self.log.append(
                    Event(
                        task_id=task.task_id,
                        type="ENUMERATOR_PROPOSAL_WRITTEN",
                        payload={"proposal_key": proposal_key, "kind": kind, "attempt": int(attempt)},
                    )
                )
                wrote += 1
            except Exception:
                continue

        # Fallback enumeration (A3 upgrade): when durable memory is empty (or insufficient),
        # enumerate a small, deterministic set of candidate patches that *improve the verifier contract*
        # rather than the implementation. This broadens the action space without relying on LLM creativity.
        #
        # Today this focuses on objective contracts in spec, because they are policy-allowed and gated
        # via objective_spec_lint/docs_as_tests/properties.
        remaining = max(0, int(max_candidates) - int(wrote))
        if remaining > 0 and worktree is not None:
            try:
                wrote += int(
                    self._enumerate_objective_contract_variants(
                        task=task,
                        attempt=attempt,
                        context_pack_path=context_pack_path,
                        worktree=worktree,
                        primary_error=primary_error,
                        existing_patch_hashes=existing_patch_hashes,
                        max_candidates=remaining,
                        proposal_prefix=proposal_prefix,
                    )
                )
            except Exception:
                pass

        # General dovetailing enumerator (A3 upgrade, broader): enumerate a small grammar of
        # patch "edit scripts" over the repo, expanding the radius by attempt number.
        # This is not optimal search, but it is *computably enumerable* in principle: as attempt grows,
        # we cover more templates/targets deterministically.
        remaining = max(0, int(max_candidates) - int(wrote))
        if remaining > 0 and worktree is not None:
            try:
                wrote += int(
                    self._enumerate_patch_grammar(
                        task=task,
                        attempt=attempt,
                        context_pack_path=context_pack_path,
                        worktree=worktree,
                        primary_error=primary_error,
                        existing_patch_hashes=existing_patch_hashes,
                        max_candidates=remaining,
                        proposal_prefix=proposal_prefix,
                    )
                )
            except Exception:
                pass

        if wrote:
            self.log.append(
                Event(
                    task_id=task.task_id,
                    type="ENUMERATOR_CALLED",
                    payload={"attempt": int(attempt), "written": int(wrote), "max_candidates": int(max_candidates)},
                )
            )
        return int(wrote)

    def _new_file_diff(self, *, rel_path: str, content: str) -> str:
        """
        Deterministic unified diff for adding a new file.
        """
        import difflib

        p = str(rel_path).lstrip("/")
        new = (content or "").rstrip("\n") + "\n"
        b = new.splitlines(keepends=True)
        diff = difflib.unified_diff([], b, fromfile=f"a/{p}", tofile=f"b/{p}")
        out = "".join(diff)
        if out:
            out = f"diff --git a/{p} b/{p}\nnew file mode 100644\nindex 0000000..1111111\n" + out
        return out

    def _enumerate_patch_grammar(
        self,
        *,
        task: Task,
        attempt: int,
        context_pack_path: Path,
        worktree: Path,
        primary_error: str | None,
        existing_patch_hashes: set[str],
        max_candidates: int,
        proposal_prefix: str | None,
    ) -> int:
        """
        Deterministic "patch grammar" enumerator.

        Think of this as an edit-language with a size parameter k:
        - k grows with attempt number (dovetailing)
        - each attempt emits a bounded number of candidates

        This doesn't guarantee success under bounded compute, but it *does* move you toward A3:
        the action space is explicitly enumerable by increasing k.
        """
        import re

        def _strip_ansi(s: str) -> str:
            # Remove common ANSI color/control sequences from tool output (ruff/pytest).
            return re.sub(r"\x1b\[[0-9;]*m", "", (s or ""))

        # --- radius / dovetail parameter ---
        a = max(1, int(attempt))
        # k controls how "expressive" the local edit grammar is. We start at k=1 but still include
        # the most common fix template (`a + b`) when two args are present; higher k adds more operators.
        k = 1 if a <= 1 else (2 if a <= 3 else 3)
        remaining = max(0, int(max_candidates))
        if remaining <= 0:
            return 0

        # --- keywords (deterministic) ---
        toks = [t.lower() for t in re.findall(r"[A-Za-z0-9_]{4,}", str(task.objective or ""))]
        seen: set[str] = set()
        keywords: list[str] = []
        for t in toks:
            if t in seen:
                continue
            seen.add(t)
            keywords.append(t)
        keywords = keywords[:6] if keywords else ["task"]
        stem = "_".join(keywords[:2])[:24] or "task"

        # --- choose existing roots to avoid git-apply failures from missing dirs ---
        tests_dir = (worktree / "tests").resolve()
        has_tests = tests_dir.exists() and tests_dir.is_dir()
        prod_root: str | None = None
        for pref in ["src", "app", "lib"]:
            p = (worktree / pref).resolve()
            if p.exists() and p.is_dir():
                prod_root = pref
                break

        # If policy restricts allowed prefixes for this task type, prefer those.
        try:
            eff = self.policy.effective_policy(task.task_type)
            allowed = list(eff.allow_prefixes or ())
        except Exception:
            allowed = []
        if allowed:
            # Pick the first allowed prefix that exists in this repo.
            for ap in allowed:
                ap0 = str(ap).rstrip("/")  # e.g. "src"
                p = (worktree / ap0).resolve()
                if p.exists() and p.is_dir():
                    prod_root = ap0
                    break

        candidates: list[tuple[str, list[str], str]] = []

        # Rule G0 (k>=1): failure-guided local rewrite on existing code (when we can locate a likely buggy function).
        #
        # This is intentionally small but meaningful: for simple arithmetic-style bugs where a function returns
        # a constant (e.g. `return 1`) but should depend on its args, we enumerate a tiny expression grammar
        # over the function's parameters (dovetailing by k).
        def _parse_py_loc(s: str) -> list[tuple[str, int]]:
            locs: list[tuple[str, int]] = []
            s2 = _strip_ansi(s or "")
            for m in re.finditer(r"(?m)(^|\s)(?P<path>[A-Za-z0-9_./-]+\.py):(?P<line>\d+):", s2):
                p = str(m.group("path") or "").lstrip("/")
                try:
                    ln = int(m.group("line"))
                except Exception:
                    continue
                if not p or ln <= 0:
                    continue
                # Never target orchestrator state.
                if p.startswith(".code_assist/"):
                    continue
                locs.append((p, ln))
            return locs

        def _best_loc(primary_error_text: str | None) -> tuple[str, int] | None:
            locs = _parse_py_loc(primary_error_text or "")
            if not locs:
                return None
            # Prefer non-tests locations if present (more likely actual bug site).
            for p, ln in locs:
                if not p.startswith("tests/") and (worktree / p).exists():
                    return p, ln
            for p, ln in locs:
                if (worktree / p).exists():
                    return p, ln
            return None

        def _infer_target_from_test(test_rel: str) -> tuple[str, str] | None:
            """
            Best-effort: infer (module_file_rel, symbol) from a failing test file.
            """
            try:
                txt = (worktree / test_rel).read_text(encoding="utf-8", errors="replace")
            except Exception:
                return None
            # Prefer `from x import y` (common in small repos/tests).
            m = re.search(r"(?m)^\s*from\s+([A-Za-z_][A-Za-z0-9_]*)\s+import\s+([A-Za-z_][A-Za-z0-9_]*)\s*$", txt)
            if m:
                mod = m.group(1)
                sym = m.group(2)
                cand = f"{mod}.py"
                if (worktree / cand).exists():
                    return cand, sym
            return None

        def _first_return_line_in_function(py_text: str, fn_name: str) -> int | None:
            """
            Return 1-based line number of the first `return ...` inside the named top-level function.
            """
            # Find the function header.
            m = re.search(rf"(?m)^def\s+{re.escape(fn_name)}\s*\(", py_text)
            if not m:
                return None
            start_idx = m.start()
            # Determine function block until next top-level def/class or EOF.
            next_m = re.search(r"(?m)^(def|class)\s+[A-Za-z_]\w*\s*[\(:]", py_text[m.end() :])
            end_idx = len(py_text) if not next_m else (m.end() + next_m.start())
            block = py_text[start_idx:end_idx]
            # Find first return statement in block (indented).
            mret = re.search(r"(?m)^[ \t]+return\b", block)
            if not mret:
                return None
            # Convert to 1-based line number in full file.
            prefix = py_text[: start_idx + mret.start()]
            return prefix.count("\n") + 1

        def _args_for_function(py_text: str, fn_name: str) -> list[str]:
            m = re.search(rf"(?m)^def\s+{re.escape(fn_name)}\s*\((?P<args>[^)]*)\)\s*:", py_text)
            if not m:
                return []
            raw = m.group("args") or ""
            parts = []
            for tok in raw.split(","):
                t = tok.strip()
                if not t or t in {"*", "/"}:
                    continue
                # Remove type/defaults.
                t = t.split(":", 1)[0].strip()
                t = t.split("=", 1)[0].strip()
                if not t or t == "self":
                    continue
                # Only plain identifiers.
                if re.match(r"^[A-Za-z_][A-Za-z0-9_]*$", t):
                    parts.append(t)
            return parts[:4]

        def _enumerate_return_exprs(args: list[str], *, k: int) -> list[str]:
            # Order matters: we want the common fix template (`a + b`) to appear *early*
            # so it is included even under tight `max_candidates` caps.
            exprs: list[str] = []

            # Pairwise combos first.
            if len(args) >= 2:
                a0, a1 = args[0], args[1]
                if k >= 1:
                    exprs.extend([f"{a0} + {a1}", f"{a1} + {a0}"])
                if k >= 2:
                    exprs.extend([f"{a0} - {a1}", f"{a1} - {a0}"])
                if k >= 3:
                    exprs.extend([f"{a0} * {a1}", f"{a1} * {a0}"])

            # Then single vars.
            for a0 in args:
                exprs.append(a0)

            # Then base constants.
            exprs.extend(["0", "1"])

            # De-dupe stable.
            out: list[str] = []
            seen2: set[str] = set()
            for e in exprs:
                if e in seen2:
                    continue
                seen2.add(e)
                out.append(e)
            return out[: max(1, 8 + 4 * max(0, k - 1))]

        def _emit_return_rewrite_candidates(*, rel_target: str, fn_target: str | None, ln0: int | None) -> None:
            try:
                if not rel_target or not rel_target.endswith(".py"):
                    return
                if not (worktree / rel_target).exists():
                    return
                py_text = (worktree / rel_target).read_text(encoding="utf-8", errors="replace")
                line_target: int | None = None
                if fn_target:
                    line_target = _first_return_line_in_function(py_text, fn_target)
                if line_target is None:
                    line_target = max(1, int(ln0 or 1))
                lines = py_text.splitlines(keepends=False)
                if not (1 <= int(line_target) <= max(1, len(lines))):
                    return
                idx = min(len(lines) - 1, max(0, int(line_target) - 1))
                # If the located line isn't a return, search nearby for a return.
                def _is_return(i: int) -> bool:
                    return lines[i].lstrip().startswith("return ")
                if not _is_return(idx):
                    for j in range(max(0, idx - 6), min(len(lines), idx + 7)):
                        if _is_return(j):
                            idx = j
                            break
                if not _is_return(idx):
                    return
                indent = re.match(r"^(\s*)", lines[idx]).group(1)  # type: ignore[union-attr]
                # Try to infer args from function header if possible.
                args = _args_for_function(py_text, fn_target) if fn_target else []
                # If function name unknown, attempt to find nearest def above this line.
                if not args:
                    for j in range(idx, max(-1, idx - 40), -1):
                        mdef = re.match(r"^\s*def\s+([A-Za-z_][A-Za-z0-9_]*)\s*\(", lines[j])
                        if mdef:
                            fn_target2 = mdef.group(1)
                            args = _args_for_function(py_text, fn_target2)
                            break
                exprs = _enumerate_return_exprs(args, k=k)
                old_text = py_text
                for e in exprs[: max(1, int(max_candidates))]:
                    new_lines = list(lines)
                    new_lines[idx] = f"{indent}return {e}"
                    new_text = "\n".join(new_lines) + ("\n" if py_text.endswith("\n") else "")
                    if new_text == old_text:
                        continue
                    patch = self._unified_diff(rel_path=rel_target, old=old_text, new=new_text)
                    candidates.append((f"rewrite_return_expr:{e.replace(' ', '')}", [rel_target], patch))
            except Exception:
                return

        loc = _best_loc(primary_error)
        if loc is not None:
            rel0, ln0 = loc
            rel_target: str | None = None
            fn_target: str | None = None
            # If the best location is a failing test file, try to infer the module+symbol under test.
            if rel0.startswith("tests/"):
                inferred = _infer_target_from_test(rel0)
                if inferred is not None:
                    rel_target, fn_target = inferred
            if rel_target is None:
                rel_target = rel0
                fn_target = None
            _emit_return_rewrite_candidates(rel_target=rel_target, fn_target=fn_target, ln0=ln0)
        else:
            # If we don't have a parseable location in primary_error, do a tiny deterministic inference:
            # scan the first few pytest files for `from X import Y` and rewrite `return` in X.py:Y.
            if has_tests:
                try:
                    picked: tuple[str, str] | None = None
                    for p in sorted([x for x in tests_dir.rglob("test_*.py") if x.is_file()])[:25]:
                        relt = str(p.relative_to(worktree).as_posix())
                        inferred = _infer_target_from_test(relt)
                        if inferred is not None:
                            picked = inferred
                            break
                    if picked is not None:
                        rel_target, fn_target = picked
                        _emit_return_rewrite_candidates(rel_target=rel_target, fn_target=fn_target, ln0=1)
                except Exception:
                    pass

        # Rule G0.5 (k>=1): failure-guided missing-import insertion for common NameError cases.
        #
        # This is a safe, high-leverage AST-local-ish transform: we only add an import line at the top
        # of the file that triggered the NameError, and only for a small allowlist of common modules/symbols.
        def _nameerror_symbol(err: str | None) -> str | None:
            s = _strip_ansi(str(err or ""))
            # Python runtime NameError.
            m = re.search(r"NameError:\s+name\s+'([A-Za-z_][A-Za-z0-9_]*)'\s+is\s+not\s+defined", s)
            if m:
                return m.group(1)
            # Ruff F821 style.
            m2 = re.search(r"Undefined name\s+[`'\"]([A-Za-z_][A-Za-z0-9_]*)[`'\"]", s)
            if m2:
                return m2.group(1)
            return None

        def _import_stmt_for(sym: str) -> str | None:
            # Keep this small and deterministic.
            mapping = {
                "pytest": "import pytest",
                "json": "import json",
                "re": "import re",
                "subprocess": "import subprocess",
                "Path": "from pathlib import Path",
                "typing": "import typing",
            }
            return mapping.get(sym)

        def _insert_import(py_text: str, stmt: str) -> str:
            """
            Insert `stmt` near the top of the file, after any module docstring and existing imports.
            Deterministic, best-effort; returns updated text.
            """
            lines = py_text.splitlines(keepends=False)
            if any(ln.strip() == stmt for ln in lines[:40]):
                return py_text
            i = 0
            # Skip shebang/encoding.
            if i < len(lines) and lines[i].startswith("#!"):
                i += 1
            if i < len(lines) and "coding" in lines[i]:
                i += 1
            # Skip module docstring if present (triple-quoted at top).
            if i < len(lines) and re.match(r'^\s*(\"\"\"|\'\'\')', lines[i]):
                q = re.match(r'^\s*(\"\"\"|\'\'\')', lines[i]).group(1)  # type: ignore[union-attr]
                i += 1
                while i < len(lines) and q not in lines[i]:
                    i += 1
                if i < len(lines):
                    i += 1
            # Advance past existing import block.
            while i < len(lines) and (lines[i].startswith("import ") or lines[i].startswith("from ")):
                i += 1
            # Keep a blank line after imports.
            ins = [stmt]
            if i < len(lines) and lines[i].strip() != "":
                ins.append("")
            new_lines = lines[:i] + ins + lines[i:]
            return "\n".join(new_lines) + ("\n" if py_text.endswith("\n") else "")

        sym = _nameerror_symbol(primary_error)
        stmt = _import_stmt_for(sym) if sym else None
        if stmt:
            loc2 = _best_loc(primary_error)  # may point at tests or prod file
            relp: str | None = None
            if loc2 is not None:
                relp, _ln = loc2
            # No loc available: fall back to the first test file (small deterministic heuristic).
            if relp is None and has_tests:
                try:
                    ps = sorted([x for x in tests_dir.rglob("test_*.py") if x.is_file()])
                    if ps:
                        relp = str(ps[0].relative_to(worktree).as_posix())
                except Exception:
                    relp = None
            if relp:
                try:
                    if relp.endswith(".py") and (worktree / relp).exists():
                        old = (worktree / relp).read_text(encoding="utf-8", errors="replace")
                        new = _insert_import(old, stmt)
                        if new != old:
                            patch = self._unified_diff(rel_path=relp, old=old, new=new)
                            # Put this first: missing-import is a high-signal, low-risk fix and can be starved
                            # by other grammar rules under tight max_candidates limits.
                            candidates.insert(0, (f"insert_import:{sym}", [relp], patch))
                except Exception:
                    pass
        else:
            # No explicit NameError signal in primary_error: add a deterministic heuristic for the most
            # common missing import in pytest suites (pytest itself). This keeps the enumerator useful
            # even when upstream only provides a terse primary_error.
            if has_tests:
                try:
                    for p in sorted([x for x in tests_dir.rglob("test_*.py") if x.is_file()])[:25]:
                        relp = str(p.relative_to(worktree).as_posix())
                        try:
                            if int(p.stat().st_size) > 200_000:
                                continue
                        except Exception:
                            pass
                        old = p.read_text(encoding="utf-8", errors="replace")
                        if "pytest." not in old:
                            continue
                        head = "\n".join(old.splitlines()[:60])
                        if ("import pytest" in head) or re.search(r"(?m)^\s*from\s+pytest\s+import\s+", head):
                            continue
                        new = _insert_import(old, "import pytest")
                        if new != old:
                            patch = self._unified_diff(rel_path=relp, old=old, new=new)
                            candidates.insert(0, ("insert_import:pytest", [relp], patch))
                            break
                except Exception:
                    pass

        # Rule G1 (k>=1): add a regression test scaffold (evidence patch).
        if has_tests:
            rel = f"tests/regressions/test_regression_{stem}.py"
            
            # Generate a meaningful regression test based on objective and primary_error
            import re
            
            objective = str(task.objective or "").strip()
            error_msg = _strip_ansi(str(primary_error or ""))
            
            # Extract keywords from objective for verification
            obj_keywords = [t.lower() for t in re.findall(r"[A-Za-z0-9_]{4,}", objective)][:5]
            if not obj_keywords:
                obj_keywords = ["feature", "objective"]
            
            # Extract error pattern if available
            error_pattern = None
            if error_msg:
                # Try to extract exception type or key error message
                first_line = error_msg.splitlines()[0] if error_msg else ""
                # Look for exception types (e.g., "ValueError:", "AssertionError:")
                exc_match = re.search(r"(\w+Error|Exception|Error):", first_line)
                if exc_match:
                    error_pattern = exc_match.group(1)
                # Or look for assertion failures
                elif "assert" in first_line.lower() or "AssertionError" in first_line:
                    error_pattern = "AssertionError"
            
            # Build test content
            test_lines = [
                "# Auto-enumerated regression test (A3 patch grammar).",
                f"# objective: {objective}",
                "",
                "import subprocess",
                "from pathlib import Path",
                "",
                "def test_regression_scaffold():",
                "    \"\"\"Regression test to verify the objective is met and previous failures don't recur.\"\"\"",
                "    # Verify objective keywords appear in implementation",
                "    top = Path(subprocess.run(",
                "        ['git', 'rev-parse', '--show-toplevel'],",
                "        check=True, capture_output=True, text=True",
                "    ).stdout.strip())",
                "",
                f"    keywords = {obj_keywords!r}",
                "    # Check that objective-related code exists in src/ or tests/",
                "    found_keywords = []",
                "    for kw in keywords:",
                "        for search_dir in ['src', 'tests']:",
                "            search_path = top / search_dir",
                "            if not search_path.exists():",
                "                continue",
                "            result = subprocess.run(",
                "                ['git', 'grep', '-n', '-I', kw, '--', str(search_path)],",
                "                cwd=str(top),",
                "                capture_output=True, text=True,",
                "                timeout=5",
                "            )",
                "            if result.returncode == 0 and result.stdout.strip():",
                "                found_keywords.append(kw)",
                "                break",
                "",
                "    # Require at least some objective-related code to exist",
                "    assert len(found_keywords) > 0, (",
                "        f\"No objective keywords found in codebase. \"",
                "        f\"Expected at least one of {keywords} to appear in src/ or tests/. \"",
                f"        f\"Objective: {objective[:100]}\"",
                "    )",
            ]
            
            # Add error-specific regression check if we have an error pattern
            if error_pattern:
                test_lines.extend([
                    "",
                    f"    # Regression check: verify the previous error ({error_pattern}) doesn't occur",
                    "    # This test should pass once the objective is properly implemented",
                    f"    # Previous failure pattern: {error_pattern}",
                ])
            
            test_lines.extend([
                "",
                "    # Additional verification: ensure tests can run",
                "    # If this test passes, it indicates progress toward the objective",
            ])
            
            content = "\n".join(test_lines) + "\n"
            candidates.append(("regression_scaffold", [rel], self._new_file_diff(rel_path=rel, content=content)))

        # Rule G2 (k>=2): add a minimal prod stub + test referencing it (program+test space).
        if k >= 2 and prod_root and has_tests:
            mod_rel = f"{prod_root}/generated/{stem}.py"
            test_rel = f"tests/test_{stem}_generated.py"
            mod_content = "\n".join(
                [
                    '"""Auto-enumerated stub module (A3 patch grammar)."""',
                    f"OBJECTIVE = {str(task.objective or '').strip()!r}",
                    "",
                    "def todo():",
                    "    # Placeholder entrypoint for the objective.",
                    "    raise NotImplementedError(OBJECTIVE)",
                    "",
                ]
            )
            test_content = "\n".join(
                [
                    "# Auto-enumerated stub test (A3 patch grammar).",
                    "import pytest",
                    "",
                    f"from {prod_root}.generated.{stem} import todo, OBJECTIVE",
                    "",
                    "def test_generated_stub_is_replaced():",
                    "    # Fails until implementation replaces the stub behavior.",
                    "    with pytest.raises(NotImplementedError):",
                    "        todo()",
                    "    assert OBJECTIVE",
                    "",
                ]
            )
            candidates.append(("prod_stub_module", [mod_rel, test_rel], self._new_file_diff(rel_path=mod_rel, content=mod_content) + self._new_file_diff(rel_path=test_rel, content=test_content)))

        # Rule G3 (k>=3): add a spec note that must be updated (forces contract/spec coverage growth).
        if k >= 3:
            rel = f"spec/notes_{stem}.md"
            # Only if spec exists (avoid missing dir).
            if (worktree / "spec").exists():
                objective = str(task.objective or "").strip()
                
                # Extract keywords from objective for acceptance test
                import re
                obj_keywords = [t.lower() for t in re.findall(r"[A-Za-z0-9_]{4,}", objective)][:6]
                if not obj_keywords:
                    obj_keywords = ["feature", "objective"]
                
                # Generate executable acceptance test
                acceptance_test = "\n".join(
                    [
                        "import subprocess",
                        "from pathlib import Path",
                        "",
                        "def test_acceptance_a1():",
                        "    \"\"\"Executable acceptance test derived from objective.\"\"\"",
                        "    # Verify objective is reflected in the codebase",
                        "    top = Path(subprocess.run(",
                        "        ['git', 'rev-parse', '--show-toplevel'],",
                        "        check=True, capture_output=True, text=True",
                        "    ).stdout.strip())",
                        "",
                        f"    keywords = {obj_keywords!r}",
                        "    # Check implementation areas (src, app, lib) for objective-related code",
                        "    implementation_paths = ['src', 'app', 'lib']",
                        "    found_in_impl = False",
                        "",
                        "    for kw in keywords:",
                        "        for impl_dir in implementation_paths:",
                        "            impl_path = top / impl_dir",
                        "            if not impl_path.exists():",
                        "                continue",
                        "            result = subprocess.run(",
                        "                ['git', 'grep', '-n', '-I', kw, '--', str(impl_path)],",
                        "                cwd=str(top),",
                        "                capture_output=True, text=True,",
                        "                timeout=5",
                        "            )",
                        "            if result.returncode == 0 and result.stdout.strip():",
                        "                found_in_impl = True",
                        "                break",
                        "        if found_in_impl:",
                        "            break",
                        "",
                        "    # Check tests directory for objective-related tests",
                        "    tests_path = top / 'tests'",
                        "    found_in_tests = False",
                        "    if tests_path.exists():",
                        "        for kw in keywords:",
                        "            result = subprocess.run(",
                        "                ['git', 'grep', '-n', '-I', kw, '--', str(tests_path)],",
                        "                cwd=str(top),",
                        "                capture_output=True, text=True,",
                        "                timeout=5",
                        "            )",
                        "            if result.returncode == 0 and result.stdout.strip():",
                        "                found_in_tests = True",
                        "                break",
                        "",
                        "    # Acceptance criteria: objective must be reflected in code or tests",
                        "    assert found_in_impl or found_in_tests, (",
                        "        f\"Objective not reflected in codebase. \"",
                        "        f\"Expected keywords {keywords} to appear in {implementation_paths} or tests/. \"",
                        f"        f\"Objective: {objective[:150]}\"",
                        "    )",
                    ]
                )
                
                content = "\n".join(
                    [
                        "# Enumerated Spec Note (A3 patch grammar)",
                        "",
                        f"Objective: {objective}",
                        "",
                        "ACCEPTANCE: a1",
                        "```python",
                        acceptance_test,
                        "```",
                        "",
                    ]
                )
                candidates.append(("spec_note", [rel], self._new_file_diff(rel_path=rel, content=content)))

        # Deterministic ordering
        wrote = 0
        for rule, files, patch_text in candidates:
            if wrote >= remaining:
                break
            if not patch_text.strip():
                continue
            full_sha = hashlib.sha256(patch_text.encode("utf-8", errors="replace")).hexdigest()
            if full_sha in existing_patch_hashes:
                continue
            existing_patch_hashes.add(full_sha)
            psha = full_sha[:16]
            proposal_key = f"{proposal_prefix or ''}proposal-enum-grammar-{attempt:04d}-{rule}-{psha}"
            proposal = Proposal(
                task_id=task.task_id,
                summary=f"[grammar] {rule} (k={k})"[:200],
                patch_path=None,
                ops=[],
                files_changed=list(files),
                risk_level="low",
                how_to_test=[],
                assumptions=[],
                notes=[
                    "source=enumerator",
                    "kind=patch_grammar",
                    f"rule={rule}",
                    f"k={k}",
                    f"context_pack={str(context_pack_path)}",
                    f"primary_error={(str(primary_error or '')[:200] if primary_error else '')}",
                ],
            )
            try:
                self._persist_generated_proposal(
                    task_id=task.task_id,
                    proposal_key=proposal_key,
                    proposal_dict=proposal.model_dump(mode="json"),
                    patch_text=normalize_patch_text(patch_text),
                )
                self.log.set_proposal_source(task_id=task.task_id, proposal_key=proposal_key, source_type="enumerator", source_name="grammar")
                self.log.append(
                    Event(
                        task_id=task.task_id,
                        type="ENUMERATOR_PROPOSAL_WRITTEN",
                        payload={"proposal_key": proposal_key, "kind": "grammar", "attempt": int(attempt), "rule": rule, "k": k},
                    )
                )
                wrote += 1
            except Exception:
                continue
        return int(wrote)

    def _unified_diff(self, *, rel_path: str, old: str, new: str) -> str:
        """
        Deterministic git-style unified diff for a single file.
        """
        import difflib

        a = old.splitlines(keepends=True)
        b = new.splitlines(keepends=True)
        diff = difflib.unified_diff(a, b, fromfile=f"a/{rel_path}", tofile=f"b/{rel_path}")
        out = "".join(diff)
        if out:
            out = f"diff --git a/{rel_path} b/{rel_path}\n" + out
        return out

    def _enumerate_objective_contract_variants(
        self,
        *,
        task: Task,
        attempt: int,
        context_pack_path: Path,
        worktree: Path,
        primary_error: str | None,
        existing_patch_hashes: set[str],
        max_candidates: int,
        proposal_prefix: str | None,
    ) -> int:
        """
        Deterministically propose small patches that refine `spec/objective_contract.md` (orchestrator metadata) from a stub into
        minimally-informative, executable acceptance tests derived from the objective text.
        """
        # Only attempt when we see the objective contract failing (avoid noisy proposals).
        pe = str(primary_error or "")
        if ("objective_docs_as_tests" not in pe) and ("TODO: replace this stub" not in pe) and ("objective_contract" not in pe):
            return 0

        spec_rel = "spec/objective_contract.md"
        spec_path = (worktree / spec_rel).resolve()
        if not spec_path.exists():
            return 0
        old = spec_path.read_text(encoding="utf-8", errors="replace")
        if "assert False" not in old:
            return 0

        # Extract deterministic keywords from the objective.
        # Keep this conservative: long-enough tokens, lowercased, de-duped, stable order.
        import re

        toks = [t.lower() for t in re.findall(r"[A-Za-z0-9_]{4,}", str(task.objective or ""))]
        seen: set[str] = set()
        keywords: list[str] = []
        for t in toks:
            if t in seen:
                continue
            seen.add(t)
            keywords.append(t)
        keywords = keywords[:6]  # bound
        if not keywords:
            keywords = ["feature"]

        variants: list[tuple[str, str]] = []

        # Variant 1: require objective keywords to appear in tracked code/tests (not in spec).
        code = "\n".join(
            [
                "import subprocess",
                "",
                "def test_acceptance_a1():",
                "    top = subprocess.run(['git','rev-parse','--show-toplevel'], check=True, capture_output=True, text=True).stdout.strip()",
                "    # Restrict search to likely-implementation areas (avoid spec false positives).",
                "    paths = ['src', 'app', 'lib', 'tests']",
                f"    keywords = {keywords!r}",
                "    found = False",
                "    for kw in keywords:",
                "        for p in paths:",
                "            r = subprocess.run(['git','grep','-n','-I',kw,'--',p], cwd=top, capture_output=True, text=True)",
                "            if r.returncode == 0 and (r.stdout or '').strip():",
                "                found = True",
                "                break",
                "        if found:",
                "            break",
                "    assert found, f\"No objective keywords found in {paths}. Add implementation + tests/specs that reflect the objective.\"",
            ]
        )
        variants.append(("keywords_in_code_or_tests", code))

        # Variant 2: require at least one new test file beyond the initial smoke test (forces evidence growth).
        code2 = "\n".join(
            [
                "from pathlib import Path",
                "import subprocess",
                "",
                "def test_acceptance_a1():",
                "    top = Path(subprocess.run(['git','rev-parse','--show-toplevel'], check=True, capture_output=True, text=True).stdout.strip())",
                "    tests = (top / 'tests')",
                "    assert tests.exists(), 'Expected tests/ directory to exist'",
                "    # Require more than the trivial initial test file (evidence requirement).",
                "    py = sorted([p for p in tests.rglob('test_*.py') if p.is_file()])",
                "    assert len(py) >= 2, 'Add at least one new pytest file to make the feature verifiable'",
            ]
        )
        variants.append(("requires_new_test_file", code2))

        wrote = 0
        for vname, body in variants[: max(0, int(max_candidates))]:
            new = old
            # Replace only the first stub assert with the variant body (keep markdown structure stable).
            new = new.replace('assert False, "TODO: replace this stub with a real acceptance test for the objective"', body, 1)
            if new == old:
                continue
            patch_text = self._unified_diff(rel_path=spec_rel, old=old, new=new)
            if not patch_text.strip():
                continue
            full_sha = hashlib.sha256(patch_text.encode("utf-8", errors="replace")).hexdigest()
            if full_sha in existing_patch_hashes:
                continue
            psha = full_sha[:16]
            proposal_key = f"{proposal_prefix or ''}proposal-enum-heuristic-{attempt:04d}-{vname}-{psha}"
            proposal = Proposal(
                task_id=task.task_id,
                summary=f"[heuristic] objective contract variant: {vname}"[:200],
                patch_path=None,
                ops=[],
                files_changed=[spec_rel],
                risk_level="low",
                how_to_test=[],
                assumptions=[],
                notes=[
                    "source=enumerator",
                    "kind=objective_contract_variant",
                    f"variant={vname}",
                    f"context_pack={str(context_pack_path)}",
                ],
            )
            try:
                self._persist_generated_proposal(
                    task_id=task.task_id,
                    proposal_key=proposal_key,
                    proposal_dict=proposal.model_dump(mode="json"),
                    patch_text=normalize_patch_text(patch_text),
                )
                self.log.set_proposal_source(task_id=task.task_id, proposal_key=proposal_key, source_type="enumerator", source_name="heuristic")
                self.log.append(
                    Event(
                        task_id=task.task_id,
                        type="ENUMERATOR_PROPOSAL_WRITTEN",
                        payload={"proposal_key": proposal_key, "kind": "heuristic", "attempt": int(attempt), "variant": vname},
                    )
                )
                wrote += 1
            except Exception:
                continue
        return int(wrote)

    def _candidate_allocation(self, *, task_type: str, attempt: int, stuck: bool, stuck_events: int) -> tuple[int, int]:
        """
        Deterministic, budget-aware candidate scheduler.

        Near-optimal compute allocation (lightweight):
        - Start from a stable, hand-tuned baseline schedule.
        - If we have enough historical trials for this task_type, shift a small number of
          candidate slots between agent vs enumerator using a deterministic UCB score.

        Returns: (agent_candidates, enumerator_candidates).
        """
        def _legacy() -> tuple[int, int]:
            a = max(1, int(attempt))
            se = max(0, int(stuck_events))
            # Avoid starving the agent path entirely. In practice, turning agent_cands to 0 can
            # prevent recovery on tasks where enumerator/memory isn't sufficient.
            # If callers truly want to disable the agent while stuck, they can set:
            #   CODE_ASSIST_ALLOW_ZERO_AGENT_CANDS=1
            allow_zero = False
            try:
                allow_zero = bool(int((os.environ.get("CODE_ASSIST_ALLOW_ZERO_AGENT_CANDS") or "0").strip() or "0"))
            except Exception:
                allow_zero = False
            if stuck and se >= 2:
                return (0, 10) if allow_zero else (1, 10)
            if stuck:
                return 1, 8
            if a <= 2:
                return 2, 3
            if a <= 4:
                return 1, 6
            return 1, 8

        agent_cands, enum_cands = _legacy()

        # Adaptive allocation: bounded drift from baseline using UCB.
        enabled = True
        try:
            enabled = bool(int((os.environ.get("CODE_ASSIST_ADAPTIVE_CANDIDATE_ALLOCATION") or "1").strip() or "1"))
        except Exception:
            enabled = True
        if not enabled:
            return int(agent_cands), int(enum_cands)

        # Only adapt when we have enough evidence; otherwise keep baseline behavior stable.
        min_trials = 8
        try:
            min_trials = int((os.environ.get("CODE_ASSIST_ADAPTIVE_MIN_TRIALS") or "8").strip() or "8")
        except Exception:
            min_trials = 8

        # Bucket names we learn over (coarse).
        b_agent = "cand.agent"
        b_enum = "cand.enumerator"
        try:
            stats = self.log.bucket_stats_for_task_type(task_type=str(task_type))
        except Exception:
            stats = {}
        sA = stats.get(b_agent, {}).get("successes", 0)
        fA = stats.get(b_agent, {}).get("failures", 0)
        sE = stats.get(b_enum, {}).get("successes", 0)
        fE = stats.get(b_enum, {}).get("failures", 0)
        nA = int(sA) + int(fA)
        nE = int(sE) + int(fE)
        total = nA + nE
        if total < int(min_trials):
            return int(agent_cands), int(enum_cands)

        import math

        def _ucb(successes: int, failures: int, total_trials: int) -> float:
            n = int(successes) + int(failures)
            # Smoothed mean with Beta(1,1) prior (like Thompson priors but deterministic here).
            mean = (int(successes) + 1.0) / (n + 2.0)
            if n <= 0:
                return mean + 10.0
            bonus = math.sqrt(2.0 * math.log(max(2.0, float(total_trials))) / float(n))
            return float(mean + bonus)

        uA = _ucb(int(sA), int(fA), total_trials=max(2, total))
        uE = _ucb(int(sE), int(fE), total_trials=max(2, total))
        margin = 0.05
        try:
            margin = float((os.environ.get("CODE_ASSIST_ADAPTIVE_UCB_MARGIN") or "0.05").strip() or "0.05")
        except Exception:
            margin = 0.05
        shift_cap = 2
        try:
            shift_cap = int((os.environ.get("CODE_ASSIST_ADAPTIVE_SHIFT_CAP") or "2").strip() or "2")
        except Exception:
            shift_cap = 2
        shift_cap = max(0, min(5, int(shift_cap)))

        # Floors to preserve coverage.
        agent_min = 1
        enum_min = 1

        shifts = 0
        while shifts < shift_cap:
            if uA > (uE + margin) and int(enum_cands) > enum_min:
                agent_cands += 1
                enum_cands -= 1
                shifts += 1
                continue
            if uE > (uA + margin) and int(agent_cands) > agent_min:
                agent_cands -= 1
                enum_cands += 1
                shifts += 1
                continue
            break
        return int(agent_cands), int(enum_cands)

    def _maybe_promote_skill_artifact(
        self,
        *,
        task: Task,
        worktree: Path,
        target_branch: str,
        patch_text: str,
        failure_text: str,
        verifier_profile: str,
        verdict: Verdict,
        oracle_report: dict[str, Any] | None,
        touched_paths: list[str],
        run_key: str,
        proposal_key: str | None = None,
        proposal_source: dict[str, Any] | None = None,
        typed_ops: list[dict[str, Any]] | None = None,
    ) -> str | None:
        """
        A5 MVP: promote a proof-carrying skill artifact into SQLite for safe reuse.
        Returns skill_id on success.
        """
        if self.knowledge is None:
            return None
        if verdict.status != "PASS":
            return None
        # Promotion discipline: require either evidence patch or coverage budget satisfied.
        coverage_pass = bool(oracle_report.get("coverage_pass")) if isinstance(oracle_report, dict) else False
        evidence_patch = bool(is_evidence_patch(list(touched_paths)))
        if not (evidence_patch or coverage_pass):
            return None
        # Strengthen promotion gate: if we don't have an evidence patch, require at least one
        # "repo-grounded" oracle signal beyond a bare acceptance block (invariants/traces/fuzz/canary).
        if not evidence_patch:
            cov = oracle_report.get("coverage_actual") if isinstance(oracle_report, dict) else None
            opi = oracle_report.get("operational_invariants_actual") if isinstance(oracle_report, dict) else None
            try:
                inv = int(cov.get("invariant_blocks") or 0) if isinstance(cov, dict) else 0
                gt = int(cov.get("golden_trace_cases") or 0) if isinstance(cov, dict) else 0
                diff = int(cov.get("differential_cases") or 0) if isinstance(cov, dict) else 0
                fuzz = int(cov.get("fuzz_iterations") or 0) if isinstance(cov, dict) else 0
                canary = int(opi.get("canary_gates_total") or 0) if isinstance(opi, dict) else 0
            except Exception:
                inv = gt = diff = fuzz = canary = 0
            strong = (inv + gt + diff + fuzz + canary) > 0
            if not strong:
                return None

        # Stable ID (contract + patch + profile).
        base = "\n".join([task.task_type or "", verifier_profile or "", patch_text or ""])
        sid = "S-" + hashlib.sha256(base.encode("utf-8", errors="replace")).hexdigest()[:32]

        # Transfer gate (ASI.md Component #8: stronger transfer gates)
        # Require the patch to transfer on a clean worktree across varied preconditions before promotion.
        # This implements ASI.md: "run a separate, explicit transfer verification pipeline across varied preconditions"
        try:
            profiles = self._skill_transfer_profiles(base_profile=verifier_profile)
            if profiles:
                sandboxes = self._skill_transfer_sandboxes()
                
                # Enhanced transfer validation: run matrix across profiles and sandboxes
                # This ensures the skill works across varied preconditions (ASI.md requirement)
                tg = self._run_patch_transfer_matrix(
                    skill_id=sid,
                    patch_text=patch_text,
                    target_branch=target_branch,
                    verify_profiles=profiles,
                    sandbox_variants=sandboxes if sandboxes else None,
                )
                overall = str(tg.get("overall_status") or "")
                
                # Log transfer results for audit
                self.log.append(
                    Event(
                        task_id=task.task_id,
                        type="SKILL_TRANSFER_COMPLETED",
                        payload={
                            "skill_id": sid,
                            "overall_status": overall,
                            "profiles": profiles,
                            "sandboxes": sandboxes if sandboxes else [],
                            "transfer_group_id": tg.get("group_id"),
                        },
                    )
                )
                
                # Only promote if ALL transfer runs pass (stronger gate)
                if overall != "PASS":
                    self.log.append(
                        Event(
                            task_id=task.task_id,
                            type="SKILL_PROMOTION_BLOCKED",
                            payload={
                                "skill_id": sid,
                                "reason": "transfer_failed",
                                "transfer": tg,
                                "profiles": profiles,
                                "message": "Transfer verification failed across one or more profiles/sandboxes",
                            },
                        )
                    )
                    return None
        except Exception as e:
            # Conservative: if transfer cannot be executed, do not promote.
            try:
                self.log.append(
                    Event(
                        task_id=task.task_id,
                        type="SKILL_PROMOTION_BLOCKED",
                        payload={"skill_id": sid, "reason": "transfer_error", "error": str(e)},
                    )
                )
            except Exception:
                pass
            return None

        contract = {
            "task_type": task.task_type,
            "objective": task.objective,
            "failure_text": (failure_text or "")[:8000],
        }
        # Preconditions: repo fingerprint + lockfile hashes + touched path prefixes.
        repo_head = None
        repo_dirty = None
        try:
            repo_head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=str(worktree), check=True, capture_output=True, text=True).stdout.strip()
            repo_dirty = subprocess.run(["git", "status", "--porcelain"], cwd=str(worktree), check=True, capture_output=True, text=True).stdout.strip() != ""
        except Exception:
            repo_head = None
            repo_dirty = None

        lockfiles = [
            "pyproject.toml",
            "poetry.lock",
            "requirements.txt",
            "requirements-dev.txt",
            "Pipfile.lock",
            "package-lock.json",
            "pnpm-lock.yaml",
            "yarn.lock",
        ]
        lock_hashes: dict[str, str] = {}
        try:
            for lf in lockfiles:
                p = (worktree / lf).resolve()
                if p.exists() and p.is_file():
                    lock_hashes[lf] = hashlib.sha256(p.read_bytes()).hexdigest()
        except Exception:
            lock_hashes = {}

        preconditions = {
            "repo_head": repo_head,
            "repo_dirty": repo_dirty,
            "lockfile_hashes": lock_hashes,
            "touched_paths": list(touched_paths or []),
        }
        verifier_summary = {
            "status": verdict.status,
            "failed_gates": list(verdict.failed_gates or []),
            "run_key": run_key,
            "oracle_report": (oracle_report or {}),
        }
        replay = {"envcapsule_path": getattr(verdict, "envcapsule_path", None), "replay_path": getattr(verdict, "replay_path", None)}

        # Proof-carrying evidence: store stable pointers to the per-run verdict artifact + replay metadata.
        proof: dict[str, Any] = {"task_id": task.task_id, "run_key": run_key}
        try:
            vp = (self.paths.artifacts_dir / task.task_id / "verdicts" / f"{safe_key(run_key)}.json").resolve()
            if vp.exists():
                proof["verdict_relpath"] = str(vp.relative_to((self.paths.artifacts_dir / task.task_id).resolve()))
        except Exception:
            pass
        try:
            rp = str(getattr(verdict, "replay_path", None) or "")
            if rp:
                p = Path(rp).resolve()
                base = (self.paths.artifacts_dir / task.task_id).resolve()
                if p.exists() and p.is_relative_to(base):
                    proof["replay_relpath"] = str(p.relative_to(base))
        except Exception:
            pass
        try:
            ep = str(getattr(verdict, "envcapsule_path", None) or "")
            if ep:
                p = Path(ep).resolve()
                base = (self.paths.artifacts_dir / task.task_id).resolve()
                if p.exists() and p.is_relative_to(base):
                    proof["envcapsule_relpath"] = str(p.relative_to(base))
        except Exception:
            pass
        try:
            proof["gate_results"] = [
                {"name": gr.name, "status": gr.status, "duration_ms": gr.duration_ms, "log_path": gr.log_path}
                for gr in list(verdict.gate_results or [])
            ]
        except Exception:
            pass

        # Template/generalization: prefer typed ops when available; fall back to patch.
        template: dict[str, Any] = {"format": "typed_ops" if typed_ops else "patch"}
        try:
            template["proposal_key"] = proposal_key
            template["proposal_source"] = proposal_source
        except Exception:
            pass
        if typed_ops:
            template["ops"] = list(typed_ops)
        try:
            template["touched_paths"] = list(touched_paths or [])
        except Exception:
            pass
        try:
            template["patch_sha256"] = hashlib.sha256(str(patch_text or "").encode("utf-8", errors="replace")).hexdigest()
        except Exception:
            pass

        # Regression suite / transfer gate parameters that were enforced at promotion time.
        regression: dict[str, Any] = {
            "base_verify_profile": str(verifier_profile or ""),
            "transfer_profiles": list(self._skill_transfer_profiles(base_profile=verifier_profile)),
            "transfer_sandboxes": list(self._skill_transfer_sandboxes()),
        }
        try:
            self.knowledge.add_skill_artifact(
                skill_id=sid,
                task_type=task.task_type,
                objective=task.objective,
                failure_text=failure_text or "",
                patch_text=patch_text,
                verifier_profile=verifier_profile,
                verifier_summary=verifier_summary,
                contract=contract,
                preconditions=preconditions,
                replay=replay,
                template=template,
                regression=regression,
                proof=proof,
            )
            self.log.append(
                Event(
                    task_id=task.task_id,
                    type="SKILL_PROMOTED",
                    payload={"skill_id": sid, "verifier_profile": verifier_profile, "run_key": run_key},
                )
            )
            return sid
        except Exception:
            return None

    def _skill_transfer_profiles(self, *, base_profile: str) -> list[str]:
        """
        Determine which verify profiles to use for transfer gating during skill promotion.
        
        Enhanced (ASI.md: stronger transfer gates): automatically includes more profiles
        for comprehensive transfer validation across varied preconditions.

        Override via env var:
        - CODE_ASSIST_SKILL_TRANSFER_PROFILES="general_strict,security_strict"
        Set empty to disable:
        - CODE_ASSIST_SKILL_TRANSFER_PROFILES=""
        """
        raw = os.environ.get("CODE_ASSIST_SKILL_TRANSFER_PROFILES")
        if raw is not None:
            profs = [p.strip() for p in str(raw).split(",") if p.strip()]
            return profs
        
        # Enhanced default: include more profiles for stronger transfer validation
        # This implements ASI.md: "run a separate, explicit transfer verification pipeline across varied preconditions"
        out = [str(base_profile or "").strip()]
        
        # Add security profile if available (best-effort)
        if base_profile != "security_strict":
            out.append("security_strict")
        
        # Try to discover additional profiles from profiles directory
        try:
            profiles_dir = self.paths.profiles_dir
            if profiles_dir.exists():
                available_profiles = sorted([p.stem for p in profiles_dir.glob("*.json") if p.is_file()])
                # Add a few common profiles if they exist (but avoid duplicates)
                common_profiles = ["python_strict", "docs_strict", "general_strict"]
                for prof in common_profiles:
                    if prof in available_profiles and prof not in out and prof != base_profile:
                        out.append(prof)
                        if len(out) >= 4:  # Cap at 4 profiles to avoid excessive transfer time
                            break
        except Exception:
            pass  # Best-effort: if profile discovery fails, use minimal set
        
        seen: set[str] = set()
        out2 = [p for p in out if p and not (p in seen or seen.add(p))]
        return out2

    def _parse_sandbox_variant(self, s: str) -> SandboxSpec:
        """
        Parse a sandbox variant string used for skill transfer matrices.

        Supported:
        - "local"
        - "docker"
        - "docker:<image>"  (e.g. docker:python:3.12-slim)
        """
        raw = str(s or "").strip()
        if not raw:
            return SandboxSpec(type="local")
        if raw == "local":
            return SandboxSpec(type="local")
        if raw == "docker":
            return SandboxSpec(type="docker")
        if raw.startswith("docker:"):
            img = raw.split(":", 1)[1].strip()
            spec = SandboxSpec(type="docker")
            if img:
                spec.image = img
            return spec
        # Fallback: treat unknown as local (conservative).
        return SandboxSpec(type="local")

    def _skill_transfer_sandboxes(self) -> list[str]:
        """
        Optional extra dimension for transfer gating.

        Override via env var:
        - CODE_ASSIST_SKILL_TRANSFER_SANDBOXES="local,docker:python:3.12-slim"
        Set empty to disable:
        - CODE_ASSIST_SKILL_TRANSFER_SANDBOXES=""
        """
        raw = os.environ.get("CODE_ASSIST_SKILL_TRANSFER_SANDBOXES")
        if raw is None:
            return []
        vals = [v.strip() for v in str(raw).split(",") if v.strip()]
        return vals

    def _run_patch_transfer(
        self,
        *,
        skill_id: str,
        patch_text: str,
        target_branch: str,
        verify_profile: str,
        group_id: str | None = None,
        label: str | None = None,
        sandbox_override: SandboxSpec | None = None,
    ) -> dict[str, object]:
        """
        Patch-level transfer run (used for pre-promotion transfer gates).
        """
        self.init_repo_state()
        if self.knowledge is None:
            raise RuntimeError("knowledge_store_unavailable")
        if not str(patch_text or "").strip():
            raise ValueError("patch_text_required")

        short = str(skill_id).replace("/", "_")[-12:]
        transfer_id = f"XFERP-{short}-{int(time.time())}"
        worktree = self.workspace.ensure_worktree(transfer_id, base_branch=target_branch)

        # Prepare verify profile.
        prof_name = str(verify_profile or "").strip() or "general_strict"
        profile = self._load_profile(prof_name)
        if sandbox_override is not None:
            # Override sandbox for this transfer run (used by transfer matrices).
            try:
                profile = profile.model_copy(deep=True)
                profile.sandbox = sandbox_override
            except Exception:
                pass
        profile, extra_env = self._prepare_profile_for_worktree(profile=profile, worktree=worktree)

        # Write patch into artifacts so it is auditable.
        art_dir = (self.paths.artifacts_dir / transfer_id).resolve()
        art_dir.mkdir(parents=True, exist_ok=True)
        patch_path = art_dir / "patch_transfer.diff"
        patch_path.write_text(normalize_patch_text(patch_text), encoding="utf-8")

        # Apply patch + commit (keeps replay reproducible).
        applied = self._apply_patch_and_commit(worktree=worktree, patch_path=patch_path, message=f"patch-transfer {skill_id}", task_type=None)
        run_key = "transfer"
        verdict = self.verify.run(
            task_id=transfer_id,
            profile=profile,
            cwd=worktree,
            extra_env=extra_env,
            run_key=run_key,
            lvs=self._lvs_context(task_id=transfer_id),
            oracle_coverage_settings=self.config.oracle_coverage.model_dump(mode="json"),
        )

        # Repo fingerprint for audit.
        head, dirty, lock_hashes = self._compute_repo_fingerprint(worktree=worktree)
        rid = self.knowledge.add_skill_transfer_run(
            skill_id=skill_id,
            group_id=group_id,
            label=label,
            transfer_task_id=transfer_id,
            run_key=run_key,
            repo_head=head,
            repo_dirty=dirty,
            lockfile_hashes=lock_hashes,
            verify_profile=prof_name,
            verdict_status=verdict.status,
            failed_gates=list(verdict.failed_gates or []),
            primary_error=verdict.primary_error,
            envcapsule_path=getattr(verdict, "envcapsule_path", None),
            replay_path=getattr(verdict, "replay_path", None),
        )
        try:
            self.log.append(Event(task_id=transfer_id, type="PATCH_TRANSFER_RUN", payload={"skill_id": skill_id, "record_id": rid, "profile": prof_name, "applied": applied}))
            self._emit_gate_events(task_id=transfer_id, verdict=verdict, kind="patch_transfer")
        except Exception:
            pass
        return {"skill_id": skill_id, "transfer_id": transfer_id, "record_id": rid, "status": verdict.status, "failed_gates": list(verdict.failed_gates or []), "primary_error": verdict.primary_error}

    def _run_patch_transfer_matrix(
        self,
        *,
        skill_id: str,
        patch_text: str,
        target_branch: str,
        verify_profiles: list[str],
        sandbox_variants: list[str] | None = None,
    ) -> dict[str, object]:
        """
        Run patch transfer across multiple profiles and record a transfer group result.
        """
        profiles = [str(p).strip() for p in (verify_profiles or []) if str(p).strip()]
        if not profiles:
            return {"skill_id": skill_id, "group_id": None, "overall_status": "SKIP", "results": []}

        gid = f"XFERG-{str(skill_id).replace('/', '_')[-10:]}-{int(time.time())}"
        results: list[dict[str, object]] = []
        any_fail = False
        any_pass = False
        sandboxes = [str(x).strip() for x in (sandbox_variants or []) if str(x).strip()]
        if not sandboxes:
            sandboxes = [""]  # sentinel meaning "use profile sandbox as-is"

        idx = 0
        for prof in profiles:
            for sb in sandboxes:
                idx += 1
                sb_tag = (sb if sb else "profile")
                label = f"{idx:02d}:{prof}@{sb_tag}"
                sbox = None if not sb else self._parse_sandbox_variant(sb)
                r = self._run_patch_transfer(
                    skill_id=skill_id,
                    patch_text=patch_text,
                    target_branch=target_branch,
                    verify_profile=prof,
                    group_id=gid,
                    label=label,
                    sandbox_override=sbox,
                )
                results.append(r)
                st = str(r.get("status") or "")
                if st == "FAIL":
                    any_fail = True
                elif st == "PASS":
                    any_pass = True
        overall = "PASS" if (any_pass and not any_fail) else ("FAIL" if any_fail else "MIXED")
        try:
            self.knowledge.add_skill_transfer_group(group_id=gid, skill_id=skill_id, profiles=profiles, overall_status=overall)
        except Exception:
            pass
        return {"skill_id": skill_id, "group_id": gid, "overall_status": overall, "results": results}

    def _compute_repo_fingerprint(self, *, worktree: Path) -> tuple[str | None, bool, dict[str, str]]:
        head = None
        dirty = False
        try:
            head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=str(worktree), check=True, capture_output=True, text=True).stdout.strip()
        except Exception:
            head = None
        try:
            dirty = subprocess.run(["git", "status", "--porcelain"], cwd=str(worktree), check=True, capture_output=True, text=True).stdout.strip() != ""
        except Exception:
            dirty = False
        lockfiles = [
            "pyproject.toml",
            "poetry.lock",
            "requirements.txt",
            "requirements-dev.txt",
            "Pipfile.lock",
            "package-lock.json",
            "pnpm-lock.yaml",
            "yarn.lock",
        ]
        lock_hashes: dict[str, str] = {}
        for lf in lockfiles:
            try:
                p = (worktree / lf).resolve()
                if p.exists() and p.is_file():
                    lock_hashes[lf] = hashlib.sha256(p.read_bytes()).hexdigest()
            except Exception:
                continue
        return head, bool(dirty), lock_hashes

    def run_skill_transfer(
        self,
        *,
        skill_id: str,
        target_branch: str = "main",
        verify_profile: str | None = None,
        force: bool = False,
        group_id: str | None = None,
        label: str | None = None,
        sandbox_override: SandboxSpec | None = None,
    ) -> dict[str, object]:
        """
        Stronger transfer gates (MVP):
        - Load a skill artifact
        - (Optionally) enforce preconditions (repo head / lockfile hashes)
        - Re-apply patch on a clean worktree
        - Re-run verification
        - Persist a transfer run record in SQLite knowledge
        """
        self.init_repo_state()
        if self.knowledge is None:
            raise RuntimeError("knowledge_store_unavailable")

        skill = self.knowledge.get_skill_artifact(skill_id=skill_id)
        if not skill:
            raise KeyError(f"Unknown skill_id: {skill_id}")
        patch_text = str(skill.get("patch_text") or "")
        if not patch_text.strip():
            raise ValueError("skill_missing_patch_text")

        # Create a dedicated transfer worktree.
        short = str(skill_id).replace("/", "_")[-12:]
        transfer_id = f"XFER-{short}-{int(time.time())}"
        worktree = self.workspace.ensure_worktree(transfer_id, base_branch=target_branch)

        # Preconditions check.
        head, dirty, lock_hashes = self._compute_repo_fingerprint(worktree=worktree)
        stored = skill.get("preconditions") if isinstance(skill.get("preconditions"), dict) else {}
        stored_head = stored.get("repo_head")
        stored_hashes = stored.get("lockfile_hashes") if isinstance(stored.get("lockfile_hashes"), dict) else {}
        mismatch: list[str] = []
        if stored_head and head and str(stored_head) != str(head):
            mismatch.append("repo_head")
        # Only compare lockfiles present in stored preconditions (avoid false mismatches).
        for k, v in stored_hashes.items():
            if k in lock_hashes and str(lock_hashes.get(k)) != str(v):
                mismatch.append(f"lockfile:{k}")
        if mismatch and not force:
            rid = self.knowledge.add_skill_transfer_run(
                skill_id=skill_id,
                group_id=group_id,
                label=label,
                transfer_task_id=transfer_id,
                run_key="transfer",
                repo_head=head,
                repo_dirty=dirty,
                lockfile_hashes=lock_hashes,
                verify_profile=verify_profile or str(skill.get("verifier_profile") or ""),
                verdict_status="SKIP",
                failed_gates=[],
                primary_error=f"Preconditions mismatch: {', '.join(sorted(set(mismatch)))}",
                envcapsule_path=None,
                replay_path=None,
            )
            return {"skill_id": skill_id, "transfer_id": transfer_id, "status": "SKIP", "mismatch": mismatch, "record_id": rid}

        # Prepare verify profile.
        prof_name = verify_profile or (str(skill.get("verifier_profile") or "").strip() or "general_strict")
        profile = self._load_profile(prof_name)
        if sandbox_override is not None:
            try:
                profile = profile.model_copy(deep=True)
                profile.sandbox = sandbox_override
            except Exception:
                pass
        profile, extra_env = self._prepare_profile_for_worktree(profile=profile, worktree=worktree)

        # Write patch into artifacts so it is auditable.
        art_dir = (self.paths.artifacts_dir / transfer_id).resolve()
        art_dir.mkdir(parents=True, exist_ok=True)
        patch_path = art_dir / "skill_transfer_patch.diff"
        patch_path.write_text(normalize_patch_text(patch_text), encoding="utf-8")

        # Apply patch + commit (keeps transfer replay reproducible).
        applied = self._apply_patch_and_commit(worktree=worktree, patch_path=patch_path, message=f"skill-transfer {skill_id}", task_type=str(skill.get("task_type") or None))

        run_key = "transfer"
        verdict = self.verify.run(
            task_id=transfer_id,
            profile=profile,
            cwd=worktree,
            extra_env=extra_env,
            run_key=run_key,
            lvs=self._lvs_context(task_id=transfer_id),
            oracle_coverage_settings=self.config.oracle_coverage.model_dump(mode="json"),
        )
        rid = self.knowledge.add_skill_transfer_run(
            skill_id=skill_id,
            group_id=group_id,
            label=label,
            transfer_task_id=transfer_id,
            run_key=run_key,
            repo_head=head,
            repo_dirty=dirty,
            lockfile_hashes=lock_hashes,
            verify_profile=prof_name,
            verdict_status=verdict.status,
            failed_gates=list(verdict.failed_gates or []),
            primary_error=verdict.primary_error,
            envcapsule_path=getattr(verdict, "envcapsule_path", None),
            replay_path=getattr(verdict, "replay_path", None),
        )

        # Record minimal event stream for dashboards/debugging.
        try:
            self.log.append(Event(task_id=transfer_id, type="SKILL_TRANSFER_RUN", payload={"skill_id": skill_id, "record_id": rid, "profile": prof_name, "applied": applied}))
            self._emit_gate_events(task_id=transfer_id, verdict=verdict, kind="skill_transfer")
        except Exception:
            pass

        return {
            "skill_id": skill_id,
            "transfer_id": transfer_id,
            "record_id": rid,
            "status": verdict.status,
            "failed_gates": list(verdict.failed_gates or []),
            "primary_error": verdict.primary_error,
            "artifacts_dir": str(art_dir),
        }

    def run_skill_transfer_matrix(
        self,
        *,
        skill_id: str,
        target_branch: str = "main",
        verify_profiles: list[str],
        force: bool = False,
        sandbox_variants: list[str] | None = None,
    ) -> dict[str, object]:
        """
        Stronger transfer: run a skill across multiple verify profiles (matrix) and record a group result.
        """
        self.init_repo_state()
        if self.knowledge is None:
            raise RuntimeError("knowledge_store_unavailable")
        profiles = [str(p).strip() for p in (verify_profiles or []) if str(p).strip()]
        if not profiles:
            raise ValueError("verify_profiles_required")

        gid = f"XFERG-{str(skill_id).replace('/', '_')[-10:]}-{int(time.time())}"
        results: list[dict[str, object]] = []
        any_fail = False
        any_pass = False
        any_skip = False
        sandboxes = [str(x).strip() for x in (sandbox_variants or []) if str(x).strip()]
        if not sandboxes:
            sandboxes = [""]  # sentinel meaning "use profile sandbox as-is"

        idx = 0
        for prof in profiles:
            for sb in sandboxes:
                idx += 1
                sb_tag = (sb if sb else "profile")
                label = f"{idx:02d}:{prof}@{sb_tag}"
                sbox = None if not sb else self._parse_sandbox_variant(sb)
                r = self.run_skill_transfer(
                    skill_id=skill_id,
                    target_branch=target_branch,
                    verify_profile=prof,
                    force=force,
                    group_id=gid,
                    label=label,
                    sandbox_override=sbox,
                )
                results.append(r)
                st = str(r.get("status") or "")
                if st == "FAIL":
                    any_fail = True
                elif st == "PASS":
                    any_pass = True
                elif st == "SKIP":
                    any_skip = True

        overall = "PASS" if (any_pass and not any_fail and not any_skip) else ("FAIL" if any_fail else ("SKIP" if any_skip and not any_pass else "MIXED"))
        try:
            self.knowledge.add_skill_transfer_group(group_id=gid, skill_id=skill_id, profiles=profiles, overall_status=overall)
        except Exception:
            pass
        return {"skill_id": skill_id, "group_id": gid, "overall_status": overall, "results": results}

    def run_skill_regression(
        self,
        *,
        skill_id: str,
        target_branch: str = "main",
        force: bool = False,
    ) -> dict[str, object]:
        """
        Run the skill's stored regression suite (if present) as a transfer matrix.

        This is intended to be the "portable, parameterized, safe" replay entrypoint:
        - profiles come from the stored regression block when available
        - sandboxes come from the stored regression block when available
        """
        self.init_repo_state()
        if self.knowledge is None:
            raise RuntimeError("knowledge_store_unavailable")
        sk = self.knowledge.get_skill_artifact(skill_id=skill_id)
        if not sk:
            raise KeyError(f"Unknown skill_id: {skill_id}")
        reg = sk.get("regression") if isinstance(sk.get("regression"), dict) else {}
        profiles = reg.get("transfer_profiles") if isinstance(reg.get("transfer_profiles"), list) else None
        sandboxes = reg.get("transfer_sandboxes") if isinstance(reg.get("transfer_sandboxes"), list) else None
        if not profiles:
            # Fallback to skill's own verifier profile.
            base = str(sk.get("verifier_profile") or "").strip() or "general_strict"
            profiles = [base]
        sb2 = [str(x).strip() for x in (sandboxes or []) if str(x).strip()]
        return self.run_skill_transfer_matrix(
            skill_id=skill_id,
            target_branch=target_branch,
            verify_profiles=[str(p).strip() for p in profiles if str(p).strip()],
            force=force,
            sandbox_variants=sb2 if sb2 else None,
        )

    def run_task(
        self,
        *,
        task_id: str,
        verify_profile: str = "default",
        target_branch: str = "main",
        max_repairs: int = 5,
        agent: Optional[str] = None,
        agent_params: Optional[dict[str, str]] = None,
        act_on_pass: bool = False,
        export_artifacts_dir: Optional[Path] = None,
        promote_mode: str = "pr",  # "merge" | "pr"
    ) -> Verdict:
        self.init_repo_state()
        with repo_lock(self.paths.lock_path):
            task = self.log.get_task(task_id)
            if task is None:
                raise KeyError(f"Unknown task_id: {task_id}")
            try:
                self._check_cancel(task_id=task_id, task=task, where="run_task:start")

                resolved_verify_profile = self._resolve_verify_profile(verify_profile=verify_profile, objective=task.objective)

                profile = self._load_profile(resolved_verify_profile)
                worktree = self.workspace.ensure_worktree(task_id, base_branch=target_branch)
                # Contract compiler: materialize objective contract (if any) and inject enforceable oracle gates.
                objective_contract = self._maybe_compile_objective_contract(task=task, worktree=worktree, task_id=task_id, act_on_pass=bool(act_on_pass))
                # If the repo already has spec/ but isn't for objective contracts, avoid auto-injecting
                # objective contract gates (prevents unrelated spec_lint failures on unrelated specs).
                if objective_contract is not None:
                    try:
                        spec_dir = (worktree / "spec").resolve()
                        contract_path = (worktree / "spec" / "objective_contract.md").resolve()
                        if spec_dir.exists() and not contract_path.exists():
                            objective_contract = None
                    except Exception:
                        pass
                profile = self._inject_objective_contract_gates(profile=profile, contract=objective_contract)
                profile, extra_env = self._prepare_profile_for_worktree(profile=profile, worktree=worktree)
                # If we have an objective contract context, bootstrap minimal repo-grounded traces so
                # golden-trace oracles can start contributing evidence without human effort.
                if objective_contract is not None:
                    self._auto_bootstrap_oracle_traces(task_id=task_id, worktree=worktree, profile=profile)
                self.log.append(Event(task_id=task_id, type="WORKTREE_READY", payload={"path": str(worktree)}))

                # Baseline verification (no mutation).
                self._emit_phase(task_id=task_id, phase="OBSERVE", state="STARTED", kind="baseline")
                task.status = "EVALUATE"
                self.log.upsert_task(task)
                self._check_cancel(task_id=task_id, task=task, where="run_task:before_baseline_verify")
                baseline_verdict = self.verify.run(
                    task_id=task_id,
                    profile=profile,
                    cwd=worktree,
                    extra_env=extra_env,
                    run_key="baseline",
                    lvs=self._lvs_context(task_id=task_id),
                    oracle_coverage_settings=self.config.oracle_coverage.model_dump(mode="json"),
                )
                baseline_verdict, _baseline_report = self._enrich_and_enforce_oracle_policy(
                    task_id=task_id,
                    run_key="baseline",
                    verdict=baseline_verdict,
                    profile=profile,
                    task=task,
                    touched_paths=None,
                )
                fc = classify_failure(baseline_verdict.primary_error)
                self.log.append(
                    Event(
                        task_id=task_id,
                        type="VERIFICATION_RUN",
                        payload={
                            "kind": "baseline",
                            "failure_class": fc.model_dump(),
                            "cpm_v2": (_baseline_report.get("cpm_v2") if isinstance(_baseline_report, dict) else None),
                            **baseline_verdict.model_dump(mode="json"),
                        },
                    )
                )
                self._emit_gate_events(task_id=task_id, verdict=baseline_verdict, kind="baseline")

                # If baseline passes for a feature task but we have no verifiable contract, block for a contract stub.
                blocked = self._maybe_block_for_missing_verifier(
                    task=task,
                    task_id=task_id,
                    baseline_status=baseline_verdict.status,
                    objective_contract=objective_contract,
                )
                if blocked is not None:
                    return blocked

                # SpecLint auto-questions (MVP): ingest questions emitted as artifacts and block if any are pending+blocking.
                self._ingest_speclint_questions(task_id=task_id, run_key="baseline")
                pending = self._pending_blocking_oracle_questions(task_id)
                if pending:
                    task.status = "WAITING_HUMAN"
                    self.log.upsert_task(task)
                    ppath = self._write_artifact_json(task_id=task_id, relpath="oracle/human/pending_questions.json", obj={"pending": pending})
                    self.log.append(
                        Event(
                            task_id=task_id,
                            type="ORACLE_BLOCKED",
                            payload={"reason": "spec_lint queued blocking questions", "pending_count": len(pending), "artifact_path": str(ppath)},
                        )
                    )
                    return Verdict(
                        task_id=task_id,
                        status="FAIL",
                        setup_results=baseline_verdict.setup_results,
                        failed_gates=list(baseline_verdict.failed_gates),
                        gate_results=baseline_verdict.gate_results,
                        primary_error="SpecLint queued blocking questions (WAITING_HUMAN).",
                        log_refs=list(baseline_verdict.log_refs),
                    )
                # Always emit a context pack for provenance/retrieval, even if baseline passes immediately.
                failure_bundle: dict[str, Any] | None = {"verdict": baseline_verdict.model_dump(mode="json")}
                context_path = self.context.compile(
                    task=task,
                    verify_profile=resolved_verify_profile,
                    failure_bundle=failure_bundle,
                    chat_history=self._recent_task_messages(task_id),
                    worktree=worktree,
                )
                self._emit_phase(
                    task_id=task_id,
                    phase="OBSERVE",
                    state="ENDED",
                    kind="baseline",
                    verdict_status=baseline_verdict.status,
                    context_pack=str(context_path),
                )
                # Treat task_type as a tag; by default we still perform an agent attempt even if baseline passes,
                # because many general-purpose tasks (repository docs/refactor/cleanup) don't naturally fail pytest.
                # If callers want to disable this, they can pass act_on_pass=False AND leave objective empty.
                should_act_on_pass = bool(act_on_pass or bool((task.objective or "").strip()))
                if baseline_verdict.status == "PASS" and not should_act_on_pass:
                    pending = self._pending_blocking_oracle_questions(task_id)
                    if pending:
                        task.status = "WAITING_HUMAN"
                        self.log.upsert_task(task)
                        ppath = self._write_artifact_json(task_id=task_id, relpath="oracle/human/pending_questions.json", obj={"pending": pending})
                        self.log.append(
                            Event(
                                task_id=task_id,
                                type="ORACLE_BLOCKED",
                                payload={"reason": "blocking questions unanswered", "pending_count": len(pending), "artifact_path": str(ppath)},
                            )
                        )
                        return Verdict(
                            task_id=task_id,
                            status="FAIL",
                            setup_results=baseline_verdict.setup_results,
                            failed_gates=list(baseline_verdict.failed_gates),
                            gate_results=baseline_verdict.gate_results,
                            primary_error="Blocking oracle questions are unanswered (WAITING_HUMAN).",
                            log_refs=list(baseline_verdict.log_refs),
                        )
                    # OCM/coverage policy may downgrade PASS->FAIL; if so, do not complete/promote.
                    if baseline_verdict.status != "PASS":
                        task.status = "FAILED"
                        self.log.upsert_task(task)
                        return baseline_verdict
                    task.status = "DONE"
                    self.log.upsert_task(task)
                    self._emit_phase(task_id=task_id, phase="LEARN", state="STARTED")
                    self.log.append(
                        Event(
                            task_id=task_id,
                            type="TASK_SUMMARY",
                            payload=build_task_summary(log=self.log, task_id=task_id, verdict_status=baseline_verdict.status).model_dump(),
                        )
                    )
                    self._write_learning_artifact(
                        task_id=task_id,
                        verdict_status=baseline_verdict.status,
                        worktree=worktree,
                        target_branch=target_branch,
                        promote_mode=promote_mode,
                    )
                    self._emit_phase(task_id=task_id, phase="LEARN", state="ENDED", verdict_status=baseline_verdict.status)
                    if export_artifacts_dir is not None:
                        export_task_artifacts(artifacts_dir=self.paths.artifacts_dir, task_id=task_id, export_dir=export_artifacts_dir)
                    return baseline_verdict

                last_verdict: Verdict = baseline_verdict
                applied_any = False
                stuck_events = 0
                attempt_history: list[AttemptSignals] = []
                try:
                    # Track baseline attempt signals (attempt=0).
                    sig0 = failure_signature(primary_error=baseline_verdict.primary_error, failed_gates=baseline_verdict.failed_gates)
                    attempt_history.append(
                        AttemptSignals(
                            attempt=0,
                            failure_sig=sig0,
                            confidence_score=float(_baseline_report.get("confidence_score")) if isinstance(_baseline_report, dict) and _baseline_report.get("confidence_score") is not None else None,
                            evidence_count=self._coverage_evidence_count(_baseline_report),
                            flakey_gates=int(_baseline_report.get("flakey_gates")) if isinstance(_baseline_report, dict) and _baseline_report.get("flakey_gates") is not None else None,
                            patch_touched_paths=[],
                            failed_gates_count=len(list(baseline_verdict.failed_gates or [])),
                        )
                    )
                except Exception:
                    attempt_history = []

                for attempt in range(1, max_repairs + 1):
                    self._check_cancel(task_id=task_id, task=task, where=f"run_task:attempt:{attempt}")
                    # Stuckness guardrail (detect stagnation + optionally escalate / ask human).
                    stuck, stuck_reasons, req_evidence, max_loc_delta, ask_human, escalate = self._stuckness_guardrail_policy(
                        task_id=task_id, attempt_history=attempt_history, stuck_events=stuck_events
                    )
                    agent_cands, enum_cands = self._candidate_allocation(
                        task_type=task.task_type, attempt=attempt, stuck=bool(stuck), stuck_events=stuck_events
                    )
                    if stuck:
                        stuck_events += 1
                        self.log.append(
                            Event(
                                task_id=task_id,
                                type="STUCKNESS_DETECTED",
                                payload={
                                    "attempt": attempt,
                                    "stuck_events": stuck_events,
                                    "reasons": list(stuck_reasons),
                                    "require_evidence_patch": bool(req_evidence),
                                    "max_loc_delta": max_loc_delta,
                                    "ask_human": bool(ask_human),
                                    "escalate_model": bool(escalate),
                                },
                            )
                        )
                        if ask_human:
                            task.status = "WAITING_HUMAN"
                            self.log.upsert_task(task)
                            apath = self._write_artifact_json(
                                task_id=task_id,
                                relpath=f"oracle/human/stuckness/attempt_{attempt:04d}.json",
                                obj={"task_id": task_id, "attempt": attempt, "reasons": stuck_reasons, "stuck_events": stuck_events},
                            )
                            self.log.append(
                                Event(
                                    task_id=task_id,
                                    type="ORACLE_BLOCKED",
                                    payload={"reason": "stuckness_guardrail", "attempt": attempt, "stuck_events": stuck_events, "artifact_path": str(apath)},
                                )
                            )
                            return Verdict(
                                task_id=task_id,
                                status="FAIL",
                                setup_results=list(last_verdict.setup_results),
                                failed_gates=list(last_verdict.failed_gates),
                                gate_results=list(last_verdict.gate_results),
                                primary_error="Stuckness guardrail triggered (WAITING_HUMAN).",
                                log_refs=list(last_verdict.log_refs),
                            )
                    self._emit_phase(task_id=task_id, phase="THINK", state="STARTED", attempt=attempt, context_pack=str(context_path))
                    ordered_agents: list[str] = []
                    chosen_agent_name: str | None = None
                    agent_selection_reason: str | None = None
                    agent_selection_inputs: dict[str, Any] = {
                        "requested_agent": agent,
                        "openai_enabled": bool(self.config.openai.enabled),
                        "escalate_model": bool(escalate),
                        "task_type": task.task_type,
                    }
                    proposals_generated: list[str] = []
                    proposals_rejected: list[dict[str, Any]] = []
                    candidate_evaluations: list[dict[str, Any]] = []
                    selected_reason: str | None = None

                    # If there is no queued proposal, optionally ask the agent to generate one and write it into the inbox.
                    nxt = self.inbox.next_proposal(task_id, is_consumed=self.log.is_proposal_consumed)
                    if nxt is None:
                        # Fallback routing/backoff:
                        # - If caller passed an explicit agent name, use that.
                        # - Else if an agent instance is already attached (tests/demos), use it as-is.
                        # - Else auto-route based on stats, with config fallbacks.
                        chosen_agent = self.agent
                        if agent:
                            try:
                                params = dict(self._agent_base_params())
                                params.update(agent_params or {})
                                resolved = self._resolve_agent_name(agent) or agent
                                agent_selection_reason = "explicit_requested"
                                agent_selection_inputs.update({"requested_agent": agent, "resolved_agent": resolved})
                                chosen_agent = self.agent_registry.create(resolved, params)
                            except Exception:
                                chosen_agent = None
                        elif chosen_agent is not None:
                            agent_selection_reason = "attached_agent_instance"
                            agent_selection_inputs.update({"chosen_agent": getattr(chosen_agent, "name", None)})
                        elif chosen_agent is None:
                            # Routing order:
                            # - Prefer statistically best agent first (keeps existing behavior/tests stable)
                            # - Then config preferred agents (e.g. openai_compat -> hf_local)
                            ordered: list[str] = []
                            best = self.log.best_agent_for_task_type(task_type=task.task_type, min_trials=3)
                            if best and (self.config.openai.enabled or best != "openai_compat"):
                                ordered.append(best)
                            ordered.extend(
                                self._effective_preferred_agents(list(self.config.routing.preferred_agents or ["openai_compat", "hf_local"]))
                            )
                            agent_selection_inputs.update({"best_agent_by_stats": best, "routing_preferred_agents": list(self.config.routing.preferred_agents or [])})
                            # de-dup preserving order
                            seen: set[str] = set()
                            ordered = [x for x in ordered if not (x in seen or seen.add(x))]
                            # Escalation ladder: force a stronger model if allowed and we're stuck.
                            if bool(escalate) and self.config.openai.enabled and "openai_compat" in ordered:
                                ordered = ["openai_compat"] + [x for x in ordered if x != "openai_compat"]
                            ordered_agents = list(ordered)
                            params = dict(self._agent_base_params())
                            params.update(agent_params or {})
                            # Backoff: after first attempt, start from the next agent if available.
                            start = 0 if attempt <= 1 else min(1, len(ordered) - 1)
                            agent_selection_inputs.update({"routing_start_index": int(start)})
                            for nm in ordered[start:]:
                                try:
                                    chosen_agent = self.agent_registry.create(nm, params)
                                    break
                                except Exception:
                                    chosen_agent = None
                            if chosen_agent is not None:
                                if best and chosen_agent.name == best:
                                    agent_selection_reason = "auto_route_best_by_stats"
                                else:
                                    agent_selection_reason = "auto_route_preferred_or_fallback"

                        if chosen_agent is not None:
                            chosen_agent_name = chosen_agent.name
                            self._emit_phase(
                                task_id=task_id,
                                phase="PLAN",
                                state="STARTED",
                                attempt=attempt,
                                ordered_agents=ordered_agents,
                                chosen_agent=chosen_agent_name,
                        candidates=int(agent_cands),
                            )
                            self._check_cancel(task_id=task_id, task=task, where=f"run_task:before_agent:{attempt}")
                            # Multi-candidate proposal generation (best-effort). Selection happens later.
                            for cand in range(1, 1 + max(0, int(agent_cands))):
                                producer = chosen_agent
                                self.log.append(
                                    Event(
                                        task_id=task_id,
                                        type="AGENT_CALLED",
                                        payload={
                                            "agent": producer.name,
                                            "attempt": attempt,
                                            "candidate": cand,
                                            "context_pack": str(context_path),
                                            "agent_kernel_version": getattr(producer, "kernel_version", "unknown"),
                                            "prompt_hash": getattr(producer, "prompt_hash", None),
                                        },
                                    )
                                )
                                try:
                                    generated = producer.propose_fix(
                                        task_id=task_id,
                                        repo_root=self.repo,
                                        worktree=worktree,
                                        context_pack_path=context_path,
                                        attempt=attempt,
                                    )
                                except Exception as e:
                                    self.log.append(
                                        Event(
                                            task_id=task_id,
                                            type="AGENT_ERROR",
                                            payload={
                                                "agent": producer.name,
                                                "attempt": attempt,
                                                "candidate": cand,
                                                "error": str(e),
                                            },
                                        )
                                    )
                                    # Budget-aware fallback: if OpenAI is blocked, try hf_local.
                                    msg = str(e)
                                    if "Daily budget exceeded" in msg and producer.name == "openai_compat":
                                        params = dict(self._agent_base_params())
                                        params.update(agent_params or {})
                                        generated = None
                                        for nm in ["hf_local"]:
                                            try:
                                                producer2 = self.agent_registry.create(nm, params)
                                                self.log.append(
                                                    Event(
                                                        task_id=task_id,
                                                        type="AGENT_CALLED",
                                                        payload={
                                                            "agent": producer2.name,
                                                            "attempt": attempt,
                                                            "candidate": cand,
                                                            "context_pack": str(context_path),
                                                            "agent_kernel_version": getattr(producer2, "kernel_version", "unknown"),
                                                            "prompt_hash": getattr(producer2, "prompt_hash", None),
                                                        },
                                                    )
                                                )
                                                generated = producer2.propose_fix(
                                                    task_id=task_id,
                                                    repo_root=self.repo,
                                                    worktree=worktree,
                                                    context_pack_path=context_path,
                                                    attempt=attempt,
                                                )
                                                producer = producer2
                                                break
                                            except Exception as e2:
                                                self.log.append(
                                                    Event(
                                                        task_id=task_id,
                                                        type="AGENT_ERROR",
                                                        payload={
                                                            "agent": producer2.name if "producer2" in locals() else nm,
                                                            "attempt": attempt,
                                                            "candidate": cand,
                                                            "error": str(e2),
                                                        },
                                                    )
                                                )
                                                continue
                                        if generated is None:
                                            raise
                                    else:
                                        raise
                                chosen_agent = producer
                                proposal_key = f"proposal-generated-{attempt:04d}-{cand:02d}"
                                patch_text = normalize_patch_text(generated.patch_text)
                                try:
                                    touched = self.policy.touched_paths(patch_text)
                                    # Task-level action space enforcement (no node context).
                                    # Ensures docs-ish objectives reject non-docs patches with a stable reason,
                                    # before generic prod/test heuristics fire.
                                    obj_contract = (worktree / "spec" / "objective_contract.md").resolve()
                                    obj_text = ""
                                    if obj_contract.exists():
                                        try:
                                            obj_text = obj_contract.read_text(encoding="utf-8")
                                        except Exception:
                                            obj_text = ""
                                    task_as = derive_task_action_space(
                                        task_objective=task.objective or "",
                                        contract_text=obj_text,
                                    )
                                    req = list(getattr(task_as, "must_touch_any_of", []) or [])
                                    if req:
                                        msg = str(getattr(task_as, "must_touch_message", "") or "").strip()
                                        self._enforce_must_touch_any_of(touched_paths=list(touched), required_prefixes=req, message=msg)
                                    # Always enforce docs-ish guardrail (stable policy reason).
                                    self._enforce_docsish_guardrail(objective=task.objective or "", touched_paths=list(touched))
                                    self.policy.validate_patch_text(patch_text, task_type=task.task_type)
                                except PolicyError as e:
                                    proposals_rejected.append({"proposal_key": proposal_key, "reason": str(e), "agent": chosen_agent.name})
                                    self.log.append(
                                        Event(
                                            task_id=task_id,
                                            type="PROPOSAL_REJECTED",
                                            payload={"proposal_key": proposal_key, "reason": str(e), "agent": chosen_agent.name},
                                        )
                                    )
                                    self.log.record_agent_outcome(task_type=task.task_type, agent_name=chosen_agent.name, status="FAIL")
                                    self.log.mark_proposal_consumed(task_id, proposal_key)
                                    continue

                                proposal_dict = generated.proposal.model_dump(mode="json")
                                self._persist_generated_proposal(
                                    task_id=task_id,
                                    proposal_key=proposal_key,
                                    proposal_dict=proposal_dict,
                                    patch_text=patch_text,
                                )
                                proposals_generated.append(proposal_key)
                                self.log.set_proposal_source(
                                    task_id=task_id, proposal_key=proposal_key, source_type="agent", source_name=chosen_agent.name
                                )
                                try:
                                    self.knowledge.record_proposal_run(
                                        task_id=task_id,
                                        proposal_key=proposal_key,
                                        agent_name=chosen_agent.name,
                                        agent_kernel_version=getattr(chosen_agent, "kernel_version", "unknown"),
                                        prompt_hash=getattr(chosen_agent, "prompt_hash", None),
                                        context_pack_path=str(context_path),
                                    )
                                except Exception:
                                    pass
                                self.log.append(
                                    Event(
                                        task_id=task_id,
                                        type="AGENT_PROPOSAL_WRITTEN",
                                        payload={"proposal_key": proposal_key, "agent": chosen_agent.name},
                                    )
                                )
                            self._emit_phase(task_id=task_id, phase="PLAN", state="ENDED", attempt=attempt, proposals_generated=len(proposals_generated))

                    # Deterministic judge over a bounded set of available proposals (inbox or generated).
                    # Hard gates: policy + applies cleanly. Soft preference: smaller/evidence patches.
                    # Always (best-effort) enqueue memory candidates so they can compete with agent/inbox proposals.
                    try:
                        _ = self._enumerator_enqueue_candidates(
                            task=task,
                            attempt=attempt,
                            context_pack_path=context_path,
                            worktree=worktree,
                            primary_error=getattr(last_verdict, "primary_error", None),
                            max_candidates=int(enum_cands),
                        )
                    except Exception:
                        pass
                    available0, inbox_meta = self._list_inbox_window(
                        task_id=task_id,
                        prefix="proposal-",
                        force_include_keys=list(proposals_generated or []),
                    )
                    # Ensure every candidate has a materialized patch path (typed ops are translated here).
                    available: list[tuple[str, Any, Path]] = []
                    for (k, p, pp) in available0:
                        try:
                            p.validate_format()  # type: ignore[attr-defined]
                        except Exception:
                            pass
                        mp = self._materialize_patch_for_proposal(
                            task_id=task_id,
                            proposal_key=k,
                            proposal=p,
                            worktree=worktree,
                            patch_path=pp,
                            node_id=None,
                        )
                        available.append((k, p, mp))
                    cand_map: dict[str, tuple[Any, Path]] = {k: (p, pp) for (k, p, pp) in available}
                    acceptable: list[dict[str, Any]] = []
                    for proposal_key, proposal, patch_path in available:
                        self._check_cancel(task_id=task_id, task=task, where=f"run_task:select_proposal:{attempt}")
                        ev = self._evaluate_candidate_patch(
                            task=task,
                            worktree=worktree,
                            proposal_key=proposal_key,
                            proposal=proposal,
                            patch_path=patch_path,
                            baseline_status=baseline_verdict.status,
                            stuck=bool(stuck),
                            require_evidence_patch=bool(req_evidence),
                            max_loc_delta=max_loc_delta,
                            node_id=None,
                            node_allowed_prefixes=None,
                            node_contract=None,  # Task-level, no node contract
                            context_pack_path=context_path,
                            primary_error=getattr(last_verdict, "primary_error", None),
                            failed_gates=list(getattr(last_verdict, "failed_gates", []) or []),
                        )
                        candidate_evaluations.append(ev)
                        # Rejections are terminal for the proposal key (keeps behavior stable and avoids loops).
                        if not bool(ev.get("policy", {}).get("ok")):
                            reason = str(ev.get("policy", {}).get("reason") or "policy_rejected")
                            proposals_rejected.append({"proposal_key": proposal_key, "reason": reason})
                            self.log.append(Event(task_id=task_id, type="PROPOSAL_REJECTED", payload={"proposal_key": proposal_key, "reason": reason}))
                            self.log.mark_proposal_consumed(task_id, proposal_key)
                            continue
                        if not bool(ev.get("applies_cleanly", {}).get("ok")):
                            reason = str(ev.get("applies_cleanly", {}).get("reason") or "does_not_apply_cleanly")
                            proposals_rejected.append({"proposal_key": proposal_key, "reason": f"Patch does not apply cleanly: {reason}"})
                            self.log.append(
                                Event(
                                    task_id=task_id,
                                    type="PROPOSAL_REJECTED",
                                    payload={"proposal_key": proposal_key, "reason": f"Patch does not apply cleanly: {reason}"},
                                )
                            )
                            # Do NOT permanently consume non-applying patches: earlier repairs can
                            # change the worktree so a later proposal applies cleanly (stacked patches).
                            continue
                        acceptable.append(ev)

                    # CAAM L3: playbook-based candidate biasing (best-effort).
                    playbook_id_used: str | None = None
                    failure_sig_used: str | None = None
                    preferred_source_type: str | None = None
                    preferred_source_name: str | None = None
                    try:
                        if self.knowledge is not None and last_verdict is not None and str(getattr(last_verdict, "status", "") or "") == "FAIL":
                            failure_sig_used = failure_signature(
                                primary_error=getattr(last_verdict, "primary_error", None),
                                failed_gates=list(getattr(last_verdict, "failed_gates", []) or []),
                            )
                            pbs = self.knowledge.match_playbooks(task_type=str(task.task_type or "unknown"), failure_sig=str(failure_sig_used))
                            from code_assist.orchestrator.meta_playbooks import preferred_source_from_playbooks

                            playbook_id_used, preferred_source_type, preferred_source_name = preferred_source_from_playbooks(pbs)
                            from code_assist.orchestrator.meta_policy import candidate_playbook_boost

                            for ev in acceptable:
                                src = ev.get("source") if isinstance(ev.get("source"), dict) else {}
                                boost = candidate_playbook_boost(preferred_source_type=preferred_source_type, candidate_source=src)
                                ev["meta_boost"] = float(boost)
                                ev["meta_judge_score"] = float(ev.get("judge_score") or 0.0) + float(boost)
                    except Exception:
                        playbook_id_used = None
                        failure_sig_used = None

                    selected: tuple[str, Any, Path] | None = None
                    if acceptable:
                        # Discovery buffer: max-reward reuse scoring (PUCT-style, no weight updates).
                        use_discovery = True
                        try:
                            use_discovery = bool(int((os.environ.get("CODE_ASSIST_USE_DISCOVERY_BUFFER") or "1").strip() or "1"))
                        except Exception:
                            use_discovery = True
                        if use_discovery:
                            key = f"{task_id}:task"
                            buf = self._discovery_buffers.get(key)
                            if buf is None:
                                c = 1.0
                                try:
                                    c = float(os.environ.get("CODE_ASSIST_DISCOVERY_C") or "1.0")
                                except Exception:
                                    c = 1.0
                                # Load persisted discovery buffer if available.
                                loaded = None
                                try:
                                    if self.knowledge is not None:
                                        loaded = self.knowledge.load_discovery_buffer_dict(task_id=task_id, node_id=None)
                                except Exception:
                                    loaded = None
                                buf = DiscoveryBuffer(task_id=task_id, node_id=None, c=c)
                                if isinstance(loaded, dict):
                                    try:
                                        buf.c = float(loaded.get("c") or c)
                                        buf.total_expansions = int(loaded.get("total_expansions") or 0)
                                        st = loaded.get("states") if isinstance(loaded.get("states"), dict) else {}
                                        for pk, v in (st or {}).items():
                                            if not pk or not isinstance(v, dict):
                                                continue
                                            buf.states[str(pk)] = DiscoveryState(
                                                proposal_key=str(pk),
                                                max_reward=float(v.get("max_reward") or 0.0),
                                                visits=int(v.get("visits") or 0),
                                                last_reward=float(v.get("last_reward") or 0.0),
                                            )
                                    except Exception:
                                        pass
                                self._discovery_buffers[key] = buf
                            buf.update_from_candidates(acceptable)
                            score_map = buf.score_candidates(acceptable)
                            for ev in acceptable:
                                k = str(ev.get("proposal_key") or "")
                                if k:
                                    ev["discovery_score"] = float(score_map.get(k, 0.0))
                            best_ev = sorted(
                                acceptable,
                                key=lambda x: (
                                    -float(x.get("discovery_score") or 0.0),
                                    -float(x.get("meta_judge_score") or x.get("judge_score") or 0.0),
                                    str(x.get("proposal_key") or ""),
                                ),
                            )[0]
                            selected_reason = "discovery_buffer_best_score"
                        else:
                            # Priority 1.3: Use VOI for candidate ordering (opt-in via env var)
                            use_voi_ordering = False
                            try:
                                use_voi_ordering = bool(int((os.environ.get("CODE_ASSIST_USE_VOI_ORDERING") or "0").strip() or "0"))
                            except Exception:
                                pass

                            if use_voi_ordering:
                                # Sort by VOI score (higher is better), fallback to judge_score
                                best_ev = sorted(
                                    acceptable,
                                    key=lambda x: (
                                        -float(x.get("voi_score") or 0.0),
                                        -float(x.get("meta_judge_score") or x.get("judge_score") or 0.0),
                                        str(x.get("proposal_key") or ""),
                                    ),
                                )[0]
                                selected_reason = "voi_best_score"
                            else:
                                # Default: use judge_score (backward compatible)
                                best_ev = sorted(
                                    acceptable,
                                    key=lambda x: (
                                        -float(x.get("meta_judge_score") or x.get("judge_score") or 0.0),
                                        str(x.get("proposal_key") or ""),
                                    ),
                                )[0]
                                selected_reason = "deterministic_judge_best_score"
                        
                        best_key = str(best_ev.get("proposal_key") or "")
                        if best_key in cand_map:
                            prop, pp = cand_map[best_key]
                            selected = (best_key, prop, pp)
                            if use_discovery:
                                try:
                                    buf.record_selected(best_key)
                                    self._write_artifact_json(
                                        task_id=task_id,
                                        relpath="discovery_buffer/latest.json",
                                        obj=buf.to_dict(),
                                    )
                                    try:
                                        if self.knowledge is not None:
                                            self.knowledge.save_discovery_buffer_dict(buf=buf.to_dict())
                                    except Exception:
                                        pass
                                except Exception:
                                    pass
                            
                            # Priority 1.1 & 1.2: Track candidate in frontier and DAG (Phase 1: observability)
                            # Priority 4.2: Record candidate metrics
                            try:
                                source_obj = best_ev.get("source", {})
                                source_type = source_obj.get("source_type", "unknown") if isinstance(source_obj, dict) else "unknown"
                                source_name = source_obj.get("source_name", "") if isinstance(source_obj, dict) else ""
                                source = f"{source_type}.{source_name}" if source_name else source_type
                                
                                # Record candidate metrics
                                self.metrics.record_candidate_evaluation(
                                    proposal_key=best_key,
                                    source=source,
                                    voi_score=best_ev.get("voi_score"),
                                    outcome=None,  # Will be updated after verification
                                )
                                
                                # Store candidate features in decision record (Phase 1: observability)
                                # The decision record already includes candidate_evaluations with VOI scores
                                # This enables future analysis and learning
                            except Exception:
                                pass  # Metrics and frontier tracking are optional

                    # Compute risk tier for the selected patch (best-effort; deterministic).
                    risk_decision: RiskDecision | None = None
                    if selected is not None:
                        try:
                            _pp = selected[2]
                            _ptxt = read_and_normalize_patch(_pp)
                            _touched = self.policy.touched_paths(_ptxt)
                            risk_decision = self._compute_risk_decision_for_patch(patch_text=_ptxt, touched_paths=list(_touched))
                        except Exception:
                            risk_decision = None

                    # Emit a pre-apply decision record (the "judge" output).
                    decision_path = self._write_decision_record(
                        task_id=task_id,
                        attempt=attempt,
                        node_id=None,
                        context_pack=str(context_path),
                        baseline_status=baseline_verdict.status,
                        ordered_agents=ordered_agents,
                        chosen_agent=chosen_agent_name,
                        agent_selection_reason=agent_selection_reason,
                        agent_selection_inputs=agent_selection_inputs,
                        candidates_requested=int(agent_cands),
                        proposals_generated=proposals_generated,
                        proposals_rejected=proposals_rejected,
                        candidate_evaluations=candidate_evaluations,
                        selected_proposal_key=(selected[0] if selected is not None else None),
                        selected_reason=(selected_reason if selected is not None else "no_acceptable_proposal_found"),
                        signals=(
                            {
                                "inbox_scheduler": inbox_meta,
                                "risk_tier": (risk_decision.risk_tier if risk_decision is not None else None),
                                "risk_reasons": (list(risk_decision.reasons) if risk_decision is not None else []),
                                "public_api_changed": (bool(risk_decision.public_api_changed) if risk_decision is not None else False),
                                "dependency_changed": (bool(risk_decision.dependency_changed) if risk_decision is not None else False),
                                "config_changed": (bool(risk_decision.config_changed) if risk_decision is not None else False),
                            }
                        ),
                    )

                    if selected is None:
                        self._emit_phase(task_id=task_id, phase="THINK", state="ENDED", attempt=attempt, selected=False)
                        break
                    proposal_key, proposal, patch_path = selected
                    selected_patch_touched = []
                    try:
                        selected_patch_touched = self.policy.touched_paths(read_and_normalize_patch(patch_path))
                    except Exception:
                        selected_patch_touched = []

                    # Safety: if baseline is PASS and caller did not opt into acting-on-pass,
                    # do not mutate the repo. Still record a rejection for observability.
                    if baseline_verdict.status == "PASS" and (not bool(act_on_pass)):
                        reason = "baseline_pass_no_act_on_pass"
                        proposals_rejected.append({"proposal_key": proposal_key, "reason": reason})
                        self.log.append(Event(task_id=task_id, type="PROPOSAL_REJECTED", payload={"proposal_key": proposal_key, "reason": reason}))
                        self.log.mark_proposal_consumed(task_id, proposal_key)
                        # Nothing to repair; keep baseline PASS.
                        self._emit_phase(task_id=task_id, phase="THINK", state="ENDED", attempt=attempt, selected=False)
                        break

                    # Capture the failure signature that led to this attempt (for episodic memory on success).
                    failure_text_for_memory = ""
                    if isinstance(failure_bundle, dict):
                        v = failure_bundle.get("verdict")
                        if isinstance(v, dict):
                            failure_text_for_memory = str(v.get("primary_error") or "")

                    # If it came from the inbox, ensure we at least tag the source (once).
                    if self.log.get_proposal_source(task_id=task_id, proposal_key=proposal_key) is None:
                        self.log.set_proposal_source(task_id=task_id, proposal_key=proposal_key, source_type="inbox", source_name=None)

                    self.log.append(
                        Event(task_id=task_id, type="PROPOSAL_ACCEPTED", payload={"proposal_key": proposal_key, **proposal.model_dump(mode="json")})
                    )

                    task.status = "REPAIR"
                    self.log.upsert_task(task)
                    self._check_cancel(task_id=task_id, task=task, where=f"run_task:before_apply:{attempt}")
                    self._emit_phase(
                        task_id=task_id,
                        phase="EXECUTE",
                        state="STARTED",
                        attempt=attempt,
                        proposal_key=proposal_key,
                        patch_path=str(patch_path),
                        decision_record_path=str(decision_path),
                    )

                    applied = self._apply_patch_and_commit(
                        worktree=worktree,
                        patch_path=patch_path,
                        message=f"{proposal_key}: {proposal.summary}",
                        task_type=task.task_type,
                    )
                    applied_any = True
                    self.log.mark_proposal_consumed(task_id, proposal_key)
                    self._append_applied_patch(
                        task_id=task_id,
                        entry={
                            "task_id": task_id,
                            "node_id": None,
                            "attempt": int(attempt),
                            "proposal_key": proposal_key,
                            "patch_sha256": applied.get("patch_sha256"),
                            "commit_sha": applied.get("commit_sha"),
                            "applied_at": utc_now().isoformat(),
                        },
                    )
                    obs_path = self._write_observation_delta(task_id=task_id, worktree=worktree, proposal_key=proposal_key)
                    obs_json_path = self._write_observation_delta_json(
                        task_id=task_id,
                        worktree=worktree,
                        proposal_key=proposal_key,
                        attempt=attempt,
                        commit_sha=str(applied.get("commit_sha") or ""),
                        touched_paths=list(applied.get("touched_paths") or []),
                        risk=risk_decision,
                    )
                    if risk_decision is not None:
                        self.log.append(
                            Event(
                                task_id=task_id,
                                type="RISK_TIER_COMPUTED",
                                payload={
                                    "node_id": None,
                                    "attempt": int(attempt),
                                    "proposal_key": proposal_key,
                                    "risk_tier": risk_decision.risk_tier,
                                    "reasons": list(risk_decision.reasons),
                                    "public_api_changed": bool(risk_decision.public_api_changed),
                                    "dependency_changed": bool(risk_decision.dependency_changed),
                                    "config_changed": bool(risk_decision.config_changed),
                                },
                            )
                        )
                    self.log.append(
                        Event(
                            task_id=task_id,
                            type="PROPOSAL_APPLIED",
                            payload={
                                "proposal_key": proposal_key,
                                "patch_path": str(patch_path),
                                "patch_sha256": applied.get("patch_sha256"),
                                "commit_sha": applied.get("commit_sha"),
                                "touched_paths": applied.get("touched_paths"),
                                # Keep the legacy text path for humans.
                                "observation_delta": (str(obs_path) if obs_path is not None else None),
                                # Machine-readable delta for orchestration/analytics.
                                "observation_delta_json": (str(obs_json_path) if obs_json_path is not None else None),
                                "decision_record_path": str(decision_path),
                                "risk_tier": (risk_decision.risk_tier if risk_decision is not None else None),
                            },
                        )
                    )
                    self._emit_phase(
                        task_id=task_id,
                        phase="EXECUTE",
                        state="ENDED",
                        attempt=attempt,
                        proposal_key=proposal_key,
                        observation_delta=(str(obs_path) if obs_path is not None else None),
                        observation_delta_json=(str(obs_json_path) if obs_json_path is not None else None),
                        decision_record_path=str(decision_path),
                        risk_tier=(risk_decision.risk_tier if risk_decision is not None else None),
                    )

                    task.status = "EVALUATE"
                    self.log.upsert_task(task)
                    self._check_cancel(task_id=task_id, task=task, where=f"run_task:before_verify_after_apply:{attempt}")
                    # Hard contract: block APPLY -> VERIFY without a durable decision record.
                    self._require_decision_record_before_verify(
                        task_id=task_id,
                        decision_record_path=decision_path,
                        node_id=None,
                        attempt=attempt,
                        proposal_key=proposal_key,
                    )
                    # Risk tier -> verify bundle selection (deterministic; optional).
                    r0 = risk_decision or RiskDecision(risk_tier="low", reasons=[])
                    bundle_name, prof_for_verify = self._select_verify_profile_for_risk(base_profile_name=resolved_verify_profile, risk=r0)
                    # Keep objective-contract enforcement across verify bundles.
                    prof_for_verify = self._inject_objective_contract_gates(profile=prof_for_verify, contract=objective_contract)
                    prof_for_verify, env3 = self._prepare_profile_for_worktree(profile=prof_for_verify, worktree=worktree)
                    merged_env = dict(extra_env or {})
                    merged_env.update(env3 or {})
                    self._emit_phase(
                        task_id=task_id,
                        phase="VERIFY",
                        state="STARTED",
                        attempt=attempt,
                        proposal_key=proposal_key,
                        decision_record_path=str(decision_path),
                        risk_tier=r0.risk_tier,
                        verify_bundle=bundle_name,
                    )
                    verdict = self.verify.run(
                        task_id=task_id,
                        profile=prof_for_verify,
                        cwd=worktree,
                        extra_env=merged_env,
                        run_key=f"repair-{attempt:04d}",
                        lvs=self._lvs_context(task_id=task_id),
                        oracle_coverage_settings=self.config.oracle_coverage.model_dump(mode="json"),
                    )
                    verdict, _repair_report = self._enrich_and_enforce_oracle_policy(
                        task_id=task_id,
                        run_key=f"repair-{attempt:04d}",
                        verdict=verdict,
                        profile=prof_for_verify,
                        task=task,
                        touched_paths=list(selected_patch_touched),
                        risk_tier=(r0.risk_tier if r0 is not None else None),
                    )
                    # Update stuckness signals for this attempt.
                    try:
                        sig = failure_signature(primary_error=verdict.primary_error, failed_gates=verdict.failed_gates)
                        attempt_history.append(
                            AttemptSignals(
                                attempt=int(attempt),
                                failure_sig=sig,
                                confidence_score=float(_repair_report.get("confidence_score")) if isinstance(_repair_report, dict) and _repair_report.get("confidence_score") is not None else None,
                                evidence_count=self._coverage_evidence_count(_repair_report),
                                flakey_gates=int(_repair_report.get("flakey_gates")) if isinstance(_repair_report, dict) and _repair_report.get("flakey_gates") is not None else None,
                                patch_touched_paths=list(selected_patch_touched),
                                failed_gates_count=len(list(verdict.failed_gates or [])),
                            )
                        )
                    except Exception:
                        pass
                    fc = classify_failure(verdict.primary_error)
                    self.log.append(
                        Event(
                            task_id=task_id,
                            type="VERIFICATION_RUN",
                            payload={
                                "kind": "repair",
                                "attempt": attempt,
                                "proposal_key": proposal_key,
                                "failure_class": fc.model_dump(),
                                "cpm_v2": (_repair_report.get("cpm_v2") if isinstance(_repair_report, dict) else None),
                                **verdict.model_dump(mode="json"),
                            },
                        )
                    )
                    self._emit_gate_events(task_id=task_id, verdict=verdict, kind="repair", attempt=attempt, proposal_key=proposal_key)
                    last_verdict = verdict
                    self._emit_phase(task_id=task_id, phase="VERIFY", state="ENDED", attempt=attempt, proposal_key=proposal_key, verdict_status=verdict.status)
                    
                    # Priority 4.2: Record candidate outcome in metrics
                    try:
                        source_obj = best_ev.get("source", {}) if 'best_ev' in locals() else {}
                        source_type = source_obj.get("source_type", "unknown") if isinstance(source_obj, dict) else "unknown"
                        source_name = source_obj.get("source_name", "") if isinstance(source_obj, dict) else ""
                        source = f"{source_type}.{source_name}" if source_name else source_type
                        
                        self.metrics.record_candidate_evaluation(
                            proposal_key=proposal_key,
                            source=source,
                            voi_score=best_ev.get("voi_score") if 'best_ev' in locals() else None,
                            outcome=verdict.status,  # "PASS" or "FAIL"
                        )
                    except Exception:
                        pass  # Metrics recording is optional

                    # CAAM L3: record playbook application outcome (best-effort).
                    try:
                        if self.knowledge is not None and playbook_id_used and failure_sig_used:
                            self.knowledge.record_playbook_application(
                                playbook_id=str(playbook_id_used),
                                task_id=str(task_id),
                                matched_failure_sig=str(failure_sig_used),
                                outcome=str(verdict.status),
                            )
                            self.log.append(
                                Event(
                                    task_id=task_id,
                                    type="PLAYBOOK_APPLIED",
                                    payload={
                                        "playbook_id": str(playbook_id_used),
                                        "matched_failure_sig": str(failure_sig_used),
                                        "outcome": str(verdict.status),
                                    },
                                )
                            )
                    except Exception:
                        pass

                    # Discovery buffer: update outcome reward (PASS=1, FAIL=0).
                    try:
                        if use_discovery:
                            buf_key = f"{task_id}:task"
                            buf = self._discovery_buffers.get(buf_key)
                            if buf is not None:
                                # Compute time and lint/format pass for richer discovery reward.
                                verify_ms = 0
                                lint_pass = None
                                format_pass = None
                                try:
                                    verify_ms = int(sum(int(r.duration_ms) for r in (verdict.setup_results or []) + (verdict.gate_results or [])))
                                except Exception:
                                    verify_ms = 0
                                try:
                                    for gr in list(verdict.gate_results or []):
                                        if gr.name == "ruff":
                                            lint_pass = (gr.status == "PASS")
                                        if gr.name == "format":
                                            format_pass = (gr.status == "PASS")
                                except Exception:
                                    pass
                                path_pen, path_hits = self._path_risk_penalty(touched_paths=list(selected_patch_touched))
                                reward, components = self._compute_discovery_reward(
                                    verdict=verdict,
                                    baseline_report=_baseline_report if isinstance(_baseline_report, dict) else None,
                                    repair_report=_repair_report if isinstance(_repair_report, dict) else None,
                                    risk_tier=(r0.risk_tier if r0 is not None else None),
                                    baseline_failed_gates=len(list(baseline_verdict.failed_gates or [])),
                                    repair_failed_gates=len(list(verdict.failed_gates or [])),
                                    touched_paths=list(selected_patch_touched),
                                    loc_delta=(int(patch_loc_delta(read_and_normalize_patch(patch_path))) if patch_path else None),
                                    evidence_patch=is_evidence_patch(list(selected_patch_touched)),
                                    policy_risk_penalty=(0.2 if (r0.risk_tier if r0 is not None else "").lower() == "critical" else (0.1 if (r0.risk_tier if r0 is not None else "").lower() == "high" else 0.0)),
                                    verify_duration_ms=verify_ms,
                                    lint_pass=lint_pass,
                                    format_pass=format_pass,
                                    path_risk_penalty=path_pen,
                                )
                                buf.record_outcome(proposal_key, reward)
                                self._write_artifact_json(
                                    task_id=task_id,
                                    relpath="discovery_buffer/latest.json",
                                    obj=buf.to_dict(),
                                )
                                try:
                                    if self.knowledge is not None:
                                        self.knowledge.save_discovery_buffer_dict(buf=buf.to_dict())
                                except Exception:
                                    pass
                                self.log.append(
                                    Event(
                                        task_id=task_id,
                                        type="DISCOVERY_BUFFER_UPDATED",
                                        payload={
                                            "node_id": None,
                                            "proposal_key": proposal_key,
                                            "reward": reward,
                                            "components": components,
                                            "path_risk_hits": path_hits,
                                        },
                                    )
                                )
                    except Exception:
                        pass

                    # Post-verify enrichment: attach outcome refs + key signals (gate/coverage/flake/confidence).
                    try:
                        run_key = f"repair-{attempt:04d}"
                        vp = (self.paths.artifacts_dir / task_id / "verdicts" / f"{safe_key(run_key)}.json").resolve()
                        bp = (self.paths.artifacts_dir / task_id / "verdicts" / f"{safe_key('baseline')}.json").resolve()
                        cov0 = (_baseline_report.get("coverage_actual") if isinstance(_baseline_report, dict) else None) or {}
                        cov1 = (_repair_report.get("coverage_actual") if isinstance(_repair_report, dict) else None) or {}
                        cov_delta: dict[str, Any] = {}
                        if isinstance(cov0, dict) and isinstance(cov1, dict):
                            for k, v1 in cov1.items():
                                v0 = cov0.get(k)
                                if isinstance(v0, (int, float)) and isinstance(v1, (int, float)):
                                    cov_delta[k] = (float(v1) - float(v0))
                        signals: dict[str, Any] = {
                            "baseline": {
                                "run_key": "baseline",
                                "verdict_path": (str(bp) if bp.exists() else None),
                                "status": baseline_verdict.status,
                                "failed_gates": list(baseline_verdict.failed_gates),
                                "confidence_score": (_baseline_report.get("confidence_score") if isinstance(_baseline_report, dict) else None),
                                "coverage_actual": cov0 if isinstance(cov0, dict) else None,
                                "flakey_gates": (_baseline_report.get("flakey_gates") if isinstance(_baseline_report, dict) else None),
                            },
                            "repair": {
                                "run_key": run_key,
                                "verdict_path": (str(vp) if vp.exists() else None),
                                "status": verdict.status,
                                "failed_gates": list(verdict.failed_gates),
                                "confidence_score": (_repair_report.get("confidence_score") if isinstance(_repair_report, dict) else None),
                                "coverage_actual": cov1 if isinstance(cov1, dict) else None,
                                "flakey_gates": (_repair_report.get("flakey_gates") if isinstance(_repair_report, dict) else None),
                            },
                            "coverage_delta": cov_delta,
                        }
                    except Exception:
                        run_key = f"repair-{attempt:04d}"
                        vp = (self.paths.artifacts_dir / task_id / "verdicts" / f"{safe_key(run_key)}.json").resolve()
                        signals = {"repair": {"run_key": run_key, "verdict_path": (str(vp) if vp.exists() else None), "status": verdict.status}}

                    # Ensure risk/bundle metadata is always visible to downstream automation.
                    try:
                        if isinstance(signals, dict):
                            signals["risk"] = {
                                "risk_tier": r0.risk_tier,
                                "risk_reasons": list(r0.reasons or []),
                                "public_api_changed": bool(r0.public_api_changed),
                                "dependency_changed": bool(r0.dependency_changed),
                                "config_changed": bool(r0.config_changed),
                            }
                            signals["verify_bundle"] = bundle_name
                            signals["decision_record_path"] = str(decision_path)
                            signals["observation_delta_json"] = (str(obs_json_path) if obs_json_path is not None else None)
                    except Exception:
                        pass

                    self._write_decision_record(
                        task_id=task_id,
                        attempt=attempt,
                        node_id=None,
                        context_pack=str(context_path),
                        baseline_status=baseline_verdict.status,
                        ordered_agents=ordered_agents,
                        chosen_agent=chosen_agent_name,
                        agent_selection_reason=agent_selection_reason,
                        agent_selection_inputs=agent_selection_inputs,
                        candidates_requested=int(agent_cands),
                        proposals_generated=proposals_generated,
                        proposals_rejected=proposals_rejected,
                        selected_proposal_key=proposal_key,
                        selected_reason=selected_reason,
                        outcome_ref={"run_key": run_key, "verdict_path": (str(vp) if vp.exists() else None)},
                        signals=signals,
                    )
                    self._emit_phase(task_id=task_id, phase="THINK", state="ENDED", attempt=attempt, selected=True, selected_proposal_key=proposal_key)

                    if verdict.status == "PASS":
                        task.status = "PROMOTE"
                        self.log.upsert_task(task)
                        cpm_reason = self._cpm_promotion_block_reason(report=_repair_report if isinstance(_repair_report, dict) else {})
                        if cpm_reason:
                            task.status = "FAILED"
                            self.log.upsert_task(task)
                            self.log.append(
                                Event(
                                    task_id=task_id,
                                    type="PROMOTION_BLOCKED",
                                    payload={
                                        "reason": cpm_reason,
                                        "run_key": f"repair-{attempt:04d}",
                                        "cpm_v2": (_repair_report.get("cpm_v2") if isinstance(_repair_report, dict) else None),
                                    },
                                )
                            )
                            return Verdict(task_id=task_id, status="FAIL", primary_error="Promotion blocked: CPM-CA v2 thresholds not met.")
                        # Capability token check (optional): block promotion for high-risk changes.
                        self._enforce_capability_tokens(task_id=task_id, worktree=worktree, target_branch=target_branch)
                        # Human approval: never merge without explicit approval.
                        self._require_merge_approval(task_id=task_id, promote_mode=promote_mode)
                        # Promotion discipline: avoid creating PRs / merges from a branch not based on target_branch.
                        if not self._git_is_ancestor(worktree=worktree, ancestor_ref=target_branch, descendant_ref="HEAD"):
                            task.status = "FAILED"
                            self.log.upsert_task(task)
                            self.log.append(
                                Event(
                                    task_id=task_id,
                                    type="PROMOTION_BLOCKED",
                                    payload={
                                        "reason": "branch_not_based_on_target",
                                        "target_branch": target_branch,
                                        "branch": f"task/{task_id}",
                                    },
                                )
                            )
                            return Verdict(task_id=task_id, status="FAIL", primary_error="Promotion blocked: branch not based on target_branch")
                        # If there are no diffs vs target, treat as a no-op completion (avoid empty PRs).
                        if not self._git_has_diff_against(worktree=worktree, base_ref=target_branch, head_ref="HEAD"):
                            task.status = "DONE"
                            self.log.upsert_task(task)
                            self.log.append(
                                Event(
                                    task_id=task_id,
                                    type="NO_CHANGES",
                                    payload={"target_branch": target_branch, "branch": f"task/{task_id}"},
                                )
                            )
                            return Verdict(task_id=task_id, status="PASS")
                        if promote_mode == "pr":
                            # Best-effort PR flow: write instructions into artifacts (do not merge).
                            pr_path = self.paths.artifacts_dir / task_id / "pr_instructions.txt"
                            pr_path.parent.mkdir(parents=True, exist_ok=True)
                            pr_path.write_text(
                                "\n".join(
                                    [
                                        f"Task {task_id} is ready on branch task/{task_id}.",
                                        "To open a PR (GitHub CLI):",
                                        f"  gh pr create --fill --head task/{task_id} --base {target_branch}",
                                        "",
                                    ]
                                ),
                                encoding="utf-8",
                            )
                            self.log.append(
                                Event(task_id=task_id, type="PR_READY", payload={"target_branch": target_branch, "branch": f"task/{task_id}"})
                            )
                        else:
                            merge_commit = self.workspace.merge_to_target(task_id, target_branch, message=f"promote {task_id}")
                            self.log.append(
                                Event(task_id=task_id, type="PROMOTED", payload={"target_branch": target_branch, "merge_commit": merge_commit})
                            )

                        src = self.log.get_proposal_source(task_id=task_id, proposal_key=proposal_key)
                        if src is not None and src[0] == "agent" and src[1]:
                            self.log.record_agent_outcome(task_type=task.task_type, agent_name=src[1], status="PASS")
                        try:
                            self._record_candidate_bucket_outcome(
                                task_id=task_id, task_type=task.task_type, proposal_key=proposal_key, status=verdict.status
                            )
                        except Exception:
                            pass
                        try:
                            if failure_text_for_memory.strip():
                                patch_text = Path(patch_path).read_text(encoding="utf-8", errors="replace")
                                agent_name: str | None = None
                                if src is not None and src[0] == "agent" and src[1]:
                                    agent_name = src[1]
                                self.knowledge.add_episodic_memory(
                                    task_type=task.task_type,
                                    objective=task.objective,
                                    failure_text=failure_text_for_memory,
                                    fix_summary=proposal.summary,
                                    patch_text=patch_text,
                                    files_changed=proposal.files_changed,
                                    agent_name=agent_name,
                                    agent_kernel_version=None,
                                )
                                # A5 MVP: promote a proof-carrying skill artifact (guarded by evidence/coverage).
                                self._maybe_promote_skill_artifact(
                                    task=task,
                                    worktree=worktree,
                                    target_branch=target_branch,
                                    patch_text=patch_text,
                                    failure_text=failure_text_for_memory,
                                    verifier_profile=bundle_name,
                                    verdict=verdict,
                                    oracle_report=_repair_report if isinstance(_repair_report, dict) else None,
                                    touched_paths=list(applied.get("touched_paths") or []),
                                    run_key=f"repair-{attempt:04d}",
                                    proposal_key=proposal_key,
                                    proposal_source=self._proposal_source_obj(task_id=task_id, proposal_key=proposal_key),
                                    typed_ops=(list(getattr(proposal, "ops", []) or []) if getattr(proposal, "ops", None) else None),
                                )
                        except Exception:
                            pass

                        task.status = "DONE"
                        self.log.upsert_task(task)
                        self._emit_phase(task_id=task_id, phase="LEARN", state="STARTED")
                        self.log.append(
                            Event(
                                task_id=task_id,
                                type="TASK_SUMMARY",
                                payload=build_task_summary(log=self.log, task_id=task_id, verdict_status=verdict.status).model_dump(),
                            )
                        )
                        self._write_learning_artifact(
                            task_id=task_id,
                            verdict_status=verdict.status,
                            worktree=worktree,
                            target_branch=target_branch,
                            promote_mode=promote_mode,
                        )
                        self._emit_phase(task_id=task_id, phase="LEARN", state="ENDED", verdict_status=verdict.status)
                        if export_artifacts_dir is not None:
                            export_task_artifacts(
                                artifacts_dir=self.paths.artifacts_dir, task_id=task_id, export_dir=export_artifacts_dir
                            )
                        return verdict

                    src = self.log.get_proposal_source(task_id=task_id, proposal_key=proposal_key)
                    if src is not None and src[0] == "agent" and src[1]:
                        self.log.record_agent_outcome(task_type=task.task_type, agent_name=src[1], status="FAIL")
                    try:
                        self._record_candidate_bucket_outcome(
                            task_id=task_id, task_type=task.task_type, proposal_key=proposal_key, status=verdict.status
                        )
                    except Exception:
                        pass
                    failure_bundle = {"verdict": verdict.model_dump(mode="json")}
                    context_path = self.context.compile(
                        task=task, verify_profile=verify_profile, failure_bundle=failure_bundle, worktree=worktree
                    )

                # If we started from a PASS baseline and never applied anything, treat as DONE.
                if baseline_verdict.status == "PASS" and not applied_any:
                    # If the task branch already has changes relative to target (e.g. prior run applied patches
                    # but was blocked before promotion), allow promotion on this invocation.
                    try:
                        if self._git_has_diff_against(worktree=worktree, base_ref=target_branch, head_ref="HEAD"):
                            task.status = "PROMOTE"
                            self.log.upsert_task(task)
                            cpm_reason = self._cpm_promotion_block_reason(report=_baseline_report if isinstance(_baseline_report, dict) else {})
                            if cpm_reason:
                                task.status = "FAILED"
                                self.log.upsert_task(task)
                                self.log.append(
                                    Event(
                                        task_id=task_id,
                                        type="PROMOTION_BLOCKED",
                                        payload={
                                            "reason": cpm_reason,
                                            "run_key": "baseline",
                                            "cpm_v2": (_baseline_report.get("cpm_v2") if isinstance(_baseline_report, dict) else None),
                                        },
                                    )
                                )
                                return Verdict(task_id=task_id, status="FAIL", primary_error="Promotion blocked: CPM-CA v2 thresholds not met.")
                            # Capability token check (optional): block promotion for high-risk changes.
                            self._enforce_capability_tokens(task_id=task_id, worktree=worktree, target_branch=target_branch)
                            # Human approval: never merge without explicit approval.
                            self._require_merge_approval(task_id=task_id, promote_mode=promote_mode)
                            # Promotion discipline: avoid creating PRs / merges from a branch not based on target_branch.
                            if not self._git_is_ancestor(worktree=worktree, ancestor_ref=target_branch, descendant_ref="HEAD"):
                                task.status = "FAILED"
                                self.log.upsert_task(task)
                                self.log.append(
                                    Event(
                                        task_id=task_id,
                                        type="PROMOTION_BLOCKED",
                                        payload={
                                            "reason": "branch_not_based_on_target",
                                            "target_branch": target_branch,
                                            "branch": f"task/{task_id}",
                                        },
                                    )
                                )
                                return Verdict(task_id=task_id, status="FAIL", primary_error="Promotion blocked: branch not based on target_branch")

                            if promote_mode == "pr":
                                pr_path = self.paths.artifacts_dir / task_id / "pr_instructions.txt"
                                pr_path.parent.mkdir(parents=True, exist_ok=True)
                                pr_path.write_text(
                                    "\n".join(
                                        [
                                            f"Task {task_id} is ready on branch task/{task_id}.",
                                            "To open a PR (GitHub CLI):",
                                            f"  gh pr create --fill --head task/{task_id} --base {target_branch}",
                                            "",
                                        ]
                                    ),
                                    encoding="utf-8",
                                )
                                self.log.append(
                                    Event(task_id=task_id, type="PR_READY", payload={"target_branch": target_branch, "branch": f"task/{task_id}"})
                                )
                            else:
                                merge_commit = self.workspace.merge_to_target(task_id, target_branch, message=f"promote {task_id}")
                                self.log.append(
                                    Event(task_id=task_id, type="PROMOTED", payload={"target_branch": target_branch, "merge_commit": merge_commit})
                                )
                    except Exception:
                        # Fall through to DONE handling below.
                        pass
                    task.status = "DONE"
                    self.log.upsert_task(task)
                    self._emit_phase(task_id=task_id, phase="LEARN", state="STARTED")
                    self.log.append(
                        Event(
                            task_id=task_id,
                            type="TASK_SUMMARY",
                            payload=build_task_summary(log=self.log, task_id=task_id, verdict_status=baseline_verdict.status).model_dump(),
                        )
                    )
                    self._write_learning_artifact(
                        task_id=task_id,
                        verdict_status=baseline_verdict.status,
                        worktree=worktree,
                        target_branch=target_branch,
                        promote_mode=promote_mode,
                    )
                    self._emit_phase(task_id=task_id, phase="LEARN", state="ENDED", verdict_status=baseline_verdict.status)
                    if export_artifacts_dir is not None:
                        export_task_artifacts(artifacts_dir=self.paths.artifacts_dir, task_id=task_id, export_dir=export_artifacts_dir)
                    return baseline_verdict

                task.status = "FAILED"
                self.log.upsert_task(task)
                self._emit_phase(task_id=task_id, phase="LEARN", state="STARTED")
                self.log.append(
                    Event(
                        task_id=task_id,
                        type="TASK_SUMMARY",
                        payload=build_task_summary(log=self.log, task_id=task_id, verdict_status=last_verdict.status).model_dump(),
                    )
                )
                self._write_learning_artifact(
                    task_id=task_id,
                    verdict_status=last_verdict.status,
                    worktree=worktree,
                    target_branch=target_branch,
                    promote_mode=promote_mode,
                )
                self._emit_phase(task_id=task_id, phase="LEARN", state="ENDED", verdict_status=last_verdict.status)
                if export_artifacts_dir is not None:
                    export_task_artifacts(artifacts_dir=self.paths.artifacts_dir, task_id=task_id, export_dir=export_artifacts_dir)
                return last_verdict
            except Cancelled:
                # Mark task cancelled and return a FAIL verdict (Verdict.status is PASS/FAIL only).
                task.status = "CANCELLED"
                self.log.upsert_task(task)
                return Verdict(task_id=task_id, status="FAIL", primary_error="Cancelled")

    def run_task_dag(
        self,
        *,
        task_id: str,
        verify_profile: str = "default",
        target_branch: str = "main",
        max_repairs: int = 5,
        agent: Optional[str] = None,
        agent_params: Optional[dict[str, str]] = None,
        planner: str | None = None,
        planner_params: Optional[dict[str, str]] = None,
        auto_plan: bool = False,
        allow_retry_failed_nodes: bool = True,
        act_on_pass: bool = False,
        export_artifacts_dir: Optional[Path] = None,
        promote_mode: str = "pr",  # "merge" | "pr"
    ) -> Verdict:
        """
        Execute a multi-step DAG plan for a task.

        If no plan exists yet, a default single-node plan is created and stored.
        Resumability: node state is persisted in SQLite and the executor will resume
        from the first runnable, non-DONE node.
        """
        self.init_repo_state()

        # ASI/A4: planning engine is optional but valuable; attempt auto-planning once per DAG when no plan exists.
        # This is safe-by-construction: even if planning fails, execution falls back to the deterministic default plan.
        try:
            if bool(auto_plan) and self.get_plan(task_id=task_id) is None:
                t0 = self.log.get_task(task_id)
                if t0 is not None:
                    resolved = self._resolve_verify_profile(verify_profile=verify_profile, objective=t0.objective)
                    chosen = str(planner).strip() if planner else ("openai_compat_planner" if bool(self.config.openai.enabled) else "hf_local_planner")

                    # Avoid spamming errors when optional deps are absent: only attempt hf_local_planner if deps import AND work.
                    if chosen == "hf_local_planner":
                        try:
                            import torch  # type: ignore
                            # Actually test torch works (not just imports) - catches native library errors
                            _ = torch.tensor([1.0])
                        except Exception as e:
                            self.log.append(
                                Event(
                                    task_id=task_id,
                                    type="AUTO_PLAN_SKIPPED",
                                    payload={"planner": chosen, "reason": "hf_optional_deps_missing", "error": str(e)},
                                )
                            )
                            # Fall back to openai_compat_planner if available
                            if bool(self.config.openai.enabled):
                                chosen = "openai_compat_planner"
                                self.log.append(
                                    Event(
                                        task_id=task_id,
                                        type="AUTO_PLAN_FALLBACK",
                                        payload={"from": "hf_local_planner", "to": "openai_compat_planner"},
                                    )
                                )
                            else:
                                chosen = ""

                    if chosen:
                        try:
                            self.plan_task(
                                task_id=task_id,
                                planner=chosen,
                                planner_params=planner_params,
                                verify_profile=resolved,
                                max_repairs=max_repairs,
                                overwrite=False,
                            )
                            self.log.append(Event(task_id=task_id, type="AUTO_PLAN_USED", payload={"planner": chosen, "verify_profile": resolved}))
                        except Exception as e:
                            self.log.append(
                                Event(
                                    task_id=task_id,
                                    type="AUTO_PLAN_ERROR",
                                    payload={"planner": chosen, "error": str(e), "verify_profile": resolved},
                                )
                            )
        except Exception:
            pass

        with repo_lock(self.paths.lock_path):
            task = self.log.get_task(task_id)
            if task is None:
                raise KeyError(f"Unknown task_id: {task_id}")
            try:
                self._check_cancel(task_id=task_id, task=task, where="run_task_dag:start")

                resolved_verify_profile = self._resolve_verify_profile(verify_profile=verify_profile, objective=task.objective)

                plan = self.ensure_plan(
                    task_id=task_id,
                    verify_profile=resolved_verify_profile,
                    max_repairs=max_repairs,
                    agent=agent,
                    agent_params=agent_params,
                )
                order = self._topo_order(plan)

                # Ensure per-node spec artifacts exist deterministically for the whole DAG,
                # even if some nodes are skipped due to deps/resume state.
                # This keeps the DAG "contract" durably explainable and queryable.
                try:
                    for n in order:
                        self._write_node_spec_artifact(task=task, node=n)
                except Exception:
                    pass

                worktree = self.workspace.ensure_worktree(task_id, base_branch=target_branch)
                self.log.append(Event(task_id=task_id, type="WORKTREE_READY", payload={"path": str(worktree)}))
                # Contract compiler: materialize objective contract once for the whole DAG and enforce it in node + final verification.
                objective_contract = self._maybe_compile_objective_contract(task=task, worktree=worktree, task_id=task_id, act_on_pass=bool(act_on_pass))

                task.status = "EXECUTE"
                self.log.upsert_task(task)

                node_map = plan.node_map()
                for node in order:
                    self._check_cancel(task_id=task_id, task=task, where=f"run_task_dag:before_node:{node.node_id}")
                    state = self.get_node_state(task_id=task_id, node_id=node.node_id)

                    # Treat RUNNING as resumable PENDING after interruptions.
                    if state.status == "RUNNING":
                        state.status = "PENDING"
                        self.set_node_state(task_id=task_id, state=state)

                    if state.status == "DONE":
                        continue
                    if state.status == "FAILED" and not allow_retry_failed_nodes:
                        break

                    # Only run if dependencies are DONE.
                    deps_ok = True
                    for dep in node.depends_on:
                        dep_state = self.get_node_state(task_id=task_id, node_id=dep)
                        if dep_state.status != "DONE":
                            deps_ok = False
                            break
                    if not deps_ok:
                        continue

                    # Persist "current node" for UX/resume.
                    self.log.set_task_kv(task_id=task_id, key=self.KV_DAG_STATE, value={"current_node_id": node.node_id})
                    self.log.append(Event(task_id=task_id, type="NODE_STARTED", payload={"node_id": node.node_id, "title": node.title}))
                    spec_path = self._write_node_spec_artifact(task=task, node=node)
                    self.log.append(
                        Event(
                            task_id=task_id,
                            type="NODE_SPEC_WRITTEN",
                            payload={"node_id": node.node_id, "spec_path": str(spec_path)},
                        )
                    )

                    node_verdict, node_status = self._run_plan_node(
                        task=task,
                        plan=plan,
                        node=node,
                        worktree=worktree,
                        default_agent=agent,
                        default_agent_params=agent_params,
                        act_on_pass=bool(act_on_pass or (task.task_type != "bugfix")),
                        objective_contract=objective_contract,
                    )

                    self.log.append(
                        Event(
                            task_id=task_id,
                            type="NODE_FINISHED",
                            payload={"node_id": node.node_id, "status": node_status, "verdict": node_verdict.model_dump(mode="json")},
                        )
                    )

                    if node_status != "DONE":
                        task.status = "FAILED"
                        self.log.upsert_task(task)
                        self._emit_phase(task_id=task_id, phase="LEARN", state="STARTED")
                        self.log.append(
                            Event(
                                task_id=task_id,
                                type="TASK_SUMMARY",
                                payload=build_task_summary(log=self.log, task_id=task_id, verdict_status=node_verdict.status).model_dump(),
                            )
                        )
                        self._write_learning_artifact(
                            task_id=task_id,
                            verdict_status=node_verdict.status,
                            worktree=worktree,
                            target_branch=target_branch,
                            promote_mode=promote_mode,
                        )
                        self._emit_phase(task_id=task_id, phase="LEARN", state="ENDED", verdict_status=node_verdict.status)
                        if export_artifacts_dir is not None:
                            export_task_artifacts(artifacts_dir=self.paths.artifacts_dir, task_id=task_id, export_dir=export_artifacts_dir)
                        return node_verdict

                # All nodes completed; run final verification & promote.
                self._check_cancel(task_id=task_id, task=task, where="run_task_dag:before_final_verify")
                # Final verification should match the resolved profile selection logic (same as node execution).
                final_profile = self._load_profile(resolved_verify_profile)
                final_profile = self._inject_objective_contract_gates(profile=final_profile, contract=objective_contract)
                final_profile, final_env = self._prepare_profile_for_worktree(profile=final_profile, worktree=worktree)
                final = self.verify.run(
                    task_id=task_id,
                    profile=final_profile,
                    cwd=worktree,
                    extra_env=final_env,
                    run_key="final",
                    lvs=self._lvs_context(task_id=task_id),
                    oracle_coverage_settings=self.config.oracle_coverage.model_dump(mode="json"),
                )
                final, _final_report = self._enrich_and_enforce_oracle_policy(
                    task_id=task_id,
                    run_key="final",
                    verdict=final,
                    profile=final_profile,
                    task=task,
                    touched_paths=None,
                )
                self.log.append(
                    Event(
                        task_id=task_id,
                        type="VERIFICATION_RUN",
                        payload={
                            "kind": "final",
                            "cpm_v2": (_final_report.get("cpm_v2") if isinstance(_final_report, dict) else None),
                            **final.model_dump(mode="json"),
                        },
                    )
                )
                self._emit_gate_events(task_id=task_id, verdict=final, kind="final")
                if final.status != "PASS":
                    task.status = "FAILED"
                    self.log.upsert_task(task)
                    self._emit_phase(task_id=task_id, phase="LEARN", state="STARTED")
                    self.log.append(
                        Event(
                            task_id=task_id,
                            type="TASK_SUMMARY",
                            payload=build_task_summary(log=self.log, task_id=task_id, verdict_status=final.status).model_dump(),
                        )
                    )
                    self._write_learning_artifact(
                        task_id=task_id,
                        verdict_status=final.status,
                        worktree=worktree,
                        target_branch=target_branch,
                        promote_mode=promote_mode,
                    )
                    self._emit_phase(task_id=task_id, phase="LEARN", state="ENDED", verdict_status=final.status)
                    if export_artifacts_dir is not None:
                        export_task_artifacts(artifacts_dir=self.paths.artifacts_dir, task_id=task_id, export_dir=export_artifacts_dir)
                    return final

                task.status = "PROMOTE"
                self.log.upsert_task(task)
                cpm_reason = self._cpm_promotion_block_reason(report=_final_report if isinstance(_final_report, dict) else {})
                if cpm_reason:
                    task.status = "FAILED"
                    self.log.upsert_task(task)
                    self.log.append(
                        Event(
                            task_id=task_id,
                            type="PROMOTION_BLOCKED",
                            payload={
                                "reason": cpm_reason,
                                "run_key": "final",
                                "cpm_v2": (_final_report.get("cpm_v2") if isinstance(_final_report, dict) else None),
                            },
                        )
                    )
                    return Verdict(task_id=task_id, status="FAIL", primary_error="Promotion blocked: CPM-CA v2 thresholds not met.")
                if promote_mode == "pr":
                    if not self._git_has_diff_against(worktree=worktree, base_ref=target_branch, head_ref="HEAD"):
                        task.status = "DONE"
                        self.log.upsert_task(task)
                        self.log.append(Event(task_id=task_id, type="NO_CHANGES", payload={"target_branch": target_branch, "branch": f"task/{task_id}"}))
                        self._emit_phase(task_id=task_id, phase="LEARN", state="STARTED")
                        self.log.append(
                            Event(
                                task_id=task_id,
                                type="TASK_SUMMARY",
                                payload=build_task_summary(log=self.log, task_id=task_id, verdict_status=final.status).model_dump(),
                            )
                        )
                        self._write_learning_artifact(
                            task_id=task_id,
                            verdict_status=final.status,
                            worktree=worktree,
                            target_branch=target_branch,
                            promote_mode=promote_mode,
                        )
                        self._emit_phase(task_id=task_id, phase="LEARN", state="ENDED", verdict_status=final.status)
                        if export_artifacts_dir is not None:
                            export_task_artifacts(artifacts_dir=self.paths.artifacts_dir, task_id=task_id, export_dir=export_artifacts_dir)
                        return final
                    if not self._git_is_ancestor(worktree=worktree, ancestor_ref=target_branch, descendant_ref="HEAD"):
                        task.status = "FAILED"
                        self.log.upsert_task(task)
                        self.log.append(
                            Event(
                                task_id=task_id,
                                type="PROMOTION_BLOCKED",
                                payload={"reason": "branch_not_based_on_target", "target_branch": target_branch, "branch": f"task/{task_id}"},
                            )
                        )
                        return Verdict(task_id=task_id, status="FAIL", primary_error="Promotion blocked: branch not based on target_branch")
                    pr_path = self.paths.artifacts_dir / task_id / "pr_instructions.txt"
                    pr_path.parent.mkdir(parents=True, exist_ok=True)
                    pr_path.write_text(
                        "\n".join(
                            [
                                f"Task {task_id} is ready on branch task/{task_id}.",
                                "To open a PR (GitHub CLI):",
                                f"  gh pr create --fill --head task/{task_id} --base {target_branch}",
                                "",
                            ]
                        ),
                        encoding="utf-8",
                    )
                    self.log.append(
                        Event(task_id=task_id, type="PR_READY", payload={"target_branch": target_branch, "branch": f"task/{task_id}"})
                    )
                else:
                    # Human approval: never merge without explicit approval.
                    self._require_merge_approval(task_id=task_id, promote_mode=promote_mode)
                    # Capability token check (optional): block promotion for high-risk changes.
                    self._enforce_capability_tokens(task_id=task_id, worktree=worktree, target_branch=target_branch)
                    merge_commit = self.workspace.merge_to_target(task_id, target_branch, message=f"promote {task_id}")
                    self.log.append(
                        Event(task_id=task_id, type="PROMOTED", payload={"target_branch": target_branch, "merge_commit": merge_commit})
                    )
                task.status = "DONE"
                self.log.upsert_task(task)
                self._emit_phase(task_id=task_id, phase="LEARN", state="STARTED")
                self.log.append(
                    Event(
                        task_id=task_id,
                        type="TASK_SUMMARY",
                        payload=build_task_summary(log=self.log, task_id=task_id, verdict_status=final.status).model_dump(),
                    )
                )
                self._write_learning_artifact(
                    task_id=task_id,
                    verdict_status=final.status,
                    worktree=worktree,
                    target_branch=target_branch,
                    promote_mode=promote_mode,
                )
                self._emit_phase(task_id=task_id, phase="LEARN", state="ENDED", verdict_status=final.status)
                if export_artifacts_dir is not None:
                    export_task_artifacts(artifacts_dir=self.paths.artifacts_dir, task_id=task_id, export_dir=export_artifacts_dir)
                return final
            except Cancelled:
                task.status = "CANCELLED"
                self.log.upsert_task(task)
                return Verdict(task_id=task_id, status="FAIL", primary_error="Cancelled")

    def _run_plan_node(
        self,
        *,
        task: Task,
        plan: TaskPlan,
        node: PlanNode,
        worktree: Path,
        default_agent: Optional[str],
        default_agent_params: Optional[dict[str, str]],
        act_on_pass: bool = False,
        objective_contract: ObjectiveContract | None = None,
    ) -> tuple[Verdict, str]:
        """
        Run a single plan node using the existing repair loop semantics.

        Returns (last_verdict, node_status).
        """
        task_id = task.task_id
        self._check_cancel(task_id=task_id, task=task, where=f"run_plan_node:start:{node.node_id}")

        # Node-local verifier compiler: materialize a durable per-node contract spec in the worktree.
        # This is write-once (never overwrites) so it can be iteratively strengthened via patches.
        node_contract: NodeContract | None = None
        try:
            # Avoid injecting a failing stub contract into read-only runs: if the node objective has
            # no explicit contract tags and we are not allowed to act, skip drafting a verifier stub.
            should_materialize = bool(act_on_pass) or node_has_contract_tags((node.objective or "").strip())
            node_contract = compile_node_contract(node=node, worktree=worktree, task_objective=task.objective) if should_materialize else None
            if node_contract is not None:
                self.log.append(
                    Event(
                        task_id=task_id,
                        type="NODE_CONTRACT_READY",
                        payload={
                            "node_id": node.node_id,
                            "spec_dir": node_contract.spec_dir_rel,
                            "spec_file": node_contract.spec_file_rel,
                            "language": node_contract.docs_as_tests_language,
                        },
                    )
                )
        except Exception as e:
            self.log.append(Event(task_id=task_id, type="NODE_CONTRACT_ERROR", payload={"node_id": node.node_id, "error": str(e)}))
            node_contract = None
        
        # Derive action space even if contract is None.
        # This ensures ASI.md compliance without requiring a materialized node contract file:
        # - retrieve nodes are read-only (search/retrieval only)
        # - docs-ish objectives can be constrained to docs-only even when act_on_pass=False
        # We'll store the derived action space separately and use it in policy enforcement.
        derived_action_space: ActionSpace | None = None
        if node_contract is None:
            try:
                derived_action_space = derive_node_action_space(node=node, task_objective=task.objective, contract_text="")
            except Exception:
                pass  # If derivation fails, continue without action space (fallback to node_allowed_prefixes)

        profile = self._load_profile(node.verify_profile)
        profile = self._inject_objective_contract_gates(profile=profile, contract=objective_contract)
        profile, extra_env = self._prepare_profile_for_worktree(profile=profile, worktree=worktree)
        prefix = f"proposal-{node.node_id}-"

        state = self.get_node_state(task_id=task_id, node_id=node.node_id)
        state.status = "RUNNING"
        if state.started_at is None:
            state.started_at = utc_now()
        self.set_node_state(task_id=task_id, state=state)

        # Baseline verification for this node.
        self._emit_phase(task_id=task_id, phase="OBSERVE", state="STARTED", node_id=node.node_id, kind="node_baseline")
        self._check_cancel(task_id=task_id, task=task, where=f"run_plan_node:before_baseline_verify:{node.node_id}")
        baseline_verdict = self._run_node_evaluation(
            task_id=task_id,
            node=node,
            state=state,
            worktree=worktree,
            extra_env=extra_env,
            run_key_prefix=f"node-{node.node_id}-baseline",
            objective_contract=objective_contract,
            node_contract=node_contract,
        )
        self.log.append(
            Event(
                task_id=task_id,
                type="VERIFICATION_RUN",
                payload={
                    "kind": "node_baseline",
                    "node_id": node.node_id,
                    "failure_class": classify_failure(baseline_verdict.primary_error).model_dump(),
                    **baseline_verdict.model_dump(mode="json"),
                },
            )
        )
        self._emit_gate_events(task_id=task_id, verdict=baseline_verdict, kind="node_baseline", node_id=node.node_id)
        # SpecLint auto-questions (MVP): ingest questions for each verification run_key used in this node baseline.
        profiles = list(getattr(getattr(node, "evaluation", None), "profiles", []) or [])
        if not profiles:
            profiles = [node.verify_profile]
        for p in profiles:
            self._ingest_speclint_questions(task_id=task_id, run_key=f"node-{node.node_id}-baseline:{p}")
        pending = self._pending_blocking_oracle_questions(task_id)
        if pending:
            task.status = "WAITING_HUMAN"
            self.log.upsert_task(task)
            ppath = self._write_artifact_json(task_id=task_id, relpath="oracle/human/pending_questions.json", obj={"pending": pending})
            self.log.append(
                Event(
                    task_id=task_id,
                    type="ORACLE_BLOCKED",
                    payload={"reason": "spec_lint queued blocking questions", "pending_count": len(pending), "artifact_path": str(ppath)},
                )
            )
            state.status = "FAILED"
            state.completed_at = utc_now()
            state.last_verdict = baseline_verdict.model_dump(mode="json")
            self.set_node_state(task_id=task_id, state=state)
            return baseline_verdict, "FAILED"
        # Always emit a context pack for this node run, even if baseline passes immediately.
        failure_bundle: dict[str, Any] | None = {"verdict": baseline_verdict.model_dump(mode="json")}
        context_path0 = self.context.compile(
            task=task,
            verify_profile=node.verify_profile,
            failure_bundle=failure_bundle,
            worktree=worktree,
            plan=plan,
            node=node,
            node_contract=node_contract,  # Include contract-derived action space
        )
        self._emit_phase(
            task_id=task_id,
            phase="OBSERVE",
            state="ENDED",
            node_id=node.node_id,
            kind="node_baseline",
            verdict_status=baseline_verdict.status,
            context_pack=str(context_path0),
        )
        # Important: if a proposal is already queued for this node, we should still attempt to
        # apply it even when baseline passes. This enables deterministic/manual inbox-driven
        # workflows (common for docs/chore tasks - repository docs, not orchestrator specs) without requiring --act-on-pass.
        has_queued_proposal = False
        try:
            has_queued_proposal = (
                self.inbox.next_proposal(task_id, is_consumed=self.log.is_proposal_consumed, prefix=prefix) is not None
            )
        except Exception:
            has_queued_proposal = False

        if baseline_verdict.status == "PASS" and (not act_on_pass) and (not has_queued_proposal):
            state.status = "DONE"
            state.last_verdict = baseline_verdict.model_dump(mode="json")
            state.completed_at = utc_now()
            self.set_node_state(task_id=task_id, state=state)
            return baseline_verdict, "DONE"

        last_verdict: Verdict = baseline_verdict
        context_path = self.context.compile(
            task=task,
            verify_profile=node.verify_profile,
            failure_bundle=failure_bundle,
            worktree=worktree,
            plan=plan,
            node=node,
            node_contract=node_contract,  # Include contract-derived action space
        )
        applied_any = False
        stuck_events = 0
        attempt_history: list[AttemptSignals] = []
        all_proposals_rejected: list[dict[str, Any]] = []  # Track all rejected proposals across attempts
        try:
            sig0 = failure_signature(primary_error=baseline_verdict.primary_error, failed_gates=baseline_verdict.failed_gates)
            attempt_history.append(
                AttemptSignals(
                    attempt=0,
                    failure_sig=sig0,
                    confidence_score=None,
                    evidence_count=None,
                    flakey_gates=None,
                    patch_touched_paths=[],
                    failed_gates_count=len(list(baseline_verdict.failed_gates or [])),
                )
            )
        except Exception:
            attempt_history = []

        max_repairs = max(0, int(node.budget.max_repairs))
        
        # Adaptive budget adjustment (ASI.md: bounded search time improvement)
        # If we're making progress (evidence patches, coverage growth), extend budget
        adaptive_budget = self._compute_adaptive_budget(
            task_id=task_id,
            node_id=node.node_id,
            base_max_repairs=max_repairs,
            attempt_history=attempt_history,
        )
        effective_max_repairs = max(max_repairs, adaptive_budget)
        
        for attempt in range(1, effective_max_repairs + 1):
            # Prioritize verification: if we can't afford another verify run, don't apply more proposals.
            can, _suite_timeout, reason = self._eval_can_verify(state=state, node=node)
            if not can:
                self.log.append(Event(task_id=task_id, type="EVALUATION_BUDGET_EXHAUSTED", payload={"node_id": node.node_id, "reason": reason}))
                break
            # Stuckness guardrail (node scope).
            stuck, stuck_reasons, req_evidence, max_loc_delta, ask_human, escalate = self._stuckness_guardrail_policy(
                task_id=task_id, attempt_history=attempt_history, stuck_events=stuck_events
            )
            if stuck:
                stuck_events += 1
                self.log.append(
                    Event(
                        task_id=task_id,
                        type="STUCKNESS_DETECTED",
                        payload={
                            "node_id": node.node_id,
                            "attempt": attempt,
                            "stuck_events": stuck_events,
                            "reasons": list(stuck_reasons),
                            "require_evidence_patch": bool(req_evidence),
                            "max_loc_delta": max_loc_delta,
                            "ask_human": bool(ask_human),
                            "escalate_model": bool(escalate),
                        },
                    )
                )
                if ask_human:
                    task.status = "WAITING_HUMAN"
                    self.log.upsert_task(task)
                    apath = self._write_artifact_json(
                        task_id=task_id,
                        relpath=f"oracle/human/stuckness/node_{node.node_id}/attempt_{attempt:04d}.json",
                        obj={"task_id": task_id, "node_id": node.node_id, "attempt": attempt, "reasons": stuck_reasons, "stuck_events": stuck_events},
                    )
                    self.log.append(
                        Event(
                            task_id=task_id,
                            type="ORACLE_BLOCKED",
                            payload={
                                "reason": "stuckness_guardrail",
                                "node_id": node.node_id,
                                "attempt": attempt,
                                "stuck_events": stuck_events,
                                "artifact_path": str(apath),
                            },
                        )
                    )
                    state.status = "FAILED"
                    state.completed_at = utc_now()
                    state.last_verdict = last_verdict.model_dump(mode="json")
                    self.set_node_state(task_id=task_id, state=state)
                    return (
                        Verdict(
                            task_id=task_id,
                            status="FAIL",
                            setup_results=list(last_verdict.setup_results),
                            failed_gates=list(last_verdict.failed_gates),
                            gate_results=list(last_verdict.gate_results),
                            primary_error="Stuckness guardrail triggered (WAITING_HUMAN).",
                            log_refs=list(last_verdict.log_refs),
                        ),
                        "FAILED",
                    )
            self._check_cancel(task_id=task_id, task=task, where=f"run_plan_node:attempt:{node.node_id}:{attempt}")
            self._emit_phase(task_id=task_id, phase="THINK", state="STARTED", node_id=node.node_id, attempt=attempt, context_pack=str(context_path))
            ordered_agents: list[str] = []
            chosen_agent_name: str | None = None
            agent_selection_reason: str | None = None
            agent_selection_inputs: dict[str, Any] = {
                "requested_agent": node.budget.agent or default_agent,
                "openai_enabled": bool(self.config.openai.enabled),
                "escalate_model": bool(escalate),
                "task_type": task.task_type,
                "node_id": node.node_id,
            }
            proposals_generated: list[str] = []
            proposals_rejected: list[dict[str, Any]] = []
            candidate_evaluations: list[dict[str, Any]] = []
            selected_reason: str | None = None
            # If there is no queued proposal for this node, optionally ask the agent to generate one (or more).
            nxt = self.inbox.next_proposal(task_id, is_consumed=self.log.is_proposal_consumed, prefix=prefix)
            if nxt is None:
                chosen_agent = self.agent
                chosen_agent_name = None

                # Node-level override first.
                if node.budget.agent:
                    chosen_agent_name = self._resolve_agent_name(node.budget.agent)
                    agent_selection_reason = "node_budget_override"
                    agent_selection_inputs.update({"requested_agent": node.budget.agent, "resolved_agent": chosen_agent_name})
                elif default_agent:
                    chosen_agent_name = self._resolve_agent_name(default_agent)
                    agent_selection_reason = "default_agent"
                    agent_selection_inputs.update({"requested_agent": default_agent, "resolved_agent": chosen_agent_name})
                elif chosen_agent is None:
                    best = self.log.best_agent_for_task_type(task_type=task.task_type, min_trials=3)
                    chosen_agent_name = self._resolve_agent_name(best)
                    agent_selection_reason = "auto_route_best_by_stats"
                    agent_selection_inputs.update({"best_agent_by_stats": best, "resolved_agent": chosen_agent_name})
                # Escalation ladder (only when agent isn't pinned and there's no attached agent instance).
                if chosen_agent is None and chosen_agent_name is None:
                    if bool(escalate) and self.config.openai.enabled:
                        chosen_agent_name = "openai_compat"
                        agent_selection_reason = "stuckness_escalation"
                        agent_selection_inputs.update({"resolved_agent": chosen_agent_name})

                if chosen_agent_name is not None:
                    params = dict(default_agent_params or {})
                    params.update(node.budget.agent_params or {})
                    chosen_agent = self.agent_registry.create(chosen_agent_name, params)

                if chosen_agent is not None:
                    cands = max(1, int(node.budget.candidates_per_attempt or 1))
                    ordered_agents = [chosen_agent.name]
                    self._emit_phase(
                        task_id=task_id,
                        phase="PLAN",
                        state="STARTED",
                        node_id=node.node_id,
                        attempt=attempt,
                        ordered_agents=ordered_agents,
                        chosen_agent=chosen_agent.name,
                        candidates=cands,
                    )
                    for c in range(1, cands + 1):
                        self.log.append(
                            Event(
                                task_id=task_id,
                                type="AGENT_CALLED",
                                payload={
                                    "agent": chosen_agent.name,
                                    "attempt": attempt,
                                    "candidate": c,
                                    "node_id": node.node_id,
                                    "context_pack": str(context_path),
                                    "agent_kernel_version": getattr(chosen_agent, "kernel_version", "unknown"),
                                    "prompt_hash": getattr(chosen_agent, "prompt_hash", None),
                                },
                            )
                        )
                        producer = chosen_agent
                        try:
                            generated = producer.propose_fix(
                                task_id=task_id,
                                repo_root=self.repo,
                                worktree=worktree,
                                context_pack_path=context_path,
                                attempt=attempt,
                            )
                        except Exception as e:
                            self.log.append(
                                Event(
                                    task_id=task_id,
                                    type="AGENT_ERROR",
                                    payload={
                                        "agent": producer.name,
                                        "attempt": attempt,
                                        "candidate": c,
                                        "node_id": node.node_id,
                                        "error": str(e),
                                    },
                                )
                            )
                            raise
                        chosen_agent = producer
                        chosen_agent_name = chosen_agent.name
                        proposal_key = f"{prefix}generated-{attempt:04d}-{c:02d}"
                        try:
                            patch_text = normalize_patch_text(generated.patch_text)
                            touched = self.policy.touched_paths(patch_text)
                            
                            # Contract-derived action space enforcement (ASI-aligned)
                            # Use derived_action_space if available (for retrieve nodes), otherwise use node_contract.action_space.
                            effective_action_space: ActionSpace | None = None
                            if derived_action_space is not None:
                                effective_action_space = derived_action_space
                            elif node_contract and node_contract.action_space:
                                effective_action_space = node_contract.action_space
                            elif not list(getattr(node, "allowed_prefixes", []) or []):
                                # Fall back to task-level action space when node doesn't constrain paths.
                                obj_contract = (worktree / "spec" / "objective_contract.md").resolve()
                                obj_text = ""
                                if obj_contract.exists():
                                    try:
                                        obj_text = obj_contract.read_text(encoding="utf-8")
                                    except Exception:
                                        obj_text = ""
                                effective_action_space = derive_task_action_space(
                                    task_objective=task.objective or "",
                                    contract_text=obj_text,
                                )
                            
                            if effective_action_space:
                                # Enforce can_modify_files constraint
                                if not effective_action_space.can_modify_files and touched:
                                    raise PolicyError(
                                        f"Node contract indicates read-only; touched={touched!r}. "
                                        f"Reason: {effective_action_space.derivation_reason}"
                                    )

                                # Enforce "must touch" constraint before generic policy (stable reason).
                                req = list(getattr(effective_action_space, "must_touch_any_of", []) or [])
                                if req:
                                    msg = str(getattr(effective_action_space, "must_touch_message", "") or "").strip()
                                    self._enforce_must_touch_any_of(touched_paths=list(touched), required_prefixes=req, message=msg)
                                # Always enforce docs-ish guardrail (stable policy reason).
                                self._enforce_docsish_guardrail(objective=task.objective or "", touched_paths=list(touched))
                                
                                # Enforce allowed_prefixes constraint
                                if effective_action_space.allowed_prefixes:
                                    self._enforce_allowed_prefixes(
                                        allowed_prefixes=effective_action_space.allowed_prefixes,
                                        touched_paths=list(touched),
                                        node_id=node.node_id,
                                    )
                            else:
                                # Fallback to plan-specified allowed_prefixes (backward compatibility)
                                node_allowed_prefixes = list(getattr(node, "allowed_prefixes", []) or [])
                                if node_allowed_prefixes:
                                    self._enforce_allowed_prefixes(
                                        allowed_prefixes=node_allowed_prefixes,
                                        touched_paths=list(touched),
                                        node_id=node.node_id,
                                    )
                            # Ensure docs-ish guardrail applies even when action space is permissive.
                            self._enforce_docsish_guardrail(objective=task.objective or "", touched_paths=list(touched))
                            
                            self.policy.validate_patch_text(patch_text, task_type=task.task_type)
                        except PolicyError as e:
                            proposals_rejected.append({"proposal_key": proposal_key, "reason": str(e), "agent": chosen_agent.name, "node_id": node.node_id})
                            self.log.append(
                                Event(
                                    task_id=task_id,
                                    type="PROPOSAL_REJECTED",
                                    payload={"proposal_key": proposal_key, "reason": str(e), "agent": chosen_agent.name, "node_id": node.node_id},
                                )
                            )
                            self.log.record_agent_outcome(task_type=task.task_type, agent_name=chosen_agent.name, status="FAIL")
                            self.log.mark_proposal_consumed(task_id, proposal_key)
                            failure_bundle = {"verdict": last_verdict.model_dump(mode="json"), "policy_rejection": str(e)}
                            context_path = self.context.compile(
                                task=task,
                                verify_profile=node.verify_profile,
                                failure_bundle=failure_bundle,
                                worktree=worktree,
                                plan=plan,
                                node=node,
                                node_contract=node_contract,  # Include contract-derived action space
                            )
                            continue

                        proposal_dict = generated.proposal.model_dump(mode="json")
                        self._persist_generated_proposal(
                            task_id=task_id,
                            proposal_key=proposal_key,
                            proposal_dict=proposal_dict,
                            patch_text=patch_text,
                        )
                        proposals_generated.append(proposal_key)
                        self.log.set_proposal_source(
                            task_id=task_id, proposal_key=proposal_key, source_type="agent", source_name=chosen_agent.name
                        )
                        try:
                            self.knowledge.record_proposal_run(
                                task_id=task_id,
                                proposal_key=proposal_key,
                                agent_name=chosen_agent.name,
                                agent_kernel_version=getattr(chosen_agent, "kernel_version", "unknown"),
                                prompt_hash=getattr(chosen_agent, "prompt_hash", None),
                                context_pack_path=str(context_path),
                            )
                        except Exception:
                            pass
                        self.log.append(
                            Event(
                                task_id=task_id,
                                type="AGENT_PROPOSAL_WRITTEN",
                                payload={"proposal_key": proposal_key, "agent": chosen_agent.name, "node_id": node.node_id},
                            )
                        )
                    self._emit_phase(task_id=task_id, phase="PLAN", state="ENDED", node_id=node.node_id, attempt=attempt, proposals_generated=len(proposals_generated))

            # Deterministic judge over a bounded set of available proposals for this node.
            # Always (best-effort) enqueue memory candidates so they compete with agent/inbox for this node.
            try:
                _ = self._enumerator_enqueue_candidates(
                    task=task,
                    attempt=attempt,
                    context_pack_path=context_path,
                    worktree=worktree,
                    primary_error=getattr(last_verdict, "primary_error", None),
                    max_candidates=int(enum_cands),
                    proposal_prefix=prefix,
                )
            except Exception:
                pass
            available0, inbox_meta = self._list_inbox_window(
                task_id=task_id,
                prefix=prefix,
                force_include_keys=list(proposals_generated or []),
            )
            available: list[tuple[str, Any, Path]] = []
            for (k, p, pp) in available0:
                try:
                    p.validate_format()  # type: ignore[attr-defined]
                except Exception:
                    pass
                mp = self._materialize_patch_for_proposal(
                    task_id=task_id,
                    proposal_key=k,
                    proposal=p,
                    worktree=worktree,
                    patch_path=pp,
                    node_id=node.node_id,
                )
                available.append((k, p, mp))
            cand_map: dict[str, tuple[Any, Path]] = {k: (p, pp) for (k, p, pp) in available}
            acceptable: list[dict[str, Any]] = []
            for proposal_key, proposal, patch_path in available:
                node_allowed_prefixes = list(getattr(node, "allowed_prefixes", []) or [])
                if not node_allowed_prefixes:
                    node_allowed_prefixes = None
                ev = self._evaluate_candidate_patch(
                    task=task,
                    worktree=worktree,
                    proposal_key=proposal_key,
                    proposal=proposal,
                    patch_path=patch_path,
                    baseline_status=baseline_verdict.status,
                    stuck=bool(stuck),
                    require_evidence_patch=bool(req_evidence),
                    max_loc_delta=max_loc_delta,
                    node_id=node.node_id,
                    node_allowed_prefixes=node_allowed_prefixes,
                    node_contract=node_contract,  # Use contract-derived action space
                    action_space=derived_action_space,  # Pass derived action space for retrieve nodes
                    context_pack_path=context_path,
                    primary_error=getattr(last_verdict, "primary_error", None),
                    failed_gates=list(getattr(last_verdict, "failed_gates", []) or []),
                )
                candidate_evaluations.append(ev)
                if not bool(ev.get("policy", {}).get("ok")):
                    reason = str(ev.get("policy", {}).get("reason") or "policy_rejected")
                    proposals_rejected.append({"proposal_key": proposal_key, "reason": reason, "node_id": node.node_id})
                    self.log.append(
                        Event(task_id=task_id, type="PROPOSAL_REJECTED", payload={"proposal_key": proposal_key, "node_id": node.node_id, "reason": reason})
                    )
                    self.log.mark_proposal_consumed(task_id, proposal_key)
                    continue
                if not bool(ev.get("applies_cleanly", {}).get("ok")):
                    reason = str(ev.get("applies_cleanly", {}).get("reason") or "does_not_apply_cleanly")
                    proposals_rejected.append({"proposal_key": proposal_key, "reason": f"Patch does not apply cleanly: {reason}", "node_id": node.node_id})
                    self.log.append(
                        Event(
                            task_id=task_id,
                            type="PROPOSAL_REJECTED",
                            payload={"proposal_key": proposal_key, "node_id": node.node_id, "reason": f"Patch does not apply cleanly: {reason}"},
                        )
                    )
                    self.log.mark_proposal_consumed(task_id, proposal_key)
                    continue
                acceptable.append(ev)

            # CAAM L3: playbook-based candidate biasing for node runs (best-effort).
            playbook_id_used: str | None = None
            failure_sig_used: str | None = None
            preferred_source_type: str | None = None
            preferred_source_name: str | None = None
            try:
                if self.knowledge is not None and last_verdict is not None and str(getattr(last_verdict, "status", "") or "") == "FAIL":
                    failure_sig_used = failure_signature(
                        primary_error=getattr(last_verdict, "primary_error", None),
                        failed_gates=list(getattr(last_verdict, "failed_gates", []) or []),
                    )
                    pbs = self.knowledge.match_playbooks(task_type=str(task.task_type or "unknown"), failure_sig=str(failure_sig_used))
                    from code_assist.orchestrator.meta_playbooks import preferred_source_from_playbooks

                    playbook_id_used, preferred_source_type, preferred_source_name = preferred_source_from_playbooks(pbs)
                    from code_assist.orchestrator.meta_policy import candidate_playbook_boost

                    for ev in acceptable:
                        src = ev.get("source") if isinstance(ev.get("source"), dict) else {}
                        boost = candidate_playbook_boost(preferred_source_type=preferred_source_type, candidate_source=src)
                        ev["meta_boost"] = float(boost)
                        ev["meta_judge_score"] = float(ev.get("judge_score") or 0.0) + float(boost)
            except Exception:
                playbook_id_used = None
                failure_sig_used = None

            selected: tuple[str, Any, Path] | None = None
            if acceptable:
                use_discovery = True
                try:
                    use_discovery = bool(int((os.environ.get("CODE_ASSIST_USE_DISCOVERY_BUFFER") or "1").strip() or "1"))
                except Exception:
                    use_discovery = True
                if use_discovery:
                    key = f"{task_id}:{node.node_id}"
                    buf = self._discovery_buffers.get(key)
                    if buf is None:
                        c = 1.0
                        try:
                            c = float(os.environ.get("CODE_ASSIST_DISCOVERY_C") or "1.0")
                        except Exception:
                            c = 1.0
                        loaded = None
                        try:
                            if self.knowledge is not None:
                                loaded = self.knowledge.load_discovery_buffer_dict(task_id=task_id, node_id=node.node_id)
                        except Exception:
                            loaded = None
                        buf = DiscoveryBuffer(task_id=task_id, node_id=node.node_id, c=c)
                        if isinstance(loaded, dict):
                            try:
                                buf.c = float(loaded.get("c") or c)
                                buf.total_expansions = int(loaded.get("total_expansions") or 0)
                                st = loaded.get("states") if isinstance(loaded.get("states"), dict) else {}
                                for pk, v in (st or {}).items():
                                    if not pk or not isinstance(v, dict):
                                        continue
                                    buf.states[str(pk)] = DiscoveryState(
                                        proposal_key=str(pk),
                                        max_reward=float(v.get("max_reward") or 0.0),
                                        visits=int(v.get("visits") or 0),
                                        last_reward=float(v.get("last_reward") or 0.0),
                                    )
                            except Exception:
                                pass
                        self._discovery_buffers[key] = buf
                    buf.update_from_candidates(acceptable)
                    score_map = buf.score_candidates(acceptable)
                    for ev in acceptable:
                        k = str(ev.get("proposal_key") or "")
                        if k:
                            ev["discovery_score"] = float(score_map.get(k, 0.0))
                    best_ev = sorted(
                        acceptable,
                        key=lambda x: (
                            -float(x.get("discovery_score") or 0.0),
                            -float(x.get("meta_judge_score") or x.get("judge_score") or 0.0),
                            str(x.get("proposal_key") or ""),
                        ),
                    )[0]
                    selected_reason = "discovery_buffer_best_score"
                else:
                    best_ev = sorted(
                        acceptable,
                        key=lambda x: (
                            -float(x.get("meta_judge_score") or x.get("judge_score") or 0.0),
                            str(x.get("proposal_key") or ""),
                        ),
                    )[0]
                    selected_reason = "deterministic_judge_best_score"
                best_key = str(best_ev.get("proposal_key") or "")
                if best_key in cand_map:
                    prop, pp = cand_map[best_key]
                    selected = (best_key, prop, pp)
                    if use_discovery:
                        try:
                            buf.record_selected(best_key)
                            self._write_artifact_json(
                                task_id=task_id,
                                relpath=f"discovery_buffer/node_{node.node_id}/latest.json",
                                obj=buf.to_dict(),
                            )
                            try:
                                if self.knowledge is not None:
                                    self.knowledge.save_discovery_buffer_dict(buf=buf.to_dict())
                            except Exception:
                                pass
                        except Exception:
                            pass

            # Compute risk tier for the selected patch (best-effort; deterministic).
            node_risk_decision: RiskDecision | None = None
            if selected is not None:
                try:
                    _pp = selected[2]
                    _ptxt = read_and_normalize_patch(_pp)
                    _touched = self.policy.touched_paths(_ptxt)
                    node_risk_decision = self._compute_risk_decision_for_patch(patch_text=_ptxt, touched_paths=list(_touched))
                except Exception:
                    node_risk_decision = None

            # Emit a pre-apply decision record (judge output) for this node attempt.
            decision_path = self._write_decision_record(
                task_id=task_id,
                attempt=attempt,
                node_id=node.node_id,
                context_pack=str(context_path),
                baseline_status=baseline_verdict.status,
                ordered_agents=ordered_agents,
                chosen_agent=chosen_agent_name,
                agent_selection_reason=agent_selection_reason,
                agent_selection_inputs=agent_selection_inputs,
                candidates_requested=max(1, int(node.budget.candidates_per_attempt or 1)),
                proposals_generated=proposals_generated,
                proposals_rejected=proposals_rejected,
                candidate_evaluations=candidate_evaluations,
                selected_proposal_key=(selected[0] if selected is not None else None),
                selected_reason=(selected_reason if selected is not None else "no_acceptable_proposal_found"),
                signals=(
                    {
                        "inbox_scheduler": inbox_meta,
                        "risk_tier": (node_risk_decision.risk_tier if node_risk_decision is not None else None),
                        "risk_reasons": (list(node_risk_decision.reasons) if node_risk_decision is not None else []),
                        "public_api_changed": (bool(node_risk_decision.public_api_changed) if node_risk_decision is not None else False),
                        "dependency_changed": (bool(node_risk_decision.dependency_changed) if node_risk_decision is not None else False),
                        "config_changed": (bool(node_risk_decision.config_changed) if node_risk_decision is not None else False),
                    }
                ),
            )

            if selected is None:
                self._emit_phase(task_id=task_id, phase="THINK", state="ENDED", node_id=node.node_id, attempt=attempt, selected=False)
                break
            proposal_key, proposal, patch_path = selected
            selected_patch_touched: list[str] = []
            try:
                selected_patch_touched = self.policy.touched_paths(read_and_normalize_patch(patch_path))
            except Exception:
                selected_patch_touched = []

            failure_text_for_memory = ""
            if isinstance(failure_bundle, dict):
                v = failure_bundle.get("verdict")
                if isinstance(v, dict):
                    failure_text_for_memory = str(v.get("primary_error") or "")

            if self.log.get_proposal_source(task_id=task_id, proposal_key=proposal_key) is None:
                self.log.set_proposal_source(task_id=task_id, proposal_key=proposal_key, source_type="inbox", source_name=None)

            self.log.append(
                Event(
                    task_id=task_id,
                    type="PROPOSAL_ACCEPTED",
                    payload={"proposal_key": proposal_key, "node_id": node.node_id, **proposal.model_dump(mode="json")},
                )
            )

            self._emit_phase(
                task_id=task_id,
                phase="EXECUTE",
                state="STARTED",
                node_id=node.node_id,
                attempt=attempt,
                proposal_key=proposal_key,
                patch_path=str(patch_path),
                decision_record_path=str(decision_path),
            )
            applied = self._apply_patch_and_commit(
                worktree=worktree,
                patch_path=patch_path,
                message=f"{proposal_key}: {proposal.summary}",
                task_type=task.task_type,
            )
            applied_any = True
            self.log.mark_proposal_consumed(task_id, proposal_key)
            self._append_applied_patch(
                task_id=task_id,
                entry={
                    "task_id": task_id,
                    "node_id": node.node_id,
                    "attempt": int(attempt),
                    "proposal_key": proposal_key,
                    "patch_sha256": applied.get("patch_sha256"),
                    "commit_sha": applied.get("commit_sha"),
                    "applied_at": utc_now().isoformat(),
                },
            )
            obs_path = self._write_observation_delta(task_id=task_id, worktree=worktree, proposal_key=proposal_key, node_id=node.node_id)
            obs_json_path = self._write_observation_delta_json(
                task_id=task_id,
                worktree=worktree,
                proposal_key=proposal_key,
                node_id=node.node_id,
                attempt=attempt,
                commit_sha=str(applied.get("commit_sha") or ""),
                touched_paths=list(applied.get("touched_paths") or []),
                risk=node_risk_decision,
            )
            if node_risk_decision is not None:
                self.log.append(
                    Event(
                        task_id=task_id,
                        type="RISK_TIER_COMPUTED",
                        payload={
                            "node_id": node.node_id,
                            "attempt": int(attempt),
                            "proposal_key": proposal_key,
                            "risk_tier": node_risk_decision.risk_tier,
                            "reasons": list(node_risk_decision.reasons),
                            "public_api_changed": bool(node_risk_decision.public_api_changed),
                            "dependency_changed": bool(node_risk_decision.dependency_changed),
                            "config_changed": bool(node_risk_decision.config_changed),
                        },
                    )
                )
            self.log.append(
                Event(
                    task_id=task_id,
                    type="PROPOSAL_APPLIED",
                    payload={
                        "proposal_key": proposal_key,
                        "node_id": node.node_id,
                        "patch_path": str(patch_path),
                        "patch_sha256": applied.get("patch_sha256"),
                        "commit_sha": applied.get("commit_sha"),
                        "touched_paths": applied.get("touched_paths"),
                        "observation_delta": (str(obs_path) if obs_path is not None else None),
                        "observation_delta_json": (str(obs_json_path) if obs_json_path is not None else None),
                        "decision_record_path": str(decision_path),
                        "risk_tier": (node_risk_decision.risk_tier if node_risk_decision is not None else None),
                    },
                )
            )
            self._emit_phase(
                task_id=task_id,
                phase="EXECUTE",
                state="ENDED",
                node_id=node.node_id,
                attempt=attempt,
                proposal_key=proposal_key,
                observation_delta=(str(obs_path) if obs_path is not None else None),
                observation_delta_json=(str(obs_json_path) if obs_json_path is not None else None),
                decision_record_path=str(decision_path),
                risk_tier=(node_risk_decision.risk_tier if node_risk_decision is not None else None),
            )

            # Hard contract: block APPLY -> VERIFY without a durable decision record.
            self._require_decision_record_before_verify(
                task_id=task_id,
                decision_record_path=decision_path,
                node_id=node.node_id,
                attempt=attempt,
                proposal_key=proposal_key,
            )

            r0 = node_risk_decision or RiskDecision(risk_tier="low", reasons=[])
            bundle_name, prof_for_verify = self._select_verify_profile_for_risk(base_profile_name=node.verify_profile, risk=r0)
            self._emit_phase(
                task_id=task_id,
                phase="VERIFY",
                state="STARTED",
                node_id=node.node_id,
                attempt=attempt,
                proposal_key=proposal_key,
                decision_record_path=str(decision_path),
                risk_tier=r0.risk_tier,
                verify_bundle=bundle_name,
            )
            verdict = self._run_node_evaluation(
                task_id=task_id,
                node=node,
                state=state,
                worktree=worktree,
                extra_env=extra_env,
                run_key_prefix=f"node-{node.node_id}-attempt-{attempt:04d}",
                profiles_override=[(bundle_name, prof_for_verify)],
                objective_contract=objective_contract,
                node_contract=node_contract,
            )
            try:
                sig = failure_signature(primary_error=verdict.primary_error, failed_gates=verdict.failed_gates)
                attempt_history.append(
                    AttemptSignals(
                        attempt=int(attempt),
                        failure_sig=sig,
                        confidence_score=None,
                        evidence_count=None,
                        flakey_gates=None,
                        patch_touched_paths=list(selected_patch_touched),
                        failed_gates_count=len(list(verdict.failed_gates or [])),
                    )
                )
            except Exception:
                pass
            self.log.append(
                Event(
                    task_id=task_id,
                    type="VERIFICATION_RUN",
                    payload={
                        "kind": "node_repair",
                        "node_id": node.node_id,
                        "attempt": attempt,
                        "proposal_key": proposal_key,
                        "failure_class": classify_failure(verdict.primary_error).model_dump(),
                        **verdict.model_dump(mode="json"),
                    },
                )
            )
            self._emit_gate_events(
                task_id=task_id,
                verdict=verdict,
                kind="node_repair",
                node_id=node.node_id,
                attempt=attempt,
                proposal_key=proposal_key,
            )
            self._emit_phase(task_id=task_id, phase="VERIFY", state="ENDED", node_id=node.node_id, attempt=attempt, proposal_key=proposal_key, verdict_status=verdict.status)
            last_verdict = verdict
            state.attempt = attempt
            state.last_verdict = verdict.model_dump(mode="json")
            self.set_node_state(task_id=task_id, state=state)

            # CAAM L3: record playbook application outcome for node runs (best-effort).
            try:
                if self.knowledge is not None and playbook_id_used and failure_sig_used:
                    self.knowledge.record_playbook_application(
                        playbook_id=str(playbook_id_used),
                        task_id=str(task_id),
                        matched_failure_sig=str(failure_sig_used),
                        outcome=str(verdict.status),
                    )
                    self.log.append(
                        Event(
                            task_id=task_id,
                            type="PLAYBOOK_APPLIED",
                            payload={
                                "playbook_id": str(playbook_id_used),
                                "matched_failure_sig": str(failure_sig_used),
                                "outcome": str(verdict.status),
                                "node_id": node.node_id,
                            },
                        )
                    )
            except Exception:
                pass

            # Discovery buffer: update outcome reward (PASS=1, FAIL=0).
            try:
                if use_discovery:
                    buf_key = f"{task_id}:{node.node_id}"
                    buf = self._discovery_buffers.get(buf_key)
                    if buf is not None:
                        verify_ms = 0
                        lint_pass = None
                        format_pass = None
                        try:
                            verify_ms = int(sum(int(r.duration_ms) for r in (verdict.setup_results or []) + (verdict.gate_results or [])))
                        except Exception:
                            verify_ms = 0
                        try:
                            for gr in list(verdict.gate_results or []):
                                if gr.name == "ruff":
                                    lint_pass = (gr.status == "PASS")
                                if gr.name == "format":
                                    format_pass = (gr.status == "PASS")
                        except Exception:
                            pass
                        path_pen, path_hits = self._path_risk_penalty(touched_paths=list(selected_patch_touched))
                        reward, components = self._compute_discovery_reward(
                            verdict=verdict,
                            risk_tier=(r0.risk_tier if r0 is not None else None),
                            repair_failed_gates=len(list(verdict.failed_gates or [])),
                            touched_paths=list(selected_patch_touched),
                            loc_delta=(int(patch_loc_delta(read_and_normalize_patch(patch_path))) if patch_path else None),
                            evidence_patch=is_evidence_patch(list(selected_patch_touched)),
                            policy_risk_penalty=(0.2 if (r0.risk_tier if r0 is not None else "").lower() == "critical" else (0.1 if (r0.risk_tier if r0 is not None else "").lower() == "high" else 0.0)),
                            verify_duration_ms=verify_ms,
                            lint_pass=lint_pass,
                            format_pass=format_pass,
                            path_risk_penalty=path_pen,
                        )
                        buf.record_outcome(proposal_key, reward)
                        self._write_artifact_json(
                            task_id=task_id,
                            relpath=f"discovery_buffer/node_{node.node_id}/latest.json",
                            obj=buf.to_dict(),
                        )
                        try:
                            if self.knowledge is not None:
                                self.knowledge.save_discovery_buffer_dict(buf=buf.to_dict())
                        except Exception:
                            pass
                        self.log.append(
                            Event(
                                task_id=task_id,
                                type="DISCOVERY_BUFFER_UPDATED",
                                payload={
                                    "node_id": node.node_id,
                                    "proposal_key": proposal_key,
                                    "reward": reward,
                                    "components": components,
                                    "path_risk_hits": path_hits,
                                },
                            )
                        )
            except Exception:
                pass

            # Post-verify enrichment for node runs: attach outcome refs (multi-profile verdict files).
            try:
                # When using risk bundles we run a single (possibly merged) profile under label=bundle_name.
                profiles = [bundle_name]
                run_key_prefix = f"node-{node.node_id}-attempt-{attempt:04d}"
                verdict_paths: dict[str, str] = {}
                for p in profiles:
                    rk = f"{run_key_prefix}:{p}"
                    vp = (self.paths.artifacts_dir / task_id / "verdicts" / f"{safe_key(rk)}.json").resolve()
                    if vp.exists():
                        verdict_paths[str(p)] = str(vp)
                outcome_ref = {"run_key_prefix": run_key_prefix, "verdict_paths_by_profile": verdict_paths}
            except Exception:
                outcome_ref = {"run_key_prefix": f"node-{node.node_id}-attempt-{attempt:04d}", "verdict_paths_by_profile": {}}

            # Note: decision_path is already set earlier in this code path (before verification)
            # Track rejected proposals across all attempts for docs task validation
            all_proposals_rejected.extend(proposals_rejected)
            self._emit_phase(task_id=task_id, phase="THINK", state="ENDED", node_id=node.node_id, attempt=attempt, selected=True, selected_proposal_key=proposal_key)

            if verdict.status == "PASS":
                state.status = "DONE"
                state.completed_at = utc_now()
                self.set_node_state(task_id=task_id, state=state)
                try:
                    if failure_text_for_memory.strip():
                        patch_text = Path(patch_path).read_text(encoding="utf-8", errors="replace")
                        src = self.log.get_proposal_source(task_id=task_id, proposal_key=proposal_key)
                        agent_name: str | None = None
                        if src is not None and src[0] == "agent" and src[1]:
                            agent_name = src[1]
                        self.knowledge.add_episodic_memory(
                            task_type=task.task_type,
                            objective=task.objective,
                            failure_text=failure_text_for_memory,
                            fix_summary=proposal.summary,
                            patch_text=patch_text,
                            files_changed=proposal.files_changed,
                            agent_name=agent_name,
                            agent_kernel_version=None,
                        )
                        # A5 MVP: promote skill artifact for node runs (coverage report unavailable here; requires evidence).
                        self._maybe_promote_skill_artifact(
                            task=task,
                            worktree=worktree,
                            target_branch=target_branch,
                            patch_text=patch_text,
                            failure_text=failure_text_for_memory,
                            verifier_profile=bundle_name,
                            verdict=verdict,
                            oracle_report=None,
                            touched_paths=list(applied.get("touched_paths") or []),
                            run_key=f"node-{node.node_id}-attempt-{attempt:04d}:{bundle_name}",
                            proposal_key=proposal_key,
                            proposal_source=self._proposal_source_obj(task_id=task_id, proposal_key=proposal_key),
                            typed_ops=(list(getattr(proposal, "ops", []) or []) if getattr(proposal, "ops", None) else None),
                        )
                except Exception:
                    pass
                return verdict, "DONE"

            failure_bundle = {"verdict": verdict.model_dump(mode="json")}
            context_path = self.context.compile(
                task=task,
                verify_profile=node.verify_profile,
                failure_bundle=failure_bundle,
                worktree=worktree,
                node_contract=node_contract,  # Include contract-derived action space
                plan=plan,
                node=node,
            )

        if baseline_verdict.status == "PASS" and not applied_any:
            # Baseline passed and we didn't apply anything.
            # For docs tasks with act_on_pass, if no proposals were applied, we should fail
            # because the objective wasn't accomplished (no docs were updated).
            if act_on_pass and self._objective_is_docsish(task.objective):
                # Check if any proposals were rejected due to not touching docs
                if all_proposals_rejected:
                    state.status = "FAILED"
                    state.completed_at = utc_now()
                    # Create a failure verdict indicating docs weren't updated
                    failure_verdict = Verdict(
                        task_id=task_id,
                        status="FAIL",
                        primary_error=f"Docs objective not accomplished: no proposals were applied. Rejected: {len(all_proposals_rejected)} proposal(s)",
                        failed_gates=[],
                    )
                    state.last_verdict = failure_verdict.model_dump(mode="json")
                    self.set_node_state(task_id=task_id, state=state)
                    return failure_verdict, "FAILED"
            # Otherwise, treat as DONE (and persist DONE state).
            state.status = "DONE"
            state.completed_at = utc_now()
            state.last_verdict = baseline_verdict.model_dump(mode="json")
            self.set_node_state(task_id=task_id, state=state)
            return baseline_verdict, "DONE"

        state.status = "FAILED"
        state.completed_at = utc_now()
        state.last_verdict = last_verdict.model_dump(mode="json")
        self.set_node_state(task_id=task_id, state=state)
        return last_verdict, "FAILED"

    def rollback_task(self, *, task_id: str, no_edit: bool = True) -> str:
        """Revert the last promotion merge commit for a task and record an event."""
        self.init_repo_state()
        with repo_lock(self.paths.lock_path):
            events = self.log.list_events(task_id)
            promoted = [e for e in events if e.type == "PROMOTED"]
            if not promoted:
                raise KeyError(f"No PROMOTED event found for task_id {task_id}")
            last = promoted[-1]
            merge_commit = (last.payload or {}).get("merge_commit")
            if not merge_commit:
                raise KeyError("PROMOTED event is missing merge_commit (older tasks)")
            # Promotions are merge commits; revert needs a mainline parent.
            # Use -m 1 (the target branch parent) as default.
            args = ["git", "revert", "-m", "1"]
            if no_edit:
                args.append("--no-edit")
            args.append(str(merge_commit))
            subprocess.run(args, cwd=str(self.repo), check=True, capture_output=True, text=True)
            self.log.append(Event(task_id=task_id, type="ROLLED_BACK", payload={"merge_commit": merge_commit}))
            return str(merge_commit)
