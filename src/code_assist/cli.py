from __future__ import annotations

import json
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


def main() -> None:
    app()


if __name__ == "__main__":
    main()


