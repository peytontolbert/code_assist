from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Literal, Optional

from pydantic import BaseModel, Field


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


TaskStatus = Literal[
    "INTAKE",
    "RETRIEVE",
    "PLAN",
    "EXECUTE",
    "EVALUATE",
    "DIAGNOSE",
    "REPAIR",
    "PROMOTE",
    "DONE",
    "FAILED",
]


class Task(BaseModel):
    task_id: str
    objective: str
    task_type: str = "bugfix"
    status: TaskStatus = "INTAKE"
    created_at: datetime = Field(default_factory=utc_now)
    updated_at: datetime = Field(default_factory=utc_now)


class Event(BaseModel):
    ts: datetime = Field(default_factory=utc_now)
    task_id: str
    type: str
    payload: dict[str, Any] = Field(default_factory=dict)


class GateSpec(BaseModel):
    name: str
    cmd: list[str]
    hard: bool = True
    timeout_seconds: int = 900
    skip_if_missing: bool = False


class VerifyProfile(BaseModel):
    name: str
    gates: list[GateSpec]
    sandbox: Optional["SandboxSpec"] = None


class SandboxSpec(BaseModel):
    type: Literal["local", "docker"] = "local"
    skip_if_missing: bool = False
    # Docker only:
    image: Optional[str] = None
    workdir: str = "/repo"


class GateResult(BaseModel):
    name: str
    status: Literal["PASS", "FAIL", "SKIP"]
    return_code: int
    duration_ms: int
    log_path: str


class Verdict(BaseModel):
    task_id: str
    status: Literal["PASS", "FAIL"]
    failed_gates: list[str] = Field(default_factory=list)
    gate_results: list[GateResult] = Field(default_factory=list)
    primary_error: Optional[str] = None
    log_refs: list[str] = Field(default_factory=list)


class Proposal(BaseModel):
    task_id: str
    summary: str
    patch_path: str
    files_changed: list[str] = Field(default_factory=list)
    risk_level: str = "medium"
    how_to_test: list[str] = Field(default_factory=list)
    assumptions: list[str] = Field(default_factory=list)
    notes: list[str] = Field(default_factory=list)


VerifyProfile.model_rebuild()



