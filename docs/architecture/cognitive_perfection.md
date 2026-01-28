Yep — the v1 I gave is solid as a taxonomy, but for your code-assist “perfection” goal it needs two upgrades:

Collapse into fewer axes that directly drive routing

Make every cell output a DAG template + gates + probability thresholds + escalation rule

Here’s a tighter, more “production policy” version.

CPM-CA v2: A matrix that actually runs your system
Axis A — Promotion Gates (what must be true to merge?)

This is the only thing that matters for “perfection,” so we make it explicit.

G0 Build+Lint+Unit tests

G1 +Integration tests / golden traces

G2 +Static contracts (types, SAST, dep scan)

G3 +Perf/latency regression gate

G4 +Sandboxed adversarial testing (fuzz/property)

A task declares the minimum gate-set required. No gate-set → no merge.

Axis B — Evidence Deficit (what’s missing right now?)

Instead of “evidence type,” track deficits, because deficits drive the next action.

D_spec unclear acceptance criteria

D_tests insufficient tests / no oracle

D_repro flaky/non-deterministic

D_scope blast radius unknown

D_sec threat surface unclear

D_perf perf budget unknown

This prevents thrash: you don’t “run more agents,” you buy the missing evidence.

Axis C — Blast Radius (how dangerous is change?)

R0 local file/function

R1 module boundary

R2 cross-service / public API

R3 infra / deploy / security boundary

Axis D — Change Kind (what type of diff?)

This is huge for code-assist routing.

K_fix bug fix

K_feat feature

K_ref refactor

K_mig migration/upgrade

K_perf perf work

K_sec security change

That’s it: 4 axes. Fewer knobs, more predictive.

Cell → DAG Template (what the matrix must produce)

Every matrix cell resolves to:

DAG nodes

Artifacts

Gates to run

Promotion threshold

Escalation rule (what to do when stuck)

Diagram
flowchart TD
  A[Label task: (Gate-set, Deficits, Radius, Kind)] --> B[Select DAG template]
  B --> C[Generate artifacts: plan, patch, tests, contracts]
  C --> D[Run gates]
  D --> E[Score: pass/fail + P(correct)]
  E --> F{Promote?}
  F -- yes --> G[Merge + audit bundle]
  F -- no --> H[Escalate by deficit type]
  H --> B

The 6 “production” templates you actually need

Most tasks fall into one of these. Each has a deterministic DAG.

T1 — Local Fix (R0–R1, K_fix, typically G0)

Goal: fastest safe patch.

Nodes: Spec-lite → Patch → Unit tests → Lint/build → Promote

Escalation: if failing tests → repair loop; if D_tests → create tests first

T2 — Feature w/ API surface (R1–R2, K_feat, G1 + G2)

Nodes: Spec → Contract/Types → Patch → Tests (unit+integration) → Docs → Gates → Promote

Escalation: if D_spec → ask clarifying questions or generate acceptance tests as spec

T3 — Refactor (K_ref, any R, G1)

Nodes: Invariant extraction → Golden traces → Mechanical refactor → Property tests → Gates

Key: refactors should be proven by equivalence (golden traces), not “seems fine”

T4 — Migration/Upgrade (K_mig, R2–R3, G1+G2)

Nodes: Compatibility matrix → Incremental diff plan → Dual-run tests → Rollback plan → Gates

T5 — Performance (K_perf, R1+, G3)

Nodes: Perf spec (metric+budget) → Benchmark harness → Patch → Variance model → Gates

Escalation: if S1 drift → stabilize benchmark before changing code

T6 — Security-sensitive (K_sec or D_sec present, any R, G2 + G4)

Nodes: Threat model → Patch → SAST + dep scan → Fuzz/property → Gates

Promotion: only if gates pass; probability threshold highest

Replace “probabilities” with a merge score that can’t lie

For code-assist, the best forecast is: evidence-backed confidence.

Define:

E = (# required gates passed) / (# required gates)

U = unmet_deficits_count

R = radius risk multiplier (R0=1, R3=4)

K = kind risk multiplier (K_ref=2, K_mig=3, K_sec=4)

Then:

MergeScore = E - 0.1·U - 0.05·R·K

Promotion requires:

E = 1.0 (all required gates pass), and

MergeScore ≥ threshold (higher threshold for higher risk)

This avoids fake certainty. If you want probabilities later, you can calibrate them from historical MergeScore → success rate.

The “Escalation Ladder” (prevents infinite dumb loops)

When stuck, do one of these per iteration:

Buy missing tests (turn D_tests → resolved)

Reduce scope (smaller diff, isolate module)

Strengthen contract (types/invariants, add assertions)

Add oracle (golden trace, snapshot, property tests)

Human question only if D_spec persists after best-effort spec extraction

This is exactly what makes a 3B model act “smart”: it stops free-form reasoning and forces evidence acquisition.

What I would change from v1 (summary)

Remove “evidence regime weights” as a primary control (too abstract)

Make gate-set the primary axis (because “perfection” = verified)

Track deficits explicitly (so the planner knows the next move)

Add change-kind and blast radius (the two strongest predictors of failure)

Use template DAGs (so routing is deterministic)