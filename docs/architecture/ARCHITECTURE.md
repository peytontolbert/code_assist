## Architecture

`code_assist` is a transactional “agent orchestrator” designed around a few invariants:

- **No mutation without verification**: repo changes are only promoted after gates pass.
- **Isolated workspaces**: work happens in per-task git worktrees.
- **Append-only audit trail**: events are recorded (and mirrored to JSONL artifacts) for postmortems and metrics.

This doc is intentionally concise and points you to the canonical code.

### Core components

- **Orchestrator**: `code_assist.orchestrator.orchestrator.Orchestrator`
  - Owns task lifecycle, worktree management, proposal consumption, gate execution, and promotion/rollback.
- **Verification**: `code_assist.orchestrator.verification.VerificationRunner`
  - Executes deterministic gates from a `VerifyProfile` (local or docker sandbox) and persists logs + verdict.
- **Policy**: `code_assist.orchestrator.policy.PolicyEngine`
  - Validates patches/paths/commands; enforces deny-lists and “production change requires tests/specs” rules.
- **Discovery buffer**: `code_assist.orchestrator.discovery_buffer.DiscoveryBuffer`
  - Test-time search reuse: max-reward tracking + PUCT-style scoring for candidate selection (no weight updates).
- **Context packs**: `code_assist.orchestrator.context_pack.ContextPackCompiler`
  - Builds deterministic context packs from repo state, domain docs, and optional world-model knowledge.
- **Event log**: `code_assist.orchestrator.event_log.SQLiteEventLog` (SQLite) + `artifacts/<TASK_ID>/events.jsonl`
  - SQLite is the source of truth; JSONL is a convenient export/streaming artifact.
- **CLI**: `code_assist.cli` (`code-assist` entrypoint)
  - Public interface for init/task management/metrics/worker queue.
- **Optional dashboard**: `code_assist.ui.fastapi_dashboard`
  - Thin UI over the same orchestrator primitives.

### Key data paths (within a target repo)

- `.code_assist/db.sqlite3`: canonical event/task store
- `.code_assist/inbox/<TASK_ID>/`: untrusted proposals (`proposal-*.json` + `patch-*.diff`)
- `.code_assist/artifacts/<TASK_ID>/`: gate logs, verdict, jsonl stream, incident/oracle artifacts
- `.code_assist/artifacts/<TASK_ID>/context_pack.json`: execution context pack
- `.code_assist/artifacts/<TASK_ID>/planning_context_pack.json`: planning context pack
- `.code_assist/artifacts/<TASK_ID>/decisions/`: **decision_record** artifacts per attempt/node (machine-queryable “why”)
- `.code_assist/artifacts/<TASK_ID>/verdicts/`: **verdict** artifacts per verification run (machine-queryable “outcome”)
- `.code_assist/profiles/*.json`: verification profiles

### Docs as enforceable contracts

Docs correctness is enforced via deterministic verification gates:

- `spec_lint`: lints `spec/**/*.md` for actionable `ACCEPTANCE:` / `INVARIANT:` blocks
- `docs_as_tests`: compiles `ACCEPTANCE:` blocks into executable tests and runs them

For docs-ish objectives, the orchestrator will automatically prefer the `docs_strict` verify profile (unless you explicitly pass a different `--verify-profile`).

### Contract-driven planning (objective contract)

Objective contracts can optionally define a full DAG plan and lint policy:

- `PLAN_NODE:` blocks (JSON) define explicit plan nodes.
- `PLAN_POLICY:` block (JSON) tunes PlanLint requirements.

Example:

    PLAN_POLICY:
    ```json
    {"require_canonical_nodes": false, "require_allowed_prefixes": false}
    ```

    PLAN_NODE: retrieve
    ```json
    {"title": "Gather context", "objective": "Locate relevant code", "depends_on": [], "verify_profile": "no_gates"}
    ```

    PLAN_NODE: implement
    ```json
    {"title": "Implement", "objective": "Apply fix", "depends_on": ["retrieve"], "verify_profile": "general_strict"}
    ```

If present, the contract-defined plan takes precedence over planner agents.

### Production contracts (orchestrator self-checks)

The orchestrator’s own “production-grade behavior” is enforced via an executable contract pack:

- **Spec pack**: `spec/production_contracts.md`
  - Validates profile seeding (`general_strict`, `docs_strict`)
  - Validates deterministic default planning (retrieve/implement/finalize)
  - Validates DAG node event emission (`NODE_STARTED` / `NODE_FINISHED`)

To enforce these continuously (recommended for CI), use the `contracts_strict` verify profile, which runs:

- `spec_lint` on `spec`
- `docs_as_tests` on `spec` (`ACCEPTANCE` blocks, Python)
- then the baseline `general_strict` gates

### Invariants and contracts

See `docs/architecture/spec/invariants.md` for the invariant-level spec and the rationale behind the guardrails.
