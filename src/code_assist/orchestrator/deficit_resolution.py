from __future__ import annotations

from typing import Iterable

from code_assist.orchestrator.models import PlanNode, Task, TaskPlan


def expand_plan_for_deficits(
    *,
    task: Task,
    plan: TaskPlan,
    deficits: list[str],
    max_repairs: int,
) -> tuple[TaskPlan, list[str]]:
    """
    Deterministic plan expansion ladder:
    - When deficits are detected (from oracle/cpm_v2), add the missing evidence-buying nodes.

    Returns: (new_plan, reasons)
    """
    reasons: list[str] = []
    have = {n.node_id for n in (plan.nodes or [])}
    nodes = list(plan.nodes or [])

    def _insert_after(after_id: str, node: PlanNode) -> None:
        nonlocal nodes
        idx = 0
        for i, n in enumerate(nodes):
            if n.node_id == after_id:
                idx = i + 1
                break
        nodes = nodes[:idx] + [node] + nodes[idx:]

    # D_spec: add a specifier node before implement if not present.
    if "D_spec" in deficits and "specify" not in have:
        reasons.append("added specify for D_spec")
        _insert_after(
            "retrieve",
            PlanNode(
                node_id="specify",
                title="Specify acceptance criteria",
                objective="Add/clarify ACCEPTANCE/INVARIANT blocks under spec/ so verification is meaningful.",
                role="specifier",
                depends_on=["retrieve"],
                verify_profile="docs_strict",
                budget={"max_repairs": max(1, int(max_repairs // 2)), "candidates_per_attempt": 1, "agent": None, "agent_params": {}},
                acceptance_criteria=["Specs compile to executable tests (docs_as_tests/properties)."],
            ),
        )
        # Ensure implement depends on specify if present.
        for n in nodes:
            if n.node_id == "implement" and "specify" not in (n.depends_on or []):
                n.depends_on = ["specify"]

    # D_tests: add an oracle_upgrade node before finalize if not present.
    if "D_tests" in deficits and "oracle_upgrade" not in have:
        reasons.append("added oracle_upgrade for D_tests")
        _insert_after(
            "implement",
            PlanNode(
                node_id="oracle_upgrade",
                title="Upgrade oracle coverage",
                objective="Add regression tests/traces/invariants to strengthen evidence and reduce overfitting risk.",
                role="testsmith",
                depends_on=["implement"],
                verify_profile="contracts_strict",
                budget={"max_repairs": max(1, int(max_repairs // 2)), "candidates_per_attempt": 1, "agent": None, "agent_params": {}},
                acceptance_criteria=["Oracle coverage increases (acceptance/invariant/traces/fuzz when configured)."],
            ),
        )
        for n in nodes:
            if n.node_id == "finalize":
                deps = list(n.depends_on or [])
                if "oracle_upgrade" not in deps:
                    deps.append("oracle_upgrade")
                n.depends_on = deps

    # D_sec: add security_review after implement.
    if "D_sec" in deficits and "security_review" not in have:
        reasons.append("added security_review for D_sec")
        _insert_after(
            "implement",
            PlanNode(
                node_id="security_review",
                title="Security verification",
                objective="Run security-focused checks and address findings.",
                role="security",
                depends_on=["implement"],
                verify_profile="security_strict",
                budget={"max_repairs": max(1, int(max_repairs // 2)), "candidates_per_attempt": 1, "agent": None, "agent_params": {}},
                acceptance_criteria=["Security-focused gates pass (when available)."],
            ),
        )
        for n in nodes:
            if n.node_id == "finalize":
                deps = list(n.depends_on or [])
                if "security_review" not in deps:
                    deps.append("security_review")
                n.depends_on = deps

    # D_perf: add benchmark node after implement (uses general_strict by default; perf gates are repo-specific).
    if "D_perf" in deficits and "benchmark" not in have:
        reasons.append("added benchmark for D_perf")
        _insert_after(
            "implement",
            PlanNode(
                node_id="benchmark",
                title="Performance evidence",
                objective="Add or run perf benchmarks and ensure no regressions (when configured).",
                role="performance",
                depends_on=["implement"],
                verify_profile="general_strict",
                budget={"max_repairs": max(1, int(max_repairs // 2)), "candidates_per_attempt": 1, "agent": None, "agent_params": {}},
                acceptance_criteria=["Performance evidence is recorded and regressions are bounded (when configured)."],
            ),
        )
        for n in nodes:
            if n.node_id == "finalize":
                deps = list(n.depends_on or [])
                if "benchmark" not in deps:
                    deps.append("benchmark")
                n.depends_on = deps

    if not reasons:
        return plan, []

    new_notes = list(plan.notes or [])
    new_notes.append(f"code_assist:deficit_expansion={','.join(sorted(set(deficits)))}")
    return TaskPlan(task_id=plan.task_id, nodes=nodes, notes=new_notes), reasons

