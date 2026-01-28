let selectedTaskId = null;
let afterId = 0;
let pollTimer = null;
let eventSource = null;
let selectedProjectId = null;
let fsCurrentPath = '/data';
let workspacePath = null; // absolute root path (repo or worktree)
let chatTab = 'chat';
let verdictRefreshTimer = null;
let openTabs = []; // [{ path, title, kind: 'file'|'diff', content }]
let activeTab = null;
let settings = { auto_accept: false, voice_mode: false, enable_risk_bundles: false };
let selectedTreePath = null; // currently-open file path (relative to workspace root)
let showHiddenFiles = false;
let monacoEditor = null;
let monacoReady = false;
let monacoState = 'init'; // init|loading|ready|error|unavailable
let monacoError = null;
let contextByKey = {}; // key -> [workspace-relative file paths]
let contextFiles = []; // current key's context list
let chatSeenEventIds = new Set();
let selectedTaskStatus = null;

const RECENT_KEY = 'code_assist_recent_project_paths_v1';
const SIDEBAR_TAB_KEY = 'code_assist_sidebar_tab_v1';

function el(id) { return document.getElementById(id); }
function fmt(o) { return JSON.stringify(o, null, 2); }

function loadShowHidden() {
  try {
    showHiddenFiles = (localStorage.getItem('ca_show_hidden') === '1');
  } catch (e) {
    showHiddenFiles = false;
  }
  try {
    const t = el('tog_hidden');
    if (t) t.setAttribute('aria-pressed', showHiddenFiles ? 'true' : 'false');
  } catch (e) {}
}

function toggleShowHidden() {
  showHiddenFiles = !showHiddenFiles;
  try { localStorage.setItem('ca_show_hidden', showHiddenFiles ? '1' : '0'); } catch (e) {}
  try {
    const t = el('tog_hidden');
    if (t) t.setAttribute('aria-pressed', showHiddenFiles ? 'true' : 'false');
  } catch (e) {}
  try { refreshWorkspace(); } catch (e) {}
}

function _ctxKey() {
  // When no task is selected, we keep "pending" context for the next created task.
  return selectedTaskId ? `task:${selectedTaskId}` : 'new';
}

function _escapeHtml(s) {
  return String(s || '')
    .replaceAll('&', '&amp;')
    .replaceAll('<', '&lt;')
    .replaceAll('>', '&gt;')
    .replaceAll('"', '&quot;')
    .replaceAll("'", '&#39;');
}

function _appendLiveMessageHtml(html) {
  // Chat message stream: both TASK_MESSAGE events and "activity" events are rendered here.
  const host = el('chatMessages');
  if (!host) return;
  const wrap = document.createElement('div');
  wrap.innerHTML = html;
  while (wrap.firstChild) host.appendChild(wrap.firstChild);
  // Keep the message list bounded, but try hard not to drop the pinned "objective" message.
  // (Older tasks can have thousands of events; without pinning, you lose the initiating user prompt.)
  while (host.childNodes.length > 1200) {
    const first = host.firstChild;
    if (!first) break;
    // Find the oldest non-pinned node.
    let victim = first;
    while (victim && victim.nodeType === 1 && victim.getAttribute && victim.getAttribute('data-pinned') === 'true') {
      victim = victim.nextSibling;
    }
    if (!victim) break;
    host.removeChild(victim);
  }
  const body = el('chatBody');
  if (body && chatTab === 'chat') body.scrollTop = body.scrollHeight;
}

function _liveFromEvent(ev) {
  const eid = ev && ev.event_id;
  if (!Number.isFinite(eid)) return;
  if (chatSeenEventIds.has(eid)) return;
  chatSeenEventIds.add(eid);

  const ts = _escapeHtml(ev.ts || '');
  const typ = _escapeHtml(ev.type || '');
  const payload = (ev && ev.payload && typeof ev.payload === 'object') ? ev.payload : {};

  if (ev.type === 'TASK_MESSAGE') {
    const role = _escapeHtml(payload.role || 'user');
    const content = _escapeHtml(payload.content || '');
    const meta = {};
    for (const [k, v] of Object.entries(payload || {})) {
      if (k === 'role' || k === 'content') continue;
      meta[k] = v;
    }
    const pinned = (meta.kind === 'objective');
    const tags = [];
    if (ts) tags.push(`<span class="tag mono">${ts}</span>`);
    tags.push(`<span class="tag mono">${typ}</span>`);
    if (meta.kind) tags.push(`<span class="tag mono">${_escapeHtml(String(meta.kind))}</span>`);
    if (meta.blocking === true) tags.push(`<span class="tag mono">blocking</span>`);
    const cfs = Array.isArray(meta.context_files) ? meta.context_files.filter(x => typeof x === 'string' && x.trim()) : [];
    if (cfs.length) tags.push(`<span class="tag mono">context:${cfs.length}</span>`);
    _appendLiveMessageHtml(
      `<div class="msg ${(role === 'assistant' || role === 'system') ? role : 'user'}" data-pinned="${pinned ? 'true' : 'false'}">
         <div class="role mono">${role}</div>
         ${tags.length ? `<div class="meta">${tags.join('')}</div>` : ``}
         <div class="content">${content}</div>
       </div>`
    );
    return;
  }

  // Generic event -> compact system bubble.
  let brief = '';
  try {
    if (ev.type === 'PHASE') brief = `${payload.phase || ''} ${payload.state || ''}`.trim();
    else if (ev.type === 'AGENT_CALLED') brief = `agent=${payload.agent || ''}`.trim();
    else if (ev.type === 'AGENT_ERROR') brief = `agent=${payload.agent || ''} error=${payload.error || ''}`.trim();
    else if (ev.type === 'GATE_RESULT') brief = `${payload.gate || ''} ${payload.status || ''}`.trim();
    else if (ev.type === 'VERIFICATION_RUN') brief = `status=${payload.status || ''}`.trim();
    else if (ev.type === 'PROPOSAL_APPLIED') brief = `proposal=${payload.proposal_key || ''}`.trim();
    else if (ev.type === 'PROPOSAL_ACCEPTED') {
      const fc = Array.isArray(payload.files_changed) ? payload.files_changed.length : 0;
      brief = `files_changed=${fc}`.trim();
    } else if (ev.type === 'PROMOTED') brief = `target=${payload.target_branch || ''}`.trim();
  } catch (e) {}

  const safeBrief = _escapeHtml(brief);
  const safePayload = _escapeHtml(fmt(payload));
  const tags = [];
  if (ts) tags.push(`<span class="tag mono">${ts}</span>`);
  tags.push(`<span class="tag mono">${typ}</span>`);
  _appendLiveMessageHtml(
    `<div class="msg system">
       <div class="role mono">system</div>
       ${tags.length ? `<div class="meta">${tags.join('')}</div>` : ``}
       <div class="content">${safeBrief ? safeBrief + '\n' : ''}${safePayload}</div>
     </div>`
  );
}

