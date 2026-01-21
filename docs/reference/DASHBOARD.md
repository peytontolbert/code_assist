## Dashboard (optional)

If you want a simple UI (running on the same machine as `code-assist`), you can run the optional FastAPI dashboard.

### Install extra deps

```bash
python -m pip install -e '.[ui]'
```

### Run on the remote machine

```bash
python -m code_assist.ui.fastapi_dashboard --host 127.0.0.1 --port 8787
```

Then use the UI to add one or more project paths (git repos) to manage.

Optionally seed an initial repo at startup:

```bash
python -m code_assist.ui.fastapi_dashboard --repo /path/to/git/repo --host 127.0.0.1 --port 8787
```

### Folder picker root

The “Browse” folder picker is rooted at `/data` by default. You can override this:

- Set `CODE_ASSIST_DASHBOARD_FS_ROOT` (server-side env var), e.g. `CODE_ASSIST_DASHBOARD_FS_ROOT=/srv`.

### Task execution model

- Creating a task in the dashboard **auto-starts the orchestrator run** (background job) by default.
- You can also select an existing task and click **Run now**.
- **Stop** requests cancellation (best-effort): the orchestrator will stop at the next safe checkpoint and mark the task `CANCELLED`.
- **Clear** removes the task worktree (and compresses logs) to reclaim disk while preserving history (SQLite event log + artifacts like `events.jsonl`/`verdict.json`).

### Task controls (advanced)

- **Interrupt** requests cancellation, waits for the task to stop, then immediately restarts the run so newly posted messages are picked up.
- **Force-stop** is an emergency/manual override that marks a task as `FAILED`/`CANCELLED`/`DONE` so it no longer appears “running” (does not kill a running process).

### Workspace browser

- The dashboard can list and read files from the repo root or a task worktree.
- Hidden files can be toggled on/off; `.git` and `.code_assist` are always hidden.

### Chat + context

- Task messages are stored as `TASK_MESSAGE` events and streamed in the UI.
- You can attach `context_files` to a message to hint which files the agent should consider.

### Settings (per dashboard instance)

The dashboard stores per-project settings in memory (not persisted on disk):

- `auto_accept`: auto-merge when verification passes (`--act-on-pass` behavior)
- `voice_mode`: UI-only toggle (no orchestrator behavior change)
- `enable_risk_bundles`: set `CODE_ASSIST_ENABLE_RISK_BUNDLES=1` around runs
- `require_typed_ops`: set `CODE_ASSIST_REQUIRE_TYPED_OPS=1` around runs
- `require_evidence_block`: set `CODE_ASSIST_REQUIRE_EVIDENCE_BLOCK=1` around runs
- `enforce_capability_tokens`: set `CODE_ASSIST_ENFORCE_CAPABILITY_TOKENS=1` around runs

### View locally (SSH port-forward)

```bash
ssh -L 8787:127.0.0.1:8787 user@remote
```

Then open `http://127.0.0.1:8787`.

