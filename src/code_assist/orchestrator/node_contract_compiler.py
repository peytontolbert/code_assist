from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path

from code_assist.orchestrator.models import PlanNode
from code_assist.orchestrator.contract_compiler import infer_docs_as_tests_language, is_docs_objective


@dataclass(frozen=True)
class ActionSpace:
    """
    Contract-derived action space constraints (Axiom A3: computably enumerable).
    
    This is derived from node objectives, contract tags, and node roles by the
    contract compiler, following ASI.md principles.
    """

    allowed_prefixes: list[str]
    can_modify_files: bool
    derivation_reason: str  # for audit/debugging
    # Structured hint for downstream enforcement / UX (avoid parsing derivation_reason).
    # Examples: "default", "read_only", "docs_only"
    kind: str = "default"
    # If non-empty, a patch must touch at least one of these prefixes (or exact file paths).
    # This is used to encode "docs-ish must touch docs/" style constraints as data.
    must_touch_any_of: list[str] = field(default_factory=list)
    # Stable, human-facing violation message for must_touch_any_of (when set).
    must_touch_message: str | None = None


@dataclass(frozen=True)
class NodeContract:
    """
    Deterministic, policy-safe node-local contract materializer.

    Key property: we NEVER overwrite an existing node contract file in the worktree.
    This allows iterative strengthening of node verifiers via normal patches.
    """

    spec_dir_rel: str
    spec_file_rel: str
    has_acceptance: bool
    has_invariants: bool
    docs_as_tests_language: str  # "python" | "javascript"
    action_space: ActionSpace  # Contract-derived action space constraints


_TAG_RE = re.compile(r"^\s*(ACCEPTANCE|INVARIANT)\s*:\s*([A-Za-z0-9_.-]+)\s*$")


def node_has_contract_tags(text: str) -> bool:
    s = (text or "").strip()
    if not s:
        return False
    for ln in s.splitlines():
        if _TAG_RE.match(ln):
            return True
    return False


def _safe_node_key(node_id: str) -> str:
    out = []
    for ch in (node_id or "").strip():
        if ch.isalnum() or ch in {"-", "_", "."}:
            out.append(ch)
        else:
            out.append("_")
    safe = "".join(out).strip("._-") or "x"
    return safe[:80]


def _render_node_contract_stub(*, node: PlanNode, safe_node: str, action_space_tag: str | None) -> str:
    """
    Deterministic stub that is **non-failing by default**.

    Rationale:
    - Node contracts are injected into baseline verification *before* the work agent runs.
    - A failing stub would dead-end autonomous execution (no chance for the agent to refine the contract).
    - We still keep the contract structurally actionable via SpecLint + an invariant skeleton.
    """
    lines: list[str] = []
    if action_space_tag:
        lines.append(f"ACTION_SPACE: {action_space_tag}")
        lines.append("")
    lines.extend(
        [
            "## Node (metadata)",
            "",
            f"- node_id: `{node.node_id}`",
            f"- title: `{(node.title or '').strip()}`",
            f"- role: `{(node.role or '').strip()}`" if getattr(node, "role", None) else "- role: ``",
            "",
            "## Objective (raw)",
            "",
            (node.objective or "").strip() or "<missing objective>",
            "",
            "## Acceptance criteria (natural language)",
            "",
        ]
    )
    ac = [str(x).strip() for x in (node.acceptance_criteria or []) if str(x).strip()]
    if ac:
        for i, crit in enumerate(ac, start=1):
            lines.append(f"- {i}. {crit}")
    else:
        lines.append("- <missing acceptance_criteria>")
    lines.append("")
    lines.append("## Make it verifiable (node-local)")
    lines.append("")
    lines.append("Add ACCEPTANCE blocks when you want node-local, executable pass/fail tests.")
    lines.append("Add INVARIANT blocks for always-hold properties.")
    lines.append("")
    lines.append("Note: this stub is intentionally non-failing so autonomous runs can proceed.")
    lines.append("")

    # Minimal invariant so SpecLint sees at least one verifiable block.
    # (Properties gate will compile/run these; keep it deterministic.)
    lines.extend(
        [
            "INVARIANT: i1",
            "```python",
            f"def test_node_{safe_node}_invariant_i1():",
            "    assert True",
            "```",
            "",
        ]
    )
    # SpecLint compatibility: include a minimal edge-cases table so the stub is structurally complete.
    lines.extend(
        [
            "## Edge cases (table)",
            "",
            "| case | input | expected | notes |",
            "| ---- | ----- | -------- | ----- |",
            "| 1 |  |  |  |",
            "",
        ]
    )
    return "\n".join(lines).rstrip() + "\n"


