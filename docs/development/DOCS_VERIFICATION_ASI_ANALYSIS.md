# Documentation Verification in ASI Architecture

> Superseded by `docs/development/ASI_COMPLIANCE_STATUS.md` (January 27, 2026). This document is historical.

## Understanding the Structure

**Critical Distinction:**
- **`spec/`** = Orchestrator/task metadata (sandbox stuff)
  - `spec/objective_contract.md` - Contract for THIS task
  - `spec/orchestrator_improvements.md` - Contracts about orchestrator
  - `spec/cli_reference.md` - Contracts about CLI
  - This is task-specific, orchestrator metadata, NOT the actual repo docs
  
- **`docs/`** = Actual repository documentation
  - `docs/reference/CLI.md` - User-facing CLI documentation
  - `docs/architecture/` - Architecture documentation
  - `docs/development/` - Development guides
  - This is what "ensure docs are updated" should verify

**The Problem:**
- `docs_as_tests` only checks `spec/` directories (default: `["spec"]`)
- It verifies the objective contract itself (which is correct)
- But it does NOT verify the actual `docs/` files in the repository
- For "ensure docs are updated", it passed without checking any actual documentation files
- The contract compiler should generate ACCEPTANCE blocks that verify `docs/`, not just `spec/`

**Why This Violates ASI.md:**

