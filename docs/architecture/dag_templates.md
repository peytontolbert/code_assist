This repo uses deterministic DAG templates (“CAAM templates”) as the default/fallback planner.
They turn a high-level objective into a small, execution-contract-compliant plan.

## Implemented template categories

The canonical execution contract expects these nodes to exist (in this order, with optional inserts):

- `retrieve` (verify profile: `no_gates`)
- `implement`
- `finalize`

Templates may insert additional nodes (e.g. `specify`, `triage`) as long as the canonical nodes remain present.

### Core change templates

- **`T_bugfix`**: correct wrong behavior
- **`T_feature`**: add new behavior (includes an explicit `specify` node)
- **`T_refactor`**: restructure with behavioral equivalence (includes an `equivalence` evidence node)
- **`T_migration`**: dependency/platform/API upgrades (includes a `compat_matrix` node)
- **`T_perf`**: performance work (includes a `benchmark` evidence node)
- **`T_security`**: security-sensitive changes (includes `security_review` node)
- **`T_docs`**: docs-only work (forces `docs_strict` verification)

### “Gap” categories (now implemented)

These are common real-world categories that previously fell back to `T_bugfix` even when that wasn’t a great fit.

- **`T_investigation`**: investigation-first / triage / diagnosis
  - Inserts `triage` between `retrieve` and `implement` to bias toward reproduction + localization first.
- **`T_tooling_ops`**: CI/build/tooling/packaging/release engineering
  - Inserts `reproduce_env` between `retrieve` and `implement` to bias toward environment reproduction + logs first.

## How templates are selected (“categories” routing)

Selection is deterministic and lives in `src/code_assist/orchestrator/template_selector.py`.

- **By `task_type`**
  - `docs` → `T_docs`
  - `security|sec` → `T_security`
  - `perf|performance` → `T_perf`
  - `migration|migrate|upgrade` → `T_migration`
  - `refactor` → `T_refactor`
  - `feature|feat` → `T_feature`
  - `debug|triage|diagnosis|investigation|incident` → `T_investigation`
  - `ci|build|ops|tooling|infra|devops` → `T_tooling_ops`

- **By objective keywords (when `task_type` isn’t set well)**
  - CI/build terms (`github actions`, `pipeline`, `docker`, `packaging`, …) → `T_tooling_ops`
  - Investigation terms (`investigate`, `root cause`, `repro`, `debug`, …) → `T_investigation`

- **By inferred deficits (best-effort)**
  - `D_sec` → `T_security`
  - `D_perf` → `T_perf`
  - `D_repro` → `T_investigation`

## Note on “no patch” investigation outcomes

Some investigations should conclude with “no code change; here’s the evidence + next steps”.
Today’s executor is patch/proposal-driven, so `T_investigation` still converges via a code artifact
when possible (e.g. a repro test, instrumentation, or the actual fix).

So: close, but I wouldn’t call it complete without at least Investigation and Tooling/Ops.