function isTaskFinal(status) {
  return status === 'DONE' || status === 'FAILED' || status === 'CANCELLED';
}

function isTaskActive(status) {
  if (!status) return false;
  if (isTaskFinal(status)) return false;
  if (status === 'WAITING_HUMAN') return false;
  return true;
}

function loadContextForCurrentKey() {
  const k = _ctxKey();
  const arr = contextByKey[k];
  contextFiles = Array.isArray(arr) ? arr.slice() : [];
  renderChatContext();
}

function saveContextForCurrentKey() {
  contextByKey[_ctxKey()] = contextFiles.slice();
}

function clearContextForCurrentKey() {
  contextFiles = [];
  saveContextForCurrentKey();
  renderChatContext();
}

function addContextFile(path) {
  const p = String(path || '').trim();
  if (!p) return;
  if (contextFiles.includes(p)) return;
  // Keep it small and deterministic.
  contextFiles = [p, ...contextFiles].slice(0, 25);
  saveContextForCurrentKey();
  renderChatContext();
}

function removeContextFile(path) {
  const p = String(path || '').trim();
  contextFiles = contextFiles.filter(x => x !== p);
  saveContextForCurrentKey();
  renderChatContext();
}

function renderChatContext() {
  const host = el('chatContext');
  if (!host) return;
  if (!selectedProjectId || !contextFiles.length) {
    host.style.display = 'none';
    host.innerHTML = '';
    return;
  }
  host.style.display = 'flex';
  host.innerHTML = '';
  const label = document.createElement('span');
  label.className = 'ctxLabel mono';
  label.textContent = 'Context';
  host.appendChild(label);

  for (const p of contextFiles) {
    const chip = document.createElement('span');
    chip.className = 'ctxChip mono';
    chip.title = p;
    chip.dataset.path = p;

    const nm = document.createElement('span');
    nm.className = 'name';
    nm.textContent = p;
    chip.appendChild(nm);

    const btn = document.createElement('button');
    btn.className = 'x';
    btn.title = 'Remove';
    btn.dataset.rm = p;
    btn.textContent = '×';
    chip.appendChild(btn);

    host.appendChild(chip);
  }

  const clearBtnEl = document.createElement('button');
  clearBtnEl.className = 'ctxClear mono';
  clearBtnEl.id = 'ctxClearBtn';
  clearBtnEl.title = 'Clear context';
  clearBtnEl.textContent = 'Clear';
  host.appendChild(clearBtnEl);

  // Bind interactions.
  for (const chip of host.querySelectorAll('.ctxChip')) {
    chip.onclick = () => {
      const p = chip.getAttribute('data-path') || '';
      if (!p) return;
      // Folder context entries are encoded with a trailing slash.
      if (p.endsWith('/')) return;
      openFile(p);
    };
  }
  for (const b of host.querySelectorAll('button[data-rm]')) {
    b.onclick = (ev) => {
      ev.preventDefault();
      ev.stopPropagation();
      const p = b.getAttribute('data-rm') || '';
      if (p) removeContextFile(p);
    };
  }
  const clearBtn = el('ctxClearBtn');
  if (clearBtn) clearBtn.onclick = (ev) => { ev.preventDefault(); clearContextForCurrentKey(); };
}

function selectSidebarTab(kind) {
  const k = (kind === 'tasks') ? 'tasks' : 'workspace';
  try { localStorage.setItem(SIDEBAR_TAB_KEY, k); } catch (e) {}

  const wtab = el('sidebarTab_workspace');
  const ttab = el('sidebarTab_tasks');
  const wpanel = el('sidebarPanel_workspace');
  const tpanel = el('sidebarPanel_tasks');

  if (wtab) wtab.setAttribute('aria-selected', k === 'workspace' ? 'true' : 'false');
  if (ttab) ttab.setAttribute('aria-selected', k === 'tasks' ? 'true' : 'false');
  if (wpanel) wpanel.style.display = (k === 'workspace') ? 'block' : 'none';
  if (tpanel) tpanel.style.display = (k === 'tasks') ? 'block' : 'none';

  if (k === 'tasks') {
    // Ensure the list is populated if user lands here first.
    try { refreshTasks(); } catch (e) {}
    try { el('objective')?.focus(); } catch (e) {}
  }
}

function restoreSidebarTab() {
  let raw = 'workspace';
  try { raw = String(localStorage.getItem(SIDEBAR_TAB_KEY) || 'workspace'); } catch (e) {}
  selectSidebarTab(raw === 'tasks' ? 'tasks' : 'workspace');
}

function setToolbarNote(s) {
  const n = el('toolbar_status');
  if (!n) return;
  // Preserve existing status text but append small state hints.
  const base = (n.dataset.base || n.textContent || '').split(' | monaco:')[0];
  n.dataset.base = base;
  n.textContent = `${base} | monaco:${s}`;
}

function updateMonacoStatus() {
  if (monacoState === 'ready') setToolbarNote('ready');
  else if (monacoState === 'loading') setToolbarNote('loading');
  else if (monacoState === 'error') setToolbarNote('error');
  else if (monacoState === 'unavailable') setToolbarNote('fallback');
  else setToolbarNote('init');
}

