# Documentation vs Spec Distinction

## Critical Architectural Distinction

Code-assist maintains a clear separation between three types of documentation:

### 1. `spec/` - Orchestrator/Task Metadata (Sandbox)

**Location**: `spec/` directory in worktree  
**Purpose**: Task-specific orchestrator metadata  
**Examples**:
- `spec/objective_contract.md` - Contract for THIS task
- `spec/orchestrator_improvements.md` - Contracts about orchestrator
- `spec/cli_reference.md` - Contracts about CLI
- `spec/code_assist_nodes/<node_id>.md` - Node-specific contracts

**Characteristics**:
- Task-specific, orchestrator-generated
- Contains ACCEPTANCE/INVARIANT blocks for verification
- Used by `docs_as_tests` gate to extract executable tests
- NOT the actual repository documentation
- Could potentially live outside the repo (orchestrator sandbox)

### 2. `docs/` - Repository Documentation (User-Facing)

**Location**: `docs/` directory in repository  
**Purpose**: Actual repository documentation for users  
**Examples**:
- `docs/reference/CLI.md` - User-facing CLI documentation
- `docs/reference/AGENTS.md` - Agent documentation
- `docs/architecture/` - Architecture documentation
- `docs/development/` - Development guides

**Characteristics**:
- Part of the actual repository (git-tracked)
- User-facing documentation
- What "ensure docs are updated" should verify
- Separate from orchestrator metadata

### 3. `.code_assist/orchestrator_docs/` - Orchestrator-Generated Docs (Internal)

**Location**: `.code_assist/orchestrator_docs/` (not git-tracked)  
**Purpose**: Orchestrator-internal generated documentation  
**Characteristics**:
- AI-produced, orchestrator-generated
- Not git-tracked
- Internal to code-assist
- Separate from both `spec/` and `docs/`

## How They're Used

### Contract Compiler
- Generates `spec/objective_contract.md` (orchestrator metadata)
- Should generate ACCEPTANCE blocks that verify `docs/` (repository docs)
- The blocks live in `spec/`, but they verify `docs/`

### `docs_as_tests` Gate
- Checks `spec/` directories for ACCEPTANCE/INVARIANT blocks
- Extracts executable tests from those blocks
- The blocks in `spec/` should verify `docs/` (repository docs)

### Domain Knowledge
- Includes both `docs/` (repository docs) and `spec/` (orchestrator metadata)
- Both are used for context, but serve different purposes

### Action Space Derivation
- For "docs" tasks: allows modifying `docs/` (repository docs)
- Does NOT allow modifying `spec/` (orchestrator metadata)
- Clear separation: tasks modify repo docs, not orchestrator specs

## Key Principle

**The contract (in `spec/`) verifies the actual repo (including `docs/`).**

- `spec/` = Where contracts/verification live (orchestrator metadata)
- `docs/` = What gets verified (repository documentation)
- The contract compiler should generate ACCEPTANCE blocks in `spec/` that verify `docs/`

## Example: "ensure docs are updated"

**What should happen:**
1. Contract compiler generates `spec/objective_contract.md` (orchestrator metadata)
2. It includes ACCEPTANCE blocks that verify `docs/` files (repository docs)
3. `docs_as_tests` gate extracts those blocks from `spec/`
4. The extracted tests verify `docs/` (actual repository documentation)

**Current gap:**
- Contract compiler only generates stub contracts
- Doesn't generate ACCEPTANCE blocks that verify `docs/`
- `docs_as_tests` correctly checks `spec/`, but finds no meaningful blocks
- Result: task passes without actually verifying repository docs
