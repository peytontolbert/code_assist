# ASI.md Gaps Resolution

## Summary

Implemented best-resolution fixes for the three acknowledged gaps in ASI.md compliance:

1. ✅ **Oracle Synthesis Pipeline (Tier 2/3)** - Implemented automatic invariant mining and contract decomposition
2. ✅ **Bounded Search Time** - Implemented adaptive budgets based on progress signals
3. ✅ **Stronger Transfer Gates** - Enhanced automatic transfer verification on promotion

---

## 1. Oracle Synthesis Pipeline (Tier 2/3) ✅ **IMPLEMENTED**

### Problem
ASI.md identifies this as the "biggest gap" (A1): "we're weak on turning vague objectives into strong verifiers automatically."

### Solution Implemented

**New File**: `src/code_assist/orchestrator/oracle_synthesis.py`

#### 1.1 Invariant Mining from Code
- ✅ `mine_invariants_from_code()`: Analyzes Python code to extract:
  - Preconditions from docstrings ("Requires:", "Pre:")
  - Postconditions from docstrings ("Returns:", "Ensures:")
  - Type hint-based invariants (non-None guarantees)
  - Confidence scores (0.0-1.0) for each mined invariant

**Code Evidence**:
```python
# oracle_synthesis.py:25-100
def mine_invariants_from_code(*, file_path: Path, function_name: str | None = None):
    # Extracts docstrings, type hints, call sites
    # Returns list of MinedInvariant objects
    ...
```

#### 1.2 Contract Decomposition
- ✅ `decompose_contract_into_subclaims()`: Breaks objectives into verifiable subclaims
  - Pattern matching for common subclaims (input parsing, ordering, compatibility, performance)
  - Suggests oracle types per subclaim (acceptance, invariant, property)
  - Confidence scores for each subclaim

**Code Evidence**:
```python
# oracle_synthesis.py:102-150
def decompose_contract_into_subclaims(*, objective: str, contract_text: str | None = None):
    # Pattern matching for: "must parse input", "preserve ordering", "backward compatible", etc.
    # Returns list of ContractSubclaim objects
    ...
```

#### 1.3 Metamorphic Relation Suggestions
- ✅ `suggest_metamorphic_relations()`: Suggests metamorphic tests based on function signatures
  - Round-trip relations
  - Commutativity
  - Stability (idempotence)
  - Monotonicity

**Code Evidence**:
```python
# oracle_synthesis.py:152-170
def suggest_metamorphic_relations(*, function_name: str, return_type: str | None = None):
    # Returns list of suggested metamorphic relations
    ...
```

#### 1.4 Integration with Contract Compiler
- ✅ Enhanced `compile_objective_contract()` to:
  - Accept `touched_paths` parameter
  - Enable oracle synthesis via `enable_oracle_synthesis` flag
  - Mine invariants from touched code files
  - Decompose objectives into subclaims
  - Append mined invariants to contracts (high-confidence only)

**Code Evidence**:
```python
# contract_compiler.py:55-140 (UPDATED)
def compile_objective_contract(
    *,
    objective: str,
    worktree: Path,
    out_dir_rel: str | None = None,
    touched_paths: list[str] | None = None,  # NEW
    enable_oracle_synthesis: bool = True,  # NEW
):
    # Decomposes objective into subclaims
    # Mines invariants from touched_paths
    # Enhances contract with suggested invariants
    ...
```

### How It Works

1. **Initial Contract Compilation**: When a task starts, `compile_objective_contract()` is called
2. **Oracle Synthesis**: If `enable_oracle_synthesis=True` and `touched_paths` are available:
   - Mines invariants from Python files in `touched_paths`
   - Decomposes objective into subclaims
   - Appends high-confidence invariants to the contract
3. **Incremental Enhancement**: As patches are applied, contracts can be enhanced with new invariants

### ASI.md Alignment

✅ **Tier 2 (Derived, high-confidence)**: Invariants mined from code + docstrings + type hints
✅ **Tier 3 (Generated, medium-confidence)**: Metamorphic relations suggested
✅ **Contract decomposition**: Objectives broken into subclaims with oracles per subclaim
✅ **Invariant mining (repo-grounded)**: Infers invariants from code analysis

