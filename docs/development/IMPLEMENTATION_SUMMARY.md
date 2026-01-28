# Implementation Summary: Optimal Resolution for Code-Assist

## Overview

This document summarizes the **optimal resolution** implemented to fix issues identified in task T-0023, where agents generated empty patches and nodes with empty `allowed_prefixes` unnecessarily called agents.

## Philosophy: Defense in Depth + Fail Fast

The optimal solution implements **multi-layer validation**:
1. **Planning Layer**: Prevent invalid plans (fail-fast)
2. **Instruction Layer**: Ensure agents understand constraints
3. **Execution Layer**: Defensive validation (already implemented)

## Implemented Fixes

### ✅ Fix 1: Plan-Level Validation (HIGHEST PRIORITY)

**File**: `src/code_assist/orchestrator/plan_lint.py`

**What**: Added validation to ensure nodes with empty `allowed_prefixes` don't request agent calls.

**Code Added**:
```python
# Validate allowed_prefixes consistency with budget.
# Nodes with empty allowed_prefixes cannot modify files, so they should not request agent calls.
node_allowed_prefixes = list(n.allowed_prefixes or [])
if not node_allowed_prefixes:
    # Read-only nodes should not request repairs
    if int(n.budget.max_repairs) > 0:
        err(
            "inconsistent_plan",
            f"Node has empty allowed_prefixes (read-only) but max_repairs={n.budget.max_repairs} > 0. "
            f"Set max_repairs=0 for read-only nodes.",
            node_id=nid,
        )
    if n.budget.agent is not None:
        warn(
            "readonly_node_with_agent",
            f"Node has empty allowed_prefixes but agent={n.budget.agent} specified. "
            f"Agent will be skipped at execution time.",
            node_id=nid,
        )
```

**Impact**:
- ✅ Invalid plans rejected at creation time
- ✅ Clear feedback to planners
- ✅ Prevents wasted execution cycles
- ✅ Catches planner errors early

---

### ✅ Fix 2: Context Pack Constraint Extraction (HIGH PRIORITY)

**File**: `src/code_assist/orchestrator/context_pack.py`

**What**: Extract and emphasize node constraints and docs-only requirements in context packs.

**Code Added**:
```python
# Extract node constraints for agent instructions
node_constraints: dict[str, Any] = {}
if node is not None:
    allowed_prefixes = list(node.allowed_prefixes or [])
    if allowed_prefixes:
        node_constraints["allowed_file_prefixes"] = allowed_prefixes
        node_constraints["constraint_type"] = "file_prefixes"
        node_constraints["instruction"] = (
            f"CRITICAL: You MUST only modify files that start with one of these prefixes: {allowed_prefixes}. "
            f"Any patch that touches files outside these prefixes will be rejected."
        )
    else:
        node_constraints["constraint_type"] = "read_only"
        node_constraints["instruction"] = (
            "CRITICAL: This node has empty allowed_prefixes, meaning it cannot modify any files. "
            "You should not generate a patch for this node."
        )

# Detect docs-only tasks
is_docs_only = _is_docsish_task(task.objective or "")

# Build agent instructions
agent_instructions: dict[str, Any] = {
    "constraints": node_constraints,
    "is_docs_only": is_docs_only,
}
if is_docs_only:
    agent_instructions["docs_only_instruction"] = (
        "This is a documentation-only task. You MUST only modify files in docs/ or README.md. "
        "Any patch that touches other files will be rejected."
    )
```

**Impact**:
- ✅ Agents receive explicit, emphasized constraints
- ✅ Context packs now include actionable constraint instructions
- ✅ Docs-only tasks are clearly identified
- ✅ Better agent output quality expected

---

### ✅ Fix 3: Execution-Time Guards (ALREADY IMPLEMENTED)

**File**: `src/code_assist/orchestrator/orchestrator.py`

**What**: 
1. Skip agent calls for nodes with empty `allowed_prefixes`
2. Better error messages for empty patches

**Impact**:
- ✅ Defense in depth
- ✅ Prevents wasted agent calls
- ✅ Clearer error messages

---

## Remaining Work (Future Enhancements)

### Enhancement 1: Agent Prompt Integration

**Status**: Not yet implemented

**What**: Modify agent prompts (`hf_local.py`, `openai_compat.py`) to read and emphasize constraints from context pack.

