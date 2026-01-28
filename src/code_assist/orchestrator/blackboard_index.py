from __future__ import annotations

from dataclasses import dataclass
from typing import Optional

from code_assist.orchestrator.blackboard_models import ArtifactType, KnowledgeSource
from code_assist.orchestrator.blackboard_store import BlackboardQuery, SQLiteBlackboardStore


@dataclass(frozen=True)
class BlackboardIndex:
    """
    Thin query wrapper over the SQLite blackboard store.
    """

    store: SQLiteBlackboardStore

    def list_task_artifacts(
        self,
        *,
        task_id: str,
        node_id: str | None = None,
        artifact_type: Optional[ArtifactType] = None,
        knowledge_source: Optional[KnowledgeSource] = None,
        tag: str | None = None,
        limit: int = 200,
    ):
        return self.store.query(
            q=BlackboardQuery(
                task_id=task_id,
                node_id=node_id,
                artifact_type=artifact_type,
                knowledge_source=knowledge_source,
                tag=tag,
                limit=limit,
            )
        )

