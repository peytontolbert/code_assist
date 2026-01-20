## CLI quick reference

Initialize:

```bash
code-assist init --repo /path/to/git/repo
```

Create + run:

```bash
code-assist task-create --repo /path/to/git/repo --objective "Fix failing tests"
code-assist task-run --repo /path/to/git/repo --task-id T-0001
```

### `task-run` execution model (default: plan + DAG)

`task-run` executes tasks using the **Task DAG runner** by default:

- If no plan exists yet, the orchestrator creates a deterministic 3-node plan:
  - `retrieve` → `implement` → `finalize`
- The event stream will include node lifecycle events like `NODE_STARTED` / `NODE_FINISHED`.
- Per-node “spec” artifacts are written under `.code_assist/artifacts/<TASK_ID>/specs/` for auditability.

#### Legacy escape hatch

If you need the old single-step behavior temporarily, use:

```bash
code-assist task-run --repo /path/to/git/repo --task-id T-0001 --legacy-single-step
```

This runs the legacy single-step flow (no DAG node events).

Docs/chore tasks (act even if baseline gates pass):

```bash
code-assist task-run --repo /path/to/git/repo --task-id T-0001 --act-on-pass --agent hf_local
```

Docs verification profile (recommended):

- For **docs-ish objectives** (e.g. “update docs”, “README”, “CLI.md”), `task-run` / `task-run-dag` will automatically prefer the `docs_strict` verify profile when you leave `--verify-profile` at its default.
- To override: pass `--verify-profile default` (or any other explicit profile) to force a different gate set.

General verification profile (default):

- For non-doc objectives, leaving `--verify-profile` at its default will select the production baseline `general_strict` profile (fast-first optional tools + pytest).

Chat / human-in-loop:

```bash
code-assist task-message  --repo /path/to/git/repo --task-id T-0001 --role user --content "Please focus on docs/reference/CLI.md"
code-assist task-messages --repo /path/to/git/repo --task-id T-0001 --limit 50
```

Run a long-lived process inside the task worktree (and stop it):

```bash
code-assist task-process-start --repo /path/to/git/repo --task-id T-0001 --name app -- python -m http.server 8000
code-assist task-process-list  --repo /path/to/git/repo --task-id T-0001
code-assist task-process-logs  --repo /path/to/git/repo --task-id T-0001 --name app
code-assist task-process-stop  --repo /path/to/git/repo --task-id T-0001 --name app
```

Notes:

- The process command is passed as argv (no shell). Use `--` before the command so flags like `-c` are treated as process args.
- Commands/args are policy-validated; avoid shell-like separators (e.g. `;`, `&&`, `|`) in arguments.

Streaming:

```bash
code-assist task-events --repo /path/to/git/repo --task-id T-0001 --follow
code-assist task-logs --repo /path/to/git/repo --task-id T-0001 --gate pytest --follow
```

Worker queue:

```bash
code-assist worker-enqueue --repo /path/to/git/repo --task-id T-0001 --type task-run --act-on-pass --agent hf_local
code-assist worker-run-next --repo /path/to/git/repo
```

Config:

```bash
code-assist config-show --repo /path/to/git/repo
```

Budget:

```bash
code-assist budget --repo /path/to/git/repo
```

Artifacts (audit-friendly, machine queryable):

- Decision records (why a proposal/agent was chosen): `.code_assist/artifacts/<TASK_ID>/decisions/`
- Verdicts (per verification run): `.code_assist/artifacts/<TASK_ID>/verdicts/`
- Full reference: `docs/reference/ARTIFACTS.md`

### Rollout + migration notes

- **Existing repos keep working**: profile seeding is **additive** and will not overwrite an existing `.code_assist/profiles/default.json`.
- **New profiles are optional**: `general_strict`, `docs_strict`, and `contracts_strict` are added only if missing.
- **Legacy flag deprecation**: `--legacy-single-step` exists as an escape hatch; plan to migrate automation to the DAG default and treat the legacy flag as temporary.


