# code_assist

`code_assist` is a **transactional orchestrator agent**: it controls *what happens next*, runs *deterministic verification gates*, and only **promotes** changes into canonical state after gates pass.

This repo is currently focused on building the Orchestrator core:

- **No mutation without verification**
- **Isolated workspaces** (git worktrees per task)
- **Append-only event log** (provenance)
- **Deterministic gates** (verify profiles)
- **Self-repair loop** (iterate proposals until pass / budget exhausted)
- **Policy enforcement** (reject patches touching `.git/` or `.code_assist/`)
- **Pluggable Work Agents** (generate proposals when inbox is empty)

## Quickstart (dev)

```bash
python -m venv .venv
source .venv/bin/activate
python -m pip install -U pip
python -m pip install -e '.[dev]'
pytest
```

## Docs

- `docs/CONFIG.md` (central config, `config.yml`)
- `docs/BUDGET.md` (daily budget + spend tracking)
- `docs/AGENTS.md` (OpenAI + local HF)
- `docs/CLI.md` (CLI reference)

## CLI (WIP)

```bash
code-assist init --repo /path/to/git/repo
code-assist task-create --repo /path/to/git/repo --objective "Fix failing tests"
code-assist task-run --repo /path/to/git/repo --task-id T-0001
code-assist task-list --repo /path/to/git/repo
code-assist task-events --repo /path/to/git/repo --task-id T-0001
```

For general-purpose tasks (e.g. docs/chore) where baseline gates may already pass, you can force the orchestrator to still call an agent:

```bash
code-assist task-run --repo /path/to/git/repo --task-id T-0001 --act-on-pass --agent hf_local
```

### Useful commands

```bash
# Stream events/logs while a task is running:
code-assist task-events --repo /path/to/git/repo --task-id T-0001 --follow
code-assist task-logs   --repo /path/to/git/repo --task-id T-0001 --gate pytest --follow

# Quick "where is my task?" helper:
code-assist task-open --repo /path/to/git/repo --task-id T-0001

# Cleanup old worktrees/artifacts:
code-assist task-prune --repo /path/to/git/repo --keep-last 25
code-assist artifact-prune --repo /path/to/git/repo --keep-last 25

# Metrics (best-effort from event log):
code-assist metrics --repo /path/to/git/repo
code-assist metrics --repo /path/to/git/repo --task-id T-0001

# CI-friendly: export artifacts to a stable directory:
code-assist task-run --repo /path/to/git/repo --task-id T-0001 --export-artifacts-dir /tmp/ci-artifacts

# PR flow: keep task branch and write PR instructions instead of merging:
code-assist task-run --repo /path/to/git/repo --task-id T-0001 --promote-mode pr

# Local worker queue (file-backed):
code-assist worker-enqueue --repo /path/to/git/repo --task-id T-0001 --type task-run
code-assist worker-run-next --repo /path/to/git/repo
```

## Proposals (inbox)

You can seed untrusted proposals manually:

- `.code_assist/inbox/<TASK_ID>/proposal-0001.json`
- `.code_assist/inbox/<TASK_ID>/patch-0001.diff`

The orchestrator consumes proposals in order and records provenance in `.code_assist/db.sqlite3` and `.code_assist/artifacts/<TASK_ID>/`.

## Agents

To auto-generate proposals when the inbox is empty:

- **Mock agent** (deterministic, for tests/demos):

```bash
code-assist task-run --repo /path/to/git/repo --task-id T-0001 --agent mock
```

- **OpenAI-compatible agent** (Chat Completions API):

Set environment variables:

- `CODE_ASSIST_OPENAI_API_KEY`
- `CODE_ASSIST_OPENAI_MODEL` (default `gpt-4o-mini`)
- `CODE_ASSIST_OPENAI_BASE_URL` (default `https://api.openai.com`)

Then run:

```bash
code-assist task-run --repo /path/to/git/repo --task-id T-0001 --agent openai_compat
```

### Events / audit trail

Use `task-events` to see all actions taken. Common event types include:

- `AGENT_CALLED` / `AGENT_ERROR` / `AGENT_PROPOSAL_WRITTEN`
- `PROPOSAL_ACCEPTED` / `PROPOSAL_APPLIED`
- `VERIFICATION_RUN` / `GATE_RESULT`
- `PROMOTED` / `PR_READY`
- `TASK_SUMMARY` (structured end-of-run summary derived from the event log)

### Central config (`config.yml`)

`code_assist` writes a default repo config at `.code_assist/config.yml` on `code-assist init`.
If you have a global config at `~/.config/code_assist/config.yml`, new repos will be seeded from it; otherwise the default comes from a template shipped inside the installed package.

Key settings:
- `daily_budget_usd` (default `10.0`)
- `openai.enabled` (master toggle)
- `openai.*` (api_key, model, price_table)
- `hf_local.*` (model_id, cache_dir `/data/checkpoints`, local_files_only)
- `routing.preferred_agents` (e.g. `["openai_compat","hf_local","mock"]`)

Show the effective config:

```bash
code-assist config-show --repo /path/to/git/repo
```


