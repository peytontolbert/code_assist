from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest
from typer.testing import CliRunner

from code_assist.cli import app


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


def test_cli_task_force_stop_marks_task_terminal_and_appends_event(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_git_repo(repo)

    runner = CliRunner()
    res_init = runner.invoke(app, ["init", "--repo", str(repo)])
    assert res_init.exit_code == 0, res_init.stdout

    created = runner.invoke(
        app,
        ["task-create", "--repo", str(repo), "--objective", "Test objective", "--task-type", "bugfix", "--no-run"],
    )
    assert created.exit_code == 0, created.stdout
    task = json.loads(created.stdout)["task"]
    task_id = task["task_id"]

    force = runner.invoke(
        app,
        ["task-force-stop", "--repo", str(repo), "--task-id", task_id, "--status", "FAILED", "--reason", "test"],
    )
    assert force.exit_code == 0, force.stdout
    out = json.loads(force.stdout)
    assert out["results"][0]["ok"] is True
    assert out["results"][0]["to"] == "FAILED"

    st = runner.invoke(app, ["task-status", "--repo", str(repo), "--task-id", task_id])
    assert st.exit_code == 0, st.stdout
    st_obj = json.loads(st.stdout)
    assert st_obj["task"]["status"] == "FAILED"

    ev = runner.invoke(app, ["task-events", "--repo", str(repo), "--task-id", task_id])
    assert ev.exit_code == 0, ev.stdout
    events = json.loads(ev.stdout)
    assert any(e.get("type") == "TASK_FORCE_STOPPED" for e in events)


def test_cli_task_force_stop_is_repeatable(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_git_repo(repo)

    runner = CliRunner()
    runner.invoke(app, ["init", "--repo", str(repo)])

    t1 = json.loads(
        runner.invoke(app, ["task-create", "--repo", str(repo), "--objective", "A", "--task-type", "chore", "--no-run"]).stdout
    )["task"]["task_id"]
    t2 = json.loads(
        runner.invoke(app, ["task-create", "--repo", str(repo), "--objective", "B", "--task-type", "chore", "--no-run"]).stdout
    )["task"]["task_id"]

    force = runner.invoke(
        app,
        ["task-force-stop", "--repo", str(repo), "--task-id", t1, "--task-id", t2, "--status", "CANCELLED"],
    )
    assert force.exit_code == 0, force.stdout
    out = json.loads(force.stdout)
    assert len(out["results"]) == 2
    assert {r["task_id"] for r in out["results"] if r.get("ok")} == {t1, t2}

    s1 = json.loads(runner.invoke(app, ["task-status", "--repo", str(repo), "--task-id", t1]).stdout)
    s2 = json.loads(runner.invoke(app, ["task-status", "--repo", str(repo), "--task-id", t2]).stdout)
    assert s1["task"]["status"] == "CANCELLED"
    assert s2["task"]["status"] == "CANCELLED"


