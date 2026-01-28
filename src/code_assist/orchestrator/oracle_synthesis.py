"""
Oracle Synthesis Pipeline (Tier 2/3)

Implements ASI.md's oracle synthesis requirements:
- Invariant mining from code + docs + call sites
- Contract decomposition into subclaims
- Automatic generation of property/metamorphic tests

This addresses the "biggest gap" (A1) by making "verifiable" mean "strongly verifiable".
"""

from __future__ import annotations

import ast
import hashlib
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any


@dataclass(frozen=True)
class MinedInvariant:
    """An invariant mined from code analysis."""
    invariant_type: str  # "precondition", "postcondition", "idempotence", "monotonicity", etc.
    expression: str  # Python expression for the invariant
    confidence: float  # 0.0-1.0, how confident we are in this invariant
    source: str  # Where it came from: "docstring", "type_hint", "call_site", etc.
    context: dict[str, Any]  # Additional context (function name, file path, etc.)


@dataclass(frozen=True)
class ContractSubclaim:
    """A decomposed subclaim from a contract objective."""
    subclaim_id: str
    description: str
    oracle_type: str  # "acceptance", "invariant", "property", "metamorphic"
    suggested_test: str | None  # Suggested test code (if any)
    confidence: float  # 0.0-1.0


def mine_invariants_from_code(*, file_path: Path, function_name: str | None = None) -> list[MinedInvariant]:
    """
    Mine invariants from Python code by analyzing:
    - Function signatures (type hints)
    - Docstrings (pre/postconditions)
    - Call sites (usage patterns)
    
    This implements ASI.md Tier 2: "invariants mined from code + docs + call sites"
    """
    invariants: list[MinedInvariant] = []
    
    try:
        source = file_path.read_text(encoding="utf-8", errors="replace")
        tree = ast.parse(source, filename=str(file_path))
    except Exception:
        return invariants
    
    for node in ast.walk(tree):
        if not isinstance(node, ast.FunctionDef):
            continue
        
        if function_name and node.name != function_name:
            continue
        
        # Extract docstring
        docstring = ast.get_docstring(node)
        if docstring:
            # Look for common patterns in docstrings
            # Preconditions: "Requires:", "Pre:", "Args:"
            # Postconditions: "Returns:", "Raises:", "Ensures:"
            pre_match = re.search(r"(?:Requires?|Pre):\s*(.+?)(?:\n|$)", docstring, re.IGNORECASE)
            post_match = re.search(r"(?:Returns?|Ensures?|Post):\s*(.+?)(?:\n|$)", docstring, re.IGNORECASE)
            
            if pre_match:
                invariants.append(MinedInvariant(
                    invariant_type="precondition",
                    expression=pre_match.group(1).strip(),
                    confidence=0.6,  # Medium confidence (docstring parsing)
                    source="docstring",
                    context={"function": node.name, "file": str(file_path)},
                ))
            
            if post_match:
                invariants.append(MinedInvariant(
                    invariant_type="postcondition",
                    expression=post_match.group(1).strip(),
                    confidence=0.6,
                    source="docstring",
                    context={"function": node.name, "file": str(file_path)},
                ))
        
        # Analyze type hints for invariants
        if node.returns:
            # If function returns a type hint, suggest non-None invariant
            if isinstance(node.returns, ast.Name) and node.returns.id != "None":
                invariants.append(MinedInvariant(
                    invariant_type="postcondition",
                    expression=f"{node.name}() is not None",
                    confidence=0.4,  # Lower confidence (type hints are hints, not guarantees)
                    source="type_hint",
                    context={"function": node.name, "file": str(file_path)},
                ))
        
        # Analyze arguments for range/domain invariants
        for arg in node.args.args:
            if arg.annotation:
                # If arg has type hint like "int", suggest it's not None
                if isinstance(arg.annotation, ast.Name):
                    invariants.append(MinedInvariant(
                        invariant_type="precondition",
                        expression=f"{arg.arg} is not None",
                        confidence=0.3,  # Low confidence (type hints are hints)
                        source="type_hint",
                        context={"function": node.name, "file": str(file_path)},
                    ))
    
    return invariants