function loadRecentProjects() {
  try {
    const raw = localStorage.getItem(RECENT_KEY);
    const arr = raw ? JSON.parse(raw) : [];
    return Array.isArray(arr) ? arr.filter(x => typeof x === 'string' && x.trim()) : [];
  } catch (e) {
    return [];
  }
}

function saveRecentProjects(paths) {
  try {
    localStorage.setItem(RECENT_KEY, JSON.stringify(paths.slice(0, 12)));
  } catch (e) {}
}

function renderRecentProjects() {
  const host = el('recent_projects');
  if (!host) return;
  const recents = loadRecentProjects();

  host.innerHTML = '';
  const header = document.createElement('div');
  header.className = 'recentHeader';
  header.innerHTML = `<div class="sectionTitle">Recent</div><div class="muted">click to reopen</div>`;
  host.appendChild(header);

  if (!recents.length) {
    const empty = document.createElement('div');
    empty.className = 'recentEmpty mono';
    empty.textContent = 'No recent projects yet. Add one to see it here.';
    host.appendChild(empty);
    return;
  }

  const list = document.createElement('div');
  list.className = 'recentList';
  for (const path of recents) {
    const row = document.createElement('div');
    row.className = 'recentItem mono';
    const pdiv = document.createElement('div');
    pdiv.className = 'path';
    pdiv.title = path;
    pdiv.textContent = path;
    row.appendChild(pdiv);
    const actions = document.createElement('div');
    actions.className = 'actions';
    const rm = document.createElement('button');
    rm.className = 'iconBtn';
    rm.title = 'Remove';
    rm.textContent = '×';
    actions.appendChild(rm);
    row.appendChild(actions);
    row.onclick = async () => {
      // Add the project back to the server list (idempotent-ish on the client side).
      try {
        const out = await api('/api/projects');
        const existing = new Set((out.projects || []).map(p => p.path));
        if (!existing.has(path)) {
          await api('/api/projects', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ path }) });
        }
        await refreshProjects();
        // Auto-select the project if present.
        const out2 = await api('/api/projects');
        const found = (out2.projects || []).find(p => p.path === path);
        if (found && found.project_id) {
          selectedProjectId = found.project_id;
          el('project_select').value = selectedProjectId;
          await onProjectChanged();
        }
      } catch (e) {
        alert('Failed to open recent project: ' + (e && e.message ? e.message : String(e)));
      }
    };
    // Remove button should not trigger open.
    rm.onclick = (ev) => {
      ev.preventDefault();
      ev.stopPropagation();
      const next = loadRecentProjects().filter(x => x !== path);
      saveRecentProjects(next);
      syncRecentButtons();
      renderRecentProjects();
    };
    list.appendChild(row);
  }
  host.appendChild(list);
}

function addRecentProject(path) {
  const p = String(path || '').trim();
  if (!p) return;
  const cur = loadRecentProjects();
  const next = [p, ...cur.filter(x => x !== p)].slice(0, 12);
  saveRecentProjects(next);
}

function mergeRecentFromServerProjects(projects) {
  // Ensure the UI has something to show even if the user added projects before recents existed.
  const cur = loadRecentProjects();
  const set = new Set(cur);
  const ordered = [...cur];
  for (const p of (projects || [])) {
    const path = p && p.path ? String(p.path).trim() : '';
    if (!path) continue;
    if (set.has(path)) continue;
    ordered.push(path);
    set.add(path);
  }
  saveRecentProjects(ordered);
}

function syncRecentButtons() {
  const r = el('restore_recent');
  const c = el('clear_recent');
  const recents = loadRecentProjects();
  if (r) r.disabled = recents.length === 0;
  if (c) c.disabled = recents.length === 0;
  renderRecentProjects();
}

async function restoreRecentProjects() {
  const recents = loadRecentProjects();
  if (!recents.length) return;
  try {
    const out = await api('/api/projects');
    const existing = new Set((out.projects || []).map(p => p.path));
    for (const path of recents) {
      if (existing.has(path)) continue;
      try {
        await api('/api/projects', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ path }),
        });
      } catch (e) {
        // Ignore invalid/missing repos; keep the recent list (user can clear).
      }
    }
    await refreshProjects();
    await refreshTasks();
  } finally {
    syncRecentButtons();
  }
}

function clearRecentProjects() {
  try { localStorage.removeItem(RECENT_KEY); } catch (e) {}
  syncRecentButtons();
}

function setIdeWidths(sidebarPx, chatPx) {
  const ide = el('ide');
  if (!ide) return;
  if (typeof sidebarPx === 'number') ide.style.setProperty('--sidebarW', `${Math.max(180, Math.min(520, sidebarPx))}px`);
  if (typeof chatPx === 'number') ide.style.setProperty('--chatW', `${Math.max(260, Math.min(640, chatPx))}px`);
}

function setupResizers() {
  const ide = el('ide');
  const rs = el('resizer_sidebar');
  const rc = el('resizer_chat');
  if (!ide || !rs || !rc) return;

  function pxFromVar(name, fallback) {
    const v = getComputedStyle(ide).getPropertyValue(name).trim();
    const n = parseFloat(v.replace('px',''));
    return Number.isFinite(n) ? n : fallback;
  }

  function bindResizer(resizer, kind) {
    resizer.addEventListener('mousedown', (ev) => {
      ev.preventDefault();
      const startX = ev.clientX;
      const startSidebar = pxFromVar('--sidebarW', 280);
      const startChat = pxFromVar('--chatW', 380);

      function onMove(e2) {
        const dx = (e2.clientX - startX);
        if (kind === 'sidebar') setIdeWidths(startSidebar + dx, null);
        if (kind === 'chat') setIdeWidths(null, startChat - dx);
      }
      function onUp() {
        window.removeEventListener('mousemove', onMove);
        window.removeEventListener('mouseup', onUp);
      }
      window.addEventListener('mousemove', onMove);
      window.addEventListener('mouseup', onUp);
    });
    resizer.addEventListener('dblclick', () => {
      if (kind === 'sidebar') setIdeWidths(280, null);
      if (kind === 'chat') setIdeWidths(null, 380);
    });
  }

  bindResizer(rs, 'sidebar');
  bindResizer(rc, 'chat');
}

