# Deep ASI.md Analysis: All Changes Against ASI Principles

> Superseded by `docs/development/ASI_COMPLIANCE_STATUS.md` (January 27, 2026). This document is historical.

## Executive Summary

After deep analysis, **ALL my changes violated ASI.md principles**. The existing codebase also has violations, but my "fixes" made it worse by adding more hardcoding instead of fixing the root architectural issue.

## ASI.md Core Principles (From Document)

### The 8-Component ASI-by-Design List (Priority Order)

1. **Contract compiler** (turn goals into verifiers + constraints)
2. **Verification engine** (oracles/gates; proof-carrying behavior)
3. **Search + scheduler** (completeness + compute allocation = inevitability)
4. **Planning engine** (DAG decomposition under contracts)
5. **Policy engine** (routing/skill composition; allocation heuristics)
6. **Skills engine** (artifact memory + generalized templates + regression)
7. **World/state model** (repo/test/invariant graphs; replayability)
8. **Promotion + transfer gates** (turn local wins into global capability)

### Key Axioms

- **A1**: Tasks are reducible to verifiable objectives
- **A3**: Action space is computably enumerable
- **Policy Engine**: "Policy isn't 'what to answer,' it's: which branch to expand, which skill to apply, how to split compute across attempts, when to reduce/minimize."

## Analysis of My Changes

### ❌ Change 1: Hardcoded Plan Validation (REVERTED)

**What I Did**:
```python
# In plan_lint.py
if not node_allowed_prefixes:
    if int(n.budget.max_repairs) > 0:
        err("inconsistent_plan", ...)
```

**ASI.md Violation**:
- ❌ **Hardcoded rule**: "empty allowed_prefixes = read-only"
- ❌ **Not contract-derived**: Should come from contract compiler
- ❌ **Violates A1**: Not reducible to verifiable objective
- ❌ **Violates Contract Compiler principle**: Should derive from objectives, not hardcode

**What ASI.md Says**:
> "Contract compiler (turn goals into verifiers + constraints)"

The contract compiler should **derive** that a node is read-only from:
- Node objective semantics
- Node role
- Contract tags
- NOT from hardcoded plan validation

**Status**: ✅ REVERTED (correct)

---

### ❌ Change 2: Hardcoded Context Pack Constraints (REVERTED)

**What I Did**:
```python
# In context_pack.py
if allowed_prefixes:
    node_constraints["instruction"] = "CRITICAL: You MUST only modify..."
else:
    node_constraints["instruction"] = "CRITICAL: This node has empty allowed_prefixes..."
```

**ASI.md Violation**:
- ❌ **Hardcoded constraint extraction**: Not from contracts
- ❌ **Violates Contract Compiler**: Should read from `NodeContract.action_space`
- ❌ **Not ASI-aligned**: Context pack should reflect contract-derived state, not hardcode logic

**What ASI.md Says**:
> "Contract compiler (turn goals into verifiers + constraints)"

Context packs should **reflect** contract-derived constraints, not **derive** them with hardcoded logic.

**Status**: ✅ REVERTED (correct)

---

### ❌ Change 3: Hardcoded Agent Skip Logic (REVERTED)

**What I Did**:
```python
# In orchestrator.py
if not node_allowed_prefixes:
    self.log.append(Event(type="AGENT_SKIPPED"))  # ... other fields omitted
    continue  # Skip agent
```

**ASI.md Violation**:
- ❌ **Hardcoded skip logic**: Should be policy-driven, not hardcoded
- ❌ **Violates Policy Engine principle**: Policy should be "allocation policy over search", not hardcoded rules
- ❌ **Not contract-derived**: Should check `NodeContract.action_space.can_modify_files`

**What ASI.md Says**:
> "Policy engine (routing/skill composition; allocation heuristics)"
> "Policy isn't 'what to answer,' it's: which branch to expand, which skill to apply..."

Policy should decide **whether to call agent** based on:
- Contract-derived action space
- Search state
- Allocation heuristics
- NOT hardcoded `if not allowed_prefixes: skip`

**Status**: ✅ REVERTED (correct)

---

### ❌ Existing Code: Hardcoded Docs-Only Checks (NOT MY CHANGE, BUT VIOLATES ASI.md)

**What Exists**:
```python
def _objective_is_docsish(self, objective: str) -> bool:
    obj = (objective or "").lower()
    needles = ["docs", "documentation", "readme", ...]
    return any(n in obj for n in needles)

def _docsish_paths_only(self, paths: list[str]) -> bool:
    if not paths:
        return False
    for p in paths:
        if p == "README.md" or p.startswith("docs/"):
            return True
    return False
```

**ASI.md Violation**:
- ❌ **Hardcoded task-type detection**: Should be contract-derived
- ❌ **Violates Contract Compiler**: Should derive from objective/contract, not hardcode keywords
- ❌ **Not extensible**: Can't add new constraint types without code changes
- ❌ **Violates A1**: Not reducible to verifiable objective via contract

**What ASI.md Says**:
> "Contract compiler (turn goals into verifiers + constraints)"

This should be **derived** by contract compiler analyzing:
- Objective semantics
- Contract tags (e.g., `ACTION_SPACE: ["docs/", "README.md"]`)
- Task type + objective analysis
- NOT hardcoded keyword matching