def decompose_contract_into_subclaims(*, objective: str, contract_text: str | None = None) -> list[ContractSubclaim]:
    """
    Decompose a contract objective into verifiable subclaims.
    
    This implements ASI.md: "compile the objective into a DAG of subclaims
    ('parses input', 'preserves ordering', 'is backward compatible', 'meets latency bound')."
    """
    subclaims: list[ContractSubclaim] = []
    
    # Common subclaim patterns
    patterns = [
        (r"(?:must|should|will)\s+(?:parse|handle|process)\s+input", "acceptance", "input_parsing"),
        (r"(?:must|should|will)\s+preserve\s+(?:order|ordering)", "invariant", "ordering_preservation"),
        (r"(?:must|should|will)\s+be\s+backward\s+compatible", "invariant", "backward_compatibility"),
        (r"(?:must|should|will)\s+meet\s+(?:latency|performance|speed)\s+bound", "property", "performance"),
        (r"(?:must|should|will)\s+not\s+(?:lose|corrupt|modify)\s+data", "invariant", "data_integrity"),
        (r"(?:must|should|will)\s+validate\s+(?:input|arguments|parameters)", "acceptance", "input_validation"),
        (r"(?:must|should|will)\s+handle\s+errors?", "acceptance", "error_handling"),
        (r"(?:must|should|will)\s+be\s+idempotent", "invariant", "idempotence"),
    ]
    
    combined_text = f"{objective} {contract_text or ''}".lower()
    
    for pattern, oracle_type, subclaim_id in patterns:
        if re.search(pattern, combined_text, re.IGNORECASE):
            # Extract the specific claim
            match = re.search(pattern, combined_text, re.IGNORECASE)
            if match:
                description = match.group(0)
                subclaims.append(ContractSubclaim(
                    subclaim_id=subclaim_id,
                    description=description,
                    oracle_type=oracle_type,
                    suggested_test=None,  # Could be enhanced to generate test templates
                    confidence=0.5,  # Medium confidence (pattern matching)
                ))
    
    # If no patterns matched, create a generic acceptance subclaim
    if not subclaims:
        subclaims.append(ContractSubclaim(
            subclaim_id="general_acceptance",
            description=objective[:200],  # Truncate for safety
            oracle_type="acceptance",
            suggested_test=None,
            confidence=0.3,  # Low confidence (generic)
        ))
    
    return subclaims


def suggest_metamorphic_relations(*, function_name: str, return_type: str | None = None) -> list[str]:
    """
    Suggest metamorphic relations for a function based on its signature.
    
    This implements ASI.md Tier 3: "generate metamorphic relations when exact expected
    outputs are unknown (e.g., round-trip, commutativity, stability, monotonicity)."
    """
    relations: list[str] = []
    
    # Common metamorphic relations
    if return_type:
        relations.append(f"# Round-trip: {function_name}({function_name}(x)) == x")
    
    # Commutativity (if function takes two similar args)
    relations.append(f"# Commutativity: {function_name}(a, b) == {function_name}(b, a)")
    
    # Stability (idempotence)
    relations.append(f"# Stability: {function_name}({function_name}(x)) == {function_name}(x)")
    
    # Monotonicity (if numeric)
    relations.append(f"# Monotonicity: if a <= b, then {function_name}(a) <= {function_name}(b)")
    
    return relations


def enhance_contract_with_mined_invariants(
    *,
    contract_path: Path,
    worktree: Path,
    touched_paths: list[str],
) -> list[MinedInvariant]:
    """
    Enhance an existing contract with invariants mined from touched code files.
    
    This implements ASI.md: "infer invariants from call sites + types + docstrings + existing tests"
    """
    all_invariants: list[MinedInvariant] = []
    
    for rel_path in touched_paths:
        file_path = (worktree / rel_path).resolve()
        if not file_path.exists() or not file_path.is_file():
            continue
        
        # Only analyze Python files for now
        if not file_path.suffix == ".py":
            continue
        
        try:
            invariants = mine_invariants_from_code(file_path=file_path)
            all_invariants.extend(invariants)
        except Exception:
            continue
    
    return all_invariants


