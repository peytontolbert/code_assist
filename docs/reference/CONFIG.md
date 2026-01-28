## Config (`config.yml`)

`code_assist` loads configuration from (first match wins):

- `$CODE_ASSIST_CONFIG_PATH`
- `<repo>/.code_assist/config.yml`
- `<repo>/.code_assist/config.yaml`
- `<repo>/.code_assist/config.json`
- `~/.config/code_assist/config.yml|config.yaml|config.json`

On `code-assist init`, a default repo config is written to `.code_assist/config.yml`.

### Universal (global) config

If you create a global config at `~/.config/code_assist/config.yml` (or `.yaml`/`.json`), `code-assist init` will seed new repos from it (first init only).

Precedence (first match wins):

- `$CODE_ASSIST_CONFIG_PATH`
- `<repo>/.code_assist/config.yml|config.yaml|config.json`
- `~/.config/code_assist/config.yml|config.yaml|config.json`

### Default template origin

If there is no repo config and no global config, `code_assist` writes the repo config from a **default template shipped inside the installed package** (wheel/sdist). This keeps the “first init” experience consistent across installs.

### Example

```yaml
daily_budget_usd: 10.0

openai:
  enabled: false            # master toggle: local-only when false
  base_url: https://api.openai.com
  api_key: ""              # prefer leaving empty and using env vars / secrets manager
  model: gpt-4o-mini
  temperature: 0.0
  max_tokens: 1400
  timeout_seconds: 120
  price_table:
    gpt-4o-mini:
      input_per_1m: 0.15
      output_per_1m: 0.60

hf_local:
  model_id: meta-llama/Llama-3.2-3B-Instruct
  cache_dir: /data/checkpoints
  local_files_only: true
  device: "cuda:0"
  # Optional: hard override for background runs (otherwise auto-detected).
  runner_python: "/home/peyton/miniconda3/envs/code_assist_runtime/bin/python3.11"
  require_cuda: true
  max_new_tokens: 512
  temperature: 0.2
  context_chunk_chars: 8000
  context_chunk_tokens: 0

routing:
  preferred_agents: ["openai_compat", "hf_local"]

domain_knowledge:
  enabled: true
  include_globs:
    - docs/**/*.md
    - spec/**/*.md
    - adr/**/*.md
    - adrs/**/*.md
    - design/**/*.md
    - rfc/**/*.md
    - README.md
  always_include_globs:
    - spec/**/*.md
    - spec/**/*.md
    - README.md
  tracked_only: true
  include_dependency_manifests: true
  max_files: 25
  max_file_bytes: 120000
  top_k_snippets: 8
  max_excerpt_chars: 4000

orchestrator_docs:
  enabled: true
  root_dir: .code_assist/orchestrator_docs
  include_globs: ["**/*.md", "**/*.txt", "**/*.json"]
  max_files: 15
  max_file_bytes: 120000
  max_excerpt_chars: 4000

world_model:
  enabled: true
  max_python_files: 500
  max_file_bytes: 200000
  max_import_edges: 5000
  max_test_files: 500
  max_spec_files: 200
  max_spec_blocks: 500

planning_search:
  enabled: false
  max_patterns: 8
  max_hits_per_pattern: 50
  timeout_seconds: 8

planning_parallel:
  enabled: false
  planners: ["openai_compat_planner", "hf_local_planner"]
  max_workers: 3

oracle_confidence:
  enabled: true
  minimum_required: 0.0

oracle_coverage:
  enabled: true
  min_acceptance_blocks: 0
  min_invariant_blocks: 0
  min_golden_trace_cases: 0
  min_differential_cases: 0
  min_fuzz_iterations: 0
  # Optional line-coverage threshold in [0,1]. When set, pytest gates are wrapped under coverage.py
  # (best-effort, local runs only) and PASS can be downgraded if coverage is below threshold.
  # If coverage tooling/artifacts are missing, the run reports `coverage_threshold_unavailable=true`
  # but does not fail solely due to missing tooling.
  coverage_threshold: null
  critical_module_globs: []

dual_control:
  enabled: false
  minimum_approvals: 2
  scopes: ["promotion"]
  apply_to_task_types: ["deploy", "security"]

learning_value_scheduler:
  enabled: true
  stable_passes_before_soak: 1
  history_limit: 200

stuckness_guardrail:
  enabled: true
  same_failure_signature_attempts: 3
  confidence_plateau_attempts: 3
  confidence_epsilon: 0.01
  no_new_evidence_attempts: 3
  flake_streak_attempts: 3
  no_failed_gate_reduction_attempts: 3
  require_evidence_patch: true
  stuck_max_loc_delta: 400
  ask_human_after_stuck_events: 2
  escalate_model_after_stuck_events: 1

path_risk:
  - glob: "security/**"
    penalty: 0.2
  - glob: "auth/**"
    penalty: 0.2
  - glob: ".github/**"
    penalty: 0.1

discovery_reward:
  # Reward shaping weights are controlled via env vars (defaults shown).
  w_pass: 1.0
  w_conf: 0.3
  w_cov: 0.1
  w_fail_gate: 0.05
  w_flake: 0.05
  w_overfit: 0.3
  w_mutation: 0.2
  w_trivial: 0.2
  w_risk_high: 0.2
  w_risk_critical: 0.4
  w_gate_delta: 0.05
  w_strength_pass: 0.2
  w_coverage_pass: 0.1
  w_loc: 0.001
  w_touch: 0.01
  w_evidence: 0.1
  w_time: 0.0001
  w_lint: 0.1
  w_format: 0.05
  min: 0.0
  max: 2.0
```

### Domain knowledge (repo-authored docs)

`domain_knowledge` controls **repo-tracked** documentation/spec grounding that is injected into context packs (and now also into planner prompts via the planning context pack).

- It is intended for docs that **live in the repository** (e.g. `docs/`, `spec/`, ADRs/RFCs, `README.md`).
- It is bounded (max files/bytes/excerpts) to keep prompts deterministic and small.

### Orchestrator docs (AI-generated, self-produced)

`orchestrator_docs` is a separate channel for **orchestrator-generated** specs/notes stored under `.code_assist/` (not git-tracked).

This avoids mixing “repo truth” with “AI-produced internal notes” while still letting the system use self-produced knowledge in future context packs/plans.

### Planning search phase (optional)

`planning_search` enables a **planner-proposed search phase**:

- the planner proposes a few search patterns
- the orchestrator executes bounded, read-only searches (deterministic + auditable)
- results are embedded into `planning_context_pack.json` before the final plan is proposed

### World model (persistent repo summary)

`world_model` builds a compact, structured summary of the repo (stored in SQLite) that can be injected into context packs to reduce repeated discovery work. It is bounded by file/graph limits to stay deterministic.

### Oracle confidence and coverage budgets

`oracle_confidence` lets the orchestrator compute a confidence score and optionally enforce a minimum.

`oracle_coverage` defines best-effort “coverage as a contract” targets. A task can fail even if verification gates pass when these budgets are too thin.

### Dual-control approvals

`dual_control` lets you require multiple independent approvals (recorded as `ORACLE_APPROVAL` events) before a PASS verdict is accepted for specific task types/scopes.

### Learning value scheduler (LVS)

`learning_value_scheduler` re-orders verification gates based on expected information gain vs cost, while respecting coverage/confidence requirements and evaluation budgets.

### Stuckness guardrail

`stuckness_guardrail` detects repeated failures or lack of progress and enforces an escalation ladder (e.g., require evidence patches, cap churn, ask for human input).
