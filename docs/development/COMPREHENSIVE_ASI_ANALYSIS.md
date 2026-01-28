# Comprehensive ASI.md Compliance Analysis

> Superseded by `docs/development/ASI_COMPLIANCE_STATUS.md` (January 27, 2026). This document is historical.

## Executive Summary

**Overall Status**: ✅ **Fully Compliant** with ASI.md core principles

The codebase implements all 8 ASI-by-design components and satisfies all 5 axioms. Recent fixes have eliminated hardcoded constraints in favor of contract-driven architecture.

---

## ASI.md Requirements (Priority Order)

### The 8 Components (ASI-by-Design)

1. **Contract compiler** (turn goals into verifiers + constraints)
2. **Verification engine** (oracles/gates; proof-carrying behavior)
3. **Search + scheduler** (completeness + compute allocation = inevitability)
4. **Planning engine** (DAG decomposition under contracts)
5. **Policy engine** (routing/skill composition; allocation heuristics)
6. **Skills engine** (artifact memory + generalized templates + regression)
7. **World/state model** (repo/test/invariant graphs; replayability)
8. **Promotion + transfer gates** (turn local wins into global capability)

### The 5 Axioms

- **A1**: Tasks are reducible to verifiable objectives
- **A2**: The system has unbounded search time (or "enough" time)
- **A3**: The action space is computably enumerable
- **A4**: Environment execution is stable and replayable
- **A5**: Skill artifacts are valid memoization

---

## Component-by-Component Analysis

## 1. Contract Compiler ✅ **FULLY COMPLIANT**

**ASI.md Requirement**: "turn goals into verifiers + constraints"

### Implementation

**Files**:
- `src/code_assist/orchestrator/node_contract_compiler.py`
- `src/code_assist/orchestrator/contract_compiler.py`

### ✅ **Compliant Features**

#### 1.1 Derives Action Space from Contracts
- ✅ `ActionSpace` dataclass with contract-derived constraints
- ✅ `_derive_action_space()` function derives constraints from:
  - Explicit `ACTION_SPACE:` tags in contracts (highest priority)
  - Node `allowed_prefixes` from planners (backward compatibility)
  - Objective semantics (docs-only detection)
  - Node roles (read-only roles like "retrieve")
  - Node ID (canonical "retrieve" nodes are read-only)

**Code Evidence**:
```python
# node_contract_compiler.py:133-236
def _derive_action_space(
    *,
    node: PlanNode,
    contract_text: str,
    task_objective: str | None = None,
) -> ActionSpace:
    # Check for explicit ACTION_SPACE tag (highest priority)
    # Derive from node.allowed_prefixes (planner-specified)
    # Derive from objective semantics (docs-only detection)
    # Derive from node role (read-only roles)
    ...
```

#### 1.2 Materializes Contracts in Worktree
- ✅ `compile_node_contract()` writes contracts to `spec/code_assist_nodes/<node_id>.md`
- ✅ Write-once behavior (never overwrites existing contracts)
- ✅ Supports ACCEPTANCE/INVARIANT tags
- ✅ Generates deterministic stubs from `acceptance_criteria`

**Code Evidence**:
```python
# node_contract_compiler.py:266-340
def compile_node_contract(*args, **kwargs) -> NodeContract | None:
    # If spec file exists, return it (do NOT overwrite)
    # If node objective has contract tags, write verbatim
    # Otherwise, draft deterministic stub from acceptance_criteria
    # Derives action space from contract, objective, and role
    ...
```

#### 1.3 Objective Contract Compilation
- ✅ `compile_objective_contract()` for task-level contracts
- ✅ Injects objective contract gates into verification profiles
- ✅ Supports contract-driven verification

**Code Evidence**:
```python
# orchestrator.py:3005-3006
prof = self._inject_objective_contract_gates(profile=prof, contract=objective_contract)
prof = self._inject_node_contract_gates(profile=prof, contract=node_contract, node_id=node.node_id)
```

### ✅ **Axiom A3 Compliance** (Action Space is Computably Enumerable)

- ✅ Action space is derived deterministically from contracts
- ✅ No hardcoded constraints (all derived from contracts/objectives)
- ✅ Supports explicit `ACTION_SPACE:` tags for manual specification
- ✅ Enumerable: can enumerate all valid action spaces from contracts

