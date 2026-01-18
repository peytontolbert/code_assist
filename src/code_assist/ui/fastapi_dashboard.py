from __future__ import annotations

import json
import threading
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from code_assist.orchestrator.budget import spent_usd_today
from code_assist.orchestrator.git_ops import is_git_repo
from code_assist.orchestrator.orchestrator import Orchestrator
from code_assist.orchestrator.models import Event
from code_assist.orchestrator.worker_queue import FileWorkerQueue, WorkItem
from code_assist.orchestrator.git_ops import git as _git
from code_assist.orchestrator.retention import compress_task_logs


INDEX_HTML = """<!doctype html>
<html>
  <head>
    <meta charset="utf-8" />
    <meta name="viewport" content="width=device-width, initial-scale=1" />
    <title>code-assist</title>
    <style>
      body { font-family: ui-sans-serif, system-ui, -apple-system, Segoe UI, Roboto, Ubuntu, Cantarell, Noto Sans, Arial; margin: 0; background: #0b1020; color: #e7e9ee; }
      header { padding: 14px 18px; background: #0f1733; border-bottom: 1px solid #1c2a55; display: flex; gap: 16px; align-items: center; }
      header .muted { color: #aab4d6; font-size: 12px; }
      main { display: grid; grid-template-columns: 360px 1fr; height: calc(100vh - 54px); }
      #left { border-right: 1px solid #1c2a55; overflow: auto; }
      #right { overflow: auto; }
      .section { padding: 14px 14px 6px; border-bottom: 1px solid #1c2a55; }
      .row { display: flex; gap: 10px; align-items: center; flex-wrap: wrap; }
      .btn { background: #2b61ff; border: 0; color: white; padding: 8px 10px; border-radius: 8px; cursor: pointer; font-weight: 600; }
      .btn.secondary { background: #2a3152; color: #e7e9ee; border: 1px solid #39436a; }
      .btn.danger { background: #c73a4a; }
      input, select { background: #0f1733; border: 1px solid #39436a; color: #e7e9ee; border-radius: 8px; padding: 8px 10px; }
      #tasks { padding: 10px 10px 18px; }
      .task { padding: 10px 12px; border: 1px solid #1c2a55; border-radius: 10px; margin: 8px 0; cursor: pointer; background: #0f1733; }
      .task:hover { border-color: #2b61ff; }
      .task .id { font-weight: 800; }
      .task .meta { color: #aab4d6; font-size: 12px; margin-top: 6px; }
      #detail { padding: 16px; }
      pre { background: #0f1733; border: 1px solid #1c2a55; padding: 12px; border-radius: 10px; overflow: auto; }
      .pill { display: inline-block; padding: 2px 8px; border-radius: 999px; background: #2a3152; border: 1px solid #39436a; color: #cfd6f5; font-size: 12px; }

      /* folder picker modal */
      .modalOverlay { position: fixed; inset: 0; background: rgba(2, 6, 23, 0.72); display: none; align-items: center; justify-content: center; z-index: 9999; }
      .modal { width: min(860px, 92vw); height: min(560px, 80vh); background: #0f1733; border: 1px solid #39436a; border-radius: 14px; box-shadow: 0 10px 50px rgba(0,0,0,0.6); display: flex; flex-direction: column; overflow: hidden; }
      .modalHeader { padding: 12px 14px; border-bottom: 1px solid #1c2a55; display: flex; align-items: center; justify-content: space-between; gap: 10px; }
      .modalTitle { font-weight: 900; }
      .modalBody { padding: 12px 14px; display: flex; flex-direction: column; gap: 10px; height: 100%; min-height: 0; }
      .crumbs { display: flex; gap: 8px; flex-wrap: wrap; align-items: center; }
      .crumb { color: #cfd6f5; cursor: pointer; border: 1px solid #39436a; background: #0b1020; padding: 4px 8px; border-radius: 999px; font-size: 12px; }
      .crumb:hover { border-color: #2b61ff; }
      .fsList { border: 1px solid #1c2a55; border-radius: 12px; overflow: auto; background: #0b1020; padding: 6px; flex: 1; min-height: 0; }
      .fsItem { padding: 10px 10px; border-radius: 10px; cursor: pointer; display: flex; justify-content: space-between; gap: 10px; border: 1px solid transparent; }
      .fsItem:hover { border-color: #2b61ff; background: rgba(43, 97, 255, 0.10); }
      .fsItem .name { font-weight: 700; }
      .fsItem .hint { color: #aab4d6; font-size: 12px; }
      .fsFooter { display: flex; align-items: center; justify-content: space-between; gap: 10px; flex-wrap: wrap; }
      .mono { font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, "Liberation Mono", "Courier New", monospace; }
    </style>
  </head>
  <body>
    <header>
      <div style="font-weight: 900;">code-assist</div>
      <div class="muted">dashboard (optional)</div>
      <div class="muted" id="status"></div>
    </header>
    <main>
      <div id="left">
        <div class="section">
          <div class="row" style="justify-content: space-between;">
            <div style="font-weight: 800;">Projects</div>
            <button class="btn secondary" onclick="refreshProjects()">Refresh</button>
          </div>
          <div class="row" style="margin-top: 10px;">
            <input id="project_path" placeholder="e.g. /data/my-repo" style="flex: 1; min-width: 220px;" />
            <button class="btn secondary" onclick="openFolderPicker()">Browse</button>
            <button class="btn secondary" onclick="addProject()">Add</button>
          </div>
          <div class="row" style="margin-top: 10px;">
            <select id="project_select" style="flex: 1; min-width: 220px;" onchange="onProjectChanged()"></select>
          </div>
        </div>
        <div class="section">
          <div class="row" style="justify-content: space-between;">
            <div style="font-weight: 800;">Tasks</div>
            <button class="btn secondary" onclick="refreshAll()">Refresh</button>
          </div>
          <div class="row" style="margin-top: 10px;">
            <input id="objective" placeholder="Objective (e.g. Fix failing tests)" style="flex: 1; min-width: 220px;" />
            <select id="task_type">
              <option value="bugfix">bugfix</option>
              <option value="refactor">refactor</option>
              <option value="migration">migration</option>
              <option value="chore">chore</option>
            </select>
            <button class="btn" onclick="createTask()">Create</button>
          </div>
        </div>
        <div id="tasks"></div>
      </div>
      <div id="right">
        <div id="detail">
          <div class="row" style="justify-content: space-between;">
            <div>
              <div style="font-size: 18px; font-weight: 900;" id="task_title">Select a task</div>
              <div class="muted" id="task_meta"></div>
            </div>
            <div class="row">
              <button class="btn" onclick="runNow()">Run now</button>
              <button class="btn danger" onclick="stopNow()">Stop</button>
              <button class="btn secondary" onclick="clearTask()">Clear</button>
              <button class="btn secondary" onclick="enqueueRun('task-run')">Enqueue Run</button>
              <button class="btn secondary" onclick="enqueueRun('task-run-dag')">Enqueue DAG</button>
              <button class="btn danger" onclick="workerRunNext()">Worker Run Next</button>
            </div>
          </div>
          <div class="section" style="margin-top: 14px; border-radius: 10px;">
            <div class="row" style="justify-content: space-between;">
              <div style="font-weight: 800;">Events</div>
              <div class="row">
                <span class="pill" id="event_cursor">after_id=0</span>
                <button class="btn secondary" onclick="resetEvents()">Reset</button>
              </div>
            </div>
            <pre id="events" style="height: 62vh; margin-top: 10px;"></pre>
          </div>
        </div>
      </div>
    </main>
    <script>
      let selectedTaskId = null;
      let afterId = 0;
      let pollTimer = null;
      let selectedProjectId = null;
      let fsCurrentPath = '/data';

      function el(id) { return document.getElementById(id); }
      function fmt(o) { return JSON.stringify(o, null, 2); }

      async function api(path, opts) {
        const res = await fetch(path, opts || {});
        const txt = await res.text();
        let obj = null;
        try { obj = JSON.parse(txt); } catch(e) { obj = { raw: txt }; }
        if (!res.ok) throw new Error((obj && obj.detail) ? obj.detail : ('HTTP ' + res.status));
        return obj;
      }

      async function refreshStatus() {
        const s = await api('/api/status');
        if (!selectedProjectId) {
          el('status').textContent = `projects=${(s.projects || []).length} | select a project`;
          return;
        }
        const ps = await api(`/api/project/${encodeURIComponent(selectedProjectId)}/status`);
        el('status').textContent = `repo=${ps.repo} | openai=${ps.openai_enabled} | budget=$${ps.budget.day_budget_usd.toFixed(2)} spent=$${ps.budget.spent_usd_today.toFixed(2)}`;
      }

      function renderTasks(tasks) {
        const root = el('tasks');
        root.innerHTML = '';
        for (const t of tasks) {
          const d = document.createElement('div');
          d.className = 'task';
          d.onclick = () => selectTask(t.task_id);
          d.innerHTML = `<div class="id">${t.task_id}</div>
                         <div>${(t.objective || '').slice(0, 140)}</div>
                         <div class="meta">${t.task_type} • ${t.status}</div>`;
          root.appendChild(d);
        }
      }

      async function refreshTasks() {
        if (!selectedProjectId) {
          renderTasks([]);
          return;
        }
        const out = await api(`/api/project/${encodeURIComponent(selectedProjectId)}/tasks`);
        renderTasks(out.tasks || []);
      }

      function setProjects(projects) {
        const sel = el('project_select');
        sel.innerHTML = '';
        for (const p of projects) {
          const opt = document.createElement('option');
          opt.value = p.project_id;
          opt.textContent = p.path;
          sel.appendChild(opt);
        }
        if (!selectedProjectId && projects.length > 0) {
          selectedProjectId = projects[0].project_id;
          sel.value = selectedProjectId;
        }
        if (selectedProjectId) sel.value = selectedProjectId;
      }

      async function refreshProjects() {
        const out = await api('/api/projects');
        const projects = out.projects || [];
        setProjects(projects);
      }

      async function addProject() {
        const path = el('project_path').value.trim();
        if (!path) return;
        try {
          const out = await api('/api/projects', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ path }) });
          el('project_path').value = '';
          await refreshProjects();
          if (out && out.project_id) {
            selectedProjectId = out.project_id;
            el('project_select').value = selectedProjectId;
            await onProjectChanged();
          }
        } catch (e) {
          alert('Add project failed: ' + (e && e.message ? e.message : String(e)));
        }
      }

      function showModal() {
        el('fs_modal').style.display = 'flex';
      }

      function hideModal() {
        el('fs_modal').style.display = 'none';
      }

      function splitCrumbs(root, path) {
        // root + path are absolute paths; render clickable crumbs down from root.
        const out = [];
        if (!root || !path) return out;
        if (!path.startsWith(root)) return [{ label: path, path: path }];
        out.push({ label: root, path: root });
        const rest = path.slice(root.length);
        const parts = rest.split('/').filter(Boolean);
        let cur = root;
        for (const p of parts) {
          cur = (cur.endsWith('/') ? cur : (cur + '/')) + p;
          out.push({ label: p, path: cur });
        }
        return out;
      }

      function renderCrumbs(root, path) {
        const holder = el('fs_crumbs');
        holder.innerHTML = '';
        for (const c of splitCrumbs(root, path)) {
          const b = document.createElement('span');
          b.className = 'crumb mono';
          b.textContent = c.label;
          b.onclick = () => fsRefresh(c.path);
          holder.appendChild(b);
        }
      }

      function renderFsList(entries) {
        const root = el('fs_list');
        root.innerHTML = '';
        for (const it of entries) {
          const d = document.createElement('div');
          d.className = 'fsItem';
          d.innerHTML = `<div class="name mono">${it.name}</div><div class="hint">open</div>`;
          d.onclick = () => fsRefresh(it.path);
          root.appendChild(d);
        }
      }

      async function fsRefresh(path) {
        const out = await api(`/api/fs/list?path=${encodeURIComponent(path || '')}`);
        fsCurrentPath = out.path;
        el('fs_selected').textContent = out.path;
        renderCrumbs(out.root, out.path);
        renderFsList(out.entries || []);
        // enable/disable "Up" based on API parent
        el('fs_up').disabled = !out.parent;
        el('fs_up').onclick = () => { if (out.parent) fsRefresh(out.parent); };
      }

      async function openFolderPicker() {
        const cur = (el('project_path').value || '').trim();
        showModal();
        try {
          await fsRefresh(cur || '/data');
        } catch (e) {
          // fall back to /data if current is invalid
          try { await fsRefresh('/data'); } catch (e2) {}
        }
      }

      function chooseFolder() {
        el('project_path').value = fsCurrentPath;
        hideModal();
      }

      async function onProjectChanged() {
        selectedProjectId = el('project_select').value || null;
        selectedTaskId = null;
        resetEvents();
        el('task_title').textContent = 'Select a task';
        el('task_meta').textContent = '';
        await refreshAll();
      }

      async function refreshAll() {
        await Promise.all([refreshProjects(), refreshStatus(), refreshTasks()]);
      }

      async function createTask() {
        if (!selectedProjectId) return;
        const objective = el('objective').value.trim();
        const task_type = el('task_type').value;
        if (!objective) return;
        try {
          const out = await api(`/api/project/${encodeURIComponent(selectedProjectId)}/tasks`, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ objective, task_type, auto_run: true }) });
          el('objective').value = '';
          await refreshTasks();
          if (out && out.task && out.task.task_id) selectTask(out.task.task_id);
        } catch (e) {
          alert('Create task failed: ' + (e && e.message ? e.message : String(e)));
        }
      }

      function resetEvents() {
        afterId = 0;
        el('event_cursor').textContent = 'after_id=0';
        el('events').textContent = '';
      }

      async function selectTask(taskId) {
        if (!selectedProjectId) return;
        selectedTaskId = taskId;
        resetEvents();
        el('task_title').textContent = taskId;
        const info = await api(`/api/project/${encodeURIComponent(selectedProjectId)}/task/${encodeURIComponent(taskId)}/info`);
        el('task_meta').textContent = `${info.task.task_type} • ${info.task.status} • worktree=${info.worktree_path}`;
        if (pollTimer) clearInterval(pollTimer);
        pollTimer = setInterval(pollEvents, 750);
        await pollEvents();
      }

      async function pollEvents() {
        if (!selectedProjectId || !selectedTaskId) return;
        const out = await api(`/api/project/${encodeURIComponent(selectedProjectId)}/task/${encodeURIComponent(selectedTaskId)}/events?after_id=${afterId}&limit=200`);
        const items = out.events || [];
        if (items.length === 0) return;
        for (const ev of items) {
          afterId = Math.max(afterId, ev.event_id);
          el('events').textContent += `[${ev.event_id}] ${ev.ts} ${ev.type}\\n${fmt(ev.payload)}\\n\\n`;
        }
        el('event_cursor').textContent = 'after_id=' + afterId;
        el('events').scrollTop = el('events').scrollHeight;
      }

      async function enqueueRun(kind) {
        if (!selectedProjectId || !selectedTaskId) return;
        try {
          await api(`/api/project/${encodeURIComponent(selectedProjectId)}/queue`, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ task_id: selectedTaskId, type: kind }) });
          alert('Enqueued ' + kind + ' for ' + selectedTaskId);
        } catch (e) {
          alert('Enqueue failed: ' + (e && e.message ? e.message : String(e)));
        }
      }

      async function workerRunNext() {
        if (!selectedProjectId) return;
        try {
          const out = await api(`/api/project/${encodeURIComponent(selectedProjectId)}/worker/run-next`, { method: 'POST' });
          alert('Started worker job ' + out.job_id + ' (runs on server)');
        } catch (e) {
          alert('Worker run failed: ' + (e && e.message ? e.message : String(e)));
        }
      }

      async function runNow() {
        if (!selectedProjectId || !selectedTaskId) return;
        try {
          const out = await api(`/api/project/${encodeURIComponent(selectedProjectId)}/task/${encodeURIComponent(selectedTaskId)}/run`, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({}) });
          alert('Started run job ' + out.job_id);
        } catch (e) {
          alert('Run failed: ' + (e && e.message ? e.message : String(e)));
        }
      }

      async function stopNow() {
        if (!selectedProjectId || !selectedTaskId) return;
        try {
          await api(`/api/project/${encodeURIComponent(selectedProjectId)}/task/${encodeURIComponent(selectedTaskId)}/cancel`, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({}) });
          alert('Cancel requested for ' + selectedTaskId + ' (best-effort)');
        } catch (e) {
          alert('Cancel failed: ' + (e && e.message ? e.message : String(e)));
        }
      }

      async function clearTask() {
        if (!selectedProjectId || !selectedTaskId) return;
        if (!confirm('Clear task worktree/logs for ' + selectedTaskId + '? History will be preserved.')) return;
        try {
          const out = await api(`/api/project/${encodeURIComponent(selectedProjectId)}/task/${encodeURIComponent(selectedTaskId)}/clear`, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ delete_branch: false, compress_logs: true }) });
          alert('Cleared: ' + JSON.stringify(out, null, 2));
        } catch (e) {
          alert('Clear failed: ' + (e && e.message ? e.message : String(e)));
        }
      }

      refreshAll();
      setInterval(refreshStatus, 2000);
    </script>

    <div id="fs_modal" class="modalOverlay" onclick="if (event.target === this) hideModal()">
      <div class="modal" role="dialog" aria-modal="true">
        <div class="modalHeader">
          <div>
            <div class="modalTitle">Select a folder (rooted at /data)</div>
            <div class="muted mono" id="fs_selected">/data</div>
          </div>
          <div class="row">
            <button class="btn secondary" id="fs_up">Up</button>
            <button class="btn secondary" onclick="hideModal()">Close</button>
          </div>
        </div>
        <div class="modalBody">
          <div class="crumbs" id="fs_crumbs"></div>
          <div class="fsList" id="fs_list"></div>
          <div class="fsFooter">
            <div class="muted">Pick the repo folder (must be a git repo/worktree).</div>
            <div class="row">
              <button class="btn secondary" onclick="chooseFolder()">Use this folder</button>
            </div>
          </div>
        </div>
      </div>
    </div>
  </body>
</html>
"""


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
        ps = ProjectState(project_id=pid, repo=repo, orch=orch, queue=FileWorkerQueue(repo / ".code_assist" / "queue.jsonl"))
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


