from __future__ import annotations

from code_assist.agents.hf_local import HFLocalAgent


def test_hf_local_prefers_hf_temperature_over_generic_temperature() -> None:
    # The orchestrator base params include openai's "temperature" which may be 0.0,
    # but hf_local should prefer hf_temperature when present.
    a = HFLocalAgent.from_params({"temperature": "0.0", "hf_temperature": "0.2"})
    assert a.config.temperature == 0.2


def test_hf_local_allows_zero_temperature_config() -> None:
    # When explicitly set to 0.0, hf_local should not crash at config parse time.
    a = HFLocalAgent.from_params({"hf_temperature": "0.0"})
    assert a.config.temperature == 0.0


def test_hf_local_parses_require_cuda_flag() -> None:
    a = HFLocalAgent.from_params({"hf_require_cuda": "true"})
    assert a.config.require_cuda is True

