# Task T-0023 Error Analysis & Fixes

## Summary

Task T-0023 ("ensure docs are updated") had **3 failed proposals**, all with the same issue: **empty patches** (`touched=[]`).

## Root Cause

All three proposals were rejected because:
1. The agent (`hf_local`) generated patches that resulted in `touched=[]` after normalization
2. The validation correctly rejected them with: `"Docs objective requires touching docs/ or README.md; touched=[]"`
3. The proposals were rejected **before** being written to disk (no `AGENT_PROPOSAL_WRITTEN` events)

## Detailed Findings

### Proposal 1: `proposal-retrieve-generated-0001-01`
- **Node**: `retrieve` 
- **Timestamp**: 2026-01-26T00:44:05
- **Agent**: `hf_local`
- **Issue**: `allowed_prefixes: []` (empty) - node cannot touch any files
- **Result**: Empty patch rejected

### Proposal 2: `proposal-implement-generated-0001-01`
- **Node**: `implement`
- **Timestamp**: 2026-01-26T00:46:09
- **Agent**: `hf_local`
- **Issue**: Despite having `allowed_prefixes: ['docs/', 'README.md']`, still generated empty patch
- **Result**: Empty patch rejected

### Proposal 3: `proposal-finalize-generated-0001-01`
- **Node**: `finalize`
- **Timestamp**: 2026-01-26T00:48:13
- **Agent**: `hf_local`
- **Issue**: `allowed_prefixes: []` (empty) - node cannot touch any files
- **Result**: Empty patch rejected

## Problems Identified

### 1. **Empty `allowed_prefixes` for `retrieve` and `finalize` nodes**
   - These nodes have `allowed_prefixes: []`, meaning they cannot modify any files
   - But the agent was still called to generate proposals for these nodes
   - This is a planning/contract issue

### 2. **Agent generating empty patches**
   - Even the `implement` node (which has correct `allowed_prefixes`) generated an empty patch
   - This suggests the agent either:
     - Generated invalid/malformed diff format
     - Generated a patch with no actual changes
     - Failed to understand the docs-only constraint

### 3. **No validation for empty patches before agent call**
   - The system should detect that `retrieve` and `finalize` nodes have empty `allowed_prefixes` and skip agent calls
   - Or these nodes should not be expected to generate file-modifying proposals

### 4. **Decision records show 0 rejected**
   - Decision records show `proposals_rejected: 0` but we know 3 were rejected
   - This suggests the rejection happens before the decision record is written
   - The rejection happens in the proposal validation step, not in the decision recording step

## Recommended Fixes

### Fix 1: Skip agent calls for nodes with empty `allowed_prefixes`
**Location**: `orchestrator.py` - DAG node execution

**Change**: Before calling the agent for a node, check if `allowed_prefixes` is empty. If so, skip the agent call and mark the node as complete (or handle it differently based on node purpose).

```python
# In run_task_dag or similar
if node_spec.allowed_prefixes == []:
    # Skip agent call for nodes that cannot modify files
    # Log this appropriately
    continue
```

### Fix 2: Better error handling for empty patches
**Location**: `orchestrator.py` - proposal validation (around line 5298-5321)

**Change**: Add explicit check for empty patches before the docs-only validation:

```python
patch_text = normalize_patch_text(generated.patch_text)
touched = self.policy.touched_paths(patch_text)

# Check for empty patch first
if not touched:
    raise PolicyError(
        f"Empty patch generated: no files would be modified. "
        f"Patch content: {patch_text[:200] if patch_text else '(empty)'}"
    )

# Then check docs-only constraint
if self._objective_is_docsish(task.objective):
    if not self._docsish_paths_only(touched):
        raise PolicyError(
            f"Docs objective requires touching docs/ or README.md; touched={touched!r}"
        )
```

### Fix 3: Improve agent instructions for docs-only tasks
**Location**: `context_pack.py` or agent prompt generation

**Change**: Ensure context packs for docs-ish tasks explicitly state:
- "This is a documentation-only task"
- "You MUST modify files in `docs/` or `README.md` only"
- "Do not modify any other files"

### Fix 4: Fix decision record tracking
**Location**: `orchestrator.py` - decision record writing

**Change**: Ensure `proposals_rejected` includes proposals rejected during validation, not just those rejected during evaluation.

### Fix 5: Validate node contracts during planning
**Location**: Planning phase / contract compiler

**Change**: During planning, validate that nodes with empty `allowed_prefixes` are not expected to generate file-modifying proposals. Either:
- Remove the agent call requirement for such nodes
- Or set appropriate `allowed_prefixes` based on the task objective

## Implementation Priority

1. **High**: Fix 1 (skip agent calls for empty `allowed_prefixes`) - prevents wasted agent calls
2. **High**: Fix 2 (better empty patch error) - improves debugging
3. **Medium**: Fix 3 (improve agent instructions) - helps agent generate correct patches
4. **Medium**: Fix 5 (validate node contracts) - prevents planning issues
5. **Low**: Fix 4 (fix decision records) - improves observability

## Testing

After implementing fixes, test with:
1. A docs task with DAG nodes
2. Verify `retrieve` and `finalize` nodes don't call agents unnecessarily
3. Verify `implement` node generates valid docs patches
4. Verify error messages are clear when patches are empty
