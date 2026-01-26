from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

from code_assist.orchestrator.oracle_synthesis import (
    decompose_contract_into_subclaims,
    enhance_contract_with_mined_invariants,
    generate_invariant_block,
    MinedInvariant,
)


@dataclass(frozen=True)
class ObjectiveContract:
    """
    A small, deterministic "contract compiler" for tasks:

    - If the task objective text contains tagged blocks (ACCEPTANCE:/INVARIANT:),
      we treat the objective itself as the source of truth for verifiable gates.
    - We materialize the objective into a markdown spec file in `spec/` (orchestrator metadata),
      then point oracle gates (docs_as_tests / properties / spec_lint) at it.
    - Note: `spec/` = orchestrator/task metadata, separate from `docs/` = repository documentation.

    This is intentionally conservative: if there are no explicit tags in the objective,
    we do not invent a contract.
    """

    spec_dir_rel: str
    spec_file_rel: str
    has_acceptance: bool
    has_invariants: bool
    docs_as_tests_language: str  # "python" | "javascript"


_TAG_RE = re.compile(r"^\s*(ACCEPTANCE|INVARIANT)\s*:\s*([A-Za-z0-9_.-]+)\s*$")


def objective_has_contract_tags(objective: str) -> bool:
    obj = (objective or "").strip()
    if not obj:
        return False
    for ln in obj.splitlines():
        if _TAG_RE.match(ln):
            return True
    return False


def infer_docs_as_tests_language(objective: str) -> str:
    """
    Infer docs-as-tests language based on fenced blocks in the objective.
    Deterministic heuristic:
    - If any ```javascript or ```js appears, prefer javascript.
    - Else default python.
    """
    low = (objective or "").lower()
    if "```javascript" in low or "```js" in low:
        return "javascript"
    return "python"