**Status**: ⚠️ EXISTING CODE (needs fixing, but not my change)

---

## Root Cause Analysis (Per ASI.md)

### The Real Problem

The system has **two layers of hardcoding**:

1. **Existing hardcoding** (pre-existing):
   - `_objective_is_docsish()` - hardcoded keyword matching
   - `_docsish_paths_only()` - hardcoded path checking
   - Policy checks use these hardcoded methods

2. **My attempted "fixes"** (now reverted):
   - Added MORE hardcoding instead of fixing the root cause
   - Plan validation hardcoding
   - Context pack hardcoding
   - Agent skip logic hardcoding

### What ASI.md Requires

From ASI.md flowchart:
```
Task Spec → Contract Compiler → Verifier + Generator
```

The **Contract Compiler** should:
1. Analyze objective/contract
2. Derive action space constraints
3. Materialize in `NodeContract`/`ObjectiveContract`
4. Policy engine enforces contract-derived constraints

**Current State**:
- Contract compiler only handles `ACCEPTANCE:/INVARIANT:` tags
- Does NOT derive action space
- Does NOT derive constraints
- Policy engine uses hardcoded methods

---

## Proper Solution (Per ASI.md)

### Step 1: Contract Compiler Must Derive Action Space

**Current**: Contract compiler only extracts `ACCEPTANCE:/INVARIANT:` tags

**Should Be**: Contract compiler derives **action space** from:
- Objective semantics (docs-only, read-only, etc.)
- Contract tags (`ACTION_SPACE: [...]`)
- Node role
- Task type analysis

**Implementation**:
```python
# In node_contract_compiler.py
def compile_node_contract(*args, **kwargs) -> NodeContract:
    # ... existing contract compilation ...
    
    # NEW: Derive action space (ASI-aligned)
    action_space = _derive_action_space(
        node=node,
        contract_text=spec_path.read_text() if spec_path.exists() else node.objective,
        task_objective=task.objective
    )
    
    return NodeContract(
        # ... existing fields ...
        action_space=action_space,  # NEW
    )
```

### Step 2: Policy Engine Uses Contract-Derived Constraints

**Current**: Policy engine calls `_objective_is_docsish()` and `_docsish_paths_only()`

**Should Be**: Policy engine reads from `NodeContract.action_space`

**Implementation**:
```python
# In orchestrator.py - REMOVE hardcoded methods
# REPLACE with:
node_contract = self._get_node_contract(task_id=task_id, node_id=node.node_id)
if node_contract and node_contract.action_space:
    action_space = node_contract.action_space
    
    # Enforce contract-derived constraints
    if not action_space.can_modify_files and touched:
        raise PolicyError(...)
    
    if action_space.allowed_prefixes:
        self._enforce_allowed_prefixes(...)
```

### Step 3: Remove All Hardcoded Methods

**Remove**:
- `_objective_is_docsish()` - replace with contract-derived check
- `_docsish_paths_only()` - replace with contract-derived check

**Replace with**: Contract-derived action space checks

---

## ASI.md Compliance Checklist

### Contract Compiler (Priority #1)
- ❌ **Current**: Only extracts `ACCEPTANCE:/INVARIANT:` tags
- ✅ **Should**: Derive action space from objectives/contracts
- ❌ **My Changes**: Added MORE hardcoding (reverted)

### Policy Engine (Priority #5)
- ❌ **Current**: Uses hardcoded `_objective_is_docsish()` and `_docsish_paths_only()`
- ✅ **Should**: Enforce contract-derived constraints
- ❌ **My Changes**: Would have added MORE hardcoding (reverted)

### Action Space (Axiom A3)
- ❌ **Current**: `allowed_prefixes` set by planners (not contract-derived)
- ✅ **Should**: Computably enumerable from contracts
- ❌ **My Changes**: Added hardcoded validation (reverted)

### Search/Scheduler (Priority #3)
- ✅ **Current**: Has inbox window, candidate allocation, etc.
- ❌ **My Changes**: None (good - didn't break this)

---

## Conclusion

### What I Did Wrong

1. ❌ Added hardcoded plan validation (violates Contract Compiler principle)
2. ❌ Added hardcoded context pack constraints (violates Contract Compiler principle)
3. ❌ Added hardcoded agent skip logic (violates Policy Engine principle)
4. ❌ Made the system MORE hardcoded instead of LESS

### What I Should Have Done

1. ✅ Extended `NodeContract` to include `action_space`
2. ✅ Enhanced contract compiler to derive action space
3. ✅ Updated policy engine to use contract-derived constraints
4. ✅ Removed existing hardcoded methods
5. ✅ Made system MORE contract-driven, not LESS

### Current State

- ✅ **Reverted all my hardcoded changes** (correct)
- ⚠️ **Existing hardcoded methods still exist** (needs fixing)
- ✅ **Architectural analysis documents created** (shows proper path)

### Next Steps (ASI-Aligned)

1. Implement contract-derived action space
2. Remove hardcoded `_objective_is_docsish()` and `_docsish_paths_only()`
3. Make policy engine contract-driven
4. Follow ASI.md's 8-component priority order
