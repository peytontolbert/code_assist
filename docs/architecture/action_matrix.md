Below is a documentation-style spec for a “best action matrix” that can drive a multi-agent code-assist ASI: a system that can take any programming task, decompose it, act (edit/run tools), verify, and iterate until promotion-quality evidence exists.

This design is not invented from scratch—it’s a composition of pre-2022, battle-tested agent/control ideas:

MAPE-K (autonomic control loop: Monitor→Analyze→Plan→Execute over Knowledge)

OODA (Observe→Orient→Decide→Act, tight feedback + adaptation)

Three-layer / 3-tier control (reactive + executive + deliberative planner)

BDI (Beliefs/Desires/Intentions: practical reasoning + commitment to plans)

Blackboard control (specialist “knowledge sources” post partial results; controller schedules next actions)

Subsumption (layered overrides—critical for safety & reliability)

HTN planning (hierarchical decomposition into executable task networks)

Teleo-reactive programs (goal pursuit via continuous sensing/acting; great for repair loops)

Code Assist ASI Action Matrix (CAAM v1)
1) Objective

Produce correct changes reliably across arbitrary programming tasks by enforcing:

Actionability: every “thought” produces an executable next step (tool call or request for missing info).

Evidence-backed correctness: promotions require objective gates, not model confidence.

Robust adaptation: the system diagnoses failures and buys the next best evidence (tests, traces, contracts) rather than thrashing.

This is an engineering control architecture, not a cognitive taxonomy.

2) Core idea: a matrix that binds thinking → actions → verification
2.1 The matrix axes

CAAM is a Timescale × Function matrix:

Timescale (rows): Reactive → Executive → Deliberative → Meta
(classic 3-tier control + meta learning)

Function (columns): Observe, Orient, Decide/Plan, Act/Execute, Verify, Learn/Update
(OODA/MAPE-K semantics aligned)

2.2 CAAM matrix (responsibility map)

Rows (Timescale)

L0 Reactive: safety + invariants + fast guards (subsumption-style overrides)

L1 Executive: workflow orchestration, retries, evidence collection (MAPE-K “manager”)

L2 Deliberative: decomposition + strategy selection (HTN/BDI planning)

L3 Meta: calibration, policy improvement, playbook mining (blackboard learning loop)

Columns (Functions)

Observe: gather repo facts, logs, test output

Orient: build working model of task + constraints (BDI “beliefs”)

Decide/Plan: choose plan + commit intentions (BDI “intentions”)

Act/Execute: edit files, run commands, create artifacts

Verify: gates, oracles, tests, static analysis

Learn/Update: update priors, store traces, refine templates

3) System architecture: Blackboard + Layered Control

You run specialists as “knowledge sources” that post artifacts onto a shared blackboard, and a controller schedules next actions (classic blackboard control problem framing).

Diagram
flowchart TD
  U[User Task] --> O[Observe: repo scan, context, constraints]
  O --> B[Blackboard: shared state + artifacts]
  B --> L2[Deliberative Planner (HTN/BDI)]
  L2 --> L1[Executive Sequencer (MAPE-K loop)]
  L1 --> A[Act: tools (edit/run/test/scan/bench)]
  A --> V[Verify: gates + oracles]
  V --> B
  L0[Reactive Guards (subsumption overrides)] --> A
  V --> L3[Meta: calibrate, store playbooks, improve priors]
  L3 --> B


Layering is from classic three-layer control architectures.

Reactive guard overrides are subsumption-inspired (suppress unsafe actions while keeping lower-level competence).

4) The universal execution loop (MAPE-K × OODA)

Each iteration is an autonomic control cycle: Monitor/Observe → Analyze/Orient → Plan/Decide → Execute/Act → Knowledge update.

Diagram
flowchart LR
  M[Monitor/Observe] --> A[Analyze/Orient]
  A --> P[Plan/Decide]
  P --> E[Execute/Act]
  E --> K[Knowledge Update]
  K --> M

5) What makes it “ASI-grade” for code assist: gates + deficits
5.1 Promotion is gate-driven (not “model confidence”)

Define a Gate Set required for each task:

G0: format/lint + build + unit tests

G1: integration tests / golden traces

G2: static contracts (types, SAST, dependency scan)