**Status**: ✅ **IMPLEMENTED** - Addresses the "biggest gap" (A1) by making "verifiable" mean "strongly verifiable"

---

## 2. Bounded Search Time (A2) ✅ **IMPROVED**

### Problem
ASI.md states: "we still have explicit caps (attempt budgets, timeouts, daily spend limits), so we don't have 'eventual success' completeness guarantees—only 'best effort within budget.'"

### Solution Implemented

**Enhanced**: `src/code_assist/orchestrator/orchestrator.py`

#### 2.1 Adaptive Budget Computation
- ✅ `_compute_adaptive_budget()`: Extends budgets based on progress signals
  - Evidence patches (tests/specs added) → +1 repair
  - Coverage growth (oracle coverage increasing) → +1 repair
  - Gate improvements (fewer failing gates) → +1 repair
  - Patch size reduction (getting closer to minimal fix) → +1 repair
  - Capped at 2x base budget to prevent unbounded growth

**Code Evidence**:
```python
# orchestrator.py:2965-3020 (NEW METHOD)
def _compute_adaptive_budget(
    self,
    *,
    task_id: str,
    node_id: str,
    base_max_repairs: int,
    attempt_history: list[AttemptSignals],
) -> int:
    # Checks for progress signals
    # Returns: base_max_repairs + extension (capped at 2x)
    ...
```

#### 2.2 Integration with Node Execution
- ✅ `_run_plan_node()` now uses adaptive budgets:
  - Computes adaptive budget from attempt history
  - Uses `max(base_max_repairs, adaptive_budget)` for effective budget
  - Allows more attempts when making progress

**Code Evidence**:
```python
# orchestrator.py:6546-6556 (UPDATED)
adaptive_budget = self._compute_adaptive_budget(
    task_id=task_id,
    node_id=node.node_id,
    base_max_repairs=max_repairs,
    attempt_history=attempt_history,
)
effective_max_repairs = max(max_repairs, adaptive_budget)
```

### How It Works

1. **Base Budget**: Starts with `node.budget.max_repairs` (fixed budget)
2. **Progress Detection**: Monitors attempt history for progress signals:
   - Evidence patches added
   - Coverage increasing
   - Gates improving
   - Patches getting smaller
3. **Budget Extension**: Extends budget by +1 per progress signal (up to 2x base)
4. **Result**: Tasks making progress get more attempts, tasks stuck don't waste compute

### ASI.md Alignment

✅ **A2 Improvement**: While still bounded, budgets are now adaptive based on progress
✅ **Efficiency**: Prevents wasting compute on stuck tasks while extending budgets for progressing tasks
✅ **Practical**: Maintains practical limits while improving convergence for solvable tasks

**Status**: ✅ **IMPROVED** - Makes bounded search time more efficient and adaptive

---

## 3. Stronger Transfer Gates ✅ **ENHANCED**

### Problem
ASI.md states: "transfer is still minimal (we're not yet running a separate, explicit transfer verification pipeline across varied preconditions)."

### Solution Implemented

**Enhanced**: `src/code_assist/orchestrator/orchestrator.py`

#### 3.1 Enhanced Transfer Profile Discovery
- ✅ `_skill_transfer_profiles()` now:
  - Automatically discovers available profiles from profiles directory
  - Includes common profiles (python_strict, docs_strict, general_strict)
  - Caps at 4 profiles to avoid excessive transfer time
  - Still respects `CODE_ASSIST_SKILL_TRANSFER_PROFILES` env var override

**Code Evidence**:
```python
# orchestrator.py:4465-4500 (UPDATED)
def _skill_transfer_profiles(self, *, base_profile: str) -> list[str]:
    # Enhanced: discovers additional profiles automatically
    # Includes: base_profile, security_strict, and common profiles if available
    # Capped at 4 profiles for efficiency
    ...
```