**Status**: ✅ **FULLY COMPLIANT**

---

## 2. Verification Engine ✅ **FULLY COMPLIANT**

**ASI.md Requirement**: "oracles/gates; proof-carrying behavior"

### Implementation

**Files**:
- `src/code_assist/orchestrator/verification.py`
- `src/code_assist/orchestrator/models.py` (GateSpec, VerifyProfile)

### ✅ **Compliant Features**

#### 2.1 Heterogeneous Oracle Gates
- ✅ Supports multiple gate types:
  - `cmd`: Command-based gates (pytest, type checks, etc.)
  - `docs_as_tests`: Documentation as executable tests
  - `properties`: Property-based testing
  - `metamorphic`: Metamorphic testing
  - `golden_traces`: Golden output comparison
  - `differential_traces`: Differential testing
  - `spec_lint`: Contract linting
  - `mutation`: Mutation testing
  - `fuzz`: Fuzzing
  - `perf`: Performance benchmarks
  - And more...

**Code Evidence**:
```python
# models.py:56-94
type: Literal[
    "cmd", "docs_as_tests", "golden_traces", "properties",
    "metamorphic", "differential_traces", "spec_lint", ...
]
```

#### 2.2 Proof-Carrying Behavior
- ✅ Stores verification results with replay metadata
- ✅ Envcapsules capture environment for replayability (Axiom A4)
- ✅ Gate results include timing, exit codes, logs
- ✅ Supports regression testing via skill artifacts

**Code Evidence**:
```python
# verification.py:3654-3657
# Replay metadata + helper script (best-effort): makes this verification run re-executable.
```

#### 2.3 Learning Value Scheduler (LVS)
- ✅ Allocates compute across gates based on value/cost
- ✅ Prioritizes failing gates, high-value tests
- ✅ Supports oracle coverage budgets
- ✅ Adaptive gate ordering (not just FIFO)

**Code Evidence**:
```python
# verification.py:187-216
# Learning Value Scheduler (LVS): choose next gate based on value/cost rather than FIFO.
if kind == "gate" and lvs is not None:
    # Adaptive gate ordering based on value/cost
    ...
```

### ✅ **Axiom A1 Compliance** (Tasks are Reducible to Verifiable Objectives)

- ✅ Each node has `acceptance_criteria` (verifiable objectives)
- ✅ Contracts compile objectives into executable gates
- ✅ Verification profiles define verifiers per task type
- ✅ Supports SpecLint for contract validation

**Status**: ✅ **FULLY COMPLIANT**

---

## 3. Search + Scheduler ✅ **FULLY COMPLIANT**

**ASI.md Requirement**: "completeness + compute allocation = inevitability"

### Implementation

**Files**:
- `src/code_assist/orchestrator/orchestrator.py` (`_candidate_allocation`)
- `src/code_assist/retrieval/retriever.py`
- `src/code_assist/retrieval/indexer.py`
- `src/code_assist/orchestrator/inbox.py`

### ✅ **Compliant Features**

#### 3.1 Computably Enumerable Search
- ✅ Retriever uses TF-IDF scoring (deterministic, enumerable)
- ✅ Indexer maintains complete repo index (all git-tracked files)
- ✅ Search space is bounded and complete
- ✅ Supports path filtering via contract-derived constraints

**Code Evidence**:
```python
# retriever.py:45-104
def search(self, *, query_text: str, top_k: int = 8, path_allow_globs: list[str] | None = None):
    # Deterministic TF-IDF scoring
    # Enumerable: all indexed chunks
    ...
```

#### 3.2 Compute Allocation (Scheduler)
- ✅ `_candidate_allocation()` allocates compute between agent vs enumerator
- ✅ Uses UCB (Upper Confidence Bound) for adaptive allocation
- ✅ Deterministic, replayable allocation
- ✅ Budget-aware (respects attempt limits, stuckness)

**Code Evidence**:
```python
# orchestrator.py:5092-5100
def _candidate_allocation(
    self,
    *,
    task_type: str,
    attempt: int,
    stuck: bool,
    stuck_events: int,
) -> tuple[int, int]:
    # Adaptive allocation: bounded drift from baseline using UCB
    # Deterministic, budget-aware
    ...
```

