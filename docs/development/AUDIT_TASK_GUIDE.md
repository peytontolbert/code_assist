# How to Audit a Passed Task and Verify It Met the Objective

This guide shows you how to verify that a "PASS" task actually accomplished its objective.

## Quick Status Check

```bash
# Get overall verdict
code-assist task-status --repo /data/code_assist --task-id T-0033 | jq '.verdict.status'
# Returns: "PASS" or "FAIL"
```

## 1. Check What Files Were Changed

```bash
# See actual file changes in the worktree
git -C .code_assist/worktrees/T-0033 diff --name-status HEAD~1

# Or see the full diff
code-assist task-diff --repo /data/code_assist --task-id T-0033
```

**Note:** If no files changed, it may mean:
- The baseline already passed (objective was already met)
- The agent generated proposals but they were rejected
- The task passed verification without needing changes

## 2. Check What Proposals Were Generated and Applied

```bash
# See all proposals that were applied
code-assist task-events --repo /data/code_assist --task-id T-0033 | \
  jq '.[] | select(.type == "PROPOSAL_APPLIED" or .type == "PROPOSAL_ACCEPTED") | {
    type: .type,
    proposal_key: .payload.proposal_key,
    summary: .payload.summary,
    files_changed: .payload.files_changed
  }'
```

**Key insight:** If no proposals were applied, check the decision records to see why proposals were rejected.

## 3. Review Decision Records

Decision records show **why** proposals were accepted or rejected:

```bash
# List all decision records
ls -la .code_assist/artifacts/T-0033/decisions/*/

# View a specific decision record
cat .code_assist/artifacts/T-0033/decisions/retrieve/attempt-0001.json | jq '.'
```

**What to look for:**
- `baseline_status`: If "PASS", the objective was already met
- `candidates.rejected`: Why proposals were rejected
- `candidates.evaluated`: Details about each proposal
- `selected`: Which proposal was chosen (if any)

## 4. Check the Objective Contract

The objective contract defines what "success" means:

```bash
cat .code_assist/worktrees/T-0033/spec/objective_contract.md
```

**What to check:**
- Does it have `ACCEPTANCE:` blocks? (executable tests)
- Does it have `INVARIANT:` blocks? (properties that must hold)
- Are the tests meaningful or just stubs?

## 5. Review Verification Results in Detail

```bash
# Get all gate results
code-assist task-status --repo /data/code_assist --task-id T-0033 | \
  jq '.verdict.gate_results[] | {name, status, duration_ms, log_path}'

# View a specific gate log
code-assist task-logs --repo /data/code_assist --task-id T-0033 --gate docs_as_tests
```

**Key gates to check:**
- `docs_as_tests`: Did documentation tests pass?
- `objective_spec_lint`: Does the objective contract have valid blocks?
- `objective_properties`: Did property-based tests pass?
- `spec_lint`: Are all spec files valid?

## 6. Check Agent Activity

```bash
# See what agents were called
code-assist task-events --repo /data/code_assist --task-id T-0033 | \
  jq '.[] | select(.type == "AGENT_CALLED") | {
    agent: .payload.agent,
    node: .payload.node_id,
    kernel_version: .payload.agent_kernel_version
  }'

# Check for agent errors
code-assist task-events --repo /data/code_assist --task-id T-0033 | \
  jq '.[] | select(.type == "AGENT_ERROR")'
```

## 7. Review Context Packs

See what information the agent had access to:

```bash
# View the context pack used
cat .code_assist/artifacts/T-0033/context_pack.json | jq '.'
```

## 8. Check the Worktree State

```bash
# See what's in the worktree
ls -la .code_assist/worktrees/T-0033/

# Check git status
git -C .code_assist/worktrees/T-0033 status

# See what branch it's on
git -C .code_assist/worktrees/T-0033 branch
```

## 9. Comprehensive Audit Script

Here's a script that checks everything:

```bash
#!/bin/bash
TASK_ID="T-0033"
REPO="/data/code_assist"

echo "=== Task Audit: $TASK_ID ==="
echo

echo "1. Verdict:"
code-assist task-status --repo "$REPO" --task-id "$TASK_ID" | jq -r '.verdict.status'
echo

echo "2. Failed Gates:"
code-assist task-status --repo "$REPO" --task-id "$TASK_ID" | jq -r '.verdict.failed_gates[]? // "None"'
echo

echo "3. Primary Error:"
code-assist task-status --repo "$REPO" --task-id "$TASK_ID" | jq -r '.verdict.primary_error // "None"'
echo

echo "4. Files Changed:"
git -C "$REPO/.code_assist/worktrees/$TASK_ID" diff --name-status HEAD~1 2>/dev/null || echo "No changes"
echo

echo "5. Proposals Applied:"
code-assist task-events --repo "$REPO" --task-id "$TASK_ID" | \
  jq -r '.[] | select(.type == "PROPOSAL_APPLIED" or .type == "PROPOSAL_ACCEPTED") | .payload.proposal_key // "None"' | \
  head -5
echo

echo "6. Agent Errors:"
code-assist task-events --repo "$REPO" --task-id "$TASK_ID" | \
  jq -r '[.[] | select(.type == "AGENT_ERROR")] | length' | \
  xargs -I {} echo "{} error(s)"
echo

echo "7. Verification Gates:"
code-assist task-status --repo "$REPO" --task-id "$TASK_ID" | \
  jq -r '.verdict.gate_results[] | "\(.name): \(.status)"'
```

