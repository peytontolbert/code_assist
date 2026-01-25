from __future__ import annotations

from pathlib import Path

import pytest

from code_assist.agents.hf_local_planner import HFLocalPlannerAgent, HFLocalPlannerConfig


def test_hf_local_planner_retries_on_cpu_after_cuda_oom(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    agent = HFLocalPlannerAgent(
        HFLocalPlannerConfig(
            model_id="dummy",
            cache_dir=str(tmp_path / "cache"),
            local_files_only=True,
            device="auto",
            max_new_tokens=900,
            temperature=0.0,
        )
    )

    calls: list[tuple[str | None]] = []

    def fake_load_model(*, device_override: str | None = None):
        calls.append((device_override,))
        return object(), object()

    # First call simulates GPU OOM; second call returns a valid minimal plan JSON.
    gen_calls = {"n": 0}

    def fake_generate_json(*, tokenizer, model, system: str, user: str, max_new_tokens: int | None = None):
        gen_calls["n"] += 1
        if gen_calls["n"] == 1:
            raise RuntimeError("CUDA out of memory. Tried to allocate ...")
        assert max_new_tokens is not None
        assert max_new_tokens <= 450
        return {
            "version": 1,
            "task_id": "T-0000",
            "nodes": [
                {
                    "node_id": "n1",
                    "title": "t",
                    "objective": "o",
                    "depends_on": [],
                    "verify_profile": "default",
                    "allowed_prefixes": [],
                    "budget": {"max_repairs": 0, "candidates_per_attempt": 1, "agent": None, "agent_params": {}},
                    "acceptance_criteria": ["ok"],
                }
            ],
            "notes": [],
        }

    monkeypatch.setattr(agent, "_load_model", fake_load_model)
    monkeypatch.setattr(agent, "_generate_json", fake_generate_json)

    out = agent.propose_plan(
        task_id="T-0009",
        repo_root=tmp_path,
        objective="ensure docs are updated",
        task_type="chore",
        verify_profile="docs_strict",
        max_repairs=5,
        planning_context_pack_path=None,
    )
    assert out.plan.task_id == "T-0009"
    # load_model called twice: initial (auto/cuda) then fallback cpu
    assert calls == [(None,), ("cpu",)]


