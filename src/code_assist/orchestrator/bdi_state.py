from __future__ import annotations

from typing import Any, Optional

from pydantic import BaseModel, Field

from code_assist.orchestrator.models import utc_now


class BDIState(BaseModel):
    """
    Minimal explicit BDI state for CAAM L2:
    - beliefs: current repo/task facts (deficits, last failure signatures, etc.)
    - desires: user goals + non-functional constraints
    - intentions: committed plan + currently-focused node
    """

    beliefs: dict[str, Any] = Field(default_factory=dict)
    desires: list[str] = Field(default_factory=list)
    intentions: dict[str, Any] = Field(default_factory=dict)
    updated_at: str = Field(default_factory=lambda: utc_now().isoformat())


KV_BDI_STATE = "bdi_state"


def load_bdi_state(*, log, task_id: str) -> BDIState:
    try:
        raw = log.get_task_kv(task_id=task_id, key=KV_BDI_STATE)
        if isinstance(raw, dict):
            return BDIState.model_validate(raw)
    except Exception:
        pass
    return BDIState()


def save_bdi_state(*, log, task_id: str, state: BDIState) -> None:
    try:
        obj = state.model_dump(mode="json")
        obj["updated_at"] = utc_now().isoformat()
        log.set_task_kv(task_id=task_id, key=KV_BDI_STATE, value=obj)
    except Exception:
        pass