## Understanding "PASS" Without Changes

If a task passes but no proposals were applied, it usually means:

1. **Baseline already passed**: The objective was already met before the task ran
   - Check `baseline_status` in decision records
   - The verification gates passed without needing changes

2. **Proposals were rejected**: The agent generated proposals but they didn't meet quality standards
   - Check decision records for rejection reasons
   - Common reasons: "Patch does not apply cleanly", policy violations, etc.

3. **Objective contract is too lenient**: The contract has stub tests that always pass
   - Check if `INVARIANT` blocks just have `assert True`
   - Consider adding meaningful acceptance criteria

## Example: Task T-0033 Analysis

For task T-0033 ("ensure docs are updated"):

- **Verdict**: PASS
- **Files Changed**: 3 files (from previous work, not this task)
- **Proposals Applied**: None
- **Baseline Status**: PASS (in decision record)
- **Conclusion**: The docs were already up to date, so no changes were needed. The task verified this and passed.

## Critical Gap: "PASS" Doesn't Mean Objective Was Met

**Important Finding:** A task can "PASS" without actually accomplishing the objective!

### Example: Task T-0033 ("ensure docs are updated")

**What actually happened:**
1. **Agent generated an empty proposal** - The proposal had no valid patches (`"No valid patches in input"`)
2. **Baseline passed** - Verification gates passed without any changes
3. **No files were modified** - The task passed but didn't update any documentation
4. **Objective contract was a stub** - Only had `INVARIANT: i1` with `assert True`

**What was verified:**
- `docs_as_tests` gate only checked if ACCEPTANCE blocks in `spec/` files pass
- It did NOT verify that documentation files (`docs/`) are actually updated
- It did NOT check if docs match the current codebase
- It did NOT identify outdated or missing documentation

**The problem:**
- "ensure docs are updated" should involve checking 17+ markdown files
- It should compare docs against the codebase to find gaps
- It should actually update outdated documentation
- But the task passed because the stub contract always passes

### How to Detect This Issue

1. **Check if proposals were actually applied:**
   ```bash
   code-assist task-events --repo /data/code_assist --task-id T-0033 | \
     jq '[.[] | select(.type == "PROPOSAL_APPLIED")] | length'
   # Returns: 0 (no proposals applied)
   ```

2. **Check if files were changed:**
   ```bash
   git -C .code_assist/worktrees/T-0033 diff --name-status HEAD~1
   # If empty, no changes were made
   ```

3. **Check the objective contract:**
   ```bash
   cat .code_assist/worktrees/T-0033/spec/objective_contract.md
   # Look for stub tests like `assert True`
   ```

4. **Check what the docs_as_tests gate actually verified:**
   ```bash
   # See what tests were generated
   cat .code_assist/artifacts/T-0033/oracle/docs_as_tests/docs_as_tests/generated_tests.json
   # These only test ACCEPTANCE blocks in spec/, not actual docs/
   ```

### How to Fix This

1. **Add meaningful ACCEPTANCE blocks** that actually verify the objective:
   ```markdown
   ACCEPTANCE: docs_are_current
   ```python
   # Verify all docs/ files are referenced and up to date
   from pathlib import Path
   docs_dir = Path("docs")
   spec_dir = Path("spec")
   
   # Check that key documentation exists
   assert (docs_dir / "reference" / "CLI.md").exists()
   assert (docs_dir / "reference" / "AGENTS.md").exists()
   
   # Check that docs reference real code symbols
   # (add actual verification logic here)
   ```
   ```

2. **Use `--act-on-pass`** to force agent execution even when baseline passes

3. **Review decision records** to understand why proposals were rejected

4. **Check gate logs** to see what was actually verified vs. what should be verified

5. **For documentation tasks, ensure the objective contract:**
   - Lists specific documentation files that should exist
   - Verifies documentation references real code symbols
   - Checks that examples in docs actually work
   - Validates that API docs match the implementation

## Next Steps

If you want to ensure tasks actually make changes when needed:

1. **Add meaningful ACCEPTANCE blocks** to the objective contract
2. **Set `--act-on-pass`** to force agents to run even when baseline passes
3. **Review decision records** to understand why proposals were rejected
4. **Check gate logs** to see what was actually verified
5. **Verify the objective contract isn't just stubs** - ensure tests actually validate the objective

## ASI Architecture Alignment

**See `DOCS_VERIFICATION_ASI_ANALYSIS.md` for detailed analysis of how documentation verification should work within the ASI architecture.**

**Key Issue**: `docs_as_tests` is currently too restrictive:
- Only checks `spec/` directories (hardcoded)
- Does NOT check actual `docs/` files
- Does NOT compare docs against codebase
- Does NOT verify examples execute

**ASI-Aligned Solution**:
1. **Contract Compiler** should derive docs requirements from objectives
2. **Oracle Synthesis** should mine docs requirements by comparing docs against codebase
3. **`docs_as_tests`** should be contract-driven (derive `spec_dirs` from contract, not hardcoded)
4. **Generate ACCEPTANCE blocks** automatically that verify docs against codebase

This aligns with ASI.md Priority #1: "Contract compiler (turn goals into verifiers + constraints)"