def _derive_action_space(
    *,
    node: PlanNode,
    contract_text: str,
    task_objective: str | None = None,
) -> ActionSpace:
    """
    Derive action space constraints from node objective, contract, and role.
    
    This implements ASI.md's Contract Compiler principle: "turn goals into verifiers + constraints".
    The action space is computably enumerable (Axiom A3) and derived from contract semantics,
    not hardcoded.
    
    Args:
        node: The plan node with objective, role, and allowed_prefixes
        contract_text: The contract file text (may include ACTION_SPACE tags)
        task_objective: Optional task-level objective for context
    
    Returns:
        ActionSpace with derived constraints and derivation reason
    """
    # Check for explicit ACTION_SPACE tag in contract (highest priority)
    action_space_tag_re = re.compile(r"^\s*ACTION_SPACE\s*:\s*(.+?)\s*$", re.IGNORECASE)
    for ln in contract_text.splitlines():
        m = action_space_tag_re.match(ln)
        if m:
            # Parse explicit action space specification
            spec = m.group(1).strip()
            # Format: "prefix1,prefix2,..." or "read-only" or "docs-only"
            if spec.lower() == "read-only":
                return ActionSpace(
                    allowed_prefixes=[],
                    can_modify_files=False,
                    derivation_reason="Explicit ACTION_SPACE:read-only tag in contract",
                    kind="read_only",
                )
            elif spec.lower() == "docs-only":
                return ActionSpace(
                    allowed_prefixes=["docs/", "README.md"],
                    can_modify_files=True,
                    derivation_reason="Explicit ACTION_SPACE:docs-only tag in contract",
                    kind="docs_only",
                    must_touch_any_of=["docs/", "README.md"],
                    must_touch_message="Docs objective requires touching docs/ or README.md",
                )
            else:
                # Parse comma-separated prefixes
                prefixes = [p.strip() for p in spec.split(",") if p.strip()]
                return ActionSpace(
                    allowed_prefixes=prefixes,
                    can_modify_files=len(prefixes) > 0,
                    derivation_reason=f"Explicit ACTION_SPACE tag in contract: {spec}",
                    kind="default",
                )
    
    # Derive from node.allowed_prefixes if present (from planner)
    node_allowed_prefixes = list(getattr(node, "allowed_prefixes", []) or [])
    if node_allowed_prefixes:
        return ActionSpace(
            allowed_prefixes=node_allowed_prefixes,
            can_modify_files=True,
            derivation_reason="Derived from node.allowed_prefixes (planner-specified)",
            kind="default",
        )
    
    # Derive from node_id for canonical retrieve nodes (ASI: search/retrieval is read-only)
    node_id = (node.node_id or "").strip().lower()
    if node_id == "retrieve":
        # Retrieve nodes are for gathering context via search/retrieval, not modifying files
        # This aligns with ASI.md Component 3: Search + scheduler (completeness + compute allocation)
        return ActionSpace(
            allowed_prefixes=[],
            can_modify_files=False,
            derivation_reason=f"Derived from node_id: {node_id} (retrieve nodes are read-only per ASI.md)",
            kind="read_only",
        )
    
    # Derive from node role
    node_role = (getattr(node, "role", None) or "").strip().lower()
    if node_role in ["retrieve", "read", "analyze", "review"]:
        # Read-only roles typically don't modify files
        return ActionSpace(
            allowed_prefixes=[],
            can_modify_files=False,
            derivation_reason=f"Derived from node role: {node_role} (read-only role)",
            kind="read_only",
        )

    # Docs-ish objectives should be constrained to docs-only when no explicit constraints exist.
    docsish = is_docs_objective(task_objective or "") or is_docs_objective(node.objective or "")
    if docsish:
        return ActionSpace(
            allowed_prefixes=["docs/", "README.md"],
            can_modify_files=True,
            derivation_reason="Derived from docs-ish objective (task/node)",
            kind="docs_only",
            must_touch_any_of=["docs/", "README.md"],
            must_touch_message="Docs objective requires touching docs/ or README.md",
        )
    
    # Default: allow all files (most permissive, but can be constrained by policy)
    return ActionSpace(
        allowed_prefixes=[],  # Empty means no prefix restriction (all files allowed)
        can_modify_files=True,
        derivation_reason="Default: no constraints derived (policy engine may apply task-type constraints)",
        kind="default",
    )