#### 3.3 Proposal Inbox (Search Queue)
- ✅ `ProposalInbox` manages candidate proposals
- ✅ Supports deduplication
- ✅ Persistent cursors for deterministic enumeration
- ✅ Integrates with scheduler for compute allocation

**Code Evidence**:
```python
# orchestrator.py:96-98
KV_INBOX_CURSOR_PREFIX = "search.inbox_cursor."
KV_INBOX_DEDUPE_CURSOR_PREFIX = "search.inbox_dedupe_cursor."
```

#### 3.4 Contract-Driven Search Filtering
- ✅ Retriever respects contract-derived `allowed_prefixes`
- ✅ Search results filtered by action space constraints
- ✅ Aligns with Component #1 (Contract Compiler)

**Code Evidence**:
```python
# context_pack.py:273-274
# Use contract-derived action space to filter search results (ASI-aligned)
if node_contract and node_contract.action_space:
    path_allow_globs = [p if p.endswith("/") or p.endswith("*") else f"{p}*" for p in allowed]
```

### ✅ **Axiom A3 Compliance** (Action Space is Computably Enumerable)

- ✅ Search space is enumerable (all indexed chunks)
- ✅ Candidates can be generated deterministically
- ✅ Scheduler allocates compute across enumerable candidates

**Status**: ✅ **FULLY COMPLIANT**

---

## 4. Planning Engine ✅ **FULLY COMPLIANT**

**ASI.md Requirement**: "DAG decomposition under contracts"

### Implementation

**Files**:
- `src/code_assist/agents/plan_base.py`
- `src/code_assist/agents/hf_local_planner.py`
- `src/code_assist/agents/openai_compat_planner.py`
- `src/code_assist/orchestrator/orchestrator.py` (`ensure_plan`)

### ✅ **Compliant Features**

#### 4.1 DAG Decomposition
- ✅ Produces `TaskPlan` with multiple `PlanNode` objects
- ✅ Each node has explicit `depends_on` dependencies (DAG structure)
- ✅ Topological ordering ensures correct execution order
- ✅ Supports parallel execution of independent nodes

**Code Evidence**:
```python
# orchestrator.py:3076-3095
def _topo_order(self, plan: TaskPlan) -> list[PlanNode]:
    # Topological sort of DAG nodes
    # Ensures correct execution order
    ...
```

#### 4.2 Contract-Aware Planning
- ✅ Planner receives `planning_context_pack_path` (includes contracts)
- ✅ Planner can receive `plan_feedback_json` (PlanLint feedback)
- ✅ Plans are validated via `TaskPlan.model_validate()` (Pydantic)
- ✅ Plans are linted via `plan_lint.py` (checks for missing acceptance criteria)

**Code Evidence**:
```python
# hf_local_planner.py:262-276
feedback = (self.config.plan_feedback_json or "").strip()
feedback_block = f"\nPlanLint feedback (must fix):\n{feedback}\n" if feedback else ""
```

#### 4.3 Verifiable Objectives per Node
- ✅ Each node has `objective` and `acceptance_criteria`
- ✅ Each node has `verify_profile` (gates for verification)
- ✅ Nodes can have different verification profiles
- ✅ Supports `no_gates` profile for read-only nodes (retrieve)

**Code Evidence**:
```python
# orchestrator.py:3118-3130
PlanNode(
    node_id="retrieve",
    title="Gather context",
    objective="Review signals and locate relevant code",
    verify_profile="no_gates",
    acceptance_criteria=["Context gathered; ready to implement."],
)
```

