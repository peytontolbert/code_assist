# Contract-Based Solution (ASI-Aligned)

## Problem with Current "Fixes"

The previous fixes were **hardcoded bandaid patches**:
1. Hardcoded `if not allowed_prefixes: skip agent` in orchestrator
2. Hardcoded `if empty + max_repairs > 0: error` in plan_lint
3. Hardcoded `if "docs" in objective: docs_only` checks

This violates ASI.md principles:
- **Axiom A1**: Tasks should be reducible to verifiable objectives via **contract compilation**
- **Contract Compiler**: Should derive constraints from objectives, not hardcode them
- **Action Space (A3)**: Should be **computably enumerable** from contracts

## Proper Architecture (Per ASI.md)

### Current State Analysis

1. **NodeContract** exists but doesn't include action space
2. **Contract compiler** doesn't derive action space from objectives
3. **Policy engine** has hardcoded task-type checks
4. **Planners** set `allowed_prefixes` manually (not contract-derived)

### What Should Happen (Per ASI.md)

1. **Contract Compiler** analyzes node objective/contract
2. **Derives action space** from semantics (docs-only, read-only, etc.)
3. **Materializes in NodeContract** as `action_space` field
4. **Policy engine** enforces contract-derived constraints
5. **No hardcoding** - all logic derived from contracts

## Implementation Plan

### Phase 1: Extend NodeContract Model

Add `action_space` to `NodeContract`:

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

### Phase 2: Contract Compiler Derives Action Space

Enhance `compile_node_contract()` to derive action space:

```python
def _derive_action_space(
    *,
    node: PlanNode,
    contract_text: str,
    task_objective: str,
) -> ActionSpace:
    """
    Derive action space from contract/objective semantics.
    
    Priority:
    1. Explicit ACTION_SPACE tag in contract
    2. Node role semantics (read-only nodes)
    3. Objective analysis (docs-only detection)
    4. Fallback to plan allowed_prefixes (backward compat)
    """
    # Check for explicit ACTION_SPACE tag
    action_space_match = re.search(r'ACTION_SPACE:\s*\[(.*?)\]', contract_text)
    if action_space_match:
        prefixes = [p.strip().strip('"\'') for p in action_space_match.group(1).split(',')]
        return ActionSpace(
            allowed_prefixes=prefixes,
            can_modify_files=bool(prefixes),
            derivation_reason="explicit ACTION_SPACE tag in contract"
        )
    
    # Check node role/ID for read-only semantics
    if node.role == "read-only" or node.node_id in ["retrieve", "analyze", "finalize"]:
        return ActionSpace(
            allowed_prefixes=[],
            can_modify_files=False,
            derivation_reason=f"node role/ID indicates read-only: {node.role or node.node_id}"
        )
    
    # Analyze objective for docs-only (semantic analysis, not hardcoding)
    objective_lower = (node.objective or task_objective or "").lower()
    docs_keywords = ["docs", "documentation", "readme", "changelog"]
    if any(kw in objective_lower for kw in docs_keywords):
        return ActionSpace(
            allowed_prefixes=["docs/", "README.md"],
            can_modify_files=True,
            derivation_reason="objective semantic analysis indicates docs-only task"
        )
    
    # Fallback: use plan allowed_prefixes (backward compatibility)
    plan_prefixes = list(node.allowed_prefixes or [])
    return ActionSpace(
        allowed_prefixes=plan_prefixes,
        can_modify_files=bool(plan_prefixes),
        derivation_reason="inherited from plan allowed_prefixes (backward compatibility)"
    )
```

### Phase 3: Policy Engine Uses Contract-Derived Action Space

Update policy enforcement to use contracts:

```python
# In _evaluate_candidate_patch and _run_plan_node:
# Get action space from node contract
node_contract = self._get_node_contract(task_id=task_id, node_id=node.node_id)
if node_contract:
    action_space = node_contract.action_space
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
```

### Phase 4: Remove Hardcoded Checks

Remove:
- `_docsish_paths_only()` hardcoded method
- `_objective_is_docsish()` hardcoded method
- Hardcoded skip logic: `if not allowed_prefixes: continue`
- Hardcoded plan validation for `allowed_prefixes`

Replace with:
- Contract-derived action space
- Policy enforcement based on contracts
- Contract compiler derives all constraints

### Phase 5: Update Context Pack to Use Contracts

Context pack should read action space from contract, not hardcode:

```python
# In context_pack.py compile():
if node is not None:
    # Get action space from contract (if available)
    node_contract = self._get_node_contract(task_id=task.task_id, node_id=node.node_id)
    if node_contract:
        action_space = node_contract.action_space
        node_constraints = {
            "allowed_file_prefixes": action_space.allowed_prefixes,
            "can_modify_files": action_space.can_modify_files,
            "derivation_reason": action_space.derivation_reason,
        }
    else:
        # Fallback to plan (backward compatibility)
        node_constraints = {
            "allowed_file_prefixes": list(node.allowed_prefixes or []),
            "can_modify_files": bool(node.allowed_prefixes),
            "derivation_reason": "plan allowed_prefixes (no contract available)",
        }
```

## Benefits

1. **Contract-driven**: All constraints derived from contracts/objectives
2. **ASI-aligned**: Follows contract compiler pattern from ASI.md
3. **Extensible**: New constraint types via contract tags (ACTION_SPACE: [...])
4. **Auditable**: Derivation reason tracked for debugging
5. **No hardcoding**: All logic derived from contracts
6. **Backward compatible**: Falls back to plan `allowed_prefixes` if no contract

## Next Steps

1. Implement `ActionSpace` dataclass
2. Extend `NodeContract` with `action_space` field
3. Implement `_derive_action_space()` in contract compiler
4. Update policy engine to use contract-derived action space
5. Remove all hardcoded checks
6. Update context pack to use contracts
7. Test with existing plans (backward compatibility)
