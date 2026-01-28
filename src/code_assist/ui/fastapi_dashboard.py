from __future__ import annotations

import json
import threading
import time
import uuid
from dataclasses import dataclass, field
from importlib import resources as importlib_resources
from pathlib import Path
from typing import Any

from code_assist.orchestrator.budget import spent_usd_today
from code_assist.orchestrator.git_ops import is_git_repo
from code_assist.orchestrator.orchestrator import Orchestrator
from code_assist.orchestrator.models import Event
from code_assist.orchestrator.worker_queue import FileWorkerQueue, WorkItem
from code_assist.orchestrator.git_ops import git as _git
from code_assist.orchestrator.retention import compress_task_logs


def _read_dashboard_asset(name: str) -> bytes:
    """
    Load dashboard static assets as package data.

    This supports both editable/source checkouts and installed distributions.
    """
    safe = str(name or "").strip().lstrip("/").replace("\\", "/")
    if safe != name or "/" in safe or safe in {"", ".", ".."}:
        raise FileNotFoundError("invalid_asset_name")
    try:
        return importlib_resources.files("code_assist.ui").joinpath("dashboard_assets", safe).read_bytes()
    except Exception:
        # Best-effort fallback for environments where package-data isn't present.
        p = Path(__file__).resolve().parent / "dashboard_assets" / safe
        return p.read_bytes()


@dataclass
class Job:
    job_id: str
    status: str  # queued|running|done|error
    project_id: str | None = None
    started_at: float | None = None
    finished_at: float | None = None
    result: dict[str, Any] | None = None
    error: str | None = None


@dataclass(frozen=True)
class Project:
    project_id: str
    path: str


@dataclass
class ProjectState:
    project_id: str
    repo: Path
    orch: Orchestrator
    queue: FileWorkerQueue
    settings: dict[str, Any] = field(default_factory=dict)


class DashboardState:
    def __init__(self):
        self.projects: dict[str, ProjectState] = {}
        self.jobs: dict[str, Job] = {}
        self._lock = threading.Lock()

    def add_project(self, repo: Path) -> str:
        repo = repo.resolve()
        if not repo.exists() or not repo.is_dir():
            raise ValueError("repo_path_not_found")
        # Accept any path inside a git worktree; normalize to repo root.
        if not is_git_repo(repo):
            raise ValueError("not_a_git_repo (path must be a git repo/worktree)")
        try:
            top = _git(repo, ["rev-parse", "--show-toplevel"], cwd=repo)
            repo = Path(top).resolve()
        except Exception:
            pass
        orch = Orchestrator.for_repo(repo)
        orch.init_repo_state()
        pid = uuid.uuid4().hex[:10]
        ps = ProjectState(
            project_id=pid,
            repo=repo,
            orch=orch,
            queue=FileWorkerQueue(repo / ".code_assist" / "queue.jsonl"),
            settings={
                # UI-only toggles (persisted in memory per dashboard instance).
                "auto_accept": False,
                "voice_mode": False,
                # Orchestrator governance toggles (applied by setting env vars around runs).
                "enable_risk_bundles": False,
                "require_typed_ops": False,
                "require_evidence_block": False,
                "enforce_capability_tokens": False,
            },
        )
        with self._lock:
            self.projects[pid] = ps
        return pid

    def list_projects(self) -> list[Project]:
        with self._lock:
            items = list(self.projects.values())
        return [Project(project_id=p.project_id, path=str(p.repo)) for p in items]

    def get_project(self, project_id: str) -> ProjectState:
        with self._lock:
            ps = self.projects.get(project_id)
        if ps is None:
            raise KeyError("unknown_project")
        return ps

    def start_job(self, fn) -> str:
        job_id = uuid.uuid4().hex[:12]
        job = Job(job_id=job_id, status="queued")
        with self._lock:
            self.jobs[job_id] = job

        def runner() -> None:
            job.status = "running"
            job.started_at = time.time()
            try:
                job.result = fn()
                job.status = "done"
            except Exception as e:
                job.status = "error"
                job.error = str(e)
            finally:
                job.finished_at = time.time()

        threading.Thread(target=runner, daemon=True).start()
        return job_id


