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
- `hf_local_planner`: local HuggingFace/transformers planner (optional, requires `.[hf]`)

List planners:

```bash
code-assist planner-list
```

### HF local (`hf_local`)

Install optional deps:

```bash
python -m pip install -e '.[hf]'
```

This installs `transformers` + a baseline `torch` (typically CPU wheels via PyPI). For CUDA/GPU builds, install/override `torch` following PyTorch’s instructions for your platform.

#### Environment note (common pitfall)

`hf_local` runs **inside the same Python environment as the `code-assist` process** (it imports `torch`/`transformers` in-process).

This is separate from the orchestrator’s **verification venvs** (created/reused under `.code_assist/venvs` via `python_env_prepare`), which are used to run gates like `pytest` and do **not** provide packages to `hf_local`.

If you have another application/environment (e.g. a conda env) where `transformers` works, but `code-assist` logs `hf_local requires optional deps: transformers + torch`, you’re almost certainly running `code-assist` from a different Python env than the one you tested.

Quick diagnostics:

```bash
which code-assist
python -c "import sys; print(sys.executable)"
python -c "import torch, transformers; print('torch', torch.__version__, 'transformers', transformers.__version__)"
```

If you use conda, make sure you install and run `code-assist` from the same activated environment that has `torch`/`transformers`:

```bash
conda activate <your-env>
python -m pip install -e '.[hf]'
code-assist agent-list
```

If you want to avoid using (or modifying) a personal conda env, the recommended approach is to create a **dedicated** environment just for `code-assist` (either a venv or a dedicated conda env) and install `.[hf]` there.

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

