from __future__ import annotations

import subprocess
import time
from pathlib import Path

import pytest

from code_assist.orchestrator.orchestrator import Orchestrator
from code_assist.orchestrator.processes import load_managed_process, read_log_tail, stop_managed_process


def _run(cmd: list[str], cwd: Path) -> None:
    subprocess.run(cmd, cwd=str(cwd), check=True, capture_output=True, text=True)


def _write(p: Path, s: str) -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(s, encoding="utf-8")


def _init_repo(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    _run(["git", "init", "-b", "main"], repo)
    _run(["git", "config", "user.email", "test@example.com"], repo)
    _run(["git", "config", "user.name", "Test User"], repo)
    _write(repo / "README.md", "x\n")
    _run(["git", "add", "-A"], repo)
    _run(["git", "commit", "-m", "init"], repo)


def test_task_process_start_writes_log_and_can_be_stopped(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    orch = Orchestrator.for_repo(repo, agent="mock")
    orch.init_repo_state()
    t = orch.create_task(objective="run app", task_type="chore")
    wt = orch.workspace.ensure_worktree(t.task_id, base_branch="main")

    # Start a long-running process.
    from code_assist.orchestrator.processes import start_managed_process

    mp = start_managed_process(
        repo_state_dir=orch.paths.state_dir,
        artifacts_dir=orch.paths.artifacts_dir,
        task_id=t.task_id,
        name="app",
        cmd=["python", "-c", "import time; print('start'); time.sleep(60)"],
        cwd=wt,
    )
    assert mp.pid > 1

    # Give it a moment to write output.
    time.sleep(0.25)
    tail = read_log_tail(log_path=Path(mp.log_path), tail_chars=4000)
    assert "start" in tail

    res = stop_managed_process(repo_state_dir=orch.paths.state_dir, task_id=t.task_id, name="app", timeout_seconds=2.0)
    assert res["stopped"] is True

    # State should still be readable.
    mp2 = load_managed_process(repo_state_dir=orch.paths.state_dir, task_id=t.task_id, name="app")
    assert mp2 is not None and mp2.pid == mp.pid


def test_task_process_name_is_sanitized(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    orch = Orchestrator.for_repo(repo, agent="mock")
    orch.init_repo_state()
    t = orch.create_task(objective="run app", task_type="chore")
    wt = orch.workspace.ensure_worktree(t.task_id, base_branch="main")

    from code_assist.orchestrator.processes import start_managed_process

    mp = start_managed_process(
        repo_state_dir=orch.paths.state_dir,
        artifacts_dir=orch.paths.artifacts_dir,
        task_id=t.task_id,
        name="../../evil/app",
        cmd=["python", "-c", "import time; print('x'); time.sleep(1)"],
        cwd=wt,
    )
    # Name should be filesystem-safe and log should live under artifacts/<task>/processes/.
    assert "/" not in mp.name and ".." not in mp.name
    lp = Path(mp.log_path).resolve()
    assert str(lp).endswith(".log")
    assert (orch.paths.artifacts_dir / t.task_id / "processes").resolve() in lp.parents
    stop_managed_process(repo_state_dir=orch.paths.state_dir, task_id=t.task_id, name=mp.name, timeout_seconds=2.0, force=True)


def test_task_process_log_refuses_symlink(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    orch = Orchestrator.for_repo(repo, agent="mock")
    orch.init_repo_state()
    t = orch.create_task(objective="run app", task_type="chore")
    wt = orch.workspace.ensure_worktree(t.task_id, base_branch="main")

    # Create a symlink at the exact expected log path.
    log_root = orch.paths.artifacts_dir / t.task_id / "processes"
    log_root.mkdir(parents=True, exist_ok=True)
    outside = tmp_path / "outside.log"
    outside.write_text("x", encoding="utf-8")
    (log_root / "app.log").symlink_to(outside)

    from code_assist.orchestrator.processes import start_managed_process

    with pytest.raises(RuntimeError):
        start_managed_process(
            repo_state_dir=orch.paths.state_dir,
            artifacts_dir=orch.paths.artifacts_dir,
            task_id=t.task_id,
            name="app",
            cmd=["python", "-c", "print('hi')"],
            cwd=wt,
        )


