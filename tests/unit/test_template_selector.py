from __future__ import annotations

import pytest

from code_assist.orchestrator.models import Task
from code_assist.orchestrator.template_selector import infer_deficits_from_task, select_template, build_template_plan


pytestmark = pytest.mark.unit


def test_infer_deficits_feature_implies_spec_and_tests() -> None:
    ds = infer_deficits_from_task(task_type="feature", objective="Add a new endpoint")
    assert ds == ["D_spec", "D_tests"]


def test_select_template_prefers_security_for_security_deficit() -> None:
    t = Task(task_id="T-1", objective="Harden auth token handling", task_type="bugfix")
    sel = select_template(task=t, verify_profile="general_strict", deficits=["D_sec"])
    assert sel.template_id == "T_security"
    assert "D_sec" in sel.deficits


def test_build_template_plan_feature_inserts_specify_before_implement() -> None:
    t = Task(task_id="T-2", objective="Add feature X", task_type="feature")
    sel, tpl = build_template_plan(task=t, verify_profile="general_strict", max_repairs=3)
    plan = tpl.plan

    ids = [n.node_id for n in plan.nodes]
    assert ids[0] == "retrieve"
    assert "specify" in ids
    assert "implement" in ids

    m = plan.node_map()
    assert m["specify"].depends_on == ["retrieve"]
    assert m["implement"].depends_on == ["specify"]
    assert any("template_selector_reasons=" in (s or "") for s in (plan.notes or []))

