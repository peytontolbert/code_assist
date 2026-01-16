from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Optional

import typer
from rich import print

from code_assist.agents.registry import AgentRegistry
from code_assist.orchestrator.orchestrator import Orchestrator

app = typer.Typer(add_completion=False, help="code_assist: transactional orchestrator agent")


@app.command()
def init(
    repo: Path = typer.Option(..., exists=True, file_okay=False, dir_okay=True, help="Path to git repo"),
) -> None:
    """Initialize .code_assist state inside a repo (db, default profiles, directories)."""
    orch = Orchestrator.for_repo(repo)
    orch.init_repo_state()
    print(f"[green]Initialized[/green] orchestrator state in {repo}")


@app.command("task-create")
def task_create(
    repo: Path = typer.Option(..., exists=True, file_okay=False, dir_okay=True),
    objective: str = typer.Option(..., help="High-level objective for the task"),
    task_type: str = typer.Option("bugfix", help="Task type key (bugfix/refactor/migration/...)"),
) -> None:
    orch = Orchestrator.for_repo(repo)
    task = orch.create_task(objective=objective, task_type=task_type)
    print(json.dumps(task.model_dump(mode="json"), indent=2))


@app.command("task-list")
def task_list(
    repo: Path = typer.Option(..., exists=True, file_okay=False, dir_okay=True),
) -> None:
    orch = Orchestrator.for_repo(repo)
    orch.init_repo_state()
    tasks = orch.log.list_tasks()
    print(json.dumps([t.model_dump(mode="json") for t in tasks], indent=2))


@app.command("task-events")
def task_events(
    repo: Path = typer.Option(..., exists=True, file_okay=False, dir_okay=True),
    task_id: str = typer.Option(...),
    limit: Optional[int] = typer.Option(None, help="Limit number of events returned"),
) -> None:
    orch = Orchestrator.for_repo(repo)
    orch.init_repo_state()
    events = orch.log.list_events(task_id, limit=limit)
    print(json.dumps([e.model_dump(mode="json") for e in events], indent=2))


@app.command("task-run")
def task_run(
    repo: Path = typer.Option(..., exists=True, file_okay=False, dir_okay=True),
    task_id: str = typer.Option(...),
    verify_profile: str = typer.Option("default", help="Verification profile name"),
    target_branch: str = typer.Option("main", help="Branch to promote into on success"),
    max_repairs: int = typer.Option(5, help="Max repair iterations consuming queued proposals"),
    agent: Optional[str] = typer.Option(
        None, help="Optional agent to generate proposals when inbox is empty (mock|openai_compat)"
    ),
    agent_param: Optional[list[str]] = typer.Option(
        None,
        help="Agent param override(s) as key=value (repeatable). Example: --agent-param model=gpt-4o-mini",
    ),
) -> None:
    orch = Orchestrator.for_repo(repo)
    params: dict[str, str] = {}
    for item in agent_param or []:
        if "=" not in item:
            raise typer.BadParameter("agent-param must be key=value")
        k, v = item.split("=", 1)
        params[k] = v
    result = orch.run_task(
        task_id=task_id,
        verify_profile=verify_profile,
        target_branch=target_branch,
        max_repairs=max_repairs,
        agent=agent,
        agent_params=params or None,
    )
    print(json.dumps(result.model_dump(mode="json"), indent=2))
    raise typer.Exit(code=0 if result.status == "PASS" else 1)


@app.command("agent-list")
def agent_list() -> None:
    reg = AgentRegistry()
    print(json.dumps([a.__dict__ for a in reg.list()], indent=2))


@app.command("agent-stats")
def agent_stats(
    repo: Path = typer.Option(..., exists=True, file_okay=False, dir_okay=True),
) -> None:
    orch = Orchestrator.for_repo(repo)
    orch.init_repo_state()
    print(json.dumps(orch.log.list_agent_stats(), indent=2))


@app.command("profile-list")
def profile_list(
    repo: Path = typer.Option(..., exists=True, file_okay=False, dir_okay=True),
) -> None:
    orch = Orchestrator.for_repo(repo)
    orch.init_repo_state()
    profiles = sorted(p.stem for p in orch.paths.profiles_dir.glob("*.json"))
    print(json.dumps(profiles, indent=2))


