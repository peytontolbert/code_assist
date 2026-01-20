## Operations

This doc focuses on running `code-assist` like a production service (even if it’s local-first).

### Runtime dependencies

- Python: 3.11+
- Git: required (worktrees, promotion, rollback)
- Optional:
  - Docker: for sandboxed verification (`SandboxSpec(type="docker")`)
  - FastAPI/Uvicorn: for dashboard (`pip install -e '.[ui]'`)

### Disk layout + backups

Within a managed repo:

- `.code_assist/db.sqlite3` is the **primary durable state**.
- `.code_assist/artifacts/` contains logs and per-task exports (useful for debugging and audits).

Backup recommendations:

- Minimum: back up `.code_assist/db.sqlite3`
- Better: back up `.code_assist/` entirely (includes profiles, config, artifacts)

### Retention / pruning

To reclaim disk safely:

- Prune old worktrees + artifacts:

```bash
code-assist task-prune --repo /path/to/repo --keep-last 25
```

- Prune artifacts only:

```bash
code-assist artifact-prune --repo /path/to/repo --keep-last 25
```

### CI integration patterns

Recommended pattern: treat `code-assist` as a *tool* that runs in CI, and export artifacts to a stable path.

Example:

```bash
code-assist task-run --repo . --task-id T-0001 --export-artifacts-dir /tmp/ci-artifacts
```

If you want to generate a GitHub Actions matrix programmatically:

```bash
code-assist ci-matrix
```

### Observability

- Stream event log:

```bash
code-assist task-events --repo /path/to/repo --task-id T-0001 --follow
```

- View last verdict/gate logs:

```bash
code-assist task-logs --repo /path/to/repo --task-id T-0001
code-assist task-logs --repo /path/to/repo --task-id T-0001 --gate pytest
```

### Security notes (ops)

- Prefer docker sandbox for untrusted repos or risky verification steps.
- Keep OpenAI disabled by default in shared environments unless explicitly enabled/configured.

See `SECURITY.md` for the security posture and disclosure policy.

