from __future__ import annotations

import hashlib
import json
from datetime import datetime
from enum import Enum
from typing import Any, Literal, Optional

from pydantic import BaseModel, Field

from code_assist.orchestrator.models import utc_now


class ArtifactType(str, Enum):
    context_pack = "context_pack"
    proposal = "proposal"
    decision_record = "decision_record"
    verdict = "verdict"
    oracle_output = "oracle_output"
    other = "other"


class KnowledgeSource(str, Enum):
    reactive = "reactive"
    executive = "executive"
    deliberative = "deliberative"
    meta = "meta"
    agent = "agent"
    enumerator = "enumerator"
    verifier = "verifier"
    unknown = "unknown"


ArtifactStatus = Literal["pending", "complete", "superseded", "failed"]


class ArtifactRef(BaseModel):
    artifact_type: ArtifactType
    task_id: str
    node_id: Optional[str] = None
    artifact_key: str
    artifact_id: Optional[str] = None
    path: Optional[str] = None


class BlackboardArtifact(BaseModel):
    # Identity
    artifact_id: str
    artifact_type: ArtifactType
    task_id: str
    node_id: Optional[str] = None
    artifact_key: str

    # Provenance
    knowledge_source: KnowledgeSource = KnowledgeSource.unknown
    created_at: datetime = Field(default_factory=utc_now)
    updated_at: Optional[datetime] = None

    # Lifecycle
    status: ArtifactStatus = "complete"
    version: int = 1

    # Content + metadata
    content: dict[str, Any] = Field(default_factory=dict)
    metadata: dict[str, Any] = Field(default_factory=dict)
    tags: list[str] = Field(default_factory=list)
    searchable_text: Optional[str] = None
    indexed_fields: dict[str, Any] = Field(default_factory=dict)

    # Convenience / integration
    path: Optional[str] = None
    references: list[ArtifactRef] = Field(default_factory=list)


def compute_artifact_id(
    *,
    artifact_type: ArtifactType,
    task_id: str,
    node_id: str | None,
    artifact_key: str,
    content: dict[str, Any] | None = None,
    path: str | None = None,
) -> str:
    """
    Deterministic ID: stable across runs for identical payload.
    """
    obj = {
        "artifact_type": str(artifact_type.value),
        "task_id": str(task_id),
        "node_id": str(node_id) if node_id is not None else None,
        "artifact_key": str(artifact_key),
        "path": str(path) if path is not None else None,
        "content": content or {},
    }
    blob = json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(blob.encode("utf-8", errors="replace")).hexdigest()

