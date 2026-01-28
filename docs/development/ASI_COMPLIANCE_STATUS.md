# ASI Compliance Status (Canonical)

**Status date**: January 27, 2026

This document is the single source of truth for ASI.md alignment. If any other doc conflicts, this one wins.

## Executive status

**Overall**: **Partially compliant** with ASI.md core principles.

**What is aligned**:
- **Contract-driven action space**: Action space constraints are derived from explicit contract tags (`ACTION_SPACE:`) or node contracts, not from policy heuristics.
- **Docs objectives now get real verifiers**: Docs objectives auto-generate ACCEPTANCE blocks that verify `docs/` and `README.md` against code (syntax + symbol references).
- **Action space enforcement**: Orchestrator enforces contract-derived constraints at evaluation time (read-only, required prefixes, must-touch constraints).
- **Replayable, gated execution**: Verification gates and sandboxes enforce deterministic pass/fail promotion.

**What remains incomplete**:
- **A1 (strong oracle synthesis)**: We still lack a general, high-coverage oracle synthesis pipeline for arbitrary tasks. The current system can generate basic invariants and docs verifiers, but not robust, task-specific oracles across the full task spectrum.
- **A2 (unbounded search)**: Search remains bounded by time/attempt limits, so completeness guarantees are not achieved.
- **Transfer gates**: Transfer verification exists but does not yet cover broad precondition families; it is best-effort rather than exhaustive.

## Action space: real state

- **Source of truth**: `ACTION_SPACE:` tags in contracts (objective or node contracts).
- **Enforcement**: In `orchestrator.py`, enforcement uses contract-derived action space; task-level enforcement reads the objective contract if present.
- **Docs-only constraint**: For docs objectives, the contract compiler emits `ACTION_SPACE: docs-only`. This is deliberate: constraints are encoded in the contract, not hardcoded in policy.

## Docs objectives: real verifier behavior

Docs objectives produce verifiers that actually inspect `docs/` and `README.md`:
- Ensure docs exist (docs directory or README).
- Parse Python code examples for syntax validity.
- Validate documented symbols that reference repository packages.

This makes `docs_as_tests` a real gate for docs objectives, not a noop over `spec/` stubs.

## Canonical references

- **ASI axiom spec**: `ASI.md`
- **Action space implementation**: `src/code_assist/orchestrator/node_contract_compiler.py`
- **Objective contract compilation**: `src/code_assist/orchestrator/contract_compiler.py`
- **Docs verifiers**: `spec/objective_contract.md` (generated)

## Known gaps to close (priority order)

1. **General oracle synthesis pipeline** (A1): generate strong, task-specific verifiers for arbitrary software tasks.
2. **Search completeness** (A2): remove boundedness or expand budgets with formal coverage guarantees.
3. **Transfer gates**: run explicit precondition sweeps before promoting skills.

## Deprecations / superseded docs

The following documents are historical and may contain stale claims:
- `docs/development/COMPREHENSIVE_ASI_ANALYSIS.md`
- `docs/development/DETAILED_ASI_COMPLIANCE_ANALYSIS.md`
- `docs/development/ASI_COMPLIANCE_VERIFICATION.md`
- `docs/development/ASI_GAPS_REMAINING.md`
- `docs/development/DEEP_ASI_ANALYSIS.md`
- `docs/development/DOCS_VERIFICATION_ASI_ANALYSIS.md`

Each should carry a superseded banner pointing here.
