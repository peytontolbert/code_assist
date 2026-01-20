from __future__ import annotations

import json
import sqlite3
import subprocess
from pathlib import Path

from code_assist.orchestrator.orchestrator import Orchestrator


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
    _write(
        repo / "demo" / "math.py",
        "def add(a: int, b: int) -> int:\n"
        "    # BUG: should add\n"
        "    return a - b\n",
    )
    _write(
        repo / "tests" / "test_math.py",
        "from demo.math import add\n\n\n"
        "def test_add():\n"
        "    assert add(2, 3) == 5\n",
    )
    _run(["git", "add", "-A"], repo)
    _run(["git", "commit", "-m", "initial buggy demo"], repo)


def test_retrieval_and_episodic_memory_are_persisted_and_retrieved(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_demo_repo(repo)

    orch = Orchestrator.for_repo(repo, agent="mock")
    orch.init_repo_state()

    t1 = orch.create_task(objective="Fix failing demo tests", task_type="bugfix")
    v1 = orch.run_task(task_id=t1.task_id, target_branch="main", max_repairs=3)
    assert v1.status == "PASS"

    # Episodic memory persisted to the same SQLite db.
    db_path = repo / ".code_assist" / "db.sqlite3"
    conn = sqlite3.connect(str(db_path))
    try:
        row = conn.execute("SELECT COUNT(1) FROM episodic_memory").fetchone()
        assert int(row[0] or 0) >= 1
    finally:
        conn.close()

    # Second task should retrieve episodic memory into the baseline context pack.
    t2 = orch.create_task(objective="Fix failing demo tests", task_type="bugfix")
    v2 = orch.run_task(task_id=t2.task_id, target_branch="main", max_repairs=3)
    assert v2.status == "PASS"

    pack_path = repo / ".code_assist" / "artifacts" / t2.task_id / "context_pack.json"
    pack = json.loads(pack_path.read_text(encoding="utf-8"))
    assert isinstance(pack.get("retrieval_snippets"), list)
    assert isinstance(pack.get("episodic_memory"), list)
    assert len(pack["episodic_memory"]) >= 1
    # Retrieval should usually find the key files in this tiny demo repo.
    paths = {h.get("path") for h in pack["retrieval_snippets"]}
    assert "demo/math.py" in paths or "tests/test_math.py" in paths


