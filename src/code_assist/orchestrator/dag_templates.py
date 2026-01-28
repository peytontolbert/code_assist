from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable

from code_assist.orchestrator.models import PlanBudget, PlanNode, Task, TaskPlan


@dataclass(frozen=True)
class TemplatePlan:
    template_id: str
    plan: TaskPlan


def _budget(*, max_repairs: int, candidates_per_attempt: int = 1) -> PlanBudget:
    return PlanBudget(max_repairs=int(max_repairs), candidates_per_attempt=int(candidates_per_attempt), agent=None, agent_params={})


def _canonical_skeleton(
    *,
    task: Task,
    verify_profile: str,
    max_repairs: int,
    implement_profile: str,
    finalize_profile: str | None = None,
) -> list[PlanNode]:
    """
    Always include canonical nodes (retrieve/implement/finalize) to satisfy the execution contract.
    """
    return [
        PlanNode(
            node_id="retrieve",
            title="Gather context",
            objective="Locate relevant code, specs, and failing behaviors without modifying files.",
            role="retrieve",
            depends_on=[],
            verify_profile="no_gates",
            budget=_budget(max_repairs=0, candidates_per_attempt=1),
            acceptance_criteria=[
                "Relevant files and symbols are identified in notes/decision artifacts.",
            ],
        ),
        PlanNode(
            node_id="implement",
            title="Implement change",
            objective="Make the minimal correct code change to satisfy the objective and unblock verification gates.",
            role="implement",
            depends_on=["retrieve"],
            verify_profile=str(implement_profile or verify_profile),
            budget=_budget(max_repairs=max_repairs, candidates_per_attempt=1),
            acceptance_criteria=[
                "All verification gates for the selected verify_profile pass.",
            ],
        ),
        PlanNode(
            node_id="finalize",
            title="Finalize and harden",
            objective="Harden the solution with additional evidence (tests/specs) and ensure promotion-quality artifacts are present.",
            role="finalize",
            depends_on=["implement"],
            verify_profile=str(finalize_profile or implement_profile or verify_profile),
            # Deterministic contract: finalize is a hardening step, not a repair loop.
            budget=_budget(max_repairs=0, candidates_per_attempt=1),
            acceptance_criteria=[
                "All required gates pass and the change is documented/tested as needed.",
            ],
        ),
    ]


def template_bugfix(*, task: Task, verify_profile: str, max_repairs: int) -> TemplatePlan:
    nodes = _canonical_skeleton(
        task=task,
        verify_profile=verify_profile,
        max_repairs=max_repairs,
        implement_profile=str(verify_profile or "default"),
        finalize_profile=str(verify_profile or "default"),
    )
    return TemplatePlan(template_id="T_bugfix", plan=TaskPlan(task_id=task.task_id, nodes=nodes, notes=["code_assist:template_plan", "template=T_bugfix"]))


def template_docs(*, task: Task, verify_profile: str, max_repairs: int) -> TemplatePlan:
    nodes = _canonical_skeleton(
        task=task,
        verify_profile=verify_profile,
        max_repairs=max_repairs,
        implement_profile="docs_strict",
        finalize_profile="docs_strict",
    )
    return TemplatePlan(template_id="T_docs", plan=TaskPlan(task_id=task.task_id, nodes=nodes, notes=["code_assist:template_plan", "template=T_docs"]))