function guessLanguage(path) {
  const p = (path || '').toLowerCase();
  const ext = p.includes('.') ? p.split('.').pop() : '';
  const map = {
    'py': 'python',
    'js': 'javascript',
    'ts': 'typescript',
    'tsx': 'typescript',
    'jsx': 'javascript',
    'json': 'json',
    'yml': 'yaml',
    'yaml': 'yaml',
    'md': 'markdown',
    'html': 'html',
    'css': 'css',
    'sh': 'shell',
    'toml': 'toml',
    'sql': 'sql',
    'go': 'go',
    'rs': 'rust',
  };
  return map[ext] || 'plaintext';
}

function tryInitMonaco() {
  if (monacoReady || monacoState === 'loading') return;
  const ide = el('editor');
  if (!ide) return;

  // If loader wasn't fetched (offline/blocked), just keep the fallback.
  if (!(window.require && window.__MONACO_CDN)) {
    monacoState = 'unavailable';
    updateMonacoStatus();
    return;
  }

  try {
    monacoState = 'loading';
    updateMonacoStatus();
    window.require.config({ paths: { vs: window.__MONACO_CDN + '/vs' } });
    window.require(['vs/editor/editor.main'], () => {
      monacoReady = true;
      monacoState = 'ready';
      updateMonacoStatus();
      // Editor instance is created lazily when we first open a file.
      if (activeTab) renderEditor();
    }, (err) => {
      monacoReady = false;
      monacoState = 'error';
      monacoError = err;
      updateMonacoStatus();
    });
  } catch (e) {
    monacoReady = false;
    monacoState = 'error';
    monacoError = e;
    updateMonacoStatus();
  }
}

async function api(path, opts) {
  // Avoid any accidental caching of rapidly-changing endpoints (events/status).
  const o = opts ? Object.assign({}, opts) : {};
  if (!('cache' in o)) o.cache = 'no-store';
  if (!('credentials' in o)) o.credentials = 'same-origin';
  const res = await fetch(path, o);
  const txt = await res.text();
  let obj = null;
  try { obj = JSON.parse(txt); } catch(e) { obj = { raw: txt }; }
  if (!res.ok) throw new Error((obj && obj.detail) ? obj.detail : ('HTTP ' + res.status));
  return obj;
}

function stopEventStream() {
  try {
    if (eventSource) {
      eventSource.close();
    }
  } catch (e) {}
  eventSource = null;
}

function startEventStream() {
  stopEventStream();
  if (!selectedProjectId || !selectedTaskId) return;
  // Prefer SSE when available (better reliability than timers in background tabs).
  if (!window.EventSource) return;

  const url = `/api/project/${encodeURIComponent(selectedProjectId)}/task/${encodeURIComponent(selectedTaskId)}/events/stream?after_id=${afterId}`;
  try {
    eventSource = new EventSource(url);
  } catch (e) {
    eventSource = null;
    return;
  }
  eventSource.onmessage = (evt) => {
    if (!evt || !evt.data) return;
    try {
      const ev = JSON.parse(evt.data);
      _processEvents([ev]);
    } catch (e) {
      // ignore malformed messages
    }
  };
  // If the connection errors repeatedly, keep the polling fallback running.
  eventSource.onerror = () => {
    // EventSource auto-reconnects; do nothing.
  };
}

async function refreshStatus() {
  const s = await api('/api/status');
  if (!selectedProjectId) {
    el('toolbar_status').textContent = `projects=${(s.projects || []).length} | select a project`;
    el('statusLeft').textContent = `projects=${(s.projects || []).length}`;
    return;
  }
  const ps = await api(`/api/project/${encodeURIComponent(selectedProjectId)}/status`);
  el('toolbar_status').textContent = `repo=${ps.repo} | openai=${ps.openai_enabled} | budget=$${ps.budget.day_budget_usd.toFixed(2)} spent=$${ps.budget.spent_usd_today.toFixed(2)}`;
  el('statusLeft').textContent = `repo=${ps.repo} | openai=${ps.openai_enabled} | remaining=$${ps.budget.remaining_usd.toFixed(2)}`;
}

function renderTasks(tasks) {
  const root = el('tasks');
  root.innerHTML = '';
  const isLiveStatus = (st) => {
    const s = String(st || '').trim();
    if (!s) return false;
    return !['DONE', 'FAILED', 'CANCELLED', 'WAITING_HUMAN'].includes(s);
  };
  for (const t of tasks) {
    const taskId = _escapeHtml(String((t && t.task_id) || ''));
    const objective = _escapeHtml(String((t && t.objective) || '').slice(0, 140));
    const taskType = _escapeHtml(String((t && t.task_type) || ''));
    const status = String((t && t.status) || '').trim();
    const statusHtml = _escapeHtml(status);
    const live = isLiveStatus(status);
    const badge = live ? `<span class="badge running mono" title="Task is live">running</span>` : '';

    const d = document.createElement('div');
    d.className = 'taskItem';
    d.onclick = () => selectTask(t.task_id);
    d.innerHTML = `<div class="taskHeader">
                     <div class="id">${taskId}</div>
                     ${badge}
                   </div>
                   <div>${objective}</div>
                   <div class="meta">${taskType} • ${statusHtml}</div>`;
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
  if (selectedTaskId) {
    for (const t of (out.tasks || [])) {
      if (t && t.task_id === selectedTaskId) {
        selectedTaskStatus = t.status || selectedTaskStatus;
        break;
      }
    }
  }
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
  mergeRecentFromServerProjects(projects);
  syncRecentButtons();
}

async function addProject() {
  const path = el('project_path').value.trim();
  if (!path) return;
  try {
    const out = await api('/api/projects', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ path }) });
    el('project_path').value = '';
    addRecentProject(path);
    syncRecentButtons();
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
    const nm = document.createElement('div');
    nm.className = 'name mono';
    nm.textContent = String(it.name || '');
    const hint = document.createElement('div');
    hint.className = 'hint';
    hint.textContent = 'open';
    d.appendChild(nm);
    d.appendChild(hint);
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
  el('task_meta').textContent = 'Select a task';
  el('chat_title').textContent = 'Chat';
  workspacePath = null;
  el('workspace_root').textContent = '—';
  el('file_tree').innerHTML = '';
  contextByKey = {};
  contextFiles = [];
  updateChatControls();
  renderChatContext();
  await loadSettings();
  await refreshAll();
  // Show workspace tree + allow browsing files even without selecting a task.
  try { await resolveWorkspaceRoot(); } catch (e) {}
  try { await refreshWorkspace(); } catch (e) {}
}

