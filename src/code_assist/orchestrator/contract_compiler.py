from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class ObjectiveContract:
    """
    A small, deterministic "contract compiler" for tasks:

    - If the task objective text contains tagged blocks (ACCEPTANCE:/INVARIANT:),
      we treat the objective itself as the source of truth for verifiable gates.
    - We materialize the objective into a markdown spec file in the worktree,
      then point oracle gates (docs_as_tests / properties / spec_lint) at it.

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


def compile_objective_contract(*, objective: str, worktree: Path, out_dir_rel: str | None = None) -> ObjectiveContract | None:
    """
    Materialize a contract from an objective into the worktree.

    Returns None if the objective contains no explicit ACCEPTANCE/INVARIANT tags.
    """
    obj = (objective or "").strip()
    if not obj:
        return None
    if not objective_has_contract_tags(obj):
        return None

    # IMPORTANT: contracts must live in a policy-allowed, human-editable location.
    # `.code_assist/` is always forbidden by policy, so storing contracts there prevents the system
    # (and humans) from iterating contracts via normal patches.
    out_dir_rel = (out_dir_rel or "spec").strip().lstrip("/")
    out_dir = (worktree / out_dir_rel).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    spec_file_rel = f"{out_dir_rel}/objective_contract.md"
    spec_path = (worktree / spec_file_rel).resolve()

    # Store the full objective verbatim; tagged blocks are parsed by downstream gates.
    # Ensure final newline for stable diffs/logging.
    spec_path.write_text(obj.rstrip() + "\n", encoding="utf-8")

    has_acc = False
    has_inv = False
    for ln in obj.splitlines():
        m = _TAG_RE.match(ln)
        if not m:
            continue
        if m.group(1) == "ACCEPTANCE":
            has_acc = True
        elif m.group(1) == "INVARIANT":
            has_inv = True

    lang = infer_docs_as_tests_language(obj)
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


