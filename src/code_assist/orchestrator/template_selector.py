from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable

from code_assist.orchestrator.dag_templates import TemplatePlan, template_by_id
from code_assist.orchestrator.models import Task


@dataclass(frozen=True)
class TemplateSelection:
    template_id: str
    reasons: list[str]
    deficits: list[str]


def infer_deficits_from_task(*, task_type: str, objective: str) -> list[str]:
    """
    Planning-time deficit inference (best-effort).

    Notes:
    - At planning time we often don't yet have verification/oracle coverage context.
    - This is intentionally conservative and only infers high-signal deficits.
    """
    tt = str(task_type or "").strip().lower()
    obj = str(objective or "").lower()
    out: list[str] = []
    # Investigation / repro tends to be needed for flaky / intermittent problems.
    if any(k in obj for k in ["flaky", "flake", "intermittent", "non-determin", "nondetermin", "race condition", "heisenbug"]):
        out.append("D_repro")
    if tt in {"security", "sec"} or any(k in obj for k in ["security", "vulnerability", "cve", "auth", "credential", "token"]):
        out.append("D_sec")
    if tt in {"performance", "perf"} or any(k in obj for k in ["perf", "performance", "benchmark", "latency", "throughput"]):
        out.append("D_perf")
    # Specs/tests are commonly needed for feature work; push toward oracles.
    if tt in {"feature", "feat"}:
        out.append("D_spec")
        out.append("D_tests")
    return sorted(set(out))


def select_template(*, task: Task, verify_profile: str | None = None, deficits: list[str] | None = None) -> TemplateSelection:
    tt = str(task.task_type or "").strip().lower()
    inferred = list(deficits or []) or infer_deficits_from_task(task_type=tt, objective=task.objective or "")
    reasons: list[str] = []

    vp = str(verify_profile or "").strip().lower()
    if tt in {"docs"} or (tt in {"chore"} and "docs" in vp):
        return TemplateSelection(template_id="T_docs", reasons=["docs_mode"], deficits=inferred)

    # Investigation / triage class tasks.
    if tt in {"investigation", "debug", "triage", "diagnosis", "diagnose", "root_cause", "rca", "incident"}:
        return TemplateSelection(template_id="T_investigation", reasons=[f"task_type={tt}"], deficits=inferred)

    # Tooling / ops class tasks (CI/build/release/packaging).
    if tt in {"tooling", "ops", "devops", "build", "ci", "infra", "chore"} and "docs" not in vp:
        return TemplateSelection(template_id="T_tooling_ops", reasons=[f"task_type={tt}"], deficits=inferred)

    # Strong routing by declared task type first.
    if tt in {"security", "sec"}:
        return TemplateSelection(template_id="T_security", reasons=["task_type=security"], deficits=inferred)
    if tt in {"performance", "perf"}:
        return TemplateSelection(template_id="T_perf", reasons=["task_type=perf"], deficits=inferred)
    if tt in {"migration", "migrate", "upgrade"}:
        return TemplateSelection(template_id="T_migration", reasons=["task_type=migration"], deficits=inferred)
    if tt in {"refactor"}:
        return TemplateSelection(template_id="T_refactor", reasons=["task_type=refactor"], deficits=inferred)
    if tt in {"feature", "feat"}:
        return TemplateSelection(template_id="T_feature", reasons=["task_type=feature"], deficits=inferred)

    # Objective keyword routing for common "category" gaps when task_type isn't set.
    obj = str(task.objective or "").lower()
    if any(k in obj for k in ["ci", "github actions", "pipeline", "build", "docker", "release", "packaging", "wheel", "sdist"]):
        return TemplateSelection(template_id="T_tooling_ops", reasons=["objective=tooling_ops_keywords"], deficits=inferred)
    if any(k in obj for k in ["investigate", "triage", "root cause", "why is", "repro", "diagnose", "debug"]):
        return TemplateSelection(template_id="T_investigation", reasons=["objective=investigation_keywords"], deficits=inferred)

    # Deficit-driven overrides.
    if "D_sec" in inferred:
        return TemplateSelection(template_id="T_security", reasons=["deficit=D_sec"], deficits=inferred)
    if "D_perf" in inferred:
        return TemplateSelection(template_id="T_perf", reasons=["deficit=D_perf"], deficits=inferred)
    if "D_repro" in inferred:
        return TemplateSelection(template_id="T_investigation", reasons=["deficit=D_repro"], deficits=inferred)

    # Default: bugfix.
    return TemplateSelection(template_id="T_bugfix", reasons=["default"], deficits=inferred)


def build_template_plan(
    *,
    task: Task,
    verify_profile: str,
    max_repairs: int,
    deficits: list[str] | None = None,
) -> tuple[TemplateSelection, TemplatePlan]:
    sel = select_template(task=task, verify_profile=verify_profile, deficits=deficits)
    # Template itself selects appropriate verify profiles per node; verify_profile acts as fallback.
    plan = template_by_id(sel.template_id, task=task, verify_profile=verify_profile, max_repairs=max_repairs)
    # Persist selection rationale in notes.
    try:
        plan.plan.notes.extend([f"template_selector_reasons={','.join(sel.reasons)}", f"deficits={','.join(sel.deficits)}"])
    except Exception:
        pass
    return sel, plan

