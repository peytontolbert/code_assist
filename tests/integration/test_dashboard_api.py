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