def template_investigation(*, task: Task, verify_profile: str, max_repairs: int) -> TemplatePlan:
    """
    Investigation-first work:
    - diagnose / localize / reproduce
    - then implement a fix OR add minimal evidence/instrumentation that unblocks the next step

    Note: the current execution contract is patch/proposal-driven; this template still uses the
    canonical nodes so the system can converge via code changes (e.g., repro test, logging, fix).
    """
    nodes = _canonical_skeleton(
        task=task,
        verify_profile=verify_profile,
        max_repairs=max_repairs,
        implement_profile=str(verify_profile or "default"),
        finalize_profile=str(verify_profile or "default"),
    )
    # Add an explicit triage node to bias toward reproduction + localization before editing.
    nodes.insert(
        1,
        PlanNode(
            node_id="triage",
            title="Triage and reproduce",
            objective="Reproduce the issue (or collect evidence), localize likely cause, and record a minimal hypothesis + next action.",
            role="localizer",
            depends_on=["retrieve"],
            verify_profile=str(verify_profile or "default"),
            budget=_budget(max_repairs=max(1, int(max_repairs // 2)), candidates_per_attempt=1),
            acceptance_criteria=[
                "A minimal repro signal exists (failing test/log) OR a clear explanation is recorded with evidence.",
                "Likely code locations are identified for the fix/evidence change.",
            ],
        ),
    )
    for n in nodes:
        if n.node_id == "implement":
            n.depends_on = ["triage"]
    return TemplatePlan(
        template_id="T_investigation",
        plan=TaskPlan(task_id=task.task_id, nodes=nodes, notes=["code_assist:template_plan", "template=T_investigation"]),
    )


def template_tooling_ops(*, task: Task, verify_profile: str, max_repairs: int) -> TemplatePlan:
    """
    Tooling / CI / build / packaging / release engineering.
    """
    nodes = _canonical_skeleton(
        task=task,
        verify_profile=verify_profile,
        max_repairs=max_repairs,
        implement_profile=str(verify_profile or "default"),
        finalize_profile=str(verify_profile or "default"),
    )
    nodes.insert(
        1,
        PlanNode(
            node_id="reproduce_env",
            title="Reproduce in target environment",
            objective="Reproduce the build/CI/tooling failure and capture logs + constraints (versions, commands, platform).",
            role="integrator",
            depends_on=["retrieve"],
            verify_profile=str(verify_profile or "default"),
            budget=_budget(max_repairs=max(1, int(max_repairs // 2)), candidates_per_attempt=1),
            acceptance_criteria=[
                "Failure mode is reproducible or clearly documented with logs and environment details.",
            ],
        ),
    )
    for n in nodes:
        if n.node_id == "implement":
            n.depends_on = ["reproduce_env"]
    return TemplatePlan(
        template_id="T_tooling_ops",
        plan=TaskPlan(task_id=task.task_id, nodes=nodes, notes=["code_assist:template_plan", "template=T_tooling_ops"]),
    )


def template_feature(*, task: Task, verify_profile: str, max_repairs: int) -> TemplatePlan:
    nodes = _canonical_skeleton(
        task=task,
        verify_profile=verify_profile,
        max_repairs=max_repairs,
        implement_profile=str(verify_profile or "default"),
        finalize_profile=str(verify_profile or "default"),
    )
    # Encourage explicit specs for public APIs/features.
    nodes.insert(
        1,
        PlanNode(
            node_id="specify",
            title="Specify acceptance criteria",
            objective="Write/update `spec/` objective contract acceptance criteria so the objective is verifiable.",
            role="specifier",
            depends_on=["retrieve"],
            verify_profile="docs_strict",
            budget=_budget(max_repairs=max(1, int(max_repairs // 2)), candidates_per_attempt=1),
            acceptance_criteria=[
                "At least one ACCEPTANCE block exists and is executable (docs_as_tests).",
            ],
        ),
    )
    # Rewire implement dependencies.
    for n in nodes:
        if n.node_id == "implement":
            n.depends_on = ["specify"]
        if n.node_id == "finalize":
            n.depends_on = ["implement"]
    return TemplatePlan(template_id="T_feature", plan=TaskPlan(task_id=task.task_id, nodes=nodes, notes=["code_assist:template_plan", "template=T_feature"]))


def template_refactor(*, task: Task, verify_profile: str, max_repairs: int) -> TemplatePlan:
    nodes = _canonical_skeleton(
        task=task,
        verify_profile=verify_profile,
        max_repairs=max_repairs,
        implement_profile=str(verify_profile or "default"),
        finalize_profile=str(verify_profile or "default"),
    )
    nodes.insert(
        1,
        PlanNode(
            node_id="equivalence",
            title="Add equivalence evidence",
            objective="Add or strengthen tests/traces that assert behavior equivalence before refactor.",
            role="testsmith",
            depends_on=["retrieve"],
            verify_profile="contracts_strict",
            budget=_budget(max_repairs=max(1, int(max_repairs // 2)), candidates_per_attempt=1),
            acceptance_criteria=[
                "Golden/differential traces or invariants exist for the refactored surface area (when applicable).",
            ],
        ),
    )
    for n in nodes:
        if n.node_id == "implement":
            n.depends_on = ["equivalence"]
    return TemplatePlan(template_id="T_refactor", plan=TaskPlan(task_id=task.task_id, nodes=nodes, notes=["code_assist:template_plan", "template=T_refactor"]))


def template_migration(*, task: Task, verify_profile: str, max_repairs: int) -> TemplatePlan:
    nodes = _canonical_skeleton(
        task=task,
        verify_profile=verify_profile,
        max_repairs=max_repairs,
        implement_profile=str(verify_profile or "default"),
        finalize_profile=str(verify_profile or "default"),
    )
    nodes.insert(
        1,
        PlanNode(
            node_id="compat_matrix",
            title="Compatibility matrix",
            objective="Define compatibility/rollback expectations and validate with contracts/tests.",
            role="integrator",
            depends_on=["retrieve"],
            verify_profile="contracts_strict",
            budget=_budget(max_repairs=max(1, int(max_repairs // 2)), candidates_per_attempt=1),
            acceptance_criteria=[
                "Rollback/compatibility expectations are recorded and verifiable.",
            ],
        ),
    )
    for n in nodes:
        if n.node_id == "implement":
            n.depends_on = ["compat_matrix"]
    return TemplatePlan(template_id="T_migration", plan=TaskPlan(task_id=task.task_id, nodes=nodes, notes=["code_assist:template_plan", "template=T_migration"]))


def template_perf(*, task: Task, verify_profile: str, max_repairs: int) -> TemplatePlan:
    nodes = _canonical_skeleton(
        task=task,
        verify_profile=verify_profile,
        max_repairs=max_repairs,
        implement_profile=str(verify_profile or "default"),
        finalize_profile=str(verify_profile or "default"),
    )
    nodes.insert(
        2,
        PlanNode(
            node_id="benchmark",
            title="Performance evidence",
            objective="Add/validate a perf baseline and ensure no regressions (repo-provided perf gate).",
            role="performance",
            depends_on=["implement"],
            verify_profile="general_strict",
            budget=_budget(max_repairs=max(1, int(max_repairs // 2)), candidates_per_attempt=1),
            acceptance_criteria=[
                "A perf benchmark exists and does not regress beyond tolerance (when configured).",
            ],
        ),
    )
    for n in nodes:
        if n.node_id == "finalize":
            n.depends_on = ["benchmark"]
    return TemplatePlan(template_id="T_perf", plan=TaskPlan(task_id=task.task_id, nodes=nodes, notes=["code_assist:template_plan", "template=T_perf"]))


def template_security(*, task: Task, verify_profile: str, max_repairs: int) -> TemplatePlan:
    nodes = _canonical_skeleton(
        task=task,
        verify_profile=verify_profile,
        max_repairs=max_repairs,
        implement_profile=str(verify_profile or "default"),
        finalize_profile=str(verify_profile or "default"),
    )
    nodes.insert(
        2,
        PlanNode(
            node_id="security_review",
            title="Security verification",
            objective="Run security-focused static checks and threat-oriented gates.",
            role="security",
            depends_on=["implement"],
            verify_profile="security_strict",
            budget=_budget(max_repairs=max(1, int(max_repairs // 2)), candidates_per_attempt=1),
            acceptance_criteria=[
                "Security-focused gates pass (gitleaks/semgrep when available) and no new obvious vulnerabilities are introduced.",
            ],
        ),
    )
    for n in nodes:
        if n.node_id == "finalize":
            n.depends_on = ["security_review"]
    return TemplatePlan(template_id="T_security", plan=TaskPlan(task_id=task.task_id, nodes=nodes, notes=["code_assist:template_plan", "template=T_security"]))


def all_templates() -> list[str]:
    return [
        "T_bugfix",
        "T_feature",
        "T_refactor",
        "T_migration",
        "T_perf",
        "T_security",
        "T_docs",
        "T_investigation",
        "T_tooling_ops",
    ]


def template_by_id(template_id: str, *, task: Task, verify_profile: str, max_repairs: int) -> TemplatePlan:
    tid = str(template_id or "").strip()
    if tid == "T_investigation":
        return template_investigation(task=task, verify_profile=verify_profile, max_repairs=max_repairs)
    if tid == "T_tooling_ops":
        return template_tooling_ops(task=task, verify_profile=verify_profile, max_repairs=max_repairs)
    if tid == "T_feature":
        return template_feature(task=task, verify_profile=verify_profile, max_repairs=max_repairs)
    if tid == "T_refactor":
        return template_refactor(task=task, verify_profile=verify_profile, max_repairs=max_repairs)
    if tid == "T_migration":
        return template_migration(task=task, verify_profile=verify_profile, max_repairs=max_repairs)
    if tid == "T_perf":
        return template_perf(task=task, verify_profile=verify_profile, max_repairs=max_repairs)
    if tid == "T_security":
        return template_security(task=task, verify_profile=verify_profile, max_repairs=max_repairs)
    if tid == "T_docs":
        return template_docs(task=task, verify_profile=verify_profile, max_repairs=max_repairs)
    return template_bugfix(task=task, verify_profile=verify_profile, max_repairs=max_repairs)

