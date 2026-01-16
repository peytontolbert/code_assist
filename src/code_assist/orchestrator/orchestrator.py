from __future__ import annotations

import json
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional

from code_assist.agents.base import WorkAgent
from code_assist.agents.registry import AgentRegistry
from code_assist.orchestrator.context_pack import ContextPackCompiler
from code_assist.orchestrator.event_log import SQLiteEventLog
from code_assist.orchestrator.git_ops import GitError, is_git_repo
from code_assist.orchestrator.inbox import ProposalInbox
from code_assist.orchestrator.lock import repo_lock
from code_assist.orchestrator.models import Event, Task, VerifyProfile, Verdict
from code_assist.orchestrator.policy import PolicyEngine, PolicyError
from code_assist.orchestrator.verification import VerificationRunner
from code_assist.orchestrator.workspace import WorkspaceManager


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
        self.log = SQLiteEventLog(self.paths.db_path)
        self.workspace = WorkspaceManager(self.repo, self.paths.state_dir)
        self.inbox = ProposalInbox(self.paths.inbox_dir)
        self.verify = VerificationRunner(self.paths.artifacts_dir)
        self.context = ContextPackCompiler(self.repo, self.paths.artifacts_dir, self.paths.profiles_dir)
        self.agent = agent
        self.policy = PolicyEngine()
        self.agent_registry = AgentRegistry()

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
            orch.agent = orch.agent_registry.create(agent)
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
        self.workspace.ensure_dirs()
        self.log.ensure_schema()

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

    def create_task(self, *, objective: str, task_type: str = "bugfix") -> Task:
        self.init_repo_state()
        # Stable, simple ID scheme for now.
        existing = list(self.paths.artifacts_dir.glob("T-*"))
        n = len(existing) + 1
        task_id = f"T-{n:04d}"
        task = Task(task_id=task_id, objective=objective, task_type=task_type, status="INTAKE")
        self.log.upsert_task(task)
        self.log.append(Event(task_id=task_id, type="TASK_CREATED", payload=task.model_dump(mode="json")))
        (self.paths.inbox_dir / task_id).mkdir(parents=True, exist_ok=True)
        return task

    def _load_profile(self, name: str) -> VerifyProfile:
        path = self.paths.profiles_dir / f"{name}.json"
        if not path.exists():
            raise FileNotFoundError(f"Verification profile not found: {path}")
        return VerifyProfile.model_validate_json(path.read_text(encoding="utf-8"))

    def _apply_patch_and_commit(self, *, worktree: Path, patch_path: Path, message: str) -> None:
        patch_text = Path(patch_path).read_text(encoding="utf-8", errors="replace")
        self.policy.validate_patch_text(patch_text)
        # Apply patch using git to preserve semantics.
        # Then stage ONLY touched paths (prevents committing unrelated artifacts
        # created during verification, e.g. __pycache__).
        proc = subprocess.run(
            ["git", "apply", "--whitespace=nowarn", str(patch_path)],
            cwd=str(worktree),
            capture_output=True,
            text=True,
        )
        if proc.returncode != 0:
            raise GitError(f"git apply failed\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}")
        touched = self.policy.touched_paths(patch_text)
        if touched:
            subprocess.run(["git", "add", "-A", "--", *touched], cwd=str(worktree), check=True)
        subprocess.run(["git", "commit", "--no-gpg-sign", "-m", message], cwd=str(worktree), check=True)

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
    ) -> Verdict:
        self.init_repo_state()
        with repo_lock(self.paths.lock_path):
            task = self.log.get_task(task_id)
            if task is None:
                raise KeyError(f"Unknown task_id: {task_id}")

            profile = self._load_profile(verify_profile)
            worktree = self.workspace.ensure_worktree(task_id, base_branch=target_branch)
            self.log.append(Event(task_id=task_id, type="WORKTREE_READY", payload={"path": str(worktree)}))

            # Baseline verification (no mutation).
            task.status = "EVALUATE"
            self.log.upsert_task(task)
            baseline_verdict = self.verify.run(task_id=task_id, profile=profile, cwd=worktree)
            self.log.append(
                Event(task_id=task_id, type="VERIFICATION_RUN", payload={"kind": "baseline", **baseline_verdict.model_dump(mode="json")})
            )
            if baseline_verdict.status == "PASS":
                task.status = "DONE"
                self.log.upsert_task(task)
                return baseline_verdict

            last_verdict: Verdict = baseline_verdict
            failure_bundle: dict[str, Any] | None = {"verdict": baseline_verdict.model_dump(mode="json")}
            context_path = self.context.compile(task=task, verify_profile=verify_profile, failure_bundle=failure_bundle, worktree=worktree)

            for attempt in range(1, max_repairs + 1):
                # If there is no queued proposal, optionally ask the agent to generate one and write it into the inbox.
                nxt = self.inbox.next_proposal(task_id, is_consumed=self.log.is_proposal_consumed)
                if nxt is None:
                    chosen_agent = self.agent
                    chosen_agent_name: str | None = None
                    if agent:
                        chosen_agent_name = agent
                    elif chosen_agent is None:
                        # Auto-route: use the best known agent for this task type (if we have stats).
                        chosen_agent_name = self.log.best_agent_for_task_type(task_type=task.task_type, min_trials=3)

                    if chosen_agent_name is not None:
                        chosen_agent = self.agent_registry.create(chosen_agent_name, agent_params or {})

                    if chosen_agent is not None:
                        self.log.append(
                            Event(
                                task_id=task_id,
                                type="AGENT_CALLED",
                                payload={"agent": chosen_agent.name, "attempt": attempt, "context_pack": str(context_path)},
                            )
                        )
                        generated = chosen_agent.propose_fix(
                            task_id=task_id,
                            repo_root=self.repo,
                            worktree=worktree,
                            context_pack_path=context_path,
                            attempt=attempt,
                        )
                        proposal_key = f"proposal-generated-{attempt:04d}"
                        try:
                            self.policy.validate_patch_text(generated.patch_text)
                        except PolicyError as e:
                            self.log.append(
                                Event(
                                    task_id=task_id,
                                    type="PROPOSAL_REJECTED",
                                    payload={"proposal_key": proposal_key, "reason": str(e), "agent": chosen_agent.name},
                                )
                            )
                            self.log.record_agent_outcome(task_type=task.task_type, agent_name=chosen_agent.name, status="FAIL")
                            # Mark it as consumed so we don't repeatedly try to apply a forbidden patch.
                            self.log.mark_proposal_consumed(task_id, proposal_key)
                            # Recompile context with the rejection reason.
                            failure_bundle = {"verdict": last_verdict.model_dump(mode="json"), "policy_rejection": str(e)}
                            context_path = self.context.compile(
                                task=task, verify_profile=verify_profile, failure_bundle=failure_bundle, worktree=worktree
                            )
                            continue

                        proposal_dict = generated.proposal.model_dump(mode="json")
                        self._persist_generated_proposal(
                            task_id=task_id,
                            proposal_key=proposal_key,
                            proposal_dict=proposal_dict,
                            patch_text=generated.patch_text,
                        )
                        self.log.set_proposal_source(
                            task_id=task_id, proposal_key=proposal_key, source_type="agent", source_name=chosen_agent.name
                        )
                        self.log.append(
                            Event(
                                task_id=task_id,
                                type="AGENT_PROPOSAL_WRITTEN",
                                payload={"proposal_key": proposal_key, "agent": chosen_agent.name},
                            )
                        )

                # Consume next available proposal (inbox or generated).
                nxt = self.inbox.next_proposal(task_id, is_consumed=self.log.is_proposal_consumed)
                if nxt is None:
                    break
                proposal_key, proposal, patch_path = nxt

                # If it came from the inbox, ensure we at least tag the source (once).
                if self.log.get_proposal_source(task_id=task_id, proposal_key=proposal_key) is None:
                    self.log.set_proposal_source(task_id=task_id, proposal_key=proposal_key, source_type="inbox", source_name=None)

                self.log.append(
                    Event(
                        task_id=task_id,
                        type="PROPOSAL_ACCEPTED",
                        payload={"proposal_key": proposal_key, **proposal.model_dump(mode="json")},
                    )
                )

                task.status = "REPAIR"
                self.log.upsert_task(task)

                self._apply_patch_and_commit(
                    worktree=worktree,
                    patch_path=patch_path,
                    message=f"{proposal_key}: {proposal.summary}",
                )
                self.log.mark_proposal_consumed(task_id, proposal_key)
                self.log.append(
                    Event(task_id=task_id, type="PROPOSAL_APPLIED", payload={"proposal_key": proposal_key, "patch_path": str(patch_path)})
                )

                task.status = "EVALUATE"
                self.log.upsert_task(task)
                verdict = self.verify.run(task_id=task_id, profile=profile, cwd=worktree)
                self.log.append(
                    Event(
                        task_id=task_id,
                        type="VERIFICATION_RUN",
                        payload={"kind": "repair", "attempt": attempt, "proposal_key": proposal_key, **verdict.model_dump(mode="json")},
                    )
                )
                last_verdict = verdict

                if verdict.status == "PASS":
                    task.status = "PROMOTE"
                    self.log.upsert_task(task)
                    merge_commit = self.workspace.merge_to_target(task_id, target_branch, message=f"promote {task_id}")
                    self.log.append(
                        Event(task_id=task_id, type="PROMOTED", payload={"target_branch": target_branch, "merge_commit": merge_commit})
                    )
                    src = self.log.get_proposal_source(task_id=task_id, proposal_key=proposal_key)
                    if src is not None and src[0] == "agent" and src[1]:
                        self.log.record_agent_outcome(task_type=task.task_type, agent_name=src[1], status="PASS")
                    task.status = "DONE"
                    self.log.upsert_task(task)
                    return verdict

                src = self.log.get_proposal_source(task_id=task_id, proposal_key=proposal_key)
                if src is not None and src[0] == "agent" and src[1]:
                    self.log.record_agent_outcome(task_type=task.task_type, agent_name=src[1], status="FAIL")
                failure_bundle = {"verdict": verdict.model_dump(mode="json")}
                context_path = self.context.compile(
                    task=task, verify_profile=verify_profile, failure_bundle=failure_bundle, worktree=worktree
                )

            task.status = "FAILED"
            self.log.upsert_task(task)
            return last_verdict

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