def create_app(*, repo: Path | None = None):
    try:
        from fastapi import FastAPI, HTTPException
        from fastapi.responses import HTMLResponse
    except Exception as e:  # pragma: no cover
        raise RuntimeError("FastAPI dashboard requires: pip install 'code-assist[ui]'") from e

    state = DashboardState()
    if repo is not None:
        try:
            state.add_project(Path(repo))
        except Exception:
            # Best-effort seed; UI can add projects later.
            pass
    app = FastAPI(title="code-assist dashboard", version="0.1")
    fs_root = Path("/data").resolve()

    @app.get("/", response_class=HTMLResponse)
    def index() -> str:
        return INDEX_HTML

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

    def _safe_fs_dir(path: str | None) -> Path:
        raw = str(path or "").strip()
        if not raw:
            p = fs_root
        else:
            req = Path(raw)
            if not req.is_absolute():
                req = fs_root / req
            p = req.resolve(strict=False)
        if not p.is_relative_to(fs_root):
            raise HTTPException(status_code=400, detail="path_outside_root (/data)")
        if not p.exists():
            raise HTTPException(status_code=404, detail="path_not_found")
        if not p.is_dir():
            raise HTTPException(status_code=400, detail="not_a_directory")
        return p

    @app.get("/api/fs/list")
    def fs_list(path: str | None = None) -> dict[str, Any]:
        """
        List directories under /data (folder picker).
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
                v = ps.orch.run_task(
                    task_id=task.task_id,
                    verify_profile="default",
                    target_branch="main",
                    max_repairs=5,
                    agent=None,
                    agent_params=None,
                )
                return {"task_id": task.task_id, "verdict": v.model_dump(mode="json")}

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
            v = ps.orch.run_task(
                task_id=task_id,
                verify_profile=str(p.get("verify_profile") or "default"),
                target_branch=str(p.get("target_branch") or "main"),
                max_repairs=int(p.get("max_repairs") or 5),
                agent=(str(p.get("agent")) if p.get("agent") else None),
                agent_params=None,
            )
            return {"task_id": task_id, "verdict": v.model_dump(mode="json")}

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

    @app.get("/api/project/{project_id}/task/{task_id}/events")
    def task_events(project_id: str, task_id: str, after_id: int = 0, limit: int = 200) -> dict[str, Any]:
        ps = state.get_project(project_id)
        events = ps.orch.log.list_events_since(task_id, after_id=int(after_id), limit=int(limit))
        out = [{"event_id": eid, "ts": ev.ts.isoformat(), "type": ev.type, "payload": ev.payload} for (eid, ev) in events]
        return {"events": out}

    @app.post("/api/project/{project_id}/queue")
    def enqueue(project_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        ps = state.get_project(project_id)
        task_id = str(payload.get("task_id") or "").strip()
        if not task_id:
            raise HTTPException(status_code=400, detail="task_id_required")
        typ = str(payload.get("type") or "task-run")
        item = WorkItem(repo=str(ps.repo), task_id=task_id, type=typ, verify_profile="default", target_branch="main", max_repairs=5, agent=None)  # type: ignore[arg-type]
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
                )
            else:
                v = orch2.run_task(
                    task_id=item.task_id,
                    verify_profile=item.verify_profile,
                    target_branch=item.target_branch,
                    max_repairs=item.max_repairs,
                    agent=item.agent,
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


