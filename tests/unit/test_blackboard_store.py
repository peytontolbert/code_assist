from __future__ import annotations

from pathlib import Path

from code_assist.orchestrator.blackboard_models import ArtifactType, KnowledgeSource
from code_assist.orchestrator.blackboard_store import BlackboardQuery, SQLiteBlackboardStore


def test_blackboard_store_upsert_and_query(tmp_path: Path) -> None:
    db_path = tmp_path / "db.sqlite3"
    store = SQLiteBlackboardStore(db_path)
    store.ensure_schema()

    aid = store.upsert(
        artifact_type=ArtifactType.context_pack,
        task_id="T-0001",
        node_id="retrieve",
        artifact_key="planning_context_pack.json:planning:docs_strict:retrieve",
        knowledge_source=KnowledgeSource.executive,
        path="/tmp/context_pack.json",
        tags=["kind:planning", "profile:docs_strict"],
        indexed_fields={"kind": "planning"},
        content={"verify_profile": "docs_strict"},
    )
    assert isinstance(aid, str) and aid

    got = store.get(artifact_id=aid)
    assert got is not None
    assert got.task_id == "T-0001"
    assert got.artifact_type == ArtifactType.context_pack

    res = store.query(q=BlackboardQuery(task_id="T-0001", node_id="retrieve", artifact_type=ArtifactType.context_pack))
    assert len(res) >= 1


def test_blackboard_store_tag_filter_and_references(tmp_path: Path) -> None:
    db_path = tmp_path / "db.sqlite3"
    store = SQLiteBlackboardStore(db_path)
    store.ensure_schema()

    a1 = store.upsert(
        artifact_type=ArtifactType.verdict,
        task_id="T-0002",
        node_id=None,
        artifact_key="verdicts/baseline.json",
        knowledge_source=KnowledgeSource.verifier,
        tags=["kind:baseline", "status:PASS"],
        content={"status": "PASS"},
    )
    a2 = store.upsert(
        artifact_type=ArtifactType.decision_record,
        task_id="T-0002",
        node_id=None,
        artifact_key="decisions/attempt-0001.json",
        knowledge_source=KnowledgeSource.executive,
        tags=["kind:decision"],
        references=[a1],
        content={"selected": {"proposal_key": "proposal-0001"}},
    )

    # Tag filtering should find only the matching artifact.
    verdicts = store.query(q=BlackboardQuery(task_id="T-0002", artifact_type=ArtifactType.verdict, tag="status:PASS", limit=50))
    assert [v.artifact_id for v in verdicts] == [a1]

    # Referencing insert should not break retrieval.
    got = store.get(artifact_id=a2)
    assert got is not None
    assert got.artifact_type == ArtifactType.decision_record
