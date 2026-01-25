## Search & scheduler pipeline (current design + gaps)

This document explains how `code_assist` does *search* and *scheduling* today (beyond “it runs gates”), and maps the current machinery to the stronger “global best-first search + allocation” ideas described in `ASI.md`.

This is **descriptive**, not a promise: the implementation is intentionally deterministic and bounded, so it prefers **auditability and safety** over theoretical optimality.

### Scope and non-goals

- **Scope**: end-to-end pipeline for `run_task` and `run_task_dag`; candidate action space; scheduling layers; where boundedness/fairness comes from; major gaps and safe next steps.
- **Non-goals**: implementing new search machinery (global best-first, VOI models, candidate DAG expansion, etc.). This doc is intended to make those changes *possible later* without changing behavior now.

### Key artifacts and state

- **Inbox (candidate pool)**: `.code_assist/inbox/<TASK_ID>/proposal-*.json` + `*.diff`
- **Decision records (“judge output”)**: `.code_assist/artifacts/<TASK_ID>/decisions/**/attempt-*.json`
- **Verdicts (“verify output”)**: `.code_assist/artifacts/<TASK_ID>/verdicts/*.json`
- **Event log (source of truth)**: `.code_assist/db.sqlite3` (mirrored to JSONL under `.code_assist/artifacts/<TASK_ID>/events.jsonl`)
- **Worktrees**: `.code_assist/worktrees/<TASK_ID>/...` (managed by `WorkspaceManager`)

Primary implementation references:

- **Orchestrator**: `src/code_assist/orchestrator/orchestrator.py`
- **Inbox**: `src/code_assist/orchestrator/inbox.py`
- **Verification + LVS**: `src/code_assist/orchestrator/verification.py`
- **Event log + bucket stats**: `src/code_assist/orchestrator/event_log.py`
- **Knowledge store (skills/episodic)**: `src/code_assist/orchestrator/knowledge.py`
- **Typed ops translator (optional action-space guardrail)**: `src/code_assist/orchestrator/typed_ops.py`

### Terms (as used in code)

- **Proposal**: an untrusted candidate change (`Proposal` in `models.py`) with either:
  - a **diff** (`patch_path`) or
  - **typed ops** (`ops`) that are deterministically translated into a diff.
- **Attempt**: a single repair iteration in the repair loop (attempt=1..N).
- **Candidate**: a proposal considered in the current attempt.
- **Gate**: a deterministic verification step inside a `VerifyProfile`.
- **Node**: a DAG step (`PlanNode`) when running in `run_task_dag`.

### Pipeline: `run_task` (single-node loop)

At a high level, `run_task` is a **Generate → Judge → Apply → Verify → Learn** loop:

- **Baseline (OBSERVE)**:
  - Create/ensure task worktree.
  - Compile objective contract (if present) and inject enforceable contract gates.
  - Run verification on the baseline repo state using **LVS** to order gates.
  - If baseline passes but the objective is not truly verifiable (e.g. missing contract), the orchestrator can block for human input (via SpecLint questions / missing verifier logic).

- **Repair loop (THINK → EXECUTE → VERIFY)** (repeat up to `max_repairs`):
  - Compute **stuckness** state (may require evidence patches / cap patch size / escalate model / ask human).
  - Compute **candidate allocation**: how many agent candidates vs enumerator candidates to request.
  - If inbox is empty, ask the chosen agent for `agent_cands` proposals and write them into the inbox.
  - Always call the enumerator to enqueue up to `enum_cands` deterministic candidates into the inbox.
  - Build the bounded **inbox window** (fair/rotating) and force-include newly generated proposal keys.
  - Materialize typed-ops proposals into patch files, then run the deterministic judge:
    - **Hard filters**: patch policy, applies cleanly, optional evidence/typed-ops constraints.
    - **Soft score**: prefer smaller LOC deltas; small bonus for evidence patches.
  - Select the best acceptable candidate (deterministic sort) and write a **decision record** (pre-apply).
  - Apply patch and commit into the task worktree; emit observation delta artifacts.
  - Verify again (optionally risk-adjusting the verify profile bundle), using **LVS**.
  - Update decision record (post-verify) with outcome refs and key signals.
  - If PASS: promote (merge or PR), update bucket stats, write learning artifacts, optionally promote a skill artifact.

### Pipeline: `run_task_dag` (multi-node DAG loop)

`run_task_dag` executes a **task decomposition DAG** (planning DAG), not a global search DAG:

- Create or load a `TaskPlan` (optionally auto-plan once if no plan exists).
- Execute nodes in topological order:
  - For each runnable node, run node baseline verification (respecting evaluation budgets).
  - Run a node-scoped repair loop similar to `run_task`, with node-specific proposal key prefixes.
  - Persist `NodeState` to enable resumability (DONE/RUNNING/PENDING).
- Run final verification for the whole DAG and promote if PASS.

### Scheduling layers that exist today

The system’s “scheduler” is **distributed**; there isn’t a single global best-first component.

#### 1) Inbox fairness: bounded *rotating window*

Problem solved: avoid starvation from lexicographic slicing (legacy “first N proposals only” behavior).

Mechanism: `ProposalInbox.list_proposals_window()` returns a bounded window but advances a persisted cursor so later proposals are eventually evaluated.

#### 2) Candidate allocation: coarse UCB between **agent vs enumerator**

Mechanism: `Orchestrator._candidate_allocation()` starts from a stable baseline schedule and optionally shifts a small number of slots using a deterministic UCB score computed from historical PASS/FAIL bucket stats:

- Buckets are coarse (`cand.agent`, `cand.enumerator`, etc.).
- Adaptation is bounded by `shift_cap` and requires a minimum number of trials.

Important: this is **not** a per-candidate VOI model; it’s a two-arm-ish bandit over broad sources.

#### 3) Candidate selection: deterministic judge over bounded candidate set

Mechanism: within an attempt, the orchestrator:

- evaluates candidates from the bounded inbox window (plus forced includes),
- rejects permanently when policy/apply checks fail,
- chooses the best by a simple, deterministic score (size + evidence preference).

This is intentionally myopic and “flat”: it does not maintain a persistent global frontier with best-first expansion.

#### 4) Verification scheduling: LVS (gate ordering) inside a verification run

Mechanism: `VerificationRunner` reorders remaining gates using a value/cost heuristic:

- prioritizes cheap gates and recently failing gates,
- uses historical stats (mean_ms, p_fail),
- incorporates coverage/confidence needs (when enabled),
- defers soak-like gates until stable passes,
- respects suite time budgets.

Important: LVS orders **gates**, not **candidates**.

#### 5) Stuckness governor: escalation ladder (search control)

Mechanism: `StucknessGovernor` detects stagnation via:

- same failure signatures,
- confidence plateaus,
- no new evidence,
- flake streaks,
- no reduction in failing gate count,

and enforces guardrails (evidence required, patch size caps, human escalation).

### Action space (what is “enumerable” today)

The action space is partially enumerable in practice:

- **Typed ops**: a conservative, typed action space translated to diffs (Python/Markdown-focused today).
- **Enumerator**: deterministic candidates from:
  - retrieved skill artifacts and episodic memory (top-N retrieval),
  - fallback “objective contract” variants (spec/test scaffolding),
  - a small “patch grammar” for common repair templates.

This moves toward A3 (“computably enumerable”) but remains **narrow** vs arbitrary program/patch/plan space.

### Gaps vs `ASI.md` (what’s missing, explicitly)

`ASI.md` implies stronger “search + allocation” machinery than what exists today:

- **Missing**: an explicit *global candidate frontier* (priority queue / best-first expansion) spanning attempts and nodes.
- **Missing**: a first-class *candidate DAG* (states, transforms, refinements, provenance) vs a flat inbox.
- **Missing**: rich *value-of-information* models that unify:
  - candidate cost,
  - expected probability of pass,
  - expected coverage/confidence gains,
  - risk tiers and policy constraints.
- **Present (but local)**: LVS gate ordering is a VOI-style heuristic, but only within a verification run.
- **Present (but coarse)**: UCB is applied only across broad candidate sources, not per-candidate decisions.

### Safe next steps (measurement-first; no behavior change)

If you want to evolve toward best-first search without destabilizing the system, the lowest-risk progression is:

- **Frontier observability (artifact-only)**:
  - log candidate “features” into decision records (source subtype, estimated cost proxies, predicted gate impacts when available),
  - persist candidate outcomes (coverage deltas, confidence deltas, risk tier, failure signature deltas).
- **Richer bucket taxonomy**:
  - split enumerator buckets (`cand.enumerator.skill` vs `cand.enumerator.episodic` vs `cand.enumerator.contract` vs `cand.enumerator.grammar`) so allocation learning can become meaningful.
- **Define a candidate-frontier schema**:
  - record (task_id, node_id, attempt, proposal_key) as nodes with edges (“derived from”, “mutates”, “refines contract”), even if the executor still uses the existing judge.

This keeps determinism, auditability, and test stability while making future schedulers *possible*.