1. **Contract Compiler (Priority #1)**: Should derive verifiers from objectives
   - "ensure docs are updated" should trigger codebase analysis
   - Should identify all docs files and what needs verification
   - Should generate ACCEPTANCE blocks that check docs against code

2. **Oracle Synthesis (Tier 2/3)**: Should mine from "code + docs + call sites"
   - Currently only mines from code files
   - Should also analyze documentation files
   - Should compare docs against codebase to find gaps

3. **Verification Engine (Priority #2)**: Should use contract-derived oracles
   - `docs_as_tests` is hardcoded to only check `spec/` directories
   - Should be configurable based on contract-derived requirements

## ASI-Aligned Solution

### Step 1: Contract Compiler Derives Documentation Requirements

**Current**: Contract compiler only extracts ACCEPTANCE/INVARIANT tags

**Should Be**: Contract compiler analyzes objective and derives:
- What documentation files should exist
- What should be verified (examples, symbols, API docs)
- Generates ACCEPTANCE blocks that check docs against codebase

**Implementation**:

```python
# In contract_compiler.py
def compile_objective_contract(*args, **kwargs) -> ObjectiveContract:
    # ... existing contract compilation ...
    
    # NEW: For "docs" objectives, derive documentation verification requirements
    if _is_docs_objective(objective):
        docs_requirements = _derive_docs_requirements(
            objective=objective,
            worktree=worktree
        )
        
        # Generate ACCEPTANCE blocks that verify docs
        for req in docs_requirements:
            contract_text += generate_docs_acceptance_block(req)
    
    # ... rest of compilation ...
```

**What `_derive_docs_requirements` should do:**
1. **Identify the actual repo documentation** (not `spec/` which is orchestrator metadata):
   - Find all documentation files in `docs/` directory (actual repo docs)
   - Find `README.md` and other root-level docs
   - Distinguish from `spec/` which is task/orchestrator metadata
   
2. **Analyze codebase to identify what should be documented:**
   - Public APIs that should be documented
   - Functions/classes with docstrings
   - CLI commands that should be in `docs/reference/CLI.md`
   
3. **Generate ACCEPTANCE blocks in `spec/objective_contract.md` that verify `docs/`:**
   - "All public functions in `src/` have docstrings"
   - "All CLI commands in `docs/reference/CLI.md` exist"
   - "All examples in `docs/` execute successfully"
   - "All referenced code symbols in `docs/` exist"
   
**Key Point**: The ACCEPTANCE blocks go in `spec/objective_contract.md` (orchestrator metadata), but they verify `docs/` (actual repo documentation)

### Step 2: Oracle Synthesis Mines Documentation Requirements

**Current**: Oracle synthesis only mines from code files

**Should Be**: Oracle synthesis also analyzes documentation and compares against codebase

**Implementation**:

```python
# In oracle_synthesis.py
def mine_docs_requirements(
    *,
    worktree: Path,
    docs_dirs: list[str] = ["docs", "spec"],
) -> list[DocsRequirement]:
    """
    Mine documentation requirements by comparing docs against codebase.
    
    This implements ASI.md: "infer invariants from call sites + types + docstrings + existing tests"
    Extended to: "infer documentation requirements from code + docs + call sites"
    """
    requirements: list[DocsRequirement] = []
    
    # 1. Find all code symbols that should be documented
    code_symbols = _extract_public_symbols(worktree)
    
    # 2. Find all documented symbols
    docs_symbols = _extract_documented_symbols(worktree, docs_dirs)
    
    # 3. Find gaps (code symbols without docs)
    missing_docs = code_symbols - docs_symbols
    for symbol in missing_docs:
        requirements.append(DocsRequirement(
            type="missing_documentation",
            symbol=symbol,
            confidence=0.8,
            source="codebase_analysis"
        ))
    
    # 4. Find outdated docs (docs referencing non-existent symbols)
    outdated_docs = docs_symbols - code_symbols
    for symbol in outdated_docs:
        requirements.append(DocsRequirement(
            type="outdated_documentation",
            symbol=symbol,
            confidence=0.9,
            source="codebase_analysis"
        ))
    
    # 5. Verify examples in docs execute
    examples = _extract_code_examples(worktree, docs_dirs)
    for example in examples:
        if not _example_executes(example):
            requirements.append(DocsRequirement(
                type="broken_example",
                example=example,
                confidence=1.0,
                source="execution_test"
            ))
    
    return requirements
```

### Step 3: Enhanced `docs_as_tests` Configuration

**Current**: `docs_as_tests` is hardcoded to `spec_dirs: ["spec"]`

**Should Be**: Contract-derived configuration based on objective

**Implementation**:

```python
# In orchestrator.py - when injecting objective contract gates
if contract.has_acceptance and "objective_docs_as_tests" not in existing:
    # Derive spec_dirs from objective and contract
    spec_dirs = _derive_spec_dirs_for_objective(
        objective=task.objective,
        contract=contract,
        worktree=worktree
    )
    
    gates.append({
        "name": "objective_docs_as_tests",
        "type": "docs_as_tests",
        "docs_as_tests": {
            "spec_dirs": spec_dirs,  # Contract-derived, not hardcoded
            "tags": ["ACCEPTANCE"],
            "language": contract.docs_as_tests_language,
            "out_dir": ".code_assist/oracle/objective_contract/generated/docs_as_tests",
        },
        "hard": True,
        "timeout_seconds": 900,
    })
```

**What `_derive_spec_dirs_for_objective` should do:**
- **For verifying the objective contract itself**: `["spec"]` (correct - this is orchestrator metadata)
- **For "ensure docs are updated"**: The contract compiler should generate ACCEPTANCE blocks in `spec/objective_contract.md` that verify `docs/` files
- The `docs_as_tests` gate should:
  - Check `spec/` for ACCEPTANCE blocks (correct - verifies the contract)
  - Those ACCEPTANCE blocks should test `docs/` files (the actual repo documentation)
  
**Key Insight**: `spec/` contains the verification contract, but the contract should verify `docs/` (the actual repo)

### Step 4: Generate ACCEPTANCE Blocks from Codebase Analysis

**For "ensure docs are updated"**, the contract compiler should generate ACCEPTANCE blocks in `spec/objective_contract.md` that verify the actual `docs/` directory:

```markdown
## Objective (raw)
ensure docs are updated

ACCEPTANCE: all_public_apis_documented
```python
# Verify all public functions/classes have docstrings
# This checks the actual repo code, not spec/
from pathlib import Path
import ast

def test_all_public_apis_documented():
    """Verify all public APIs in src/ are documented."""
    src_dir = Path("src")
    undocumented = []
    
    for py_file in src_dir.rglob("*.py"):
        # Parse AST to find public functions/classes
        # Check if they have docstrings
        # Collect undocumented ones
        pass
    
    assert len(undocumented) == 0, f"Undocumented APIs: {undocumented}"
```

ACCEPTANCE: all_docs_examples_execute
```python
# Verify all code examples in docs/ (actual repo docs) execute successfully
# Note: This checks docs/, not spec/
from pathlib import Path
import re
import subprocess

def test_all_docs_examples_execute():
    """Verify all code examples in docs/ execute without errors."""
    docs_dir = Path("docs")  # Actual repo docs, not spec/
    examples = []
    
    for md_file in docs_dir.rglob("*.md"):
        # Extract code blocks
        # Try to execute them
        # Collect failures
        pass
    
    assert len(examples) > 0, "No examples found in docs"
    # Run examples and verify they pass
```

ACCEPTANCE: all_cli_commands_documented
```python
# Verify all CLI commands are documented in docs/reference/CLI.md
# This checks the actual repo docs, not spec/
from pathlib import Path
import subprocess
import re

def test_all_cli_commands_documented():
    """Verify all CLI commands appear in docs/reference/CLI.md."""
    # Get actual commands from code_assist.cli
    proc = subprocess.run(
        ["python", "-m", "code_assist.cli", "--help"],
        capture_output=True,
        text=True
    )
    actual_commands = _extract_commands(proc.stdout)
    
    # Get documented commands from docs/reference/CLI.md (actual repo docs)
    cli_md = Path("docs/reference/CLI.md").read_text()
    documented_commands = _extract_documented_commands(cli_md)
    
    missing = set(actual_commands) - set(documented_commands)
    assert len(missing) == 0, f"Undocumented commands: {missing}"
```

ACCEPTANCE: all_docs_symbols_exist
```python
# Verify all code symbols referenced in docs/ (actual repo docs) actually exist
# Note: This checks docs/, not spec/
from pathlib import Path
import ast
import importlib

def test_all_docs_symbols_exist():
    """Verify all code symbols referenced in docs exist in codebase."""
    docs_dir = Path("docs")  # Actual repo docs, not spec/
    referenced_symbols = []
    
    for md_file in docs_dir.rglob("*.md"):
        # Extract code symbol references (e.g., `Orchestrator`, `code_assist.cli`)
        # Try to import/verify they exist
        # Collect failures
        pass
    
    assert len(referenced_symbols) > 0, "No symbol references found"
    # Verify all symbols exist
```

## Implementation Priority (Per ASI.md)

### Priority #1: Contract Compiler
1. ✅ Extend contract compiler to analyze "docs" objectives
2. ✅ Derive documentation requirements from codebase
3. ✅ Generate ACCEPTANCE blocks automatically

### Priority #2: Verification Engine
1. ✅ Make `docs_as_tests` configurable (contract-derived spec_dirs)
2. ✅ Support checking `docs/` directories, not just `spec/`
3. ✅ Execute examples found in documentation

### Priority #3: Oracle Synthesis (Tier 2/3)
1. ✅ Extend oracle synthesis to mine docs requirements
2. ✅ Compare docs against codebase
3. ✅ Generate verification tests automatically

## Current Gap

**What's Missing:**
- Contract compiler doesn't analyze "docs" objectives to generate ACCEPTANCE blocks
- Oracle synthesis doesn't compare `docs/` (actual repo docs) against codebase
- `docs_as_tests` correctly checks `spec/` for ACCEPTANCE blocks, but:
  - The contract compiler didn't generate ACCEPTANCE blocks that verify `docs/`
  - The stub contract only had `assert True`
- No automatic generation of ACCEPTANCE blocks that verify actual `docs/` files

**Why Task T-0033 Passed Incorrectly:**
1. Objective contract in `spec/objective_contract.md` was a stub (`assert True`)
2. `docs_as_tests` correctly checked `spec/` for ACCEPTANCE blocks
3. But the ACCEPTANCE blocks in `spec/` didn't verify `docs/` (actual repo docs)
4. No verification of actual `docs/` files against codebase
5. No detection of missing/outdated documentation in `docs/`

**The Fix:**
- Contract compiler should generate ACCEPTANCE blocks in `spec/objective_contract.md`
- Those ACCEPTANCE blocks should verify `docs/` (actual repo documentation)
- `docs_as_tests` will then run those ACCEPTANCE blocks (which is correct)
- The distinction: `spec/` = orchestrator metadata (contracts), `docs/` = actual repo docs (what gets verified)

## Next Steps

1. **Enhance contract compiler** to derive docs requirements from objectives:
   - For "docs" objectives, analyze the actual `docs/` directory (not `spec/`)
   - Generate ACCEPTANCE blocks in `spec/objective_contract.md` that verify `docs/`
   - Distinguish between `spec/` (orchestrator metadata) and `docs/` (actual repo docs)

2. **Extend oracle synthesis** to mine docs requirements from codebase:
   - Compare `docs/` files against codebase
   - Detect missing/outdated documentation
   - Generate ACCEPTANCE blocks automatically

3. **Keep `docs_as_tests` checking `spec/`** (this is correct):
   - `docs_as_tests` should check `spec/` for ACCEPTANCE blocks (orchestrator metadata)
   - But those ACCEPTANCE blocks should verify `docs/` (actual repo documentation)
   - The contract compiler generates the blocks, `docs_as_tests` runs them

4. **Generate ACCEPTANCE blocks** in `spec/objective_contract.md` that verify `docs/`:
   - Blocks go in `spec/` (orchestrator metadata)
   - Blocks verify `docs/` (actual repo documentation)
   - Clear separation: contract location vs. what gets verified

5. **Consider structural separation**:
   - `spec/` could be outside the repo (orchestrator sandbox)
   - `docs/` stays in the repo (actual documentation)
   - This makes the distinction clearer

This aligns with ASI.md's principle: **"Contract compiler (turn goals into verifiers + constraints)"**

**Key Insight**: The contract (in `spec/`) verifies the actual repo (including `docs/`). The contract compiler should generate ACCEPTANCE blocks that check `docs/`, even though the blocks themselves live in `spec/`.
