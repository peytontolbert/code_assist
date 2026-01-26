# Architectural Analysis: Contract-Based Action Space

## Problem with Current Approach

The fixes I applied were **bandaid patches** with hardcoded logic:
- Hardcoded check: `if not node_allowed_prefixes: skip agent`
- Hardcoded validation: `empty allowed_prefixes + max_repairs > 0 = error`
- Hardcoded detection: `if "docs" in objective: docs_only`

This violates ASI.md principles:
- **Axiom A1**: Tasks should be reducible to verifiable objectives via **contract compilation**
- **Contract Compiler**: Should derive constraints from objectives, not hardcode them
- **Action Space (A3)**: Should be **computably enumerable** from contracts, not hardcoded

## Proper Architecture (Per ASI.md)

### 1. Contract Compiler Should Derive Action Space

From ASI.md:
> "Contract compiler (turn goals into verifiers + constraints)"

The `allowed_prefixes` should be **derived** from:
- Node objective semantics (e.g., "docs" → `["docs/", "README.md"]`)
- Node contract tags (e.g., `ACTION_SPACE: ["docs/"]`)
- Node role (e.g., "read-only" → `[]`)
- Task type + objective analysis

### 2. Node Contracts Should Define Action Space

Currently:
- `allowed_prefixes` is a **plan field** set by planners
- No contract compiler derives it
- No semantic analysis of objectives

Should be:
- Contract compiler analyzes node objective
- Derives action space constraints
- Materializes them in node contract
- Policy engine enforces contract-derived constraints

### 3. Policy Engine Should Enforce Contracts

Currently:
- Policy engine has hardcoded `_docsish_paths_only()` check
- Policy engine has hardcoded `_objective_is_docsish()` check

Should be:
- Policy engine reads action space from **node contract**
- Enforces contract-derived constraints
- No task-type-specific hardcoding

## Proper Solution

### Step 1: Extend NodeContract to Include Action Space

```python
@dataclass(frozen=True)
class NodeContract:
    spec_dir_rel: str
    spec_file_rel: str
    has_acceptance: bool
    has_invariants: bool
    docs_as_tests_language: str
    # NEW: Contract-derived action space
    action_space: ActionSpace  # derived from objective/contract
```

### Step 2: Contract Compiler Derives Action Space

```python
def compile_node_contract(
    *,
    node: PlanNode,
    worktree: Path,
    task: Task,
    out_dir_rel: str | None = None,
) -> NodeContract | None:
    # ... existing contract compilation ...
    
    # Derive action space from contract/objective
    action_space = _derive_action_space(
        node=node,
        task=task,
        contract_text=spec_path.read_text() if spec_path.exists() else node.objective
    )
    
    return NodeContract(
        # ... existing fields ...
        action_space=action_space,
    )
```

### Step 3: Action Space Derivation Logic

```python
@dataclass(frozen=True)
class ActionSpace:
    """Contract-derived action space constraints."""
    allowed_prefixes: list[str]
    can_modify_files: bool
    derivation_reason: str  # for audit/debugging

def _derive_action_space(
    *,
    node: PlanNode,
    task: Task,
    contract_text: str,
) -> ActionSpace:
    """
    Derive action space from:
    1. Explicit ACTION_SPACE tags in contract
    2. Node role semantics
    3. Objective analysis (docs-only, etc.)
    4. Task type defaults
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
    
    # Check node role
    if node.role == "read-only" or node.node_id in ["retrieve", "analyze"]:
        return ActionSpace(
            allowed_prefixes=[],
            can_modify_files=False,
            derivation_reason=f"node role/ID indicates read-only: {node.role or node.node_id}"
        )
    
    # Analyze objective for docs-only
    if _is_docsish_objective(node.objective or task.objective):
        return ActionSpace(
            allowed_prefixes=["docs/", "README.md"],
            can_modify_files=True,
            derivation_reason="objective indicates docs-only task"
        )
    
    # Default: inherit from plan (backward compatibility)
    plan_prefixes = list(node.allowed_prefixes or [])
    return ActionSpace(
        allowed_prefixes=plan_prefixes,
        can_modify_files=bool(plan_prefixes),
        derivation_reason="inherited from plan allowed_prefixes"
    )
```

### Step 4: Policy Engine Uses Contract-Derived Action Space

```python
def _evaluate_candidate_patch(
    self,
    *,
    task: Task,
    worktree: Path,
    proposal_key: str,
    proposal: Proposal,
    patch_path: Path,
    baseline_status: str,
    stuck: bool,
    require_evidence_patch: bool,
    max_loc_delta: int | None,
    node_id: str | None,
    context_pack_path: Path | None,
    primary_error: str | None,
    failed_gates: list[str],
) -> dict[str, Any]:
    # ... existing code ...
    
    # Get action space from node contract (if available)
    action_space: ActionSpace | None = None
    if node_id:
        node_contract = self._get_node_contract(task_id=task.task_id, node_id=node_id)
        if node_contract:
            action_space = node_contract.action_space
    
    # Fallback to plan allowed_prefixes (backward compatibility)
    if action_space is None:
        # ... get from plan ...
        action_space = ActionSpace(
            allowed_prefixes=list(node.allowed_prefixes or []),
            can_modify_files=bool(node.allowed_prefixes),
            derivation_reason="fallback to plan allowed_prefixes"
        )
    
    # Enforce contract-derived action space
    if not action_space.can_modify_files:
        if touched:
            raise PolicyError(
                f"Node contract indicates read-only (cannot modify files); "
                f"touched={touched!r}. Reason: {action_space.derivation_reason}"
            )
    
    if action_space.allowed_prefixes:
        self._enforce_allowed_prefixes(
            allowed_prefixes=action_space.allowed_prefixes,
            touched_paths=list(touched),
            node_id=node_id
        )
```

### Step 5: Remove Hardcoded Checks

Remove:
- `_docsish_paths_only()` hardcoded check
- `_objective_is_docsish()` hardcoded check  
- Hardcoded skip logic for empty `allowed_prefixes`
- Hardcoded plan validation for `allowed_prefixes`

Replace with:
- Contract-derived action space
- Policy enforcement based on contracts
- Contract compiler derives constraints

## Implementation Plan

1. **Extend NodeContract model** to include `action_space`
2. **Enhance contract compiler** to derive action space
3. **Update policy engine** to use contract-derived constraints
4. **Remove hardcoded checks** from orchestrator
5. **Update plan lint** to validate contracts, not hardcode rules

## Benefits

1. **Contract-driven**: Constraints derived from objectives/contracts
2. **Extensible**: New constraint types via contract tags
3. **Auditable**: Derivation reason tracked
4. **ASI-aligned**: Follows contract compiler pattern
5. **No hardcoding**: All logic derived from contracts
