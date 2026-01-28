## Artifacts reference

This system produces **durable, machine-queryable artifacts** under `.code_assist/artifacts/<TASK_ID>/`.

These artifacts complement the append-only event stream (`events.jsonl`) by providing **stable decision records**
and **stable outcomes** that can be indexed, diffed, and audited.

Note: `code-assist task-run` executes tasks via the **DAG runner by default**, so you should expect DAG node events
and per-node artifacts even for “simple” objectives.

### Directory layout (per task)

- **Events (streaming)**: `.code_assist/artifacts/<TASK_ID>/events.jsonl`
- **Context packs**:
  - Execution: `.code_assist/artifacts/<TASK_ID>/context_pack.json`
  - Planning: `.code_assist/artifacts/<TASK_ID>/planning_context_pack.json`
- **Decision records (per attempt / optional per node)**: `.code_assist/artifacts/<TASK_ID>/decisions/`
  - Node-scoped (DAG runs): `.code_assist/artifacts/<TASK_ID>/decisions/<NODE_ID>/attempt-0001.json`
  - Non-node tasks: `.code_assist/artifacts/<TASK_ID>/decisions/attempt-0001.json`
- **Node specs (DAG plan contracts)**: `.code_assist/artifacts/<TASK_ID>/specs/<NODE_ID>.json`
- **Plan candidates**: `.code_assist/artifacts/<TASK_ID>/plan_candidates/attempt-0001.json`
- **Plan lint results**: `.code_assist/artifacts/<TASK_ID>/plan_lint.json` and `plan_lint/attempt-0001.json`
- **Planning search**: `.code_assist/artifacts/<TASK_ID>/planning_search/latest.json`
- **Verdicts (per verification run)**: `.code_assist/artifacts/<TASK_ID>/verdicts/<RUN_KEY>.json`
  - Example run keys: `baseline`, `repair-0001`, `final`, `node-main-baseline`, etc.
- **Learning bundle (per task run)**: `.code_assist/artifacts/<TASK_ID>/learning.json`
  - Compatibility alias: `.code_assist/artifacts/<TASK_ID>/learn.json`
- **Typed-ops patches**: `.code_assist/artifacts/<TASK_ID>/typed_ops/<PROPOSAL_KEY>.diff` (or node-scoped)
- **Oracle artifacts**: `.code_assist/artifacts/<TASK_ID>/oracle/**` (docs-as-tests, traces, spec_lint, properties, etc.)
- **Incident artifacts**: `.code_assist/artifacts/<TASK_ID>/incident/<KIND>/<TS>.json`
- **Discovery buffer**: `.code_assist/artifacts/<TASK_ID>/discovery_buffer/latest.json` (task) and `discovery_buffer/node_<NODE_ID>/latest.json` (node)

### Decision record (`decisions/.../attempt-####.json`)

One decision record is emitted per attempt (and optionally per plan node). It captures:

- **why this agent was chosen**
- **why proposal A beat proposal B** (or why others were rejected)
- **what signals mattered** for the decision (policy checks, applicability, and references to verification signals)
- **what was tried before** (stable hashes of prior patches / attempts)

#### Schema (high-level)

- **task_id**: string
- **node_id**: string | null
- **attempt**: integer
- **context_pack**: string | null (path to context pack used for this attempt)
- **baseline_status**: string | null
- **agent_selection**
  - **ordered_agents**: string[]
  - **chosen_agent**: string | null
  - **reason**: string | null
  - **inputs**: object (e.g. requested agent, routing prefs, escalation flags)
- **candidates**
  - **requested**: integer
  - **generated**: string[] (proposal keys)
  - **evaluated**: object[] (one per candidate)
    - **proposal_key**: string
    - **source**: object | null (agent/inbox metadata when known)
    - **patch_sha256**: string | null
    - **policy**: { **ok**: bool, **reason**: string | null }
    - **applies_cleanly**: { **ok**: bool, **reason**: string | null }
    - **judge_score**: number
    - **judge_reasons**: string[]
- **selected**
  - **proposal_key**: string | null
  - **reason**: string | null
- **prior_attempts**
  - **patch_hashes**: string[] (sha256) — “what was tried before”
  - **proposal_keys**: string[]
- **outcome_ref** (filled post-verify when available)
  - **run_key**: string | null
  - **verdict_path**: string | null

Notes:

- The judge step is designed to be **deterministic and replayable** (no hidden state).
- This artifact is intended to be safe to ingest into analytics (PII should be in events and subject to redaction).

### Verdict (`verdicts/<RUN_KEY>.json`)

Verdict artifacts are emitted by verification. They contain:

- overall status (`PASS`/`FAIL`)
- per-gate results, failures, and primary error
- confidence/coverage signals (when enabled) used by the oracle policy

These are the canonical “outcome” artifacts referenced from decision records.

### Observation delta (`observations/...`)

After applying a proposal patch, the orchestrator writes a deterministic “observation delta” snapshot:

- **Human-friendly text**: `.code_assist/artifacts/<TASK_ID>/observations/<NODE_ID_?> <PROPOSAL_KEY>.txt`
- **Human-friendly text**: `.code_assist/artifacts/<TASK_ID>/observations/<PROPOSAL_KEY>.txt` (task scope) or `observations/<NODE_ID>_<PROPOSAL_KEY>.txt` (node scope)
- **Machine-readable JSON**: `.code_assist/artifacts/<TASK_ID>/observations/<PROPOSAL_KEY>.json` (task scope) or `observations/<NODE_ID>_<PROPOSAL_KEY>.json` (node scope)

The JSON delta includes (best-effort): `touched_paths`, `diffstat`, and `risk_tier`/reasons. The path is also
referenced from `PROPOSAL_APPLIED` events as `observation_delta_json`.

### Oracle artifacts (`oracle/...`)

Oracle gates write structured artifacts per gate run (specs, compile results, run summaries, diffs, generated tests).
Human-in-loop question/answer flows are stored under `oracle/human/` (see `task-question` / `task-answer`).