G3: perf regression gate

G4: fuzz/property/adversarial tests

The Executive cannot promote unless all required gates pass.

5.2 The system reasons in “evidence deficits” (actionable uncertainty)

Every failure or uncertainty must map to a Deficit (which determines the next action):

D_spec: acceptance criteria unclear

D_tests: no oracle / insufficient tests

D_repro: flakiness / nondeterminism

D_scope: blast radius unclear

D_sec: threat surface unclear

D_perf: performance budget unclear

This is where teleo-reactive thinking helps: the loop is “keep acting to make the goal condition true,” using continuous feedback rather than one-shot planning.

6) Deliberative planning model: HTN + BDI commitments
6.1 HTN decomposition (universal task compiler)

HTN replaces abstract goals with tasks and task networks—ideal for turning “do X” into an actionable DAG.

Task → HTN Methods (examples)

“Fix bug” → reproduce → localize → patch → add regression test → run gates

“Add feature” → spec → API contract → implement → tests → docs → gates

“Refactor” → invariants → golden traces → transform → equivalence tests → gates

“Migration” → compatibility matrix → staged rollout plan → dual-run tests → gates

6.2 BDI state (keeps the swarm coherent)

Beliefs: current repo facts, failing tests, dependencies, constraints

Desires: user goals + nonfunctional requirements

Intentions: committed plan (active DAG) that resists thrash but can be reconsidered when evidence changes

7) Executive layer: DAG sequencer + repair policy

The Executive runs a deterministic policy:

Select next node (highest value-of-information / unblocks gates)

Run action (tool call)

Collect artifacts (diffs, logs, traces) onto blackboard

Verify

If fail → classify deficit → schedule the deficit-resolving node

Repair ladder (never thrash)

Buy oracle (tests / golden trace)

Reduce scope (smaller diff, isolate module)

Strengthen contract (types, assertions, invariants)

Add adversarial coverage (property/fuzz)

Ask human only for unresolved D_spec

8) Reactive layer: subsumption-style safety + invariants

Reactive guards run always, and can suppress Executive/Deliberative actions:

prevent deleting/rewriting large areas unless explicitly authorized

block networked execution if sandbox policy forbids

enforce “no merge without gates”

enforce secret-handling policy (no printing env secrets, no uploading keys)

This is the same “layered competence with override” principle described in subsumption architectures.

9) Meta layer: calibration + playbooks (how it improves over time)

Blackboard systems explicitly support opportunistic control: specialists post partial solutions; the controller chooses next steps based on state.

Meta continuously:

stores failure modes → successful repair sequences

updates priors (e.g., “this repo’s tests are flaky”)

refines HTN methods (template improvements)

tracks gate pass probabilities by task type

This is how a smaller model becomes “systemically smarter”: it stops guessing and starts using learned workflows.

Default Specialist Agents (Knowledge Sources)

Minimum useful set (each posts artifacts to blackboard):

Specifier: acceptance criteria, edge cases, nonfunctional requirements

Localizer: finds relevant files, call graph slices, reproduction steps

Patcher: minimal diff implementation

Testsmith: regression tests + property tests; upgrades oracle

Static: types/contracts/lint/SAST

Integrator: integration tests, golden traces

Performance: benchmarks + variance handling

Security: threat model + dep scan + fuzz targets

Auditor: builds the “audit bundle” (what changed, why, evidence)

“Takes all programming tasks” coverage

This architecture generalizes because every task reduces to one of a few action families:

Modify code (edit/patch)

Generate evidence (tests/traces/contracts)

Run verifiers (gates)

Diagnose failures (deficit classification)

Iterate until gates pass

HTN provides the universal decomposition mechanism.
MAPE-K/OODA provide the universal control loop.
Blackboard provides multi-agent coordination.

Next: I can tailor CAAM v1 into your repo-ready “docs/” spec

If you tell me your current gates/tools (e.g., pytest, ruff, mypy, eslint, go test, cargo test, bandit/semgrep, benchmarks), I’ll output:

docs/action-matrix.md (this spec, tightened)

policy/action_matrix.yaml (routing rules: deficits → DAG templates → commands)

schemas/blackboard.json (artifact schema: diffs/logs/test results)

and 3–6 HTN method templates for your most common task kinds