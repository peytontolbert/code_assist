from __future__ import annotations

import json
from pathlib import Path

from code_assist.orchestrator.knowledge import SQLiteKnowledgeStore


def test_skill_artifact_roundtrip_and_retrieval(tmp_path: Path) -> None:
    db = tmp_path / "db.sqlite3"
    ks = SQLiteKnowledgeStore(db)
    ks.ensure_schema()

    ks.add_skill_artifact(
        skill_id="S-test",
        task_type="bugfix",
        objective="Fix frobnicator crash",
        failure_text="NameError: name 'frobnicate' is not defined",
        patch_text="diff --git a/x.py b/x.py\n--- a/x.py\n+++ b/x.py\n@@\n+print('hi')\n",
        verifier_profile="general_strict",
        verifier_summary={"status": "PASS"},
        contract={"task_type": "bugfix"},
        preconditions={"touched_paths": ["src/x.py"]},
        replay={"envcapsule_path": "/tmp/env.json", "replay_path": "/tmp/replay.json"},
    )

    out = ks.retrieve_skill_artifacts(task_type="bugfix", query_text="frobnicator NameError frobnicate", limit=3)
    assert out
    top = out[0]
    assert top["skill_id"] == "S-test"
    assert "patch_text" in top and top["patch_text"]
    # Stored JSON blobs should round-trip as dicts.
    assert isinstance(top["contract"], dict)
    assert isinstance(top["preconditions"], dict)
    assert isinstance(top["replay"], dict)
    assert isinstance(top.get("template"), dict)
    assert isinstance(top.get("regression"), dict)
    assert isinstance(top.get("proof"), dict)