@app.command("task-status")
def task_status(
    repo: Path = typer.Option(..., exists=True, file_okay=False, dir_okay=True),
    task_id: str = typer.Option(...),
) -> None:
    orch = Orchestrator.for_repo(repo)
    orch.init_repo_state()
    task = orch.log.get_task(task_id)
    if task is None:
        raise typer.Exit(code=2)
    wt = orch.workspace.worktree_path(task_id)
    verdict_path = orch.paths.artifacts_dir / task_id / "verdict.json"
    verdict = json.loads(verdict_path.read_text(encoding="utf-8")) if verdict_path.exists() else None
    print(
        json.dumps(
            {
                "task": task.model_dump(mode="json"),
                "worktree_path": str(wt),
                "verdict": verdict,
            },
            indent=2,
        )
    )


@app.command("task-diff")
def task_diff(
    repo: Path = typer.Option(..., exists=True, file_okay=False, dir_okay=True),
    task_id: str = typer.Option(...),
) -> None:
    orch = Orchestrator.for_repo(repo)
    orch.init_repo_state()
    wt = orch.workspace.worktree_path(task_id)
    if not wt.exists():
        raise typer.BadParameter("worktree does not exist for task_id")
    r = subprocess.run(["git", "diff"], cwd=str(wt), capture_output=True, text=True)
    print(r.stdout)


@app.command("task-logs")
def task_logs(
    repo: Path = typer.Option(..., exists=True, file_okay=False, dir_okay=True),
    task_id: str = typer.Option(...),
    gate: Optional[str] = typer.Option(None, help="Gate name (e.g. pytest). If omitted, prints verdict.json."),
    tail_chars: int = typer.Option(8000, help="How many characters from the end of the log to print"),
) -> None:
    orch = Orchestrator.for_repo(repo)
    orch.init_repo_state()
    if gate is None:
        verdict_path = orch.paths.artifacts_dir / task_id / "verdict.json"
        if not verdict_path.exists():
            raise typer.BadParameter("No verdict.json found for task_id")
        print(verdict_path.read_text(encoding="utf-8"))
        return
    log_path = orch.paths.artifacts_dir / task_id / "gates" / f"{gate}.log"
    if not log_path.exists():
        raise typer.BadParameter(f"No log found for gate {gate!r}")
    txt = log_path.read_text(encoding="utf-8", errors="replace")
    if len(txt) > tail_chars:
        txt = txt[-tail_chars:]
    print(txt)


@app.command("task-resume")
def task_resume(
    repo: Path = typer.Option(..., exists=True, file_okay=False, dir_okay=True),
    task_id: str = typer.Option(...),
    verify_profile: str = typer.Option("default"),
    target_branch: str = typer.Option("main"),
    max_repairs: int = typer.Option(5),
    agent: Optional[str] = typer.Option(None),
    agent_param: Optional[list[str]] = typer.Option(None),
) -> None:
    orch = Orchestrator.for_repo(repo)
    params: dict[str, str] = {}
    for item in agent_param or []:
        if "=" not in item:
            raise typer.BadParameter("agent-param must be key=value")
        k, v = item.split("=", 1)
        params[k] = v
    result = orch.run_task(
        task_id=task_id,
        verify_profile=verify_profile,
        target_branch=target_branch,
        max_repairs=max_repairs,
        agent=agent,
        agent_params=params or None,
    )
    print(json.dumps(result.model_dump(mode="json"), indent=2))
    raise typer.Exit(code=0 if result.status == "PASS" else 1)


@app.command("task-rollback")
def task_rollback(
    repo: Path = typer.Option(..., exists=True, file_okay=False, dir_okay=True),
    task_id: str = typer.Option(...),
    no_edit: bool = typer.Option(True, help="Use --no-edit on git revert"),
) -> None:
    orch = Orchestrator.for_repo(repo)
    merge_commit = orch.rollback_task(task_id=task_id, no_edit=no_edit)
    print(json.dumps({"rolled_back": merge_commit}, indent=2))


@app.command("task-clean")
def task_clean(
    repo: Path = typer.Option(..., exists=True, file_okay=False, dir_okay=True),
    task_id: str = typer.Option(...),
    delete_branch: bool = typer.Option(False, help="Also delete task branch task/<TASK_ID>"),
) -> None:
    orch = Orchestrator.for_repo(repo)
    orch.init_repo_state()
    orch.workspace.remove_worktree(task_id)
    if delete_branch:
        orch.workspace.delete_task_branch(task_id)
    print(json.dumps({"cleaned": task_id, "deleted_branch": delete_branch}, indent=2))

def main() -> None:
    app()


if __name__ == "__main__":
    main()


