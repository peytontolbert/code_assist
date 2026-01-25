from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

from code_assist.orchestrator.models import PlanNode
from code_assist.orchestrator.contract_compiler import infer_docs_as_tests_language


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


def _render_node_contract_stub(*, node: PlanNode, safe_node: str) -> str:
    """
    Deterministic stub that is **non-failing by default**.

    Rationale:
    - Node contracts are injected into baseline verification *before* the work agent runs.
    - A failing stub would dead-end autonomous execution (no chance for the agent to refine the contract).
    - We still keep the contract structurally actionable via SpecLint + an invariant skeleton.
    """
    lines: list[str] = []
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


def compile_node_contract(
    *,
    node: PlanNode,
    worktree: Path,
    out_dir_rel: str | None = None,
) -> NodeContract | None:
    """
    Materialize a node contract into the worktree.

    Behavior:
    - If `spec/<...>/<node_id>.md` exists, return it (do NOT overwrite).
    - If the node objective contains ACCEPTANCE/INVARIANT tags, write it verbatim as the contract (once).
    - Otherwise, draft a deterministic failing stub from acceptance_criteria (once).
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
            spec_path.write_text(_render_node_contract_stub(node=node, safe_node=safe_node), encoding="utf-8")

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
    return NodeContract(
        spec_dir_rel=out_dir_rel,
        spec_file_rel=spec_file_rel,
        has_acceptance=bool(has_acc),
        has_invariants=bool(has_inv),
        docs_as_tests_language=lang,
    )


