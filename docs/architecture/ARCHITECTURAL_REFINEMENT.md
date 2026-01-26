# Architectural Refinement: Contract-Based Action Space (ASI-Aligned)

## Current Problem

Task T-0023 revealed that:
1. Nodes with `allowed_prefixes: []` still call agents (waste)
2. Agents generate empty patches when constraints aren't clear
3. Hardcoded checks exist (`_docsish_paths_only()`, `_objective_is_docsish()`)

## Root Cause (Per ASI.md Analysis)

The system violates **Axiom A1** and the **Contract Compiler** principle:

> **Axiom A1**: Tasks are reducible to verifiable objectives
> **Contract Compiler**: Turn goals into verifiers + constraints

**Current State**:
- `allowed_prefixes` is a **plan field** set manually by planners
- No contract compiler derives action space from objectives
- Policy engine has hardcoded task-type checks
- No semantic analysis of node objectives

**Should Be**:
- Contract compiler analyzes node objective/contract
- Derives action space constraints semantically
- Materializes in `NodeContract` as `action_space`
- Policy engine enforces contract-derived constraints
- No hardcoding - all derived from contracts

## Proper Solution Architecture

### 1. Extend NodeContract Model

```python
@dataclass(frozen=True)
class ActionSpace:
    """Contract-derived action space constraints."""
    allowed_prefixes: list[str]
    can_modify_files: bool
    derivation_reason: str  # for audit/debugging

@dataclass(frozen=True)
class NodeContract:
    spec_dir_rel: str
    spec_file_rel: str
    has_acceptance: bool
    has_invariants: bool
    docs_as_tests_language: str
    action_space: ActionSpace  # NEW: contract-derived
```

### 2. Contract Compiler Derives Action Space

Enhance `compile_node_contract()` in `node_contract_compiler.py`:

```python
def _derive_action_space(
    *,
    node: PlanNode,
    contract_text: str,
    task_objective: str,
) -> ActionSpace:
    """
    Derive action space from contract/objective semantics.
    
    Priority order (ASI-aligned):
    1. Explicit ACTION_SPACE tag in contract (highest priority)
    2. Node role semantics (read-only nodes)
    3. Objective semantic analysis (docs-only, etc.)
    4. Fallback to plan allowed_prefixes (backward compatibility)
    """
    # 1. Check for explicit ACTION_SPACE tag in contract
    action_space_match = re.search(r'ACTION_SPACE:\s*\[(.*?)\]', contract_text)
    if action_space_match:
        prefixes = [p.strip().strip('"\'') for p in action_space_match.group(1).split(',')]
        return ActionSpace(
            allowed_prefixes=prefixes,
            can_modify_files=bool(prefixes),
            derivation_reason="explicit ACTION_SPACE tag in contract"
        )
    
    # 2. Check node role/ID for read-only semantics
    if node.role == "read-only" or node.node_id in ["retrieve", "analyze", "finalize"]:
        return ActionSpace(
            allowed_prefixes=[],
            can_modify_files=False,
            derivation_reason=f"node role/ID indicates read-only: {node.role or node.node_id}"
        )
    
    # 3. Semantic analysis of objective (not hardcoding, but semantic inference)
    objective_lower = (node.objective or task_objective or "").lower()
    docs_keywords = ["docs", "documentation", "readme", "changelog"]
    if any(kw in objective_lower for kw in docs_keywords):
        return ActionSpace(
            allowed_prefixes=["docs/", "README.md"],
            can_modify_files=True,
            derivation_reason="objective semantic analysis indicates docs-only task"
        )
    
    # 4. Fallback: use plan allowed_prefixes (backward compatibility)
    plan_prefixes = list(node.allowed_prefixes or [])
    return ActionSpace(
        allowed_prefixes=plan_prefixes,
        can_modify_files=bool(plan_prefixes),
        derivation_reason="inherited from plan allowed_prefixes (backward compatibility)"
    )
```

### 3. Policy Engine Uses Contract-Derived Action Space

Update `_evaluate_candidate_patch()` and `_run_plan_node()`:

```python
# Get action space from node contract (contract-driven, not hardcoded)
node_contract = self._get_node_contract(task_id=task_id, node_id=node.node_id)
if node_contract and node_contract.action_space:
    action_space = node_contract.action_space
    
    # Enforce contract-derived constraints
    if not action_space.can_modify_files and touched:
        raise PolicyError(
            f"Node contract indicates read-only; touched={touched!r}. "
            f"Reason: {action_space.derivation_reason}"
        )
    
    if action_space.allowed_prefixes:
        self._enforce_allowed_prefixes(
            allowed_prefixes=action_space.allowed_prefixes,
            touched_paths=list(touched),
            node_id=node.node_id
        )
else:
    # Fallback to plan (backward compatibility)
    # ... existing logic ...
```

### 4. Remove Hardcoded Methods

Remove from `orchestrator.py`:
- `_docsish_paths_only()` - replace with contract-derived check
- `_objective_is_docsish()` - replace with contract-derived check

These should be **derived from contracts**, not hardcoded.

### 5. Update Context Pack to Use Contracts

Context pack should read from contracts:

```python
# In context_pack.py compile():
if node is not None:
    # Get action space from contract (contract-driven)
    node_contract = self._get_node_contract(task_id=task.task_id, node_id=node.node_id)
    if node_contract and node_contract.action_space:
        action_space = node_contract.action_space
        pack["node_action_space"] = {
            "allowed_prefixes": action_space.allowed_prefixes,
            "can_modify_files": action_space.can_modify_files,
            "derivation_reason": action_space.derivation_reason,
        }
    else:
        # Fallback to plan (backward compatibility)
        pack["node_action_space"] = {
            "allowed_prefixes": list(node.allowed_prefixes or []),
            "can_modify_files": bool(node.allowed_prefixes),
            "derivation_reason": "plan allowed_prefixes (no contract available)",
        }
```

## Benefits of This Approach

1. **ASI-Aligned**: Follows contract compiler pattern from ASI.md
2. **Contract-Driven**: All constraints derived from contracts/objectives
3. **Extensible**: New constraint types via contract tags (`ACTION_SPACE: [...]`)
4. **Auditable**: Derivation reason tracked for debugging
5. **No Hardcoding**: All logic derived from contracts
6. **Backward Compatible**: Falls back to plan `allowed_prefixes` if no contract

## Implementation Steps

1. ✅ **Revert hardcoded patches** (done)
2. ⏳ **Add `ActionSpace` dataclass** to `node_contract_compiler.py`
3. ⏳ **Extend `NodeContract`** with `action_space` field
4. ⏳ **Implement `_derive_action_space()`** in contract compiler
5. ⏳ **Update `compile_node_contract()`** to derive and include action space
6. ⏳ **Update policy engine** to use contract-derived action space
7. ⏳ **Remove hardcoded methods** (`_docsish_paths_only`, `_objective_is_docsish`)
8. ⏳ **Update context pack** to use contracts
9. ⏳ **Test backward compatibility** with existing plans

## Key Insight

The issue isn't that we need "better validation" - it's that we need **contract-driven constraint derivation**. The contract compiler should analyze objectives and derive action space, not rely on planners to set it correctly or hardcode checks.

This aligns with ASI.md's vision: **"Contract compiler (turn goals into verifiers + constraints)"**.
