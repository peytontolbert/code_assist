# Optimal Resolution Analysis for Code-Assist T-0023 Issues

## Executive Summary

The highest optimal resolution requires a **multi-layered architectural fix** that addresses root causes at planning, instruction, and execution levels. The current fixes are execution-time guards; the optimal solution prevents issues at their source.

## Root Cause Analysis

### Layer 1: Planning Phase (Root Cause)
**Problem**: Plans can have nodes with `allowed_prefixes: []` but still request agent calls via `max_repairs > 0` or `agent != null`.

**Evidence**:
- Default plan correctly sets `max_repairs: 0` for `retrieve` and `finalize`
- But planners (LLM-based) can generate inconsistent plans
- PlanLint doesn't validate this constraint
- No semantic distinction between "read-only" and "modify" nodes

### Layer 2: Agent Instruction Phase (Contributing Factor)
**Problem**: Agents receive context packs but don't get explicit, emphasized instructions about:
- `allowed_prefixes` constraints
- Docs-only task requirements
- Node-level action space restrictions

**Evidence**:
- Agent prompts are generic (`_kernel_prompt()`)
- Context packs include `plan_node` JSON but don't extract/emphasize constraints
- No explicit instruction: "You MUST only modify files matching these prefixes: ..."

### Layer 3: Execution Phase (Symptom)
**Problem**: Empty patches are generated and rejected late in the pipeline.

**Evidence**:
- Agent generates patches that don't match constraints
- Validation happens after agent call (wasted compute)
- Error messages are generic

## Optimal Resolution Strategy

### Principle: **Fail Fast, Fail Clear**

The optimal solution implements **defense in depth** with validation at each layer:

1. **Planning Layer**: Prevent invalid plans from being created
2. **Instruction Layer**: Ensure agents understand constraints
3. **Execution Layer**: Defensive validation (already implemented)

---

## Resolution 1: Plan-Level Validation (HIGHEST PRIORITY)

### Implementation

**Add to `plan_lint.py`**:

```python
# In lint_plan(), add after budget validation:

# Validate allowed_prefixes consistency with budget
node_allowed_prefixes = list(n.allowed_prefixes or [])
if not node_allowed_prefixes:
    # Nodes with empty allowed_prefixes cannot modify files
    # They should not request agent calls
    if int(n.budget.max_repairs) > 0:
        err(
            "inconsistent_plan",
            f"Node has empty allowed_prefixes (read-only) but max_repairs={n.budget.max_repairs} > 0. "
            f"Set max_repairs=0 for read-only nodes.",
            node_id=nid
        )
    if n.budget.agent is not None:
        warn(
            "readonly_node_with_agent",
            f"Node has empty allowed_prefixes but agent={n.budget.agent} specified. "
            f"Agent will be skipped at execution time.",
            node_id=nid
        )
```

**Impact**:
- ✅ Prevents invalid plans at creation time
- ✅ Catches planner errors early
- ✅ Provides clear feedback to planners
- ✅ Reduces wasted execution cycles

**Location**: `src/code_assist/orchestrator/plan_lint.py` (after line 133)

---

## Resolution 2: Enhanced Agent Instructions (HIGH PRIORITY)

### Implementation

**Modify `context_pack.py`** to extract and emphasize constraints:

```python
# In compile(), add constraint extraction for agent instructions:

def _extract_node_constraints(node: PlanNode | None) -> dict[str, Any]:
    """Extract actionable constraints from node for agent instructions."""
    if node is None:
        return {}
    
    constraints = {}
    allowed_prefixes = list(node.allowed_prefixes or [])
    if allowed_prefixes:
        constraints["allowed_file_prefixes"] = allowed_prefixes
        constraints["constraint_type"] = "file_prefixes"
        constraints["instruction"] = (
            f"CRITICAL: You MUST only modify files that start with one of these prefixes: {allowed_prefixes}. "
            f"Any patch that touches files outside these prefixes will be rejected."
        )
    else:
        constraints["constraint_type"] = "read_only"
        constraints["instruction"] = (
            "CRITICAL: This node has empty allowed_prefixes, meaning it cannot modify any files. "
            "You should not generate a patch for this node."
        )
    
    return constraints

# Then in compile(), add to pack:
node_constraints = _extract_node_constraints(node)
pack["node_constraints"] = node_constraints
pack["agent_instructions"] = {
    "constraints": node_constraints,
    "docs_only": _is_docsish_task(task.objective),
    "explicit_instruction": _build_agent_instruction(task, node, node_constraints)
}
```

**Modify agent prompts** to reference constraints:

```python
# In hf_local.py and openai_compat.py, enhance _kernel_prompt():

def _kernel_prompt(self, *, node_constraints: dict[str, Any] | None = None) -> str:
    base = (
        "You are a Work Agent producing an UNTRUSTED proposal for an Orchestrator.\n"
        "Non-negotiables:\n"
        "- Output MUST be valid JSON ONLY (no markdown).\n"
        "- Include a single unified diff patch as 'patch' that applies with `git apply`.\n"
        "- Do minimal changes.\n"
        "- Do not edit .git/ or .code_assist/.\n"
    )
    
    # Add constraint instructions if provided
    if node_constraints:
        constraint_inst = node_constraints.get("instruction", "")
        if constraint_inst:
            base += f"\n{constraint_inst}\n"
    
    base += (
        "\nJSON schema:\n"
        # ... rest of schema
    )
    return base
```

