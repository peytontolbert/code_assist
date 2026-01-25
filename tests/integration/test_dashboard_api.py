from __future__ import annotations

import subprocess
from pathlib import Path

import pytest


pytestmark = pytest.mark.integration


def _run(cmd: list[str], cwd: Path) -> None:
    subprocess.run(cmd, cwd=str(cwd), check=True, capture_output=True, text=True)


def _init_git_repo(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    _run(["git", "init", "-b", "main"], repo)
    _run(["git", "config", "user.email", "test@example.com"], repo)
    _run(["git", "config", "user.name", "Test User"], repo)
    (repo / "README.md").write_text("x\n", encoding="utf-8")
    _run(["git", "add", "-A"], repo)
    _run(["git", "commit", "-m", "init"], repo)


def test_dashboard_fs_list_root_and_symlink_escape_filtered(tmp_path: Path) -> None:
    fastapi = pytest.importorskip("fastapi")
    _ = fastapi  # silence unused-import warnings
    from fastapi.testclient import TestClient

    from code_assist.ui.fastapi_dashboard import create_app

    root = tmp_path / "root"
    root.mkdir(parents=True, exist_ok=True)
    (root / "a").mkdir()

    outside = tmp_path / "outside"
    outside.mkdir(parents=True, exist_ok=True)
    try:
        (root / "escape").symlink_to(outside, target_is_directory=True)
    except Exception:
        # If symlinks aren't supported, just skip the escape assertion.
        pass

    app = create_app(fs_root=root)
    client = TestClient(app)

    out = client.get("/api/fs/list").json()
    assert Path(out["root"]) == root.resolve()
    names = {e["name"] for e in out.get("entries", [])}
    assert "a" in names
    assert "escape" not in names

    r = client.get("/api/fs/list", params={"path": "/"})
    assert r.status_code == 400

    # Regression: reject traversal attempts even when separators are backslashes.
    r2 = client.get("/api/fs/list", params={"path": "..\\outside"})
    assert r2.status_code == 400


def test_dashboard_add_project_requires_git_repo(tmp_path: Path) -> None:
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient

    from code_assist.ui.fastapi_dashboard import create_app

    app = create_app(fs_root=tmp_path)
    client = TestClient(app)

    non_repo = tmp_path / "not_git"
    non_repo.mkdir()
    r = client.post("/api/projects", json={"path": str(non_repo)})
    assert r.status_code == 400


def test_dashboard_add_project_then_list(tmp_path: Path) -> None:
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient

    from code_assist.ui.fastapi_dashboard import create_app

    repo = tmp_path / "repo"
    _init_git_repo(repo)

    app = create_app(fs_root=tmp_path)
    client = TestClient(app)
    created = client.post("/api/projects", json={"path": str(repo)})
    assert created.status_code == 200
    pid = created.json()["project_id"]
    listed = client.get("/api/projects").json()["projects"]
    assert any(p["project_id"] == pid for p in listed)


def test_dashboard_events_stream_once_yields_new_event(tmp_path: Path) -> None:
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient

    from code_assist.ui.fastapi_dashboard import create_app

    repo = tmp_path / "repo"
    _init_git_repo(repo)

    app = create_app(fs_root=tmp_path)
    client = TestClient(app)
    created = client.post("/api/projects", json={"path": str(repo)})
    assert created.status_code == 200
    pid = created.json()["project_id"]

    # Create task without auto-running (keeps test fast/deterministic).
    t = client.post(f"/api/project/{pid}/tasks", json={"objective": "hello", "task_type": "bugfix", "auto_run": False}).json()
    task_id = t["task"]["task_id"]

    # Append a message -> should be present in the event stream.
    r = client.post(f"/api/project/{pid}/task/{task_id}/messages", json={"role": "user", "content": "ping"})
    assert r.status_code == 200

    # Fetch stream once and ensure we see the TASK_MESSAGE event.
    with client.stream(
        "GET",
        f"/api/project/{pid}/task/{task_id}/events/stream",
        params={"after_id": 0, "once": 1, "heartbeat_seconds": 2},
    ) as s:
        assert s.status_code == 200
        buf = ""
        # Read a bounded amount; once=1 should terminate quickly.
        for chunk in s.iter_text(chunk_size=4096):
            buf += chunk
            if "event: event" in buf and "TASK_MESSAGE" in buf:
                break
        assert "event: event" in buf
        assert "TASK_MESSAGE" in buf