def create_app(*, repo: Path | None = None, fs_root: Path | None = None):
    try:
        from fastapi import FastAPI, HTTPException, Request
        from fastapi.responses import HTMLResponse, Response, StreamingResponse
    except Exception as e:  # pragma: no cover
        raise RuntimeError("FastAPI dashboard requires: pip install 'code-assist[ui]'") from e

    # FastAPI/Pydantic may resolve annotations using module globals; ensure these names exist.
    # (With `from __future__ import annotations`, return types become forward refs like "Response".)
    globals()["Response"] = Response
    globals()["HTMLResponse"] = HTMLResponse
    globals()["StreamingResponse"] = StreamingResponse
    globals()["Request"] = Request

    state = DashboardState()
    if repo is not None:
        try:
            state.add_project(Path(repo))
        except Exception:
            # Best-effort seed; UI can add projects later.
            pass
    app = FastAPI(title="code-assist dashboard", version="0.1")
    # Folder picker root:
    # - default: /data (fits this environment)
    # - override: fs_root argument or CODE_ASSIST_DASHBOARD_FS_ROOT env var
    import os

    if fs_root is None:
        env_root = str(os.environ.get("CODE_ASSIST_DASHBOARD_FS_ROOT") or "").strip()
        fs_root = Path(env_root) if env_root else Path("/data")
    fs_root = fs_root.resolve(strict=False)

    @app.get("/", response_class=HTMLResponse)
    def index() -> Response:
        # Avoid sticky browser caching during active development.
        return Response(
            content=_read_dashboard_asset("index.html"),
            media_type="text/html; charset=utf-8",
            headers={"Cache-Control": "no-store, max-age=0"},
        )

    @app.get("/assets/dashboard.css")
    def dashboard_css() -> Response:
        return Response(
            content=_read_dashboard_asset("dashboard.css"),
            media_type="text/css; charset=utf-8",
            headers={"Cache-Control": "no-store, max-age=0"},
        )

    @app.get("/assets/dashboard.js")
    def dashboard_js() -> Response:
        return Response(
            content=_read_dashboard_asset("dashboard.js"),
            media_type="application/javascript; charset=utf-8",
            headers={"Cache-Control": "no-store, max-age=0"},
        )

    @app.get("/api/status")
    def status() -> dict[str, Any]:
        return {
            "projects": [p.__dict__ for p in state.list_projects()],
        }

    @app.get("/api/projects")
    def projects() -> dict[str, Any]:
        return {"projects": [p.__dict__ for p in state.list_projects()]}

    @app.post("/api/projects")
    def add_project(payload: dict[str, Any]) -> dict[str, Any]:
        path = str(payload.get("path") or "").strip()
        if not path:
            raise HTTPException(status_code=400, detail="path_required")
        try:
            pid = state.add_project(Path(path))
            return {"project_id": pid}
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e)) from e

    @app.get("/api/project/{project_id}/settings")
    def get_settings(project_id: str) -> dict[str, Any]:
        ps = state.get_project(project_id)
        return {"settings": dict(ps.settings or {})}

    @app.post("/api/project/{project_id}/settings")
    def set_settings(project_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        ps = state.get_project(project_id)
        s = payload.get("settings")
        if not isinstance(s, dict):
            raise HTTPException(status_code=400, detail="settings_required")
        # Only allow known keys.
        allow = {
            "auto_accept",
            "voice_mode",
            "enable_risk_bundles",
            "require_typed_ops",
            "require_evidence_block",
            "enforce_capability_tokens",
        }
        merged = dict(ps.settings or {})
        for k, v in s.items():
            if k not in allow:
                continue
            merged[k] = bool(v)
        ps.settings = merged
        return {"settings": dict(ps.settings or {})}

    def _with_project_env(ps: ProjectState, fn):
        """
        Best-effort: apply per-project UI settings by temporarily setting env vars for the duration
        of a task-run job. Thread-safe enough for a single-user dashboard; avoid using in multi-tenant deployments.
        """
        import os

        mapping = {
            "enable_risk_bundles": ("CODE_ASSIST_ENABLE_RISK_BUNDLES", "1"),
            "require_typed_ops": ("CODE_ASSIST_REQUIRE_TYPED_OPS", "1"),
            "require_evidence_block": ("CODE_ASSIST_REQUIRE_EVIDENCE_BLOCK", "1"),
            "enforce_capability_tokens": ("CODE_ASSIST_ENFORCE_CAPABILITY_TOKENS", "1"),
        }
        prev: dict[str, str | None] = {}
        try:
            for key, (envk, onval) in mapping.items():
                prev[envk] = os.environ.get(envk)
                if bool((ps.settings or {}).get(key, False)):
                    os.environ[envk] = onval
                else:
                    if envk in os.environ:
                        os.environ.pop(envk, None)
            return fn()
        finally:
            for envk, val in prev.items():
                if val is None:
                    os.environ.pop(envk, None)
                else:
                    os.environ[envk] = val

    def _workspace_root(ps: ProjectState, *, task_id: str | None) -> Path:
        # Prefer the task worktree when it exists; fall back to repo root.
        if task_id:
            try:
                wt = ps.orch.workspace.worktree_path(task_id).resolve(strict=False)
                if wt.exists() and wt.is_dir():
                    return wt
            except Exception:
                pass
        return ps.repo.resolve(strict=False)

    def _safe_workspace_path(ps: ProjectState, *, task_id: str | None, relpath: str) -> Path:
        base = _workspace_root(ps, task_id=task_id)
        raw = str(relpath or "").strip()
        # Treat both '/' and '\\' as separators to prevent traversal across platforms.
        norm = raw.replace("\\", "/")
        if raw.startswith("/") or raw.startswith("\\") or ".." in norm.split("/"):
            raise HTTPException(status_code=400, detail="invalid_path")
        p = (base / raw).resolve(strict=False)
        if not p.is_relative_to(base):
            raise HTTPException(status_code=400, detail="path_outside_workspace")
        # Hide orchestrator internals + git metadata
        try:
            rp = str(p.relative_to(base))
        except Exception:
            rp = raw
        if rp.startswith(".git") or rp.startswith(".code_assist"):
            raise HTTPException(status_code=403, detail="forbidden_path")
        return p

    @app.get("/api/project/{project_id}/workspace/root")
    def workspace_root(project_id: str, task_id: str | None = None) -> dict[str, Any]:
        ps = state.get_project(project_id)
        root = _workspace_root(ps, task_id=task_id)
        return {"root": str(root)}

    @app.get("/api/project/{project_id}/workspace/list")
    def workspace_list(
        project_id: str, task_id: str | None = None, path: str | None = None, show_hidden: bool = False
    ) -> dict[str, Any]:
        ps = state.get_project(project_id)
        base = _workspace_root(ps, task_id=task_id)
        rel = str(path or "").strip()
        if rel == "":
            p = base
        else:
            p = _safe_workspace_path(ps, task_id=task_id, relpath=rel)
        if not p.exists() or not p.is_dir():
            raise HTTPException(status_code=404, detail="not_a_directory")
        entries: list[dict[str, Any]] = []
        try:
            kids = list(p.iterdir())
        except PermissionError as e:
            raise HTTPException(status_code=403, detail="permission_denied") from e
        for k in sorted(kids, key=lambda x: x.name.casefold()):
            try:
                # Hide dotfiles by default; many repos want them visible sometimes (e.g. .env, .python-version).
                # Always hide orchestrator/git internals regardless.
                if k.name in {".git", ".code_assist"}:
                    continue
                if k.name.startswith(".") and not bool(show_hidden):
                    continue
                if k.name in {"__pycache__", "node_modules"}:
                    continue
                kp = k.resolve(strict=False)
                if not kp.is_relative_to(base):
                    continue
                relp = str(kp.relative_to(base))
                if relp.startswith(".git") or relp.startswith(".code_assist"):
                    continue
                kind = "dir" if kp.is_dir() else "file"
                entries.append({"name": k.name, "path": relp, "kind": kind})
            except Exception:
                continue
        return {"root": str(base), "path": str(p.relative_to(base)) if p != base else "", "entries": entries}

    @app.get("/api/project/{project_id}/workspace/read")
    def workspace_read(project_id: str, task_id: str | None = None, path: str | None = None) -> dict[str, Any]:
        ps = state.get_project(project_id)
        if not path:
            raise HTTPException(status_code=400, detail="path_required")
        p = _safe_workspace_path(ps, task_id=task_id, relpath=str(path))
        if not p.exists() or not p.is_file():
            raise HTTPException(status_code=404, detail="file_not_found")
        # Limit size; refuse obvious binary.
        max_bytes = 350_000
        b = p.read_bytes()
        if b"\x00" in b[:2048]:
            raise HTTPException(status_code=415, detail="binary_file")
        truncated = False
        if len(b) > max_bytes:
            b = b[:max_bytes]
            truncated = True
        txt = b.decode("utf-8", errors="replace")
        # Return path relative to workspace root for stable tab IDs.
        base = _workspace_root(ps, task_id=task_id)
        relp = str(p.resolve(strict=False).relative_to(base))
        return {"path": relp, "content": txt, "truncated": truncated, "bytes": int(len(b))}

    @app.get("/api/project/{project_id}/task/{task_id}/diff")
    def task_diff(project_id: str, task_id: str, target_branch: str = "main") -> dict[str, Any]:
        ps = state.get_project(project_id)
        wt = _workspace_root(ps, task_id=task_id)
        # If worktree doesn't exist, return empty.
        if wt == ps.repo:
            return {"diff": ""}
        try:
            diff = _git(wt, ["diff", f"{target_branch}..HEAD"], cwd=wt)
        except Exception:
            diff = ""
        return {"diff": diff}

    @app.get("/api/project/{project_id}/task/{task_id}/messages")
    def get_messages(project_id: str, task_id: str, limit: int = 200) -> dict[str, Any]:
        ps = state.get_project(project_id)
        if ps.orch.log.get_task(task_id) is None:
            raise HTTPException(status_code=404, detail="unknown_task")
        evs = ps.orch.log.list_events(task_id, limit=max(1, min(2000, int(limit))))
        msgs: list[dict[str, Any]] = []
        for e in evs:
            if e.type != "TASK_MESSAGE":
                continue
            p = e.payload if isinstance(e.payload, dict) else {}
            msgs.append(
                {
                    "ts": e.ts.isoformat(),
                    "role": p.get("role"),
                    "content": p.get("content"),
                    "meta": {k: v for k, v in p.items() if k not in {"role", "content"}},
                }
            )
        return {"messages": msgs}

    @app.post("/api/project/{project_id}/task/{task_id}/messages")
    def post_message(project_id: str, task_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        ps = state.get_project(project_id)
        if ps.orch.log.get_task(task_id) is None:
            raise HTTPException(status_code=404, detail="unknown_task")
        role = str(payload.get("role") or "user").strip()
        content = str(payload.get("content") or "").rstrip()
        if not content:
            raise HTTPException(status_code=400, detail="content_required")
        # Preserve structured metadata for context packs (e.g. oracle_question kinds, context_files).
        meta_raw = {k: v for k, v in (payload or {}).items() if k not in {"role", "content"}}

        # Minimal allowlist + sanitization to avoid huge/unbounded payloads.
        meta: dict[str, Any] = {}
        if isinstance(meta_raw.get("kind"), str):
            meta["kind"] = str(meta_raw["kind"])[:80]
        if meta_raw.get("blocking") is not None:
            meta["blocking"] = bool(meta_raw.get("blocking"))
        if meta_raw.get("sla_hours") is not None:
            try:
                meta["sla_hours"] = float(meta_raw.get("sla_hours"))
            except Exception:
                pass
        if isinstance(meta_raw.get("context_files"), list):
            cfs: list[str] = []
            for x in meta_raw.get("context_files") or []:
                if not isinstance(x, str):
                    continue
                s = x.strip()
                if not s:
                    continue
                # Keep paths reasonably sized; these are usually workspace-relative.
                cfs.append(s[:400])
                if len(cfs) >= 25:
                    break
            if cfs:
                meta["context_files"] = cfs

        ps.orch.log.append(Event(task_id=task_id, type="TASK_MESSAGE", payload={"role": role, "content": content, **meta}))
        return {"ok": True}

    def _safe_fs_dir(path: str | None) -> Path:
        raw = str(path or "").strip()
        if not raw:
            p = fs_root
        else:
            # Treat both '/' and '\\' as separators so traversal attempts are rejected consistently
            # across platforms and clients.
            if ".." in raw.replace("\\", "/").split("/"):
                raise HTTPException(status_code=400, detail="invalid_path")
            req = Path(raw)
            if not req.is_absolute():
                req = fs_root / req
            p = req.resolve(strict=False)
        if not p.is_relative_to(fs_root):
            raise HTTPException(status_code=400, detail=f"path_outside_root ({fs_root})")
        if not p.exists():
            raise HTTPException(status_code=404, detail="path_not_found")
        if not p.is_dir():
            raise HTTPException(status_code=400, detail="not_a_directory")
        return p

    @app.get("/api/fs/list")
    def fs_list(path: str | None = None) -> dict[str, Any]:
        """
        List directories under the configured root (folder picker).
        Security: rejects traversal and symlink escapes via resolve()+is_relative_to().
        """
        p = _safe_fs_dir(path)
        parent: str | None = None
        try:
            if p != fs_root:
                par = p.parent.resolve(strict=False)
                if par.is_relative_to(fs_root):
                    parent = str(par)
        except Exception:
            parent = None

        entries: list[dict[str, Any]] = []
        try:
            kids = list(p.iterdir())
        except PermissionError as e:
            raise HTTPException(status_code=403, detail="permission_denied") from e

        for k in sorted(kids, key=lambda x: x.name.casefold()):
            try:
                if k.name.startswith("."):
                    continue
                if not k.is_dir():
                    continue
                kp = k.resolve(strict=False)
                # Skip symlink escapes so the UI can't even "see" them.
                if not kp.is_relative_to(fs_root):
                    continue
                entries.append({"name": k.name, "path": str(kp), "kind": "dir"})
            except Exception:
                continue

        return {"root": str(fs_root), "path": str(p), "parent": parent, "entries": entries}

    @app.get("/api/project/{project_id}/status")
    def project_status(project_id: str) -> dict[str, Any]:
        ps = state.get_project(project_id)
        spent = spent_usd_today(db_path=ps.orch.paths.db_path)
        limit = float(ps.orch.config.daily_budget_usd)
        return {
            "project_id": project_id,
            "repo": str(ps.repo),
            "config_path": str(ps.orch.config_path) if ps.orch.config_path else None,
            "openai_enabled": bool(ps.orch.config.openai.enabled),
            "budget": {
                "day_budget_usd": float(limit),
                "spent_usd_today": float(spent),
                "remaining_usd": float(max(0.0, float(limit) - float(spent))),
            },
        }

    @app.get("/api/project/{project_id}/tasks")
    def tasks(project_id: str) -> dict[str, Any]:
        ps = state.get_project(project_id)
        return {"tasks": [t.model_dump(mode="json") for t in ps.orch.log.list_tasks()]}

    @app.post("/api/project/{project_id}/tasks")
    def create_task(project_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        ps = state.get_project(project_id)
        objective = str(payload.get("objective") or "").strip()
        task_type = str(payload.get("task_type") or "bugfix").strip()
        auto_run = bool(payload.get("auto_run") if payload.get("auto_run") is not None else True)
        if not objective:
            raise HTTPException(status_code=400, detail="objective_required")
        task = ps.orch.create_task(objective=objective, task_type=task_type)
        out: dict[str, Any] = {"task": task.model_dump(mode="json")}
        if auto_run:
            ps.orch.clear_cancel(task_id=task.task_id)

            def do_work() -> dict[str, Any]:
                def _inner() -> dict[str, Any]:
                    v = ps.orch.run_task(
                        task_id=task.task_id,
                        verify_profile="default",
                        target_branch="main",
                        max_repairs=5,
                        agent=None,
                        agent_params=None,
                        act_on_pass=bool((ps.settings or {}).get("auto_accept", False)),
                    )
                    return {"task_id": task.task_id, "verdict": v.model_dump(mode="json")}

                return _with_project_env(ps, _inner)

            job_id = state.start_job(do_work)
            with state._lock:
                j = state.jobs.get(job_id)
                if j is not None:
                    j.project_id = project_id
            out["job_id"] = job_id
        return out

    @app.post("/api/project/{project_id}/task/{task_id}/run")
    def run_task_now(project_id: str, task_id: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        ps = state.get_project(project_id)
        if ps.orch.log.get_task(task_id) is None:
            raise HTTPException(status_code=404, detail="unknown_task")
        ps.orch.clear_cancel(task_id=task_id)

        p = payload or {}

        def do_work() -> dict[str, Any]:
            def _inner() -> dict[str, Any]:
                v = ps.orch.run_task(
                    task_id=task_id,
                    verify_profile=str(p.get("verify_profile") or "default"),
                    target_branch=str(p.get("target_branch") or "main"),
                    max_repairs=int(p.get("max_repairs") or 5),
                    agent=(str(p.get("agent")) if p.get("agent") else None),
                    agent_params=None,
                    act_on_pass=bool(p.get("act_on_pass")) if p.get("act_on_pass") is not None else bool((ps.settings or {}).get("auto_accept", False)),
                )
                return {"task_id": task_id, "verdict": v.model_dump(mode="json")}

            return _with_project_env(ps, _inner)

        job_id = state.start_job(do_work)
        with state._lock:
            j = state.jobs.get(job_id)
            if j is not None:
                j.project_id = project_id
        return {"job_id": job_id}

    @app.post("/api/project/{project_id}/task/{task_id}/interrupt")
    def interrupt_task(project_id: str, task_id: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        """
        Human-in-loop helper: request cancellation of a currently running task, wait for it to stop,
        then restart the run so newly posted TASK_MESSAGE events are incorporated.
        """
        ps = state.get_project(project_id)
        if ps.orch.log.get_task(task_id) is None:
            raise HTTPException(status_code=404, detail="unknown_task")

        p = payload or {}
        wait_seconds = float(p.get("wait_seconds") or 60.0)
        wait_seconds = float(max(1.0, min(600.0, wait_seconds)))

        def do_work() -> dict[str, Any]:
            # Best-effort cancel signal for the currently running task.
            ps.orch.request_cancel(task_id=task_id)

            # Wait for the task to stop (or become human-blocked) before restarting; otherwise clearing
            # the cancel request could let the existing run continue.
            deadline = time.time() + wait_seconds
            while time.time() < deadline:
                t = ps.orch.log.get_task(task_id)
                if t is None:
                    raise RuntimeError("unknown_task")
                if t.status in {"DONE", "FAILED", "CANCELLED", "WAITING_HUMAN"}:
                    break
                time.sleep(0.25)
            else:
                raise RuntimeError("interrupt_timeout")

            def _inner() -> dict[str, Any]:
                ps.orch.clear_cancel(task_id=task_id)
                v = ps.orch.run_task(
                    task_id=task_id,
                    verify_profile=str(p.get("verify_profile") or "default"),
                    target_branch=str(p.get("target_branch") or "main"),
                    max_repairs=int(p.get("max_repairs") or 5),
                    agent=(str(p.get("agent")) if p.get("agent") else None),
                    agent_params=None,
                    act_on_pass=bool(p.get("act_on_pass")) if p.get("act_on_pass") is not None else bool((ps.settings or {}).get("auto_accept", False)),
                )
                return {"task_id": task_id, "verdict": v.model_dump(mode="json")}

            return _with_project_env(ps, _inner)

        job_id = state.start_job(do_work)
        with state._lock:
            j = state.jobs.get(job_id)
            if j is not None:
                j.project_id = project_id
        return {"job_id": job_id}

    @app.post("/api/project/{project_id}/task/{task_id}/cancel")
    def cancel_task(project_id: str, task_id: str) -> dict[str, Any]:
        ps = state.get_project(project_id)
        if ps.orch.log.get_task(task_id) is None:
            raise HTTPException(status_code=404, detail="unknown_task")
        p = ps.orch.request_cancel(task_id=task_id)
        return {"cancel_requested": True, "path": str(p)}

    @app.post("/api/project/{project_id}/task/{task_id}/force-stop")
    def force_stop_task(project_id: str, task_id: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        """
        Emergency/manual override: mark a task as terminal (FAILED/CANCELLED/DONE) so it no longer shows as "running".

        Note: this does NOT terminate an already-running Python process. Use /cancel for best-effort cancellation first.
        """
        ps = state.get_project(project_id)
        task = ps.orch.log.get_task(task_id)
        if task is None:
            raise HTTPException(status_code=404, detail="unknown_task")

        p = payload or {}
        desired = str(p.get("status") or "FAILED").strip().upper()
        if desired not in {"FAILED", "CANCELLED", "DONE"}:
            raise HTTPException(status_code=400, detail="invalid_status (use FAILED|CANCELLED|DONE)")
        reason = p.get("reason")

        # Best-effort: set cancel flag so any in-flight run can observe it.
        try:
            ps.orch.request_cancel(task_id=task_id)
        except Exception:
            pass

        prev = str(task.status)
        task.status = desired  # type: ignore[assignment]
        ps.orch.log.upsert_task(task)
        try:
            ps.orch.log.append(
                Event(
                    task_id=task_id,
                    type="TASK_FORCE_STOPPED",
                    payload={"from": prev, "to": desired, "reason": (str(reason) if reason is not None else None)},
                )
            )
        except Exception:
            pass

        return {"task_id": task_id, "from": prev, "to": desired, "ok": True}

    @app.post("/api/project/{project_id}/task/{task_id}/clear")
    def clear_task(project_id: str, task_id: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        ps = state.get_project(project_id)
        task = ps.orch.log.get_task(task_id)
        if task is None:
            raise HTTPException(status_code=404, detail="unknown_task")
        # Only clear tasks that are not actively executing.
        if task.status not in {"CANCELLED", "FAILED", "DONE"}:
            raise HTTPException(status_code=409, detail=f"task_not_stopped (status={task.status})")

        p = payload or {}
        delete_branch = bool(p.get("delete_branch") or False)
        compress_logs = bool(p.get("compress_logs") if p.get("compress_logs") is not None else True)

        cleared_worktree = False
        deleted_branch = False
        files_compressed = 0
        try:
            ps.orch.workspace.remove_worktree(task_id)
            cleared_worktree = True
        except Exception:
            cleared_worktree = False

        if delete_branch:
            try:
                ps.orch.workspace.delete_task_branch(task_id)
                deleted_branch = True
            except Exception:
                deleted_branch = False

        if compress_logs:
            try:
                files_compressed = compress_task_logs(artifacts_dir=ps.orch.paths.artifacts_dir, task_id=task_id)
            except Exception:
                files_compressed = 0

        try:
            ps.orch.log.append(
                Event(
                    task_id=task_id,
                    type="TASK_CLEARED",
                    payload={
                        "cleared_worktree": cleared_worktree,
                        "deleted_branch": deleted_branch,
                        "files_compressed": files_compressed,
                    },
                )
            )
        except Exception:
            pass

        return {
            "task_id": task_id,
            "cleared_worktree": cleared_worktree,
            "deleted_branch": deleted_branch,
            "files_compressed": int(files_compressed),
        }

    @app.get("/api/project/{project_id}/task/{task_id}/info")
    def task_info(project_id: str, task_id: str) -> dict[str, Any]:
        ps = state.get_project(project_id)
        task = ps.orch.log.get_task(task_id)
        if task is None:
            raise HTTPException(status_code=404, detail="unknown_task")
        wt = ps.orch.workspace.worktree_path(task_id)
        return {"task": task.model_dump(mode="json"), "worktree_path": str(wt), "branch": f"task/{task_id}"}

    @app.get("/api/project/{project_id}/task/{task_id}/verdict/latest")
    def task_latest_verdict(project_id: str, task_id: str) -> dict[str, Any]:
        ps = state.get_project(project_id)
        task = ps.orch.log.get_task(task_id)
        if task is None:
            raise HTTPException(status_code=404, detail="unknown_task")
        vdir = (ps.orch.paths.artifacts_dir / task_id / "verdicts").resolve()
        if not vdir.exists():
            return {"verdict": None}
        latest_path: Path | None = None
        latest_mtime = 0.0
        for cand in vdir.glob("*.json"):
            try:
                st = cand.stat()
            except Exception:
                continue
            if st.st_mtime > latest_mtime:
                latest_mtime = st.st_mtime
                latest_path = cand
        if latest_path is None:
            return {"verdict": None}
        try:
            obj = json.loads(latest_path.read_text(encoding="utf-8", errors="replace"))
        except Exception:
            obj = None
        run_key = latest_path.stem
        return {
            "verdict": obj if isinstance(obj, dict) else None,
            "run_key": run_key,
            "path": str(latest_path),
        }

    @app.get("/api/project/{project_id}/task/{task_id}/events")
    def task_events(project_id: str, task_id: str, after_id: int = 0, limit: int = 200) -> dict[str, Any]:
        ps = state.get_project(project_id)
        events = ps.orch.log.list_events_since(task_id, after_id=int(after_id), limit=int(limit))
        out = [{"event_id": eid, "ts": ev.ts.isoformat(), "type": ev.type, "payload": ev.payload} for (eid, ev) in events]
        return {"events": out}

    @app.get("/api/project/{project_id}/task/{task_id}/events/stream")
    def task_events_stream(
        request: Request,
        project_id: str,
        task_id: str,
        after_id: int = 0,
        heartbeat_seconds: float = 15.0,
        once: bool = False,
    ) -> StreamingResponse:
        """
        Server-Sent Events (SSE) stream of task events.

        - Uses `id: <event_id>` so EventSource reconnects resume via Last-Event-ID.
        - `once=1` is a test/helper mode: flush current events and return.
        """
        ps = state.get_project(project_id)

        # Prefer Last-Event-ID on reconnect (EventSource), but allow explicit after_id too.
        last = str(request.headers.get("last-event-id") or "").strip()
        try:
            last_id = int(last) if last else 0
        except Exception:
            last_id = 0
        cursor = max(int(after_id or 0), int(last_id or 0))

        hb = float(heartbeat_seconds or 15.0)
        hb = float(max(2.0, min(120.0, hb)))

        def gen():
            nonlocal cursor
            last_hb = time.time()
            try:
                while True:
                    # Drain available events.
                    items = ps.orch.log.list_events_since(task_id, after_id=int(cursor), limit=500)
                    if items:
                        for eid, ev in items:
                            cursor = max(int(cursor), int(eid))
                            payload = {
                                "event_id": int(eid),
                                "ts": ev.ts.isoformat(),
                                "type": ev.type,
                                "payload": ev.payload,
                            }
                            yield f"id: {int(eid)}\n"
                            yield "event: event\n"
                            yield f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"
                        last_hb = time.time()
                    else:
                        now = time.time()
                        if now - last_hb >= hb:
                            # Keep-alive comment so proxies/browsers don't time out idle connections.
                            yield ": heartbeat\n\n"
                            last_hb = now
                        if once:
                            return
                        time.sleep(0.25)
            except GeneratorExit:
                return
            except Exception:
                # Best-effort: end the stream on unexpected errors.
                return

        return StreamingResponse(
            gen(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-store, max-age=0",
                "X-Accel-Buffering": "no",
            },
        )

    @app.post("/api/project/{project_id}/queue")
    def enqueue(project_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        ps = state.get_project(project_id)
        task_id = str(payload.get("task_id") or "").strip()
        if not task_id:
            raise HTTPException(status_code=400, detail="task_id_required")
        typ = str(payload.get("type") or "task-run")
        verify_profile = str(payload.get("verify_profile") or "default")
        target_branch = str(payload.get("target_branch") or "main")
        max_repairs = int(payload.get("max_repairs") or 5)
        agent = (str(payload.get("agent")) if payload.get("agent") is not None else None)
        act_on_pass = bool(payload.get("act_on_pass") or False)
        auto_plan = bool(payload.get("auto_plan") if payload.get("auto_plan") is not None else True)
        planner = (str(payload.get("planner")) if payload.get("planner") is not None else None)
        planner_params = payload.get("planner_params")
        if not isinstance(planner_params, dict):
            planner_params = None
        item = WorkItem(
            repo=str(ps.repo),
            task_id=task_id,
            type=typ,  # type: ignore[arg-type]
            verify_profile=verify_profile,
            target_branch=target_branch,
            max_repairs=max_repairs,
            agent=agent,
            act_on_pass=act_on_pass,
            auto_plan=auto_plan,
            planner=planner,
            planner_params=planner_params,  # type: ignore[arg-type]
        )
        ps.queue.enqueue(item)
        return {"enqueued": item.model_dump(), "queue_path": str(ps.queue.path)}

    @app.post("/api/project/{project_id}/worker/run-next")
    def worker_run_next(project_id: str) -> dict[str, Any]:
        ps = state.get_project(project_id)
        def do_work() -> dict[str, Any]:
            item = ps.queue.dequeue()
            if item is None:
                return {"ran": False, "reason": "queue_empty"}
            wrepo = Path(item.repo)
            orch2 = Orchestrator.for_repo(wrepo, agent=item.agent)
            orch2.init_repo_state()
            if item.type == "task-run-dag":
                v = orch2.run_task_dag(
                    task_id=item.task_id,
                    verify_profile=item.verify_profile,
                    target_branch=item.target_branch,
                    max_repairs=item.max_repairs,
                    agent=item.agent,
                    act_on_pass=item.act_on_pass,
                    auto_plan=bool(getattr(item, "auto_plan", True)),
                    planner=getattr(item, "planner", None),
                    planner_params=getattr(item, "planner_params", None),
                    promote_mode="pr",
                )
            else:
                v = orch2.run_task(
                    task_id=item.task_id,
                    verify_profile=item.verify_profile,
                    target_branch=item.target_branch,
                    max_repairs=item.max_repairs,
                    agent=item.agent,
                    act_on_pass=item.act_on_pass,
                    promote_mode="pr",
                )
            return {"ran": True, "item": item.model_dump(), "verdict": v.model_dump(mode="json")}

        job_id = state.start_job(do_work)
        with state._lock:
            j = state.jobs.get(job_id)
            if j is not None:
                j.project_id = project_id
        return {"job_id": job_id}

    @app.get("/api/job/{job_id}")
    def job(job_id: str) -> dict[str, Any]:
        with state._lock:
            j = state.jobs.get(job_id)
        if j is None:
            raise HTTPException(status_code=404, detail="unknown_job")
        return json.loads(json.dumps(j.__dict__))  # ensure JSONable

    return app


def main() -> None:
    import argparse

    parser = argparse.ArgumentParser(description="code-assist optional FastAPI dashboard")
    parser.add_argument("--repo", required=False, default=None, help="Optional initial repo to add at startup")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8787)
    args = parser.parse_args()

    try:
        import uvicorn
    except Exception as e:  # pragma: no cover
        raise RuntimeError("FastAPI dashboard requires: pip install 'code-assist[ui]'") from e

    app = create_app(repo=(Path(args.repo) if args.repo else None))
    uvicorn.run(app, host=str(args.host), port=int(args.port), log_level="info")


if __name__ == "__main__":
    main()

