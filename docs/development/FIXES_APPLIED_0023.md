# Fixes Applied for Task T-0023 Issues

## Summary

Fixed issues identified in task T-0023 where 3 proposals were rejected due to empty patches (`touched=[]`).

## Changes Made

### 1. Improved Empty Patch Error Message
**File**: `src/code_assist/orchestrator/orchestrator.py`
**Locations**: 
- Line ~5300 (non-DAG path, `run_task`)
- Line ~6676 (DAG path, `_run_plan_node`)

**Change**: Added explicit check for empty patches before other validations, with a clearer error message:

```python
# Check for empty patch first (better error message)
if not touched:
    raise PolicyError(
        f"Empty patch generated: no files would be modified. "
        f"This may indicate the agent failed to generate a valid diff. "
        f"Patch preview: {patch_text[:200] if patch_text else '(empty)'}"
    )
```

**Benefit**: 
- Better debugging: shows patch preview when empty
- Clearer error message explaining the issue
- Helps identify when agents fail to generate valid diffs

### 2. Skip Agent Calls for Nodes with Empty `allowed_prefixes`
**File**: `src/code_assist/orchestrator/orchestrator.py`
**Location**: Line ~6590 (DAG path, `_run_plan_node`)

**Change**: Added check to skip agent calls when node has empty `allowed_prefixes`:

```python
if chosen_agent is not None:
    # Skip agent call if node has empty allowed_prefixes (cannot modify any files)
    node_allowed_prefixes = list(getattr(node, "allowed_prefixes", []) or [])
    if not node_allowed_prefixes:
        self.log.append(
            Event(
                task_id=task_id,
                type="AGENT_SKIPPED",
                payload={
                    "node_id": node.node_id,
                    "attempt": attempt,
                    "reason": "node has empty allowed_prefixes (cannot modify files)",
                },
            )
        )
        # Skip agent generation for this node
        continue
```

**Benefit**:
- Prevents wasted agent calls for nodes that cannot modify files
- Saves compute resources and API costs
- Logs the skip reason for observability
- Prevents confusing empty patch rejections

## Root Cause Analysis

### Issue 1: Empty Patches
- **Problem**: Agent (`hf_local`) generated patches that resulted in `touched=[]` after normalization
- **Cause**: Either invalid diff format, empty diffs, or agent failure
- **Fix**: Better error message + validation

### Issue 2: Nodes with Empty `allowed_prefixes` Calling Agents
- **Problem**: `retrieve` and `finalize` nodes had `allowed_prefixes: []` but still called agents
- **Cause**: No validation before agent call
- **Fix**: Skip agent call if `allowed_prefixes` is empty

## Testing Recommendations

1. **Test empty patch detection**:
   - Create a test where agent generates empty patch
   - Verify error message is clear and helpful

2. **Test node skip logic**:
   - Create a DAG with nodes that have empty `allowed_prefixes`
   - Verify agents are not called and `AGENT_SKIPPED` events are logged

3. **Test docs-only tasks**:
   - Run a docs task with DAG nodes
   - Verify `implement` node generates valid docs patches
   - Verify `retrieve` and `finalize` nodes skip agent calls appropriately

## Files Modified

- `src/code_assist/orchestrator/orchestrator.py` (3 locations)

## Next Steps (Future Improvements)

1. **Improve agent instructions for docs-only tasks** (Fix 3 from analysis)
   - Enhance context pack generation to explicitly state docs-only constraints
   - Location: `context_pack.py`

2. **Fix decision record tracking** (Fix 4 from analysis)
   - Ensure `proposals_rejected` includes validation rejections
   - Location: decision record writing logic

3. **Validate node contracts during planning** (Fix 5 from analysis)
   - Add validation that nodes with empty `allowed_prefixes` are not expected to generate file-modifying proposals
   - Location: planning phase / contract compiler