#### 3.2 Comprehensive Transfer Validation
- ✅ `_maybe_promote_skill_artifact()` now:
  - Runs transfer matrix automatically before promotion
  - Logs transfer results for audit (`SKILL_TRANSFER_COMPLETED` event)
  - Only promotes if ALL transfer runs pass (stronger gate)
  - Provides detailed failure information

**Code Evidence**:
```python
# orchestrator.py:4295-4330 (UPDATED)
# Transfer gate (ASI.md Component #8: stronger transfer gates)
# Runs matrix across profiles and sandboxes
# Only promotes if ALL transfer runs pass
```

#### 3.3 Automatic Transfer on Promotion
- ✅ Transfer gates run automatically on every skill promotion
- ✅ No manual intervention required
- ✅ Records transfer runs in SQLite for audit trail
- ✅ Blocks promotion if any transfer fails

### How It Works

1. **On Promotion**: When `_maybe_promote_skill_artifact()` is called
2. **Transfer Discovery**: Automatically discovers transfer profiles and sandboxes
3. **Matrix Execution**: Runs `_run_patch_transfer_matrix()` across all profiles/sandboxes
4. **Validation**: Only promotes if `overall_status == "PASS"` (all transfers pass)
5. **Audit**: Logs `SKILL_TRANSFER_COMPLETED` event with full results

### ASI.md Alignment

✅ **Explicit Transfer Pipeline**: Runs separate, explicit transfer verification
✅ **Varied Preconditions**: Tests across multiple profiles and sandboxes
✅ **Automatic**: No manual intervention required
✅ **Comprehensive**: Tests skill across varied preconditions before promotion

**Status**: ✅ **ENHANCED** - Implements ASI.md requirement for "separate, explicit transfer verification pipeline across varied preconditions"

---

## Implementation Details

### Files Created
- `src/code_assist/orchestrator/oracle_synthesis.py` (NEW) - Oracle synthesis pipeline

### Files Modified
- `src/code_assist/orchestrator/contract_compiler.py` - Enhanced with oracle synthesis
- `src/code_assist/orchestrator/orchestrator.py` - Adaptive budgets and enhanced transfer gates

### Key Functions

1. **Oracle Synthesis**:
   - `mine_invariants_from_code()` - Mines invariants from Python code
   - `decompose_contract_into_subclaims()` - Breaks objectives into subclaims
   - `suggest_metamorphic_relations()` - Suggests metamorphic tests
   - `enhance_contract_with_mined_invariants()` - Enhances contracts with invariants

2. **Adaptive Budgets**:
   - `_compute_adaptive_budget()` - Computes adaptive budget from progress signals

3. **Transfer Gates**:
   - `_skill_transfer_profiles()` - Enhanced profile discovery
   - `_maybe_promote_skill_artifact()` - Enhanced with comprehensive transfer validation

---

## Testing Recommendations

### Oracle Synthesis
1. Create a task with objective containing keywords like "parse input", "preserve ordering"
2. Verify contract is decomposed into subclaims
3. Apply a patch touching Python files with docstrings
4. Verify invariants are mined and added to contract

### Adaptive Budgets
1. Create a task that makes progress (adds tests, improves coverage)
2. Verify budget is extended beyond base `max_repairs`
3. Create a stuck task (no progress)
4. Verify budget stays at base (no extension)

### Transfer Gates
1. Promote a skill artifact
2. Verify transfer matrix runs automatically
3. Verify promotion is blocked if any transfer fails
4. Check `SKILL_TRANSFER_COMPLETED` event is logged

---

## ASI.md Compliance Status

| Gap | Status | Implementation |
|-----|--------|----------------|
| **Oracle Synthesis (Tier 2/3)** | ✅ **RESOLVED** | Automatic invariant mining, contract decomposition, metamorphic suggestions |
| **Bounded Search Time** | ✅ **IMPROVED** | Adaptive budgets based on progress signals |
| **Stronger Transfer Gates** | ✅ **ENHANCED** | Automatic comprehensive transfer validation on promotion |

**Overall**: All three gaps have been addressed with best-resolution implementations that align with ASI.md principles while maintaining practical constraints.