async function refreshAll() {
  // IMPORTANT: refreshProjects may set selectedProjectId on first load.
  // Tasks/settings depend on selectedProjectId, so ensure projects load first.
  await refreshProjects();
  await Promise.all([refreshStatus(), refreshTasks(), loadSettings()]);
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
  chatSeenEventIds = new Set();
  const cm = el('chatMessages');
  if (cm) cm.innerHTML = '';
  stopEventStream();
}

async function selectTask(taskId) {
  if (!selectedProjectId) return;
  selectedTaskId = taskId;
  resetEvents();
  renderVerdict({ verdict: null });
  const info = await api(`/api/project/${encodeURIComponent(selectedProjectId)}/task/${encodeURIComponent(taskId)}/info`);
  selectedTaskStatus = info && info.task ? info.task.status : null;
  const obj = (info && info.task && typeof info.task.objective === 'string') ? info.task.objective.trim() : '';
  const objShort = obj && obj.length > 140 ? (obj.slice(0, 140) + '…') : obj;
  // Show the objective in the header so the initiating user prompt is visible even if chat history is truncated.
  el('task_meta').textContent = `${info.task.task_type} • ${info.task.status}${objShort ? ` • ${objShort}` : ''} • ${info.worktree_path}`;
  el('chat_title').textContent = `Chat • ${taskId}`;
  updateChatControls();
  loadContextForCurrentKey();
  await resolveWorkspaceRoot();
  await refreshWorkspace();
  await hydrateChatFromEvents();
  await refreshVerdict();
  // Start live updates: SSE when possible, polling as a safety net.
  startEventStream();
  if (pollTimer) clearInterval(pollTimer);
  pollTimer = setInterval(pollEvents, 1200);
  await pollEvents(); // immediate fetch to reduce perceived latency
}

function _processEvents(items) {
  if (!Array.isArray(items) || items.length === 0) return;
  let sawVerdict = false;
  for (const ev of items) {
    afterId = Math.max(afterId, ev.event_id);
    el('events').textContent += `[${ev.event_id}] ${ev.ts} ${ev.type}\n${fmt(ev.payload)}\n\n`;
    _liveFromEvent(ev);
    if (ev.type === 'VERIFICATION_RUN' || ev.type === 'PROMOTION_BLOCKED') {
      sawVerdict = true;
    }
  }
  el('event_cursor').textContent = 'after_id=' + afterId;
  if (chatTab === 'events') el('events').scrollTop = el('events').scrollHeight;
  if (sawVerdict) scheduleVerdictRefresh();
}

async function hydrateChatFromEvents() {
  if (!selectedProjectId || !selectedTaskId) return;
  // Walk forward from after_id=0 until we catch up (best-effort, capped).
  const maxTotal = 1200;
  let total = 0;
  while (true) {
    const out = await api(`/api/project/${encodeURIComponent(selectedProjectId)}/task/${encodeURIComponent(selectedTaskId)}/events?after_id=${afterId}&limit=200`);
    const items = out.events || [];
    if (items.length === 0) break;
    _processEvents(items);
    total += items.length;
    if (total >= maxTotal) {
      _appendLiveMessageHtml(
        `<div class="msg system"><div class="role mono">system</div><div class="content">Chat history truncated (showing newest ~${maxTotal} events). Use Events tab for raw logs.</div></div>`
      );
      break;
    }
  }
}

async function pollEvents() {
  if (!selectedProjectId || !selectedTaskId) return;
  const out = await api(`/api/project/${encodeURIComponent(selectedProjectId)}/task/${encodeURIComponent(selectedTaskId)}/events?after_id=${afterId}&limit=200`);
  const items = out.events || [];
  if (items.length === 0) return;
  _processEvents(items);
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
    const out = await api(`/api/project/${encodeURIComponent(selectedProjectId)}/task/${encodeURIComponent(selectedTaskId)}/run`, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ act_on_pass: !!settings.auto_accept }) });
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

