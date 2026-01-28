from __future__ import annotations

import json
import subprocess
from pathlib import Path

from code_assist.orchestrator.blackboard_models import ArtifactType
from code_assist.orchestrator.blackboard_store import BlackboardQuery, SQLiteBlackboardStore
from code_assist.orchestrator.orchestrator import Orchestrator
from code_assist.orchestrator.stuckness import failure_signature


def _run(cmd: list[str], cwd: Path) -> None:
    subprocess.run(cmd, cwd=str(cwd), check=True, capture_output=True, text=True)


def _write(p: Path, s: str) -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(s, encoding="utf-8")


def _init_demo_repo(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    _run(["git", "init", "-b", "main"], repo)
    _run(["git", "config", "user.email", "test@example.com"], repo)
    _run(["git", "config", "user.name", "Test User"], repo)
    _write(repo / "demo" / "__init__.py", "")
    _write(repo / "demo" / "math.py", "def add(a: int, b: int) -> int:\n    return a - b\n")
    _write(repo / "tests" / "test_math.py", "from demo.math import add\n\ndef test_add():\n    assert add(2, 3) == 5\n")
    _run(["git", "add", "-A"], repo)
    _run(["git", "commit", "-m", "initial buggy demo"], repo)


def _patch_noop() -> str:
    return (
        "diff --git a/demo/math.py b/demo/math.py\n"
        "index 1111111..2222222 100644\n"
        "--- a/demo/math.py\n"
        "+++ b/demo/math.py\n"
        "@@ -1,1 +1,2 @@\n"
        " def add(a: int, b: int) -> int:\n"
        "+    # noop\n"
        "     return a - b\n"
    )


def _patch_fix() -> str:
    return (
        "diff --git a/demo/math.py b/demo/math.py\n"
        "index 1111111..3333333 100644\n"
        "--- a/demo/math.py\n"
        "+++ b/demo/math.py\n"
        "@@ -1,2 +1,2 @@\n"
        " def add(a: int, b: int) -> int:\n"
        "-    return a - b\n"
        "+    return a + b\n"
    )


def _last_fail_signature(artifacts_dir: Path, task_id: str) -> str | None:
    vdir = artifacts_dir / task_id / "verdicts"
    if not vdir.exists():
        return None
    last_fail = None
    for p in sorted(vdir.glob("*.json")):
        obj = json.loads(p.read_text(encoding="utf-8", errors="replace"))
        if isinstance(obj, dict) and str(obj.get("status") or "").upper() == "FAIL":
            last_fail = obj
    if not last_fail:
        return None
    return failure_signature(primary_error=last_fail.get("primary_error"), failed_gates=list(last_fail.get("failed_gates") or []))


def test_blackboard_dual_write_and_playbook_mine_and_reuse(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_demo_repo(repo)

    orch = Orchestrator.for_repo(repo)
    orch.init_repo_state()

    # --- First task: mine a playbook on PASS ---
    task1 = orch.create_task(objective="Fix failing demo tests", task_type="bugfix")
    inbox1 = repo / ".code_assist" / "inbox" / task1.task_id
    inbox1.mkdir(parents=True, exist_ok=True)
    _write(inbox1 / "patch-0001.diff", _patch_noop())
    _write(
        inbox1 / "proposal-0001.json",
        json.dumps({"task_id": task1.task_id, "summary": "noop", "patch_path": "patch-0001.diff", "files_changed": ["demo/math.py"]}, indent=2),
    )
    _write(inbox1 / "patch-0002.diff", _patch_fix())
    _write(
        inbox1 / "proposal-0002.json",
        json.dumps({"task_id": task1.task_id, "summary": "fix", "patch_path": "patch-0002.diff", "files_changed": ["demo/math.py"]}, indent=2),
    )
    # Ensure proposal source exists so playbook stores a usable preference.
    orch.log.set_proposal_source(task_id=task1.task_id, proposal_key="proposal-0001", source_type="inbox", source_name="user")
    orch.log.set_proposal_source(task_id=task1.task_id, proposal_key="proposal-0002", source_type="inbox", source_name="user")

    verdict1 = orch.run_task(task_id=task1.task_id, target_branch="main", max_repairs=3)
    assert verdict1.status == "PASS"

    fsig = _last_fail_signature(repo / ".code_assist" / "artifacts", task1.task_id)
    assert fsig is not None
    playbooks = orch.knowledge.match_playbooks(task_type="bugfix", failure_sig=fsig, limit=5)
    assert len(playbooks) >= 1

    # Blackboard should contain at least a verdict artifact for the task.
    bb = SQLiteBlackboardStore(repo / ".code_assist" / "db.sqlite3")
    got = bb.query(q=BlackboardQuery(task_id=task1.task_id, artifact_type=ArtifactType.verdict, limit=20))
    assert len(got) >= 1

    # --- Second task: reuse playbook (should record PLAYBOOK_APPLIED) ---
    task2 = orch.create_task(objective="Fix failing demo tests again", task_type="bugfix")
    inbox2 = repo / ".code_assist" / "inbox" / task2.task_id
    inbox2.mkdir(parents=True, exist_ok=True)
    _write(inbox2 / "patch-0001.diff", _patch_noop())
    _write(
        inbox2 / "proposal-0001.json",
        json.dumps({"task_id": task2.task_id, "summary": "noop", "patch_path": "patch-0001.diff", "files_changed": ["demo/math.py"]}, indent=2),
    )
    _write(inbox2 / "patch-0002.diff", _patch_fix())
    _write(
        inbox2 / "proposal-0002.json",
        json.dumps({"task_id": task2.task_id, "summary": "fix", "patch_path": "patch-0002.diff", "files_changed": ["demo/math.py"]}, indent=2),
    )
    orch.log.set_proposal_source(task_id=task2.task_id, proposal_key="proposal-0001", source_type="inbox", source_name="user")
    orch.log.set_proposal_source(task_id=task2.task_id, proposal_key="proposal-0002", source_type="inbox", source_name="user")

    verdict2 = orch.run_task(task_id=task2.task_id, target_branch="main", max_repairs=3)
    assert verdict2.status == "PASS"

    types = orch.log.list_event_types(task2.task_id)
    assert "PLAYBOOK_APPLIED" in types