def compile_objective_contract(
    *,
    objective: str,
    worktree: Path,
    out_dir_rel: str | None = None,
    touched_paths: list[str] | None = None,
    enable_oracle_synthesis: bool = True,
) -> ObjectiveContract | None:
    """
    Materialize a contract from an objective into the worktree.
    
    Implements ASI.md oracle synthesis (Tier 2/3):
    - Decomposes objective into subclaims
    - Mines invariants from touched code files
    - Enhances contract with suggested invariants
    
    Returns None if the objective contains no explicit ACCEPTANCE/INVARIANT tags
    and oracle synthesis is disabled or finds nothing.
    """
    obj = (objective or "").strip()
    if not obj:
        return None
    
    # IMPORTANT: contracts must live in a policy-allowed, human-editable location.
    # `.code_assist/` is always forbidden by policy, so storing contracts there prevents the system
    # (and humans) from iterating contracts via normal patches.
    out_dir_rel = (out_dir_rel or "spec").strip().lstrip("/")
    out_dir = (worktree / out_dir_rel).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    spec_file_rel = f"{out_dir_rel}/objective_contract.md"
    spec_path = (worktree / spec_file_rel).resolve()
    
    # Check if contract already exists (write-once behavior for core content)
    contract_text = obj
    if spec_path.exists():
        # Contract exists, read it but allow incremental enhancement with oracle synthesis
        contract_text = spec_path.read_text(encoding="utf-8")
        # Check if we should enhance existing contract with new invariants
        should_enhance = enable_oracle_synthesis and touched_paths and "# Mined Invariants" not in contract_text
    else:
        should_enhance = enable_oracle_synthesis
        contract_text = obj
    
    # Enhance with oracle synthesis if enabled (new contracts or existing contracts without mined invariants)
    if should_enhance:
        # Decompose objective into subclaims (ASI.md: contract decomposition)
        subclaims = decompose_contract_into_subclaims(objective=obj, contract_text=contract_text if spec_path.exists() else None)
        
        # Mine invariants from touched code files (ASI.md: invariant mining)
        mined_invariants: list[MinedInvariant] = []
        if touched_paths:
            mined_invariants = enhance_contract_with_mined_invariants(
                contract_path=spec_path,
                worktree=worktree,
                touched_paths=touched_paths,
            )
        
        # Enhance contract with mined invariants (only high-confidence ones)
        if mined_invariants:
            high_confidence = [inv for inv in mined_invariants if inv.confidence >= 0.5]
            if high_confidence:
                contract_text += "\n\n## Mined Invariants (Oracle Synthesis)\n\n"
                contract_text += "# The following invariants were automatically mined from code analysis.\n"
                contract_text += "# Review and refine them as needed.\n\n"
                for inv in high_confidence[:5]:  # Limit to top 5
                    contract_text += generate_invariant_block(invariant=inv) + "\n"
        
        # Add subclaims as comments (for future enhancement)
        if subclaims:
            contract_text += "\n## Contract Subclaims (Decomposed)\n\n"
            for claim in subclaims:
                contract_text += f"- **{claim.subclaim_id}**: {claim.description} (oracle: {claim.oracle_type}, confidence: {claim.confidence:.2f})\n"
            contract_text += "\n"
    
    # Store the enhanced contract (write-once for core content, but allow oracle synthesis enhancements)
    # Ensure final newline for stable diffs/logging.
    if not spec_path.exists() or should_enhance:
        spec_path.write_text(contract_text.rstrip() + "\n", encoding="utf-8")

    # Parse tags from the final contract text (may include oracle synthesis enhancements)
    has_acc = False
    has_inv = False
    final_contract_text = contract_text if spec_path.exists() and not should_enhance else contract_text
    for ln in final_contract_text.splitlines():
        m = _TAG_RE.match(ln)
        if not m:
            continue
        if m.group(1) == "ACCEPTANCE":
            has_acc = True
        elif m.group(1) == "INVARIANT":
            has_inv = True

    # CRITICAL: Only return a contract object if there are actual ACCEPTANCE/INVARIANT blocks.
    # If oracle synthesis only found subclaims but no verifiable blocks, return None to avoid
    # injecting gates that will fail spec_lint.
    if not has_acc and not has_inv:
        # If we wrote a file with only subclaims (no blocks), remove it to avoid confusion.
        # The draft contract path in _maybe_compile_objective_contract will create a proper stub.
        if spec_path.exists() and not objective_has_contract_tags(obj):
            try:
                spec_path.unlink()
            except Exception:
                pass
        return None

    lang = infer_docs_as_tests_language(final_contract_text)
    return ObjectiveContract(
        spec_dir_rel=out_dir_rel,
        spec_file_rel=spec_file_rel,
        has_acceptance=bool(has_acc),
        has_invariants=bool(has_inv),
        docs_as_tests_language=lang,
    )


def render_contract_stub(*, objective: str) -> str:
    """
    Deterministic stub users can fill in to make a vague objective verifiable.
    This is intentionally generic and repo-agnostic.
    """
    obj = (objective or "").strip()
    if not obj:
        obj = "<describe your goal here>"
    return "\n".join(
        [
            "## Objective (raw)",
            obj,
            "",
            "## Make it verifiable",
            "",
            "Add ACCEPTANCE blocks when you want executable, task-specific pass/fail tests.",
            "Add INVARIANT blocks when you want properties to always hold.",
            "",
            "Note: this stub is intentionally **non-failing** so it doesn't dead-end autonomous runs.",
            "If you want strict enforcement, add real ACCEPTANCE/INVARIANT assertions.",
            "",
            "INVARIANT: i1",
            "```python",
            "# Write measurable invariants here (assert/expect).",
            "# Keep this lightweight and deterministic. Replace this with a real invariant when possible.",
            "def test_invariant_i1():",
            "    assert True",
            "```",
            "",
            "## Edge cases (table)",
            "",
            "| case | input | expected | notes |",
            "| ---- | ----- | -------- | ----- |",
            "| 1 |  |  |  |",
            "",
        ]
    ).rstrip() + "\n"