async function forceStopTask() {
  if (!selectedProjectId || !selectedTaskId) return;
  if (!confirm('Force-stop ' + selectedTaskId + ' (mark FAILED)? This is a manual override for stuck tasks.')) return;
  try {
    const out = await api(`/api/project/${encodeURIComponent(selectedProjectId)}/task/${encodeURIComponent(selectedTaskId)}/force-stop`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ status: 'FAILED', reason: 'manual force-stop via dashboard' }),
    });
    alert('Force-stopped: ' + JSON.stringify(out, null, 2));
    try { await refreshTasks(); } catch (e) {}
  } catch (e) {
    alert('Force-stop failed: ' + (e && e.message ? e.message : String(e)));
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

function toggleSidebar() {
  document.body.classList.toggle('sidebar-collapsed');
}
function toggleChat() {
  document.body.classList.toggle('chat-collapsed');
}

function selectChatTab(kind) {
  if (kind === 'verdict') chatTab = 'verdict';
  else if (kind === 'events') chatTab = 'events';
  else chatTab = 'chat';
  el('chatTab_chat').setAttribute('aria-selected', chatTab === 'chat' ? 'true' : 'false');
  el('chatTab_events').setAttribute('aria-selected', chatTab === 'events' ? 'true' : 'false');
  el('chatTab_verdict').setAttribute('aria-selected', chatTab === 'verdict' ? 'true' : 'false');
  el('chatMessages').style.display = (chatTab === 'chat') ? 'block' : 'none';
  el('events').style.display = (chatTab === 'events') ? 'block' : 'none';
  el('verdictPanel').style.display = (chatTab === 'verdict') ? 'block' : 'none';
  if (chatTab === 'verdict') {
    refreshVerdict();
  }
}

function _fmtNum(n, digits) {
  if (!Number.isFinite(n)) return '—';
  const d = Number.isFinite(digits) ? digits : 3;
  return n.toFixed(d);
}

function _badge(text, extra) {
  const cls = extra ? `badge ${extra}` : 'badge';
  return `<span class="${cls}">${_escapeHtml(String(text || ''))}</span>`;
}

function renderVerdict(payload) {
  const host = el('verdictPanel');
  if (!host) return;
  const v = payload && payload.verdict && typeof payload.verdict === 'object' ? payload.verdict : null;
  if (!v) {
    host.innerHTML = `<div class="verdictEmpty">No verdict yet.</div>`;
    return;
  }
  const cpm = v.cpm_v2 && typeof v.cpm_v2 === 'object' ? v.cpm_v2 : null;
  const status = String(v.status || 'UNKNOWN');
  const runKey = payload && payload.run_key ? String(payload.run_key) : '';
  const gatePass = cpm ? `${Math.round((Number(cpm.gate_pass_fraction) || 0) * 100)}%` : '—';
  const mergeScore = cpm ? _fmtNum(Number(cpm.merge_score), 3) : '—';
  const blast = cpm ? String(cpm.blast_radius || '—') : '—';
  const kind = cpm ? String(cpm.change_kind || '—') : '—';
  const gatesReq = cpm && Array.isArray(cpm.gate_set_required) ? cpm.gate_set_required : [];
  const deficits = cpm && Array.isArray(cpm.deficits) ? cpm.deficits : [];
  const missing = cpm && Array.isArray(cpm.missing_gates) ? cpm.missing_gates : [];
  const riskTier = cpm && cpm.risk_tier ? String(cpm.risk_tier) : '';
  const pathHits = cpm && Array.isArray(cpm.path_risk_hits) ? cpm.path_risk_hits.length : 0;

  host.innerHTML = `
    <div class="verdictHeader">
      <div class="verdictTitle">CPM-CA v2</div>
      ${_badge(status, status === 'PASS' ? 'running' : '')}
      ${runKey ? _badge(`run:${runKey}`) : ''}
      ${riskTier ? _badge(`risk:${riskTier}`) : ''}
      ${pathHits ? _badge(`path-risk:${pathHits}`) : ''}
    </div>
    <div class="verdictGrid">
      <div class="verdictCard"><div class="verdictLabel">MergeScore</div><div class="verdictValue mono">${_escapeHtml(mergeScore)}</div></div>
      <div class="verdictCard"><div class="verdictLabel">Gate Pass</div><div class="verdictValue mono">${_escapeHtml(gatePass)}</div></div>
      <div class="verdictCard"><div class="verdictLabel">Blast Radius</div><div class="verdictValue mono">${_escapeHtml(blast)}</div></div>
      <div class="verdictCard"><div class="verdictLabel">Change Kind</div><div class="verdictValue mono">${_escapeHtml(kind)}</div></div>
    </div>
    <div class="verdictCard" style="margin-top:10px;">
      <div class="verdictLabel">Required Gate Set</div>
      <div class="verdictList">${gatesReq.length ? gatesReq.map(x => _badge(x)).join('') : '<span class="verdictEmpty">—</span>'}</div>
    </div>
    <div class="verdictCard" style="margin-top:10px;">
      <div class="verdictLabel">Deficits</div>
      <div class="verdictList">${deficits.length ? deficits.map(x => _badge(x)).join('') : '<span class="verdictEmpty">none</span>'}</div>
    </div>
    <div class="verdictCard" style="margin-top:10px;">
      <div class="verdictLabel">Missing Gates</div>
      <div class="verdictList">${missing.length ? missing.map(x => _badge(x)).join('') : '<span class="verdictEmpty">none</span>'}</div>
    </div>
  `;
}

async function refreshVerdict() {
  if (!selectedProjectId || !selectedTaskId) return;
  try {
    const out = await api(`/api/project/${encodeURIComponent(selectedProjectId)}/task/${encodeURIComponent(selectedTaskId)}/verdict/latest`);
    renderVerdict(out || {});
  } catch (e) {
    renderVerdict({ verdict: null });
  }
}

function scheduleVerdictRefresh() {
  if (verdictRefreshTimer) clearTimeout(verdictRefreshTimer);
  verdictRefreshTimer = setTimeout(() => refreshVerdict(), 200);
}

async function loadSettings() {
  if (!selectedProjectId) return;
  try {
    const out = await api(`/api/project/${encodeURIComponent(selectedProjectId)}/settings`);
    settings = out.settings || settings;
    renderSettings();
  } catch(e) {
    // ignore best-effort
  }
}

function renderSettings() {
  const map = [
    ['auto_accept', 'tog_auto'],
    ['voice_mode', 'tog_voice'],
    ['enable_risk_bundles', 'tog_risk'],
  ];
  for (const [k, id] of map) {
    const v = !!settings[k];
    el(id).setAttribute('aria-pressed', v ? 'true' : 'false');
  }
}

async function toggleSetting(key) {
  settings[key] = !settings[key];
  renderSettings();
  if (!selectedProjectId) return;
  try {
    await api(`/api/project/${encodeURIComponent(selectedProjectId)}/settings`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ settings }),
    });
  } catch(e) {
    alert('Settings update failed: ' + (e && e.message ? e.message : String(e)));
  }
}

