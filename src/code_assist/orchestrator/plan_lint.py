from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from code_assist.orchestrator.models import Task, TaskPlan


@dataclass(frozen=True)
class PlanLintResult:
    ok: bool
    errors: list[dict[str, Any]]
    warnings: list[dict[str, Any]]
    questions: list[dict[str, Any]]

    def model_dump(self) -> dict[str, Any]:
        return {
            "ok": bool(self.ok),
            "errors": list(self.errors),
            "warnings": list(self.warnings),
            "questions": list(self.questions),
        }


def _load_profile_json(*, profiles_dir: Path, name: str) -> dict[str, Any] | None:
    p = (profiles_dir / f"{name}.json").resolve()
    if not p.exists() or not p.is_file():
        return None
    try:
        obj = json.loads(p.read_text(encoding="utf-8"))
        return obj if isinstance(obj, dict) else None
    except Exception:
        return None


def lint_plan(*, task: Task, plan: TaskPlan, profiles_dir: Path, policy: dict[str, Any] | None = None) -> PlanLintResult:
    """
    Plan guardrails (best-effort). Goal: catch "thin / vague / unconstrained" plans early,
    before execution time is wasted.
    """
    errors: list[dict[str, Any]] = []
    warnings: list[dict[str, Any]] = []
    questions: list[dict[str, Any]] = []

    task_type = (task.task_type or "").strip().lower()

    def err(code: str, msg: str, *, node_id: str | None = None) -> None:
        errors.append({"code": code, "message": msg, "node_id": node_id})

    def warn(code: str, msg: str, *, node_id: str | None = None) -> None:
        warnings.append({"code": code, "message": msg, "node_id": node_id})

    def q(msg: str, *, node_id: str | None = None, blocking: bool = True) -> None:
        questions.append({"question": msg, "node_id": node_id, "blocking": bool(blocking)})

    if not plan.nodes:
        err("empty_plan", "Plan has no nodes")
        return PlanLintResult(ok=False, errors=errors, warnings=warnings, questions=questions)

    node_ids = {n.node_id for n in plan.nodes}

    # DAG integrity: all dependencies must refer to existing nodes and cannot be self-referential.
    for n in plan.nodes:
        nid = n.node_id
        for dep in (n.depends_on or []):
            if dep == nid:
                err("self_dependency", "Node depends_on itself", node_id=nid)
            elif dep not in node_ids:
                err("unknown_dependency", f"Node depends_on references unknown node {dep!r}", node_id=nid)

    # Auto-generated plan contract detection: when we know the orchestrator created the plan,
    # enforce canonical node IDs (retrieve → implement → finalize).
    canonical_ids = {"retrieve", "implement", "finalize"}
    notes_blob = "\n".join([x for x in (plan.notes or []) if isinstance(x, str)])
    is_autogen = "Default deterministic 3-node plan" in notes_blob or "code_assist:auto_plan" in notes_blob
    require_canonical = bool((policy or {}).get("require_canonical_nodes", True))
    if require_canonical and (is_autogen or any(nid in canonical_ids for nid in node_ids)):
        missing = sorted(canonical_ids - node_ids)
        if missing:
            err(
                "missing_canonical_nodes",
                f"Plan is missing canonical nodes required by the execution contract: {missing}",
            )

    max_nodes = int((policy or {}).get("max_nodes", 25))
    if len(plan.nodes) > max_nodes:
        warn("too_many_nodes", f"Plan has many nodes ({len(plan.nodes)}); consider collapsing to reduce coordination overhead")

    # Verify profiles exist and are non-empty (for non-docs tasks).
    def profile_has_gates(vp: str) -> bool | None:
        pj = _load_profile_json(profiles_dir=profiles_dir, name=vp)
        if pj is None:
            return None
        gates = pj.get("gates")
        if not isinstance(gates, list):
            return None
        return len(gates) > 0

    for n in plan.nodes:
        nid = n.node_id
        if not (n.title or "").strip():
            err("missing_title", "Node title is empty", node_id=nid)
        if not (n.objective or "").strip():
            err("missing_objective", "Node objective is empty", node_id=nid)

        # Acceptance criteria are a strong anti-drift signal.
        if not (n.acceptance_criteria or []):
            err("missing_acceptance_criteria", "Node is missing acceptance_criteria (measurable definition-of-done)", node_id=nid)
            q(f"Define acceptance criteria for node {nid!r} (what must be true to mark it done?).", node_id=nid, blocking=True)

        # Verify profile existence.
        vp = (n.verify_profile or "").strip()
        if not vp:
            err("missing_verify_profile", "Node verify_profile is empty", node_id=nid)
        else:
            has = profile_has_gates(vp)
            if has is None:
                err("unknown_verify_profile", f"Node verify_profile {vp!r} not found/invalid in profiles dir", node_id=nid)
            else:
                # no_gates is only allowed for the canonical retrieve node.
                allow_no_gates = bool((policy or {}).get("allow_no_gates_for_non_retrieve", False))
                if vp == "no_gates" and n.node_id != "retrieve" and not allow_no_gates:
                    err("no_gates_not_allowed", "no_gates is only allowed for the 'retrieve' node", node_id=nid)
                # Empty profiles are suspicious (but no_gates for retrieve is explicitly allowed).
                if has is False and not (vp == "no_gates" and n.node_id == "retrieve"):
                    warn("empty_verify_profile", f"verify_profile {vp!r} contains zero gates; plan may be under-verified", node_id=nid)

        # Budget sanity.
        if int(n.budget.max_repairs) < 0:
            err("negative_budget", f"budget.max_repairs must be >= 0 (got {n.budget.max_repairs})", node_id=nid)
        if int(n.budget.candidates_per_attempt) <= 0:
            err("invalid_candidates", f"budget.candidates_per_attempt must be >= 1 (got {n.budget.candidates_per_attempt})", node_id=nid)
        if int(n.budget.candidates_per_attempt) > 5:
            warn("high_candidates", f"budget.candidates_per_attempt is high ({n.budget.candidates_per_attempt}); may waste budget", node_id=nid)

        # Contract boundaries (allowed_prefixes) reduce drift/mis-edits.
        # NOTE: Action space should be derived from node contracts, not hardcoded here.
        # This is a temporary check until contract compiler derives action space.
        require_allowed_prefixes = bool((policy or {}).get("require_allowed_prefixes", True))
        if require_allowed_prefixes and task_type in {"bugfix", "feature"} and not (n.allowed_prefixes or []):
            warn("missing_allowed_prefixes", "Consider setting allowed_prefixes for this node to constrain edits", node_id=nid)

        # Nonsense heuristic: objectives that are too generic.
        low_obj = (n.objective or "").strip().lower()
        if low_obj in {"fix it", "do the thing", "make it work"}:
            err("vague_objective", "Node objective is too vague", node_id=nid)

    ok = len(errors) == 0
    return PlanLintResult(ok=ok, errors=errors, warnings=warnings, questions=questions)