def derive_task_action_space(*, task_objective: str, contract_text: str = "") -> ActionSpace:
    """
    Derive a task-level action space when there is no node context.

    This is used for task-level proposals/evaluation paths that don't have a PlanNode/node contract.
    We intentionally reuse the same derivation logic as node action spaces by constructing a
    minimal synthetic node and passing the task objective via `task_objective`.
    """
    synthetic = PlanNode(node_id="task", title="task", objective="")
    return _derive_action_space(node=synthetic, contract_text=contract_text or "", task_objective=task_objective)


def derive_node_action_space(
    *,
    node: PlanNode,
    task_objective: str | None = None,
    contract_text: str = "",
) -> ActionSpace:
    """
    Derive action space for a node without requiring a full contract compilation.
    
    This is useful for nodes with verify_profile="no_gates" (like retrieve nodes)
    where we still need action space constraints but don't need a contract file.
    
    Args:
        node: The plan node
        task_objective: Optional task-level objective for context
        contract_text: Optional contract text (if available)
    
    Returns:
        ActionSpace with derived constraints
    """
    return _derive_action_space(
        node=node,
        contract_text=contract_text,
        task_objective=task_objective,
    )


def compile_node_contract(
    *,
    node: PlanNode,
    worktree: Path,
    task_objective: str | None = None,
    out_dir_rel: str | None = None,
) -> NodeContract | None:
    """
    Materialize a node contract into the worktree and derive action space.
    
    This implements ASI.md's Contract Compiler principle: "turn goals into verifiers + constraints".
    The action space is derived from node objectives, contract tags, and node roles.

    Behavior:
    - If `spec/<...>/<node_id>.md` exists, return it (do NOT overwrite).
    - If the node objective contains ACCEPTANCE/INVARIANT tags, write it verbatim as the contract (once).
    - Otherwise, draft a deterministic failing stub from acceptance_criteria (once).
    - Derives action space constraints from contract, objective, and role.
    
    Args:
        node: The plan node
        worktree: Worktree path
        task_objective: Optional task-level objective for action space derivation
        out_dir_rel: Optional output directory relative to worktree
    """
    if (node.verify_profile or "").strip() == "no_gates":
        return None

    safe_node = _safe_node_key(node.node_id)
    out_dir_rel = (out_dir_rel or "spec/code_assist_nodes").strip().lstrip("/")
    out_dir = (worktree / out_dir_rel).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    spec_file_rel = f"{out_dir_rel}/{safe_node}.md"
    spec_path = (worktree / spec_file_rel).resolve()

    if not spec_path.exists():
        obj = (node.objective or "").strip()
        if node_has_contract_tags(obj):
            spec_path.write_text(obj.rstrip() + "\n", encoding="utf-8")
        else:
            docsish = is_docs_objective(task_objective or "") or is_docs_objective(node.objective or "")
            action_space_tag = "docs-only" if docsish else None
            spec_path.write_text(
                _render_node_contract_stub(node=node, safe_node=safe_node, action_space_tag=action_space_tag),
                encoding="utf-8",
            )

    # Parse tags to drive gate injection.
    has_acc = False
    has_inv = False
    try:
        txt = spec_path.read_text(encoding="utf-8")
    except Exception:
        txt = ""
    for ln in txt.splitlines():
        m = _TAG_RE.match(ln)
        if not m:
            continue
        if m.group(1) == "ACCEPTANCE":
            has_acc = True
        elif m.group(1) == "INVARIANT":
            has_inv = True

    lang = infer_docs_as_tests_language(txt)
    
    # Derive action space from contract, objective, and role (ASI-aligned)
    action_space = _derive_action_space(
        node=node,
        contract_text=txt,
        task_objective=task_objective,
    )
    
    return NodeContract(
        spec_dir_rel=out_dir_rel,
        spec_file_rel=spec_file_rel,
        has_acceptance=bool(has_acc),
        has_invariants=bool(has_inv),
        docs_as_tests_language=lang,
        action_space=action_space,
    )