function tabTitleFromPath(p) {
  const parts = (p || '').split('/');
  return parts[parts.length - 1] || p;
}

function renderTabs() {
  const root = el('tabs');
  root.innerHTML = '';
  for (const t of openTabs) {
    const d = document.createElement('div');
    d.className = 'tab mono';
    d.setAttribute('aria-selected', (activeTab && activeTab.path === t.path && activeTab.kind === t.kind) ? 'true' : 'false');
    const title = document.createElement('span');
    title.textContent = (t.kind === 'diff' ? 'Diff' : tabTitleFromPath(t.path));
    const x = document.createElement('span');
    x.className = 'x';
    x.title = 'Close';
    x.textContent = '×';
    d.appendChild(title);
    d.appendChild(x);
    d.onclick = (ev) => {
      const x = ev.target && (ev.target.classList && ev.target.classList.contains('x'));
      if (x) { closeTab(t); return; }
      activateTab(t);
    };
    root.appendChild(d);
  }
}

function activateTab(t) {
  activeTab = t;
  renderTabs();
  renderEditor();
}

function closeTab(t) {
  openTabs = openTabs.filter(x => !(x.path === t.path && x.kind === t.kind));
  if (activeTab && activeTab.path === t.path && activeTab.kind === t.kind) {
    activeTab = openTabs.length ? openTabs[openTabs.length - 1] : null;
  }
  renderTabs();
  renderEditor();
}

function renderEditor() {
  const root = el('editor');
  root.innerHTML = '';
  if (!activeTab) {
    root.innerHTML = '<div class="emptyState">No file open. Click a file in the workspace tree.</div>';
    return;
  }
  // If Monaco is available, it may still be initializing asynchronously.
  tryInitMonaco();
  // Monaco if available, otherwise fallback to <pre>.
  if (monacoReady && window.monaco) {
    const m = document.createElement('div');
    m.id = 'monaco';
    root.appendChild(m);
    const lang = guessLanguage(activeTab.path);
    if (!monacoEditor) {
      monacoEditor = window.monaco.editor.create(m, {
        value: activeTab.content || '',
        language: lang,
        theme: 'vs-dark',
        automaticLayout: true,
        minimap: { enabled: true },
        fontSize: 13,
      });
    } else {
      monacoEditor.setValue(activeTab.content || '');
      window.monaco.editor.setModelLanguage(monacoEditor.getModel(), lang);
      monacoEditor.layout();
      // Re-attach existing dom node.
      m.replaceWith(monacoEditor.getDomNode());
    }
    return;
  }
  if (monacoState === 'loading') {
    root.innerHTML = '<div class="emptyState">Loading Monaco editor… (fallback will be used if it fails)</div>';
    const pre = document.createElement('pre');
    pre.className = 'code mono';
    pre.textContent = activeTab.content || '';
    root.appendChild(pre);
    return;
  }
  const pre = document.createElement('pre');
  pre.className = 'code mono';
  pre.textContent = activeTab.content || '';
  root.appendChild(pre);
}

async function openFile(relpath) {
  if (!selectedProjectId) return;
  if (!workspacePath) await resolveWorkspaceRoot();
  const out = await api(`/api/project/${encodeURIComponent(selectedProjectId)}/workspace/read?task_id=${encodeURIComponent(selectedTaskId || '')}&path=${encodeURIComponent(relpath)}`);
  const tab = { kind: 'file', path: out.path, title: tabTitleFromPath(out.path), content: out.content || '' };
  selectedTreePath = relpath;
  // de-dupe
  openTabs = openTabs.filter(x => !(x.kind === 'file' && x.path === tab.path));
  openTabs.push(tab);
  activateTab(tab);
  // re-render tree to update selection highlight
  try { await refreshWorkspace(); } catch (e) {}
}

async function showDiff() {
  if (!selectedProjectId || !selectedTaskId) {
    alert('Select a task first.');
    return;
  }
  const out = await api(`/api/project/${encodeURIComponent(selectedProjectId)}/task/${encodeURIComponent(selectedTaskId)}/diff?target_branch=main`);
  const tab = { kind: 'diff', path: 'diff', title: 'Diff', content: out.diff || '' };
  openTabs = openTabs.filter(x => !(x.kind === 'diff'));
  openTabs.push(tab);
  activateTab(tab);
}

async function resolveWorkspaceRoot() {
  if (!selectedProjectId) return;
  const out = await api(`/api/project/${encodeURIComponent(selectedProjectId)}/workspace/root?task_id=${encodeURIComponent(selectedTaskId || '')}`);
  workspacePath = out.root;
  el('workspace_root').textContent = out.root || '—';
}

function renderTree(entries, holder) {
  holder.innerHTML = '';
  for (const it of entries || []) {
    const li = document.createElement('li');
    const row = document.createElement('div');
    row.className = 'treeRow';
    row.dataset.path = it.path;
    if (it.kind === 'file' && selectedTreePath && it.path === selectedTreePath) {
      row.classList.add('selected');
    }
    const icon = document.createElement('span');
    icon.className = 'icon';
    icon.textContent = (it.kind === 'dir' ? '▸' : '•');
    const name = document.createElement('span');
    name.className = 'name';
    name.textContent = String(it.name || '');
    row.appendChild(icon);
    row.appendChild(name);
    li.appendChild(row);
    if (it.kind === 'dir') {
      const kids = document.createElement('ul');
      kids.className = 'tree treeChildren mono';
      kids.style.display = 'none';
      row.onclick = async () => {
        const open = kids.style.display !== 'none';
        if (open) { kids.style.display = 'none'; icon.textContent = '▸'; return; }
        icon.textContent = '▾';
        kids.style.display = 'block';
        // lazy load
        if (!kids.dataset.loaded) {
          const out = await api(`/api/project/${encodeURIComponent(selectedProjectId)}/workspace/list?task_id=${encodeURIComponent(selectedTaskId || '')}&path=${encodeURIComponent(it.path)}&show_hidden=${showHiddenFiles ? '1' : '0'}`);
          kids.dataset.loaded = '1';
          renderTree(out.entries || [], kids);
        }
      };
      row.oncontextmenu = (ev) => {
        ev.preventDefault();
        // Right-click to attach folder path as chat context (workspace-relative).
        // Encode folders distinctly to avoid trying to open them as files from chips.
        addContextFile(it.path.endsWith('/') ? it.path : (it.path + '/'));
      };
      li.appendChild(kids);
    } else {
      row.onclick = () => openFile(it.path);
      row.oncontextmenu = (ev) => {
        ev.preventDefault();
        // Right-click to attach file path as chat context (workspace-relative).
        addContextFile(it.path);
      };
    }
    holder.appendChild(li);
  }
}