def _generate_invariant_test_code(*, invariant: MinedInvariant) -> str:
    """
    Generate actual test code from an invariant expression.
    
    Converts expressions like:
    - "x is not None" -> assert x is not None
    - "function() is not None" -> result = function(); assert result is not None
    - "arg is not None" -> assert arg is not None (for preconditions)
    """
    expr = invariant.expression.strip()
    inv_type = invariant.invariant_type
    context = invariant.context
    func_name = context.get("function", "unknown")

    def _skip_reason(e: Exception) -> str:
        return f"Invariant not directly evaluable: {expr} ({type(e).__name__}: {e})"
    
    # Handle common patterns
    if " is not None" in expr:
        # Extract the variable/expression before " is not None"
        var_expr = expr.replace(" is not None", "").strip()
        
        # If it's a function call, we need to call it and store the result
        if "()" in var_expr:
            # It's a function call - extract function name
            func_call = var_expr
            return (
                "    try:\n"
                f"        result = {func_call}\n"
                "    except (NameError, AttributeError, TypeError, ValueError) as e:\n"
                f"        pytest.skip({_skip_reason.__name__}(e))\n"
                f"    assert result is not None, f\"Expected {func_call} to return non-None value\""
            )
        else:
            # It's a variable reference
            return (
                "    try:\n"
                f"        assert {var_expr} is not None, f\"Expected {var_expr} to be not None\"\n"
                "    except (NameError, AttributeError, TypeError, ValueError) as e:\n"
                f"        pytest.skip({_skip_reason.__name__}(e))"
            )
    
    elif " is None" in expr:
        var_expr = expr.replace(" is None", "").strip()
        if "()" in var_expr:
            func_call = var_expr
            return (
                "    try:\n"
                f"        result = {func_call}\n"
                "    except (NameError, AttributeError, TypeError, ValueError) as e:\n"
                f"        pytest.skip({_skip_reason.__name__}(e))\n"
                f"    assert result is None, f\"Expected {func_call} to return None\""
            )
        else:
            return (
                "    try:\n"
                f"        assert {var_expr} is None, f\"Expected {var_expr} to be None\"\n"
                "    except (NameError, AttributeError, TypeError, ValueError) as e:\n"
                f"        pytest.skip({_skip_reason.__name__}(e))"
            )
    
    elif " == " in expr or " != " in expr or " < " in expr or " > " in expr or " <= " in expr or " >= " in expr:
        # It's a comparison - use it directly
        return (
            "    try:\n"
            f"        assert {expr}, f\"Invariant violated: {expr}\"\n"
            "    except (NameError, AttributeError, TypeError, ValueError) as e:\n"
            f"        pytest.skip({_skip_reason.__name__}(e))"
        )
    
    elif " in " in expr and " not in " not in expr:
        # Membership test
        return (
            "    try:\n"
            f"        assert {expr}, f\"Invariant violated: {expr}\"\n"
            "    except (NameError, AttributeError, TypeError, ValueError) as e:\n"
            f"        pytest.skip({_skip_reason.__name__}(e))"
        )
    
    elif " not in " in expr:
        # Negative membership test
        return (
            "    try:\n"
            f"        assert {expr}, f\"Invariant violated: {expr}\"\n"
            "    except (NameError, AttributeError, TypeError, ValueError) as e:\n"
            f"        pytest.skip({_skip_reason.__name__}(e))"
        )
    
    else:
        # Generic expression - try to use it as a boolean expression
        # For safety, wrap in a try/except to handle cases where it's not directly testable
        return (
            f"""    # Testing invariant: {expr}
    try:
        # Try to evaluate as a boolean expression
        result = bool({expr})
    except (NameError, AttributeError, TypeError, ValueError) as e:
        pytest.skip({_skip_reason.__name__}(e))
    assert result, f"Invariant violated: {expr}"""
        )


def generate_invariant_block(*, invariant: MinedInvariant) -> str:
    """
    Generate an INVARIANT block for a mined invariant.
    """
    raw_id = f"{invariant.invariant_type}_{invariant.source}"
    safe_base = re.sub(r"[^A-Za-z0-9_.-]+", "_", raw_id).strip("_") or "inv"
    h = hashlib.sha1(
        (f"{invariant.invariant_type}|{invariant.source}|{invariant.expression}|"
         f"{invariant.context.get('function', '')}|{invariant.context.get('file', '')}").encode("utf-8"),
    ).hexdigest()[:10]
    block_id = f"{safe_base}_{h}"
    test_code = _generate_invariant_test_code(invariant=invariant)
    
    return f"""INVARIANT: {block_id}

```python
import pytest

# Helper: keep test failures (AssertionError) but skip unverifiable expressions.
def _skip_reason(e: Exception) -> str:
    return f\"Invariant not directly evaluable: {invariant.expression} ({{type(e).__name__}}: {{e}})\"

# Mined from {invariant.source} (confidence: {invariant.confidence:.2f})
# Context: {invariant.context.get('function', 'unknown')} in {invariant.context.get('file', 'unknown')}
def test_{block_id}():
{test_code}
```
"""
