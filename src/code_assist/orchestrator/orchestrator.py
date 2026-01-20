from __future__ import annotations

import json
import os
import shutil
import subprocess
import re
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
from code_assist.orchestrator.models import Event, NodeState, PlanNode, Task, TaskPlan, VerifyProfile, Verdict, utc_now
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
from code_assist.orchestrator.oracle_confidence import (
    compute_confidence_score,
    compute_coverage_actual,
    compute_operational_invariants_actual,
    safe_key,
)
from code_assist.orchestrator.stuckness import (
    AttemptSignals,
    StucknessGovernor,
    failure_signature,
    is_evidence_patch,
    patch_loc_delta,
)
from code_assist.orchestrator.risk import RiskDecision, compute_risk_decision
from code_assist.orchestrator.typed_ops import TypedOpError, translate_ops_to_patch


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
        self.workspace = WorkspaceManager(self.repo, self.paths.state_dir)
        self.inbox = ProposalInbox(self.paths.inbox_dir)
        self.verify = VerificationRunner(self.paths.artifacts_dir)
        self.context = ContextPackCompiler(
            self.repo,
            self.paths.artifacts_dir,
            self.paths.profiles_dir,
            knowledge=self.knowledge,
            domain_knowledge=self.config.domain_knowledge,
            orchestrator_docs=self.config.orchestrator_docs,
        )
        self.agent = agent
        self.policy = PolicyEngine()
        self.agent_registry = AgentRegistry()
        self.planner_registry = PlannerRegistry()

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
                            {"name": "ruff", "cmd": ["ruff", "check", "."], "hard": True, "skip_if_missing": True},
                            {
                                "name": "format",
                                "cmd": ["ruff", "format", "--check", "."],
                                "hard": True,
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
                                    "spec_dirs": ["docs/spec"],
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
                                    "spec_dirs": ["docs/spec"],
                                    "tags": ["ACCEPTANCE"],
                                    "language": "python",
                                    "out_dir": ".code_assist/oracle/docs_as_tests/generated",
                                },
                                "hard": True,
                                "timeout_seconds": 900,
                            },
                            # Optional hygiene (skipped if tool missing).
                            {"name": "ruff", "cmd": ["ruff", "check", "."], "hard": True, "skip_if_missing": True},
                            {"name": "format", "cmd": ["ruff", "format", "--check", "."], "hard": True, "skip_if_missing": True},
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
                                    "spec_dirs": ["docs/spec"],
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
                                    "spec_dirs": ["docs/spec"],
                                    "tags": ["ACCEPTANCE"],
                                    "language": "python",
                                    "out_dir": ".code_assist/oracle/docs_as_tests/generated",
                                },
                                "hard": True,
                                "timeout_seconds": 900,
                            },
                            # general_strict gates (fast-first; optional tools are skipped if missing)
                            {"name": "ruff", "cmd": ["ruff", "check", "."], "hard": True, "skip_if_missing": True},
                            {"name": "format", "cmd": ["ruff", "format", "--check", "."], "hard": True, "skip_if_missing": True},
                            {"name": "mypy", "cmd": ["mypy", "."], "hard": False, "skip_if_missing": True},
                            {"name": "pytest", "cmd": ["pytest", "-q"], "hard": True},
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
        except Exception:
            pass

    def create_task(self, *, objective: str, task_type: str = "bugfix") -> Task:
        self.init_repo_state()
        # Stable, simple ID scheme for now.
        existing = list(self.paths.artifacts_dir.glob("T-*"))
        n = len(existing) + 1
        task_id = f"T-{n:04d}"
        task = Task(task_id=task_id, objective=objective, task_type=task_type, status="INTAKE")
        self.log.upsert_task(task)
        self.log.append(Event(task_id=task_id, type="TASK_CREATED", payload=task.model_dump(mode="json")))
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
        params["hf_max_new_tokens"] = str(cfg.hf_local.max_new_tokens)
        params["hf_temperature"] = str(cfg.hf_local.temperature)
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
        except Exception:
            return []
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
                "oracle_coverage_budget": cov_budget,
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

        coverage = compute_coverage_actual(artifacts_dir=self.paths.artifacts_dir, task_id=task_id, run_key=run_key)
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

        cov_fail: list[str] = []
        if coverage_enabled and covset is not None:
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

        report: dict[str, Any] = {
            "confidence_enabled": confidence_enabled,
            "confidence_score": float(score),
            "confidence_reasons": list(reasons),
            "confidence_unknowns_count": int(unknowns),
            "confidence_minimum_required": float(min_required),
            "coverage_enabled": coverage_enabled,
            "coverage_budget": covset.model_dump(mode="json") if covset is not None else None,
            "coverage_actual": coverage.model_dump(),
            "coverage_pass": len(cov_fail) == 0,
            "coverage_fail_reasons": list(cov_fail),
            "unanswered_blocking_questions": int(unanswered),
            "flakey_gates": int(flakey),
            "operational_invariants_actual": opi.model_dump(),
            "run_key": run_key,
            "node_id": node_id,
        }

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
                            "operational_invariants_actual": report["operational_invariants_actual"],
                        }
                    )
                    vp.write_text(json.dumps(obj, indent=2, ensure_ascii=False), encoding="utf-8")
        except Exception:
            pass

        # Enforce only when verdict is PASS (block promotion/finish).
        if verdict.status == "PASS":
            if coverage_enabled and cov_fail:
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
                        failed_gates=list(verdict.failed_gates) + ["oracle_coverage_budget"],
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

        return verdict, report

    def _objective_is_docsish(self, objective: str) -> bool:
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
        """
        if verify_profile != "default":
            return verify_profile
        if self._objective_is_docsish(objective):
            return "docs_strict"
        return "general_strict"

    def _docsish_paths_only(self, paths: list[str]) -> bool:
        """
        Guardrail: for docs-ish objectives, reject patches that don't touch docs.
        """
        if not paths:
            return False
        for p in paths:
            if p == "README.md" or p.startswith("docs/"):
                return True
        return False

    def _effective_preferred_agents(self, preferred: list[str] | None) -> list[str]:
        """
        Apply config master toggles to routing preferences.
        """
        base = list(preferred or [])
        if not self.config.openai.enabled:
            base = [a for a in base if a not in {"openai_compat"}]
        return base

    def _choose_non_openai_fallback(self) -> str:
        """
        Best-effort fallback agent name when OpenAI is disabled or blocked.
        """
        preferred = self._effective_preferred_agents(self.config.routing.preferred_agents)
        for nm in preferred:
            if nm not in {"openai_compat"}:
                return nm
        return "mock"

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
        out = (self.paths.artifacts_dir / task_id / relpath).resolve()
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
            proc = subprocess.run(
                ["rg", "-n", "--no-heading", "--max-count", str(max_hits), pattern, "."],
                cwd=str(worktree),
                capture_output=True,
                text=True,
                timeout=max(1, timeout_s),
            )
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
        out = (self.paths.artifacts_dir / task_id / relpath).resolve()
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

        # med: add docs/spec contracts when public API appears to change.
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

            # Docs-ish guardrail (same behavior as the execution path).
            if baseline_status == "PASS" and self._objective_is_docsish(task.objective):
                if not self._docsish_paths_only(list(touched)):
                    raise PolicyError(f"Docs objective requires touching docs/ or README.md; touched={list(touched)!r}")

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
                    return out
        except Exception:
            pass

        out.write_text(json.dumps(base_obj, indent=2, ensure_ascii=False), encoding="utf-8")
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
        planner: str = "mock_planner",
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

            # Bounded plan-repair loop: if PlanLint fails, retry planner with feedback.
            max_retries = 2
            last_res = None
            last_plan = None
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
                    if not n.verify_profile:
                        n.verify_profile = verify_profile
                    if n.budget.max_repairs <= 0:
                        n.budget.max_repairs = max_repairs

                # Persist candidate for audit/debug.
                self._write_artifact_json(task_id=task_id, relpath=f"plan_candidates/attempt-{attempt:04d}.json", obj=plan.model_dump(mode="json"))

                # PlanLint: catch thin/vague/under-verified plans before persisting/executing.
                res = lint_plan(task=task, plan=plan, profiles_dir=self.paths.profiles_dir)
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
            self.log.append(
                Event(
                    task_id=task_id,
                    type="PLAN_BLOCKED",
                    payload={"reason": "plan_lint_failed_after_retries", "retries": max_retries, "planner": planner},
                )
            )
            if last_res is not None and last_res.questions:
                qpath = self._write_artifact_json(
                    task_id=task_id,
                    relpath="oracle/human/plan_lint/questions.json",
                    obj={"questions": last_res.questions, "errors": last_res.errors, "warnings": last_res.warnings},
                )
                self.log.append(Event(task_id=task_id, type="ORACLE_BLOCKED", payload={"reason": "plan_lint", "artifact_path": str(qpath)}))
                task.status = "WAITING_HUMAN"
                self.log.upsert_task(task)
            raise ValueError("PlanLint failed after retries")

    def _node_state_key(self, node_id: str) -> str:
        return f"{self.KV_NODE_PREFIX}{node_id}"

    def get_node_state(self, *, task_id: str, node_id: str) -> NodeState:
        raw = self.log.get_task_kv(task_id=task_id, key=self._node_state_key(node_id))
        if raw is None:
            return NodeState(node_id=node_id)
        return NodeState.model_validate(raw)

    def set_node_state(self, *, task_id: str, state: NodeState) -> None:
        self.log.set_task_kv(task_id=task_id, key=self._node_state_key(state.node_id), value=state.model_dump(mode="json"))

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

        # Default planner: deterministic 3-node plan (retrieve → implement → finalize).
        # This is the always-on execution contract even when no planner agent is configured.
        plan = TaskPlan(
            task_id=task_id,
            nodes=[
                PlanNode(
                    node_id="retrieve",
                    title="Gather context",
                    objective="Review signals and locate relevant code",
                    depends_on=[],
                    verify_profile="no_gates",
                    acceptance_criteria=["Context gathered; ready to implement."],
                    budget={
                        "max_repairs": 0,
                        "candidates_per_attempt": 1,
                        "agent": None,
                        "agent_params": {},
                    },
                ),
                PlanNode(
                    node_id="implement",
                    title="Implement objective",
                    objective=(t.objective or "").strip(),
                    depends_on=["retrieve"],
                    verify_profile=verify_profile,
                    acceptance_criteria=["All verification gates pass for the chosen verify_profile."],
                    budget={
                        "max_repairs": int(max_repairs),
                        "candidates_per_attempt": 1,
                        "agent": agent,
                        "agent_params": agent_params or {},
                    },
                ),
                PlanNode(
                    node_id="finalize",
                    title="Finalize",
                    objective="Re-run verification and ensure clean state for promotion",
                    depends_on=["implement"],
                    verify_profile=verify_profile,
                    acceptance_criteria=["No remaining failing gates."],
                    budget={
                        "max_repairs": 0,
                        "candidates_per_attempt": 1,
                        "agent": None,
                        "agent_params": {},
                    },
                ),
            ],
            notes=["Default deterministic 3-node plan (no planner agent configured)."],
        )

        # Enforce the PlanLint contract before persisting; failure here indicates an internal bug.
        res = lint_plan(task=t, plan=plan, profiles_dir=self.paths.profiles_dir)
        if not res.ok:
            raise ValueError(f"PlanLint failed for generated default plan: {json.dumps(res.model_dump(), indent=2)}")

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
        (tdir / f"{proposal_key}.json").write_text(json.dumps(proposal_dict, indent=2), encoding="utf-8")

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
        promote_mode: str = "merge",  # "merge" | "pr"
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
                profile, extra_env = self._prepare_profile_for_worktree(profile=profile, worktree=worktree)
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
                )
                baseline_verdict, _baseline_report = self._enrich_and_enforce_oracle_policy(
                    task_id=task_id, run_key="baseline", verdict=baseline_verdict
                )
                fc = classify_failure(baseline_verdict.primary_error)
                self.log.append(
                    Event(
                        task_id=task_id,
                        type="VERIFICATION_RUN",
                        payload={"kind": "baseline", "failure_class": fc.model_dump(), **baseline_verdict.model_dump(mode="json")},
                    )
                )
                self._emit_gate_events(task_id=task_id, verdict=baseline_verdict, kind="baseline")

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
                # because many general-purpose tasks (docs/refactor/cleanup) don't naturally fail pytest.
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
                        # - Else auto-route based on stats, with mock fallback.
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
                            # - Then config preferred agents (e.g. openai_compat -> hf_local -> mock)
                            # - Always end with mock
                            ordered: list[str] = []
                            best = self.log.best_agent_for_task_type(task_type=task.task_type, min_trials=3)
                            if best and (self.config.openai.enabled or best != "openai_compat"):
                                ordered.append(best)
                            ordered.extend(
                                self._effective_preferred_agents(list(self.config.routing.preferred_agents or ["openai_compat", "hf_local", "mock"]))
                            )
                            ordered.append("mock")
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
                                candidates=2,
                            )
                            self._check_cancel(task_id=task_id, task=task, where=f"run_task:before_agent:{attempt}")
                            # Multi-candidate proposal generation (best-effort). Selection happens later.
                            for cand in range(1, 1 + 2):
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
                                    # Budget-aware fallback: if OpenAI is blocked, try hf_local then mock.
                                    msg = str(e)
                                    if "Daily budget exceeded" in msg and producer.name == "openai_compat":
                                        params = dict(self._agent_base_params())
                                        params.update(agent_params or {})
                                        generated = None
                                        for nm in ["hf_local", "mock"]:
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
                                    # HF local runtime failure: fall back to mock.
                                    elif producer.name == "hf_local":
                                        params = dict(self._agent_base_params())
                                        params.update(agent_params or {})
                                        producer2 = self.agent_registry.create("mock", params)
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
                                    else:
                                        raise
                                chosen_agent = producer
                                proposal_key = f"proposal-generated-{attempt:04d}-{cand:02d}"
                                patch_text = normalize_patch_text(generated.patch_text)
                                try:
                                    self.policy.validate_patch_text(patch_text, task_type=task.task_type)
                                    # If this is a docs-ish objective, do not accept patches that don't touch docs.
                                    if baseline_verdict.status == "PASS" and self._objective_is_docsish(task.objective):
                                        touched = self.policy.touched_paths(patch_text)
                                        if not self._docsish_paths_only(touched):
                                            raise PolicyError(
                                                f"Docs objective requires touching docs/ or README.md; touched={touched!r}"
                                            )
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
                    available0 = self.inbox.list_proposals(task_id, is_consumed=self.log.is_proposal_consumed)[:50]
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
                            self.log.mark_proposal_consumed(task_id, proposal_key)
                            continue
                        acceptable.append(ev)

                    selected: tuple[str, Any, Path] | None = None
                    if acceptable:
                        best_ev = sorted(acceptable, key=lambda x: (-float(x.get("judge_score") or 0.0), str(x.get("proposal_key") or "")))[0]
                        best_key = str(best_ev.get("proposal_key") or "")
                        if best_key in cand_map:
                            prop, pp = cand_map[best_key]
                            selected = (best_key, prop, pp)
                            selected_reason = "deterministic_judge_best_score"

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
                        candidates_requested=2,
                        proposals_generated=proposals_generated,
                        proposals_rejected=proposals_rejected,
                        candidate_evaluations=candidate_evaluations,
                        selected_proposal_key=(selected[0] if selected is not None else None),
                        selected_reason=(selected_reason if selected is not None else "no_acceptable_proposal_found"),
                        signals=(
                            {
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
                    )
                    verdict, _repair_report = self._enrich_and_enforce_oracle_policy(
                        task_id=task_id, run_key=f"repair-{attempt:04d}", verdict=verdict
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
                                **verdict.model_dump(mode="json"),
                            },
                        )
                    )
                    self._emit_gate_events(task_id=task_id, verdict=verdict, kind="repair", attempt=attempt, proposal_key=proposal_key)
                    last_verdict = verdict
                    self._emit_phase(task_id=task_id, phase="VERIFY", state="ENDED", attempt=attempt, proposal_key=proposal_key, verdict_status=verdict.status)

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
                        candidates_requested=2,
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
                        # Capability token check (optional): block promotion for high-risk changes.
                        self._enforce_capability_tokens(task_id=task_id, worktree=worktree, target_branch=target_branch)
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
                            export_task_artifacts(artifacts_dir=self.paths.artifacts_dir, task_id=task_id, export_dir=export_artifacts_dir)
                        return verdict

                    src = self.log.get_proposal_source(task_id=task_id, proposal_key=proposal_key)
                    if src is not None and src[0] == "agent" and src[1]:
                        self.log.record_agent_outcome(task_type=task.task_type, agent_name=src[1], status="FAIL")
                    failure_bundle = {"verdict": verdict.model_dump(mode="json")}
                    context_path = self.context.compile(
                        task=task, verify_profile=verify_profile, failure_bundle=failure_bundle, worktree=worktree
                    )

                # If we started from a PASS baseline and never applied anything, treat as DONE.
                if baseline_verdict.status == "PASS" and not applied_any:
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
        allow_retry_failed_nodes: bool = True,
        act_on_pass: bool = False,
        export_artifacts_dir: Optional[Path] = None,
        promote_mode: str = "merge",  # "merge" | "pr"
    ) -> Verdict:
        """
        Execute a multi-step DAG plan for a task.

        If no plan exists yet, a default single-node plan is created and stored.
        Resumability: node state is persisted in SQLite and the executor will resume
        from the first runnable, non-DONE node.
        """
        self.init_repo_state()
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
                final_profile = self._load_profile(verify_profile)
                final_profile, final_env = self._prepare_profile_for_worktree(profile=final_profile, worktree=worktree)
                final = self.verify.run(
                    task_id=task_id,
                    profile=final_profile,
                    cwd=worktree,
                    extra_env=final_env,
                    run_key="final",
                    lvs=self._lvs_context(task_id=task_id),
                )
                final, _final_report = self._enrich_and_enforce_oracle_policy(task_id=task_id, run_key="final", verdict=final)
                self.log.append(Event(task_id=task_id, type="VERIFICATION_RUN", payload={"kind": "final", **final.model_dump(mode="json")}))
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
    ) -> tuple[Verdict, str]:
        """
        Run a single plan node using the existing repair loop semantics.

        Returns (last_verdict, node_status).
        """
        task_id = task.task_id
        self._check_cancel(task_id=task_id, task=task, where=f"run_plan_node:start:{node.node_id}")
        profile = self._load_profile(node.verify_profile)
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
        if baseline_verdict.status == "PASS" and not act_on_pass:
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
        )
        applied_any = False
        stuck_events = 0
        attempt_history: list[AttemptSignals] = []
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
        for attempt in range(1, max_repairs + 1):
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
                            # Node-level fallback: if hf_local fails, fall back to mock (keeps orchestrator resilient).
                            if producer.name == "hf_local":
                                params = dict(self._agent_base_params())
                                params.update(default_agent_params or {})
                                producer2 = self.agent_registry.create("mock", params)
                                self.log.append(
                                    Event(
                                        task_id=task_id,
                                        type="AGENT_CALLED",
                                        payload={
                                            "agent": producer2.name,
                                            "attempt": attempt,
                                            "candidate": c,
                                            "node_id": node.node_id,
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
                            else:
                                raise
                        chosen_agent = producer
                        chosen_agent_name = chosen_agent.name
                        proposal_key = f"{prefix}generated-{attempt:04d}-{c:02d}"
                        try:
                            self.policy.validate_patch_text(generated.patch_text)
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
                            )
                            continue

                        proposal_dict = generated.proposal.model_dump(mode="json")
                        self._persist_generated_proposal(
                            task_id=task_id,
                            proposal_key=proposal_key,
                            proposal_dict=proposal_dict,
                            patch_text=generated.patch_text,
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
            available0 = self.inbox.list_proposals(task_id, is_consumed=self.log.is_proposal_consumed, prefix=prefix)[:50]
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

            selected: tuple[str, Any, Path] | None = None
            if acceptable:
                best_ev = sorted(acceptable, key=lambda x: (-float(x.get("judge_score") or 0.0), str(x.get("proposal_key") or "")))[0]
                best_key = str(best_ev.get("proposal_key") or "")
                if best_key in cand_map:
                    prop, pp = cand_map[best_key]
                    selected = (best_key, prop, pp)
                    selected_reason = "deterministic_judge_best_score"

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

            self._write_decision_record(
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
                selected_proposal_key=proposal_key,
                selected_reason=selected_reason,
                outcome_ref=outcome_ref,
                signals={
                    "node_id": node.node_id,
                    "baseline_status": baseline_verdict.status,
                    "repair_status": verdict.status,
                    "verify_bundle": bundle_name,
                    "decision_record_path": str(decision_path),
                    "observation_delta_json": (str(obs_json_path) if obs_json_path is not None else None),
                    "risk": {
                        "risk_tier": r0.risk_tier,
                        "risk_reasons": list(r0.reasons or []),
                        "public_api_changed": bool(r0.public_api_changed),
                        "dependency_changed": bool(r0.dependency_changed),
                        "config_changed": bool(r0.config_changed),
                    },
                },
            )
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
                except Exception:
                    pass
                return verdict, "DONE"

            failure_bundle = {"verdict": verdict.model_dump(mode="json")}
            context_path = self.context.compile(
                task=task,
                verify_profile=node.verify_profile,
                failure_bundle=failure_bundle,
                worktree=worktree,
                plan=plan,
                node=node,
            )

        if baseline_verdict.status == "PASS" and not applied_any:
            # Baseline passed and we didn't apply anything: treat as DONE (and persist DONE state).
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