async function refreshWorkspace() {
  if (!selectedProjectId) return;
  if (!workspacePath) await resolveWorkspaceRoot();
  const out = await api(`/api/project/${encodeURIComponent(selectedProjectId)}/workspace/list?task_id=${encodeURIComponent(selectedTaskId || '')}&path=&show_hidden=${showHiddenFiles ? '1' : '0'}`);
  renderTree(out.entries || [], el('file_tree'));
}

async function refreshChat() {
  if (!selectedProjectId || !selectedTaskId) return;
  // Chat is rendered from the task event stream (TASK_MESSAGE + activity events).
  resetEvents();
  await hydrateChatFromEvents();
}

async function sendChat() {
  if (!selectedProjectId) {
    alert('Select a project first.');
    return;
  }
  const t = el('chatText');
  const raw = (t && t.value) ? t.value : '';
  const txt = raw.trim();
  if (!txt) return;

  const btn = el('chatSendBtn');
  if (t) t.value = '';
  if (t) t.disabled = true;
  if (btn) btn.disabled = true;
  try {
    let createdTask = false;
    // If no task is selected, treat this message as a "kick off a new task" action.
    if (!selectedTaskId) {
      const pendingCtx = contextFiles.slice();
      const taskTypeSel = el('task_type');
      const task_type = (taskTypeSel && taskTypeSel.value) ? String(taskTypeSel.value) : 'bugfix';
      // Keep objectives short & scannable; full detail goes into the first chat message.
      const objective = txt.length > 180 ? (txt.slice(0, 177) + '…') : txt;
      const out = await api(`/api/project/${encodeURIComponent(selectedProjectId)}/tasks`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        // Create first, then post the first chat message, then run. Avoid racing the run vs first message.
        body: JSON.stringify({ objective, task_type, auto_run: false }),
      });
      if (out && out.task && out.task.task_id) {
        await selectTask(out.task.task_id);
        createdTask = true;
        // Carry "pending" context onto the newly created task.
        contextFiles = pendingCtx;
        saveContextForCurrentKey();
        renderChatContext();
        // Clear the pending context bucket.
        contextByKey['new'] = [];
      } else {
        throw new Error('task_create_failed');
      }
    }

    // Now log the message into the selected task.
    await api(`/api/project/${encodeURIComponent(selectedProjectId)}/task/${encodeURIComponent(selectedTaskId)}/messages`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ role: 'user', content: txt, context_files: contextFiles.slice() }),
    });

    // Pull the message into the live chat view immediately.
    await pollEvents();

    // If the task is actively running, treat a new message as an "interrupt + update" signal.
    // (This will request cancel, then re-run after the current run stops.)
    if (!createdTask) {
      try {
        const info = await api(`/api/project/${encodeURIComponent(selectedProjectId)}/task/${encodeURIComponent(selectedTaskId)}/info`);
        selectedTaskStatus = info && info.task ? info.task.status : selectedTaskStatus;
      } catch (e) {}
      if (isTaskActive(selectedTaskStatus)) {
        const out2 = await api(`/api/project/${encodeURIComponent(selectedProjectId)}/task/${encodeURIComponent(selectedTaskId)}/interrupt`, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ act_on_pass: !!settings.auto_accept, verify_profile: 'default', target_branch: 'main', max_repairs: 5 }),
        });
        _appendLiveMessageHtml(
          `<div class="msg system"><div class="role mono">system</div><div class="content">Interrupt requested; restart job=${_escapeHtml((out2 && out2.job_id) ? out2.job_id : '')}</div></div>`
        );
      }
    } else {
      // Newly created via chat: kick off a run now that the first message exists.
      try { await runNow(); } catch (e) {}
    }
  } catch (e) {
    // Restore the draft so the user doesn't lose it.
    if (t) t.value = raw;
    alert('Send failed: ' + (e && e.message ? e.message : String(e)));
  } finally {
    if (t) t.disabled = false;
    if (btn) btn.disabled = false;
  }
}

function updateChatControls() {
  const t = el('chatText');
  const btn = el('chatSendBtn');
  const enabled = !!selectedProjectId;
  if (t) t.disabled = !enabled;
  if (btn) btn.disabled = !enabled;
  if (t) {
    if (!selectedProjectId) {
      t.placeholder = 'Select a project to enable chat…';
    } else if (!selectedTaskId) {
      t.placeholder = 'Message to create a new task…';
    } else {
      t.placeholder = 'Message… (stored as TASK_MESSAGE events)';
    }
  }
  renderChatContext();
}

function setupChatInput() {
  const t = el('chatText');
  if (!t || t.dataset.bound) return;
  t.dataset.bound = '1';
  t.addEventListener('keydown', (ev) => {
    if (ev.key === 'Enter' && !ev.shiftKey) {
      ev.preventDefault();
      sendChat();
    }
  });
}

// Initial load
tryInitMonaco();
loadShowHidden();
refreshAll();
setInterval(refreshStatus, 2000);
setupChatInput();
setupResizers();
syncRecentButtons();
updateChatControls();
restoreSidebarTab();
// Auto-restore recent workspaces if the server has none yet.
setTimeout(() => {
  restoreRecentProjects();
}, 50);