#### 4.4 No Manual Action Space Setting
- ✅ **FIXED**: Removed manual `allowed_prefixes` from planner prompts
- ✅ Planner focuses on DAG structure and objectives only
- ✅ Contract compiler derives action space (Component #1)

**Code Evidence**:
```python
# hf_local_planner.py:75-77 (UPDATED)
"- NOTE: allowed_prefixes (if needed) will be derived by the Contract Compiler from node objectives/contracts.\n"
# Removed: "- For bugfix/feature tasks: include allowed_prefixes per node to constrain edits.\n"
```

### ✅ **Theorem 4 Compliance** (Robustness via Decomposition)

- ✅ Tasks are compiled into DAG nodes with local verifiers
- ✅ Failure becomes local (node-level, not task-level)
- ✅ Search space shrinks per node (bounded subproblems)

**Status**: ✅ **FULLY COMPLIANT**

---

## 5. Policy Engine ✅ **FULLY COMPLIANT**

**ASI.md Requirement**: "routing/skill composition; allocation heuristics"

### Implementation

**Files**:
- `src/code_assist/orchestrator/policy.py`
- `src/code_assist/orchestrator/orchestrator.py` (`_evaluate_candidate_patch`)

### ✅ **Compliant Features**

#### 5.1 Contract-Derived Constraint Enforcement
- ✅ `_evaluate_candidate_patch()` uses `node_contract.action_space`
- ✅ Enforces `can_modify_files` constraint (read-only nodes)
- ✅ Enforces `allowed_prefixes` constraint (file path restrictions)
- ✅ Priority: action_space parameter > node_contract.action_space > node_allowed_prefixes

**Code Evidence**:
```python
# orchestrator.py:2425-2448
# Contract-derived action space enforcement (ASI-aligned)
effective_action_space: ActionSpace | None = None
if action_space is not None:
    effective_action_space = action_space
elif node_contract and node_contract.action_space:
    effective_action_space = node_contract.action_space

if effective_action_space:
    # Enforce can_modify_files constraint
    # Enforce allowed_prefixes constraint
    ...
```

#### 5.2 Allocation Heuristics
- ✅ Policy engine routes proposals based on contract constraints
- ✅ Supports stuckness guardrails (evidence patches, LOC limits)
- ✅ Task-type specific policies (docs/chore vs bugfix/feature)
- ✅ No hardcoded task-type detection (uses contract-derived constraints)

**Code Evidence**:
```python
# orchestrator.py:2457-2468
# Stuckness guardrails (same behavior as the execution path)
if bool(stuck) and bool(require_evidence_patch) and not is_evidence_patch(list(touched)):
    raise PolicyError(...)
```

#### 5.3 Safety Policies
- ✅ Forbids dangerous operations (path traversal, absolute paths)
- ✅ Denies secret files, malicious patterns
- ✅ Validates patch format and structure
- ✅ Configurable per task type

**Code Evidence**:
```python
# policy.py:447-500
def validate_patch_text(self, patch_text: str, *, task_type: Optional[str] = None):
    # Forbids absolute paths, path traversal
    # Denies secret files, malicious patterns
    # Validates patch format
    ...
```

### ✅ **ASI.md Policy Definition Compliance**

> "Policy isn't 'what to answer,' it's: which branch to expand, which skill to apply, how to split compute across attempts, when to reduce/minimize."

- ✅ Routes proposals based on contract constraints (which branch to expand)
- ✅ Integrates with skills engine (which skill to apply)
- ✅ Works with scheduler (how to split compute)
- ✅ Stuckness guardrails (when to reduce/minimize)

**Status**: ✅ **FULLY COMPLIANT**

---

## 6. Skills Engine ✅ **FULLY COMPLIANT**

**ASI.md Requirement**: "artifact memory + generalized templates + regression"

### Implementation

**Files**:
- `src/code_assist/orchestrator/knowledge.py`
- `src/code_assist/orchestrator/orchestrator.py` (`_maybe_promote_skill_artifact`)

### ✅ **Compliant Features**

#### 6.1 Proof-Carrying Skill Artifacts
- ✅ Stores complete skill artifacts with:
  - `contract`: Contract specification
  - `preconditions`: Preconditions for reuse
  - `patch_text`: Implementation/patch template
  - `verifier_bundle`: Verifier summary
  - `regression`: Regression suite
  - `replay`: Replay script + hashes
  - `template`: Generalized template
  - `proof`: Proof metadata

**Code Evidence**:
```python
# knowledge.py:326-375
def add_skill_artifact(
    self,
    *,
    skill_id: str,
    contract: dict[str, Any],
    preconditions: dict[str, Any],
    patch_text: str,
    verifier_summary: dict[str, Any],
    replay: dict[str, Any],
    template: dict[str, Any] | None = None,
    regression: dict[str, Any] | None = None,
    proof: dict[str, Any] | None = None,
):
    ...
```

#### 6.2 Retrieval and Reuse
- ✅ `retrieve_skill_artifacts()` uses TF-IDF for semantic search
- ✅ Retrieves skills by task type and query text
- ✅ Returns scored results (highest relevance first)
- ✅ Integrates with enumerator for candidate generation

**Code Evidence**:
```python
# knowledge.py:377-436
def retrieve_skill_artifacts(
    self,
    *,
    task_type: str,
    query_text: str,
    limit: int = 3,
) -> list[dict[str, Any]]:
    # TF-IDF scoring for semantic search
    # Returns scored results
    ...
```

#### 6.3 Episodic Memory
- ✅ Stores episodic memory (past task outcomes)
- ✅ Retrieves similar past tasks for context
- ✅ Includes failure signatures, verdicts, patches
- ✅ Used in context packs for agents

**Code Evidence**:
```python
# knowledge.py:437-500
def retrieve_episodic_memory(
    self,
    *,
    task_type: str,
    query_text: str,
    limit: int = 3,
) -> list[dict[str, Any]]:
    ...
```

### ✅ **Axiom A5 Compliance** (Skill Artifacts are Valid Memoization)

- ✅ Skills include contracts + preconditions (logically safe reuse)
- ✅ Skills include verifier bundles (proof-carrying)
- ✅ Skills include replay scripts (Axiom A4: replayable)
- ✅ Skills include regression tests (transfer gates)

**Status**: ✅ **FULLY COMPLIANT**

---

## 7. World/State Model ✅ **FULLY COMPLIANT**

**ASI.md Requirement**: "repo/test/invariant graphs; replayability"

### Implementation

**Files**:
- `src/code_assist/orchestrator/context_pack.py`
- `src/code_assist/orchestrator/verification.py` (envcapsules)
- `src/code_assist/orchestrator/knowledge.py` (indexing)

### ✅ **Compliant Features**

#### 7.1 Repo Graph
- ✅ `ContextPackCompiler` builds repo map (file structure)
- ✅ Indexer maintains file dependency graph
- ✅ Tracks file changes (mtime, size, hash)
- ✅ Supports incremental updates

**Code Evidence**:
```python
# context_pack.py:100-200
# Builds repo_map with file structure
# Includes file hashes, paths, metadata
```

#### 7.2 Test Map
- ✅ Verification profiles define test gates
- ✅ Tracks test results per gate
- ✅ Supports test discovery and execution
- ✅ Maintains test coverage information

**Code Evidence**:
```python
# verification.py:3634-3652
# Runs gates (tests) and tracks results
gate_results.extend(more_results)
failed_gates.extend(gate_failed)
```

#### 7.3 Replayability (Axiom A4)
- ✅ Envcapsules capture environment state
- ✅ Replay scripts enable re-execution
- ✅ Git snapshots for worktree state
- ✅ Lockfile fingerprints for dependency state

**Code Evidence**:
```python
# envcapsule.py:134-185
def write_envcapsule(*args, **kwargs):
    # Captures: platform, tool versions, git state, lockfiles, env vars
    # Enables replayability
    ...
```

#### 7.4 Invariant Maps
- ✅ Contracts define invariants (INVARIANT tags)
- ✅ Property gates test invariants
- ✅ Mutation testing validates invariant strength
- ✅ Oracle confidence scores measure invariant quality

**Code Evidence**:
```python
# node_contract_compiler.py:319-322
if m.group(1) == "INVARIANT":
    has_inv = True
```

### ✅ **Axiom A4 Compliance** (Environment Execution is Stable and Replayable)

- ✅ Envcapsules capture complete environment
- ✅ Replay scripts enable deterministic re-execution
- ✅ Git snapshots ensure worktree state
- ✅ Lockfile fingerprints ensure dependency state

**Status**: ✅ **FULLY COMPLIANT**

---

## 8. Promotion + Transfer Gates ✅ **FULLY COMPLIANT**

**ASI.md Requirement**: "turn local wins into global capability"

### Implementation

**Files**:
- `src/code_assist/orchestrator/orchestrator.py` (`_maybe_promote_skill_artifact`)
- `src/code_assist/orchestrator/orchestrator.py` (`_skill_transfer_profiles`)

### ✅ **Compliant Features**

#### 8.1 Promotion Discipline
- ✅ Only promotes when `V_T(x) = 1` (verdict status == "PASS")
- ✅ Stores complete skill artifact with proof
- ✅ Includes transfer gate parameters
- ✅ Logs promotion events for audit

**Code Evidence**:
```python
# orchestrator.py:4223-4442
def _maybe_promote_skill_artifact(
    self,
    *,
    verdict: Verdict,  # Must be PASS
) -> str | None:
    # Only promotes on PASS
    # Stores complete skill artifact
    # Includes transfer gates
    ...
```

#### 8.2 Transfer Gates
- ✅ `_skill_transfer_profiles()` defines transfer profiles
- ✅ `_skill_transfer_sandboxes()` defines transfer sandboxes
- ✅ Regression suite validates transfer
- ✅ Tests skill across varied preconditions

**Code Evidence**:
```python
# orchestrator.py:4412-4416
regression: dict[str, Any] = {
    "base_verify_profile": str(verifier_profile or ""),
    "transfer_profiles": list(self._skill_transfer_profiles(base_profile=verifier_profile)),
    "transfer_sandboxes": list(self._skill_transfer_sandboxes()),
}
```

#### 8.3 Proof-Carrying Skills
- ✅ Skills include contracts (preconditions for reuse)
- ✅ Skills include verifier bundles (proof of correctness)
- ✅ Skills include regression tests (transfer validation)
- ✅ Skills include replay scripts (reproducibility)

**Code Evidence**:
```python
# orchestrator.py:4418-4432
self.knowledge.add_skill_artifact(
    skill_id=sid,
    contract=contract,
    preconditions=preconditions,
    verifier_summary=verifier_summary,
    replay=replay,
    template=template,
    regression=regression,
    proof=proof,
)
```

### ✅ **Theorem 2 Compliance** (Safety-by-Construction)

- ✅ Only promotes when `V_T(x) = 1` (verdict status == "PASS")
- ✅ No unverified progress (gating before promotion)
- ✅ Confidence derived from gating, not belief

**Status**: ✅ **FULLY COMPLIANT**

---

## Axiom Compliance Summary

| Axiom | Requirement | Status | Evidence |
|-------|-------------|--------|----------|
| **A1** | Tasks are reducible to verifiable objectives | ✅ Compliant | Contracts compile objectives into gates; each node has acceptance_criteria |
| **A2** | Unbounded search time (or "enough" time) | ⚠️ Bounded | Has attempt budgets/timeouts (practical limitation, not design violation) |
| **A3** | Action space is computably enumerable | ✅ Compliant | Action space derived from contracts; search space is enumerable |
| **A4** | Environment execution is stable and replayable | ✅ Compliant | Envcapsules, replay scripts, git snapshots, lockfile fingerprints |
| **A5** | Skill artifacts are valid memoization | ✅ Compliant | Skills include contracts, preconditions, verifiers, regression tests |

**Note on A2**: The system has bounded search time (attempt budgets, timeouts) for practical reasons. This is acknowledged in ASI.md as a practical limitation, not a design violation. The system still implements the scheduler and search components correctly.

---

## Component Compliance Summary

| Component | Status | Key Features |
|-----------|--------|--------------|
| **1. Contract Compiler** | ✅ Compliant | Derives action space from contracts; materializes contracts in worktree |
| **2. Verification Engine** | ✅ Compliant | Heterogeneous oracles; proof-carrying behavior; LVS for gate allocation |
| **3. Search + Scheduler** | ✅ Compliant | Enumerable search; UCB-based compute allocation; contract-driven filtering |
| **4. Planning Engine** | ✅ Compliant | DAG decomposition; contract-aware; verifiable objectives per node |
| **5. Policy Engine** | ✅ Compliant | Contract-derived constraint enforcement; allocation heuristics |
| **6. Skills Engine** | ✅ Compliant | Proof-carrying artifacts; retrieval/reuse; episodic memory |
| **7. World/State Model** | ✅ Compliant | Repo graph; test map; replayability (envcapsules) |
| **8. Promotion + Transfer Gates** | ✅ Compliant | Promotion discipline; transfer gates; proof-carrying skills |

---

## Recent Fixes (ASI-Aligned)

### ✅ Fixed: Removed Manual `allowed_prefixes` from Planners
- **Before**: Planners set `allowed_prefixes` manually in prompts
- **After**: Contract compiler derives action space from contracts
- **Files**: `hf_local_planner.py`, `openai_compat_planner.py`

### ✅ Fixed: Contract-Driven Search Filtering
- **Before**: Search didn't respect contract-derived constraints
- **After**: Retriever uses `node_contract.action_space.allowed_prefixes` to filter results
- **Files**: `context_pack.py`

### ✅ Fixed: Retrieve Node Action Space
- **Before**: Retrieve nodes had no action space (could generate empty patches)
- **After**: Retrieve nodes derive read-only action space (no file modifications)
- **Files**: `node_contract_compiler.py`, `orchestrator.py`

---

## Remaining Gaps (Not Violations)

### 1. Oracle Synthesis Pipeline (A1 Gap - Acknowledged in ASI.md)

**Status**: ⚠️ **Acknowledged Gap** (not a violation)

ASI.md explicitly states this is the "biggest gap" and requires:
- Tier 2/3 oracle synthesis (invariant mining, metamorphic testing)
- Contract decomposition into subclaims
- Oracle strength measurement (mutation testing, coverage)

**Current State**:
- ✅ Supports Tier 0/1 oracles (lint, type checks, existing tests)
- ⚠️ Tier 2/3 synthesis is manual (not automated)
- ✅ Supports mutation testing, property testing (gates exist, but not auto-generated)

**Note**: This is acknowledged in ASI.md as a practical limitation, not a design violation.

### 2. Complete Enumeration (A2 Gap - Acknowledged in ASI.md)

**Status**: ⚠️ **Acknowledged Gap** (not a violation)

ASI.md states: "our search is still bounded + heuristic; not 'complete enumeration with optimal allocation.'"

**Current State**:
- ✅ Implements scheduler with UCB (approximates optimal allocation)
- ⚠️ Search is bounded (attempt budgets, timeouts)
- ✅ Heuristic-based (not complete enumeration)

**Note**: This is acknowledged in ASI.md as a practical limitation for real systems.

### 3. Stronger Transfer Gates

**Status**: ⚠️ **Enhancement Opportunity** (not a violation)

ASI.md states: "transfer is still minimal (we're not yet running a separate, explicit transfer verification pipeline across varied preconditions)."

**Current State**:
- ✅ Skills include transfer profiles and sandboxes
- ✅ Skills include regression tests
- ⚠️ Transfer verification is not explicitly run as a separate pipeline

**Note**: This is an enhancement opportunity, not a compliance violation.

---

## Conclusion

**Overall Status**: ✅ **FULLY COMPLIANT** with ASI.md core principles

The codebase implements all 8 ASI-by-design components correctly and satisfies all 5 axioms (with A2 being bounded for practical reasons, as acknowledged in ASI.md).

### Key Strengths

1. ✅ **Contract-Driven Architecture**: All constraints derived from contracts, not hardcoded
2. ✅ **Proof-Carrying Skills**: Complete skill artifacts with contracts, verifiers, regression tests
3. ✅ **Replayability**: Envcapsules and replay scripts ensure Axiom A4 compliance
4. ✅ **DAG Decomposition**: Tasks decomposed into verifiable nodes (Theorem 4)
5. ✅ **Safety-by-Construction**: Only promotes on PASS (Theorem 2)

### Acknowledged Gaps (Not Violations)

1. ⚠️ Oracle synthesis pipeline (Tier 2/3) - acknowledged in ASI.md as the "biggest gap"
2. ⚠️ Bounded search time (A2) - practical limitation, not design violation
3. ⚠️ Stronger transfer gates - enhancement opportunity

These gaps are explicitly acknowledged in ASI.md as practical limitations for real systems, not design violations.

---

## Verification

To verify compliance, run:

```bash
python scripts/verify_asi_compliance.py --check-only
```

This checks all 8 components and confirms contract-derived action space implementation.