**Impact**:
- ✅ Agents receive explicit, emphasized constraints
- ✅ Reduces constraint violations
- ✅ Better agent output quality
- ✅ Clearer failure modes when constraints are violated

**Locations**:
- `src/code_assist/orchestrator/context_pack.py` (add constraint extraction)
- `src/code_assist/agents/hf_local.py` (enhance prompt)
- `src/code_assist/agents/openai_compat.py` (enhance prompt)

---

## Resolution 3: Docs-Only Task Detection in Context Pack (MEDIUM PRIORITY)

### Implementation

**Add to `context_pack.py`**:

```python
# In compile(), detect docs-only tasks:

def _is_docsish_task(objective: str) -> bool:
    """Detect if task is docs-only."""
    obj = (objective or "").lower()
    needles = ["docs", "documentation", "readme", "changelog"]
    return any(n in obj for n in needles)

# Add to pack:
pack["task_metadata"] = {
    "is_docs_only": _is_docsish_task(task.objective),
    "docs_only_instruction": (
        "This is a documentation-only task. You MUST only modify files in docs/ or README.md. "
        "Any patch that touches other files will be rejected."
    ) if _is_docsish_task(task.objective) else None
}
```

**Impact**:
- ✅ Agents understand docs-only requirements upfront
- ✅ Reduces docs task failures
- ✅ Better agent behavior for specialized task types

**Location**: `src/code_assist/orchestrator/context_pack.py`

---

## Resolution 4: Planner Instruction Enhancement (MEDIUM PRIORITY)

### Implementation

**Enhance planner prompts** to understand node types:

```python
# In hf_local_planner.py and openai_compat_planner.py:

def _kernel_prompt(self) -> str:
    return (
        # ... existing prompt ...
        "\n"
        "Node Type Guidelines:\n"
        "- Read-only nodes (retrieve, analyze): Set allowed_prefixes=[], max_repairs=0, agent=null\n"
        "- Modify nodes (implement, fix): Set allowed_prefixes=[...], max_repairs>0, agent=...\n"
        "- Finalize nodes: Usually read-only (allowed_prefixes=[], max_repairs=0)\n"
        "\n"
        "CRITICAL: If a node has allowed_prefixes=[], it MUST have max_repairs=0 and agent=null.\n"
        # ... rest of prompt ...
    )
```

**Impact**:
- ✅ Planners generate more consistent plans
- ✅ Reduces plan validation errors
- ✅ Better plan quality

**Locations**:
- `src/code_assist/agents/hf_local_planner.py`
- `src/code_assist/agents/openai_compat_planner.py`

---

## Resolution 5: Execution-Time Guards (ALREADY IMPLEMENTED)

The fixes we already applied are good defensive programming:
- ✅ Skip agent calls for empty `allowed_prefixes`
- ✅ Better empty patch error messages

These should remain as **defense in depth**.

---

## Implementation Priority & Impact Matrix

| Resolution | Priority | Impact | Effort | Risk |
|------------|----------|--------|--------|------|
| **1. Plan Validation** | **HIGHEST** | **Very High** | Low | Low |
| **2. Agent Instructions** | **HIGH** | **High** | Medium | Low |
| **3. Docs-Only Detection** | Medium | Medium | Low | Low |
| **4. Planner Instructions** | Medium | Medium | Low | Low |
| **5. Execution Guards** | Low | Medium | Done | None |

---

## Recommended Implementation Order

### Phase 1: Quick Wins (1-2 days)
1. ✅ **Plan validation** (Resolution 1) - Prevents bad plans
2. ✅ **Docs-only detection** (Resolution 3) - Simple addition

### Phase 2: Core Improvements (3-5 days)
3. ✅ **Agent instruction enhancement** (Resolution 2) - Major quality improvement
4. ✅ **Planner instruction enhancement** (Resolution 4) - Better plan generation

### Phase 3: Validation & Testing
5. Test with docs tasks
6. Test with various node configurations
7. Verify planner output quality

---

## Expected Outcomes

### After Full Implementation:

1. **Planning Phase**:
   - Invalid plans rejected at creation time
   - Clear feedback to planners
   - Consistent plan structure

2. **Agent Behavior**:
   - Agents understand constraints upfront
   - Higher success rate for constrained tasks
   - Better error messages when constraints violated

3. **System Efficiency**:
   - Fewer wasted agent calls
   - Faster failure detection
   - Lower compute costs

4. **User Experience**:
   - Clearer error messages
   - Better task success rates
   - More predictable behavior

---

## Alternative Approaches Considered

### Option A: Runtime-Only Fixes (Current)
- ✅ Pros: Quick, defensive
- ❌ Cons: Doesn't prevent issues, wastes compute

### Option B: Planning-Only Fixes
- ✅ Pros: Prevents issues early
- ❌ Cons: Doesn't help if plans are already created

### Option C: Multi-Layer (RECOMMENDED)
- ✅ Pros: Comprehensive, fail-fast, defense in depth
- ✅ Cons: More implementation work
- ✅ **Best long-term solution**

---

## Conclusion

The **optimal resolution** is **Resolution 1 + Resolution 2** (Plan Validation + Agent Instructions), which addresses root causes at both planning and execution levels. This provides:

1. **Fail-fast** at planning time
2. **Better agent behavior** at execution time
3. **Defense in depth** with existing execution guards

This combination prevents issues at their source while maintaining robust execution-time validation.
