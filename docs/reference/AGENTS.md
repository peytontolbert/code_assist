## Agents

### Built-in agents

- `mock`: deterministic, for tests/demos
- `openai_compat`: OpenAI-compatible Chat Completions API
- `hf_local`: local HuggingFace/transformers agent (Llama instruct-style models)

Note: OpenAI usage can be globally disabled via `openai.enabled: false` in `.code_assist/config.yml` (or `CODE_ASSIST_OPENAI_ENABLED=0`).

List agents:

```bash
code-assist agent-list
```

### Built-in planners

- `mock_planner`: deterministic planner (tests/demos)
- `openai_compat_planner`: OpenAI-compatible planner

List planners:

```bash
code-assist planner-list
```

### HF local (`hf_local`)

Install optional deps:

```bash
python -m pip install -e '.[hf]'
```

You’ll also need a compatible `torch` install for your platform/CUDA stack.

The agent is configured to use `cache_dir=/data/checkpoints` and to prefer local files only.
Default model is `meta-llama/Llama-3.2-3B-Instruct` (since it exists in `/data/checkpoints`).

Run:

```bash
code-assist task-run --repo /path/to/git/repo --task-id T-0001 --agent hf_local
```

For general-purpose tasks (e.g. docs/chore) where baseline gates may already pass:

```bash
code-assist task-run --repo /path/to/git/repo --task-id T-0001 --agent hf_local --act-on-pass
```

### Routing / fallback

When no `--agent` is provided and the inbox is empty, the orchestrator:

- prefers the best agent by prior success stats (if enough trials)
- then tries `routing.preferred_agents` from config
- always falls back to `mock`

### Observability

Agent call failures are recorded as `AGENT_ERROR` events (see `code-assist task-events ...`).

### Plugins

Agents and planners can be provided via entry points:

- Work agents: `code_assist.work_agents`
- Planner agents: `code_assist.plan_agents`

Use `agent-list` / `planner-list` to see plugin sources.

