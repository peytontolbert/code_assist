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

### View locally (SSH port-forward)

```bash
ssh -L 8787:127.0.0.1:8787 user@remote
```

Then open `http://127.0.0.1:8787`.