**Implementation**:
```python
def _kernel_prompt(self, *, context_pack_path: Path | None = None) -> str:
    base = "You are a Work Agent..."
    
    # Read constraints from context pack if available
    if context_pack_path:
        try:
            pack = json.loads(Path(context_pack_path).read_text())
            instructions = pack.get("agent_instructions", {})
            if instructions.get("explicit_constraint"):
                base += f"\n\n{instructions['explicit_constraint']}\n"
            if instructions.get("docs_only_instruction"):
                base += f"\n\n{instructions['docs_only_instruction']}\n"
        except Exception:
            pass
    
    return base
```

**Priority**: Medium (agents can read from context pack JSON, but explicit prompt integration is better)

---

### Enhancement 2: Planner Instruction Enhancement

**Status**: Not yet implemented

**What**: Enhance planner prompts to understand node type semantics.

**Implementation**: Add to planner prompts:
```
"Node Type Guidelines:\n"
"- Read-only nodes (retrieve, analyze): Set allowed_prefixes=[], max_repairs=0, agent=null\n"
"- Modify nodes (implement, fix): Set allowed_prefixes=[...], max_repairs>0, agent=...\n"
"- Finalize nodes: Usually read-only (allowed_prefixes=[], max_repairs=0)\n"
"\n"
"CRITICAL: If a node has allowed_prefixes=[], it MUST have max_repairs=0 and agent=null.\n"
```

**Priority**: Medium (plan validation will catch errors, but better planner instructions reduce errors)

---

## Testing Recommendations

### Test 1: Plan Validation
```python
# Test that invalid plans are rejected
plan = TaskPlan(
    nodes=[
        PlanNode(
            node_id="test",
            allowed_prefixes=[],  # Empty = read-only
            budget={"max_repairs": 5}  # Should fail validation
        )
    ]
)
result = lint_plan(task=task, plan=plan, profiles_dir=profiles_dir)
assert not result.ok
assert any("inconsistent_plan" in str(e) for e in result.errors)
```

### Test 2: Context Pack Constraints
```python
# Test that context packs include constraints
node = PlanNode(
    node_id="implement",
    allowed_prefixes=["docs/", "README.md"]
)
pack_path = compiler.compile(task=task, node=node)  # ... other args omitted
pack = json.loads(pack_path.read_text())
assert "node_constraints" in pack
assert pack["node_constraints"]["allowed_file_prefixes"] == ["docs/", "README.md"]
assert "CRITICAL" in pack["node_constraints"]["instruction"]
```

### Test 3: Docs-Only Detection
```python
# Test docs-only task detection
task = Task(objective="ensure docs are updated")
pack_path = compiler.compile(task=task)  # ... other args omitted
pack = json.loads(pack_path.read_text())
assert pack["agent_instructions"]["is_docs_only"] is True
assert "docs_only_instruction" in pack["agent_instructions"]
```

---

## Expected Outcomes

### Immediate Benefits

1. **Invalid plans rejected early**
   - Planners get immediate feedback
   - No wasted execution cycles
   - Clearer error messages

2. **Better agent context**
   - Agents receive explicit constraints
   - Docs-only tasks clearly identified
   - Higher success rate expected

3. **System efficiency**
   - Fewer wasted agent calls
   - Faster failure detection
   - Lower compute costs

### Long-Term Benefits

1. **Improved plan quality**
   - Planners learn from validation feedback
   - More consistent plan structure
   - Better node type semantics

2. **Better agent behavior**
   - Agents understand constraints upfront
   - Fewer constraint violations
   - Better patch quality

3. **Enhanced observability**
   - Clear constraint information in context packs
   - Better debugging capabilities
   - More predictable system behavior

---

## Files Modified

1. ✅ `src/code_assist/orchestrator/plan_lint.py` - Plan validation
2. ✅ `src/code_assist/orchestrator/context_pack.py` - Constraint extraction
3. ✅ `src/code_assist/orchestrator/orchestrator.py` - Execution guards (already done)

## Files for Future Enhancement

1. ⏳ `src/code_assist/agents/hf_local.py` - Prompt integration
2. ⏳ `src/code_assist/agents/openai_compat.py` - Prompt integration
3. ⏳ `src/code_assist/agents/hf_local_planner.py` - Planner instructions
4. ⏳ `src/code_assist/agents/openai_compat_planner.py` - Planner instructions

---

## Conclusion

The **optimal resolution** implements **multi-layer defense**:

1. **Planning layer** prevents invalid plans (fail-fast)
2. **Instruction layer** ensures agents understand constraints
3. **Execution layer** provides defensive validation

This combination addresses root causes while maintaining robust execution-time validation, providing the highest long-term value for code-assist.
