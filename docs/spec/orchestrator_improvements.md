# Orchestrator workflow improvements (2026-01)

This document captures small but high-leverage improvements to the orchestrator’s
default workflow, based on observed behavior in baseline runs.

## Goals

- Make baseline verification faster for **spec-only failures**.
- Make “docs-ish” objectives enforce **docs-only patches** consistently and with clear errors.

## Non-goals

- Redesign the full verification/profile model (e.g., per-gate setup isolation).
- Change the semantic policy requirements for production code (tests/specs), except where
  we improve error clarity for docs-only tasks.

## Improvements

### 1) SpecLint preflight (run before setup)

ACCEPTANCE: speclint_preflight_short_circuit

- Given a verify profile that includes:
  - at least one `spec_lint` gate (hard)
  - at least one setup step (e.g., creating a venv or installing deps)
- And the `spec_lint` gate would FAIL
- Then verification MUST:
  - run `spec_lint` before setup
  - short-circuit without running any setup steps
  - return a FAIL verdict whose `setup_results` are empty

Rationale: `spec_lint` is a pure repo-content lint and does not require environment setup.

### 2) Docs-ish objective guardrail (always enforce docs-only patches)

ACCEPTANCE: docsish_guardrail_always

- Given a task objective that is “docs-ish” (contains “docs”, “readme”, etc.)
- When evaluating any candidate patch (agent-generated or inbox):
  - If the patch does not touch `docs/` or `README.md`, it MUST be rejected with a clear policy error:
    - `Docs objective requires touching docs/ or README.md; touched=[...]`
  - This rejection MUST happen even if baseline verification is currently FAILing.

Rationale: For docs tasks, we should not propose code changes to fix unrelated failures; instead we should
produce a docs patch that resolves the docs-related gate failures.

## Edge cases

| Scenario | Expected behavior |
|---|---|
| Docs-ish objective + patch touches `src/` only | Reject with docs-only error (not “touch tests/”) |
| Docs-ish objective + patch touches `README.md` only | Accept (subject to other policy checks) |
| Non-doc objective + patch touches `src/` only | Normal policy applies |
| `spec_lint` fails hard early | Setup steps are skipped; gate logs/report still written |


