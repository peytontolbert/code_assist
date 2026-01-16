# code_assist

`code_assist` is a **transactional orchestrator agent**: it controls *what happens next*, runs *deterministic verification gates*, and only **promotes** changes into canonical state after gates pass.

This repo is currently focused on building the Orchestrator core described in `research.md`:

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

## CLI (WIP)

```bash
code-assist init --repo /path/to/git/repo
code-assist task create --repo /path/to/git/repo --objective "Fix failing tests"
code-assist task-run --repo /path/to/git/repo --task-id T-0001
code-assist task-list --repo /path/to/git/repo
code-assist task-events --repo /path/to/git/repo --task-id T-0001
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


