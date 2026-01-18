from __future__ import annotations

import json
import subprocess
import time
from pathlib import Path
from typing import Optional

import typer
from rich import print

from code_assist.agents.registry import AgentRegistry
from code_assist.agents.planner_registry import PlannerRegistry
from code_assist.orchestrator.orchestrator import Orchestrator
from code_assist.orchestrator.models import Event, TaskPlan
from code_assist.orchestrator.metrics import compute_repo_metrics, compute_task_metrics
from code_assist.orchestrator.retention import prune_artifacts
from code_assist.orchestrator.worker_queue import FileWorkerQueue, WorkItem
from code_assist.orchestrator.budget import spent_usd_today, daily_budget_usd
from code_assist.orchestrator.processes import (
    list_managed_processes,
    load_managed_process,
    read_log_tail,
    start_managed_process,
    stop_managed_process,
)

app = typer.Typer(add_completion=False, help="code_assist: transactional orchestrator agent")


@app.command()
def init(
    repo: Path = typer.Option(..., exists=True, file_okay=False, dir_okay=True, help="Path to git repo"),
) -> None:
    """Initialize .code_assist state inside a repo (db, default profiles, directories)."""
    orch = Orchestrator.for_repo(repo)
    orch.init_repo_state()
    print(f"[green]Initialized[/green] orchestrator state in {repo}")


@app.command("config-show")
def config_show(
    repo: Path = typer.Option(..., exists=True, file_okay=False, dir_okay=True),
) -> None:
    orch = Orchestrator.for_repo(repo)
    orch.init_repo_state()
    from code_assist.orchestrator.config import load_config

    cfg, path = load_config(repo)
    print(json.dumps({"path": str(path) if path else None, "config": cfg.model_dump(mode="json")}, indent=2))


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
    follow: bool = typer.Option(False, "--follow", help="Stream events as they are appended"),
    poll_seconds: float = typer.Option(0.25, help="Polling interval for --follow"),
) -> None:
    orch = Orchestrator.for_repo(repo)
    orch.init_repo_state()
    if not follow:
        events = orch.log.list_events(task_id, limit=limit)
        print(json.dumps([e.model_dump(mode="json") for e in events], indent=2))
        return

    # Follow mode: print existing events as JSON lines, then stream new ones.
    after_id = 0
    existing = orch.log.list_events_since(task_id, after_id=after_id, limit=limit)
    for eid, e in existing:
        print(json.dumps({"event_id": eid, **e.model_dump(mode="json")}, ensure_ascii=False))
        after_id = max(after_id, eid)
    while True:
        new_events = orch.log.list_events_since(task_id, after_id=after_id)
        if not new_events:
            time.sleep(max(0.05, float(poll_seconds)))
            continue
        for eid, e in new_events:
            print(json.dumps({"event_id": eid, **e.model_dump(mode="json")}, ensure_ascii=False))
            after_id = max(after_id, eid)


@app.command("task-message")
def task_message(
    repo: Path = typer.Option(..., exists=True, file_okay=False, dir_okay=True),
    task_id: str = typer.Option(...),
    role: str = typer.Option("user", help="Message role (user|assistant|system)"),
    content: str = typer.Option(..., help="Message content"),
) -> None:
    """
    Append a human-in-loop message to the task event log.

    Agents can read these messages via the context pack (chat_history).
    """
    orch = Orchestrator.for_repo(repo)
    orch.init_repo_state()
    orch.log.append(
        # Stored as an Event so it streams like everything else.
        # The orchestrator will include recent messages in future context packs.
        # (No direct mutation of repo state.)
        Event(task_id=task_id, type="TASK_MESSAGE", payload={"role": role, "content": content})
    )
    print(json.dumps({"appended": True, "task_id": task_id, "role": role}, indent=2))


def _safe_artifact_key(s: str) -> str:
    # Mirror orchestrator artifact key behavior (avoid traversal/weird filenames).
    out = []
    for ch in (s or "").strip():
        if ch.isalnum() or ch in {"-", "_", "."}:
            out.append(ch)
        else:
            out.append("_")
    safe = "".join(out).strip("._-") or "x"
    return safe[:80]


def _write_oracle_human_artifact(*, orch: Orchestrator, task_id: str, kind: str, obj: dict) -> str:
    ts_ms = int(time.time() * 1000)
    safe_kind = _safe_artifact_key(kind)
    rel = f"oracle/human/{safe_kind}/{ts_ms}.json"
    path = (orch.paths.artifacts_dir / task_id / rel).resolve()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj, indent=2, ensure_ascii=False), encoding="utf-8")
    return str(path)


def _write_incident_artifact(*, orch: Orchestrator, task_id: str, kind: str, obj: dict) -> str:
    """
    Write an incident lifecycle artifact under:
      artifacts/<task_id>/incident/<kind>/<ts>.json
    """
    ts_ms = int(time.time() * 1000)
    safe_kind = _safe_artifact_key(kind)
    rel = f"incident/{safe_kind}/{ts_ms}.json"
    path = (orch.paths.artifacts_dir / task_id / rel).resolve()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj, indent=2, ensure_ascii=False), encoding="utf-8")
    return str(path)


@app.command("incident-create")
def incident_create(
    repo: Path = typer.Option(..., exists=True, file_okay=False, dir_okay=True),
    summary: str = typer.Option(..., help="Incident summary (what happened)"),
    severity: str = typer.Option("SEV2", help="Severity label (SEV1/SEV2/...)"),
    signals: Optional[str] = typer.Option(None, help="Optional JSON string of detected signals/metrics/log refs"),
) -> None:
    """
    Always-on incident loop (MVP): detect → triage → mitigate → learn → regression.

    Creates a new task with task_type=incident and stores a DETECT artifact + event.
    """
    orch = Orchestrator.for_repo(repo, agent="mock")
    orch.init_repo_state()
    task = orch.create_task(objective=f"Incident: {summary}", task_type="incident")
    sig_obj = None
    if signals:
        try:
            sig_obj = json.loads(signals)
        except Exception:
            sig_obj = {"raw": signals}
    payload = {"summary": summary, "severity": severity, "signals": sig_obj}
    artifact_path = _write_incident_artifact(orch=orch, task_id=task.task_id, kind="detect", obj={"task_id": task.task_id, **payload})
    orch.log.append(Event(task_id=task.task_id, type="INCIDENT_DETECTED", payload={"artifact_path": artifact_path, **payload}))
    # Also emit a TASK_MESSAGE for deterministic injection into context packs.
    orch.log.append(Event(task_id=task.task_id, type="TASK_MESSAGE", payload={"role": "system", "content": f"[INCIDENT_DETECTED] {summary}", "kind": "incident_detected"}))
    print(json.dumps({"created": True, "task_id": task.task_id, "artifact_path": artifact_path}, indent=2, ensure_ascii=False))


@app.command("incident-triage")
def incident_triage(
    repo: Path = typer.Option(..., exists=True, file_okay=False, dir_okay=True),
    task_id: str = typer.Option(...),
    triage: str = typer.Option(..., help="Triage notes (impact, suspected causes, next steps)"),
) -> None:
    orch = Orchestrator.for_repo(repo)
    orch.init_repo_state()
    artifact_path = _write_incident_artifact(orch=orch, task_id=task_id, kind="triage", obj={"task_id": task_id, "triage": triage})
    orch.log.append(Event(task_id=task_id, type="INCIDENT_TRIAGED", payload={"artifact_path": artifact_path}))
    orch.log.append(Event(task_id=task_id, type="TASK_MESSAGE", payload={"role": "assistant", "content": triage, "kind": "incident_triage"}))
    print(json.dumps({"recorded": True, "task_id": task_id, "artifact_path": artifact_path}, indent=2, ensure_ascii=False))


@app.command("incident-mitigate")
def incident_mitigate(
    repo: Path = typer.Option(..., exists=True, file_okay=False, dir_okay=True),
    task_id: str = typer.Option(...),
    mitigation: str = typer.Option(..., help="Mitigation steps taken (and rollback if applicable)"),
) -> None:
    orch = Orchestrator.for_repo(repo)
    orch.init_repo_state()
    artifact_path = _write_incident_artifact(orch=orch, task_id=task_id, kind="mitigate", obj={"task_id": task_id, "mitigation": mitigation})
    orch.log.append(Event(task_id=task_id, type="INCIDENT_MITIGATED", payload={"artifact_path": artifact_path}))
    orch.log.append(Event(task_id=task_id, type="TASK_MESSAGE", payload={"role": "assistant", "content": mitigation, "kind": "incident_mitigation"}))
    print(json.dumps({"recorded": True, "task_id": task_id, "artifact_path": artifact_path}, indent=2, ensure_ascii=False))


@app.command("incident-learn")
def incident_learn(
    repo: Path = typer.Option(..., exists=True, file_okay=False, dir_okay=True),
    task_id: str = typer.Option(...),
    learnings: str = typer.Option(..., help="What we learned + what to change (runbooks, alerts, tests)"),
) -> None:
    orch = Orchestrator.for_repo(repo)
    orch.init_repo_state()
    artifact_path = _write_incident_artifact(orch=orch, task_id=task_id, kind="learn", obj={"task_id": task_id, "learnings": learnings})
    orch.log.append(Event(task_id=task_id, type="INCIDENT_LEARNED", payload={"artifact_path": artifact_path}))
    orch.log.append(Event(task_id=task_id, type="TASK_MESSAGE", payload={"role": "assistant", "content": learnings, "kind": "incident_learnings"}))
    print(json.dumps({"recorded": True, "task_id": task_id, "artifact_path": artifact_path}, indent=2, ensure_ascii=False))


@app.command("incident-regression")
def incident_regression(
    repo: Path = typer.Option(..., exists=True, file_okay=False, dir_okay=True),
    task_id: str = typer.Option(...),
    regression: str = typer.Option(..., help="Link/description of the regression test added (trace/id/spec block/etc)"),
) -> None:
    orch = Orchestrator.for_repo(repo)
    orch.init_repo_state()
    artifact_path = _write_incident_artifact(orch=orch, task_id=task_id, kind="regression", obj={"task_id": task_id, "regression": regression})
    orch.log.append(Event(task_id=task_id, type="INCIDENT_REGRESSION_ADDED", payload={"artifact_path": artifact_path}))
    orch.log.append(Event(task_id=task_id, type="TASK_MESSAGE", payload={"role": "assistant", "content": regression, "kind": "incident_regression"}))
    print(json.dumps({"recorded": True, "task_id": task_id, "artifact_path": artifact_path}, indent=2, ensure_ascii=False))

@app.command("task-question")
def task_question(
    repo: Path = typer.Option(..., exists=True, file_okay=False, dir_okay=True),
    task_id: str = typer.Option(...),
    question: str = typer.Option(..., help="Question for the human oracle"),
    blocking: bool = typer.Option(True, help="If true, this question blocks promotion until answered"),
    sla_hours: Optional[float] = typer.Option(None, help="Optional SLA hint for the answer"),
) -> None:
    """
    Record a human-oracle question as both a durable artifact and an event.

    Also emits a TASK_MESSAGE with meta so it appears in context packs deterministically.
    """
    orch = Orchestrator.for_repo(repo)
    orch.init_repo_state()
    payload = {"question": question, "blocking": bool(blocking), "sla_hours": float(sla_hours) if sla_hours is not None else None}
    artifact_path = _write_oracle_human_artifact(orch=orch, task_id=task_id, kind="questions", obj={"task_id": task_id, **payload})
    orch.log.append(Event(task_id=task_id, type="ORACLE_QUESTION", payload={"artifact_path": artifact_path, **payload}))
    orch.log.append(
        Event(
            task_id=task_id,
            type="TASK_MESSAGE",
            payload={"role": "assistant", "content": question, "kind": "oracle_question", "blocking": bool(blocking), "sla_hours": sla_hours},
        )
    )
    print(json.dumps({"recorded": True, "task_id": task_id, "artifact_path": artifact_path}, indent=2, ensure_ascii=False))


@app.command("task-answer")
def task_answer(
    repo: Path = typer.Option(..., exists=True, file_okay=False, dir_okay=True),
    task_id: str = typer.Option(...),
    answer: str = typer.Option(..., help="Answer from the human oracle"),
    question_ref: Optional[str] = typer.Option(None, help="Optional question artifact path or ID this answers"),
) -> None:
    """
    Record a human-oracle answer as both a durable artifact and an event.

    Also emits a TASK_MESSAGE with meta so it appears in context packs deterministically.
    """
    orch = Orchestrator.for_repo(repo)
    orch.init_repo_state()
    payload = {"answer": answer, "question_ref": question_ref}
    artifact_path = _write_oracle_human_artifact(orch=orch, task_id=task_id, kind="answers", obj={"task_id": task_id, **payload})
    orch.log.append(Event(task_id=task_id, type="ORACLE_ANSWER", payload={"artifact_path": artifact_path, **payload}))
    orch.log.append(
        Event(
            task_id=task_id,
            type="TASK_MESSAGE",
            payload={"role": "user", "content": answer, "kind": "oracle_answer", "question_ref": question_ref},
        )
    )
    print(json.dumps({"recorded": True, "task_id": task_id, "artifact_path": artifact_path}, indent=2, ensure_ascii=False))


@app.command("oracle-trace-record")
def oracle_trace_record(
    repo: Path = typer.Option(..., exists=True, file_okay=False, dir_okay=True),
    trace_file: str = typer.Option("oracle/traces/recorded.jsonl", help="Repo-relative JSONL trace file to append to"),
    trace_id: Optional[str] = typer.Option(None, help="Optional trace case id; if omitted a timestamp-based id is used"),
    cwd: Optional[str] = typer.Option(None, help="Optional repo-relative cwd for running cmd"),
    cmd: list[str] = typer.Argument(..., help="Command to run (no shell). Example: python -c \"print('hi')\""),
) -> None:
    """
    Record a golden trace case by running a command and appending a JSONL entry under `oracle/traces/`.

    This is intentionally opt-in and writes to the repo (not artifacts). Be careful with PII.
    """
    if not cmd:
        raise typer.BadParameter("cmd is empty")
    repo = repo.resolve()
    run_cwd = (repo / cwd).resolve() if cwd else repo
    if not run_cwd.exists() or not run_cwd.is_dir():
        raise typer.BadParameter("cwd does not exist")

    p = subprocess.run(cmd, cwd=str(run_cwd), capture_output=True, text=True)
    tid = trace_id or f"recorded_{int(time.time() * 1000)}"
    entry = {
        "id": tid,
        "cmd": list(cmd),
        "cwd": cwd,
        "expect": {"return_code": int(p.returncode), "stdout": p.stdout, "stderr": p.stderr},
    }
    out_path = (repo / trace_file).resolve()
    if repo not in out_path.parents and out_path != repo:
        raise typer.BadParameter("trace_file must be within repo")
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with out_path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(entry, ensure_ascii=False) + "\n")
    print(json.dumps({"recorded": True, "trace_file": str(out_path), "id": tid}, indent=2, ensure_ascii=False))


@app.command("task-messages")
def task_messages(
    repo: Path = typer.Option(..., exists=True, file_okay=False, dir_okay=True),
    task_id: str = typer.Option(...),
    limit: int = typer.Option(50, help="Max number of TASK_MESSAGE events to print"),
) -> None:
    orch = Orchestrator.for_repo(repo)
    orch.init_repo_state()
    events = orch.log.list_events(task_id, limit=int(limit))
    msgs = [e.model_dump(mode="json") for e in events if e.type == "TASK_MESSAGE"]
    print(json.dumps(msgs, indent=2, ensure_ascii=False))


@app.command("task-process-start")
def task_process_start(
    repo: Path = typer.Option(..., exists=True, file_okay=False, dir_okay=True),
    task_id: str = typer.Option(...),
    name: str = typer.Option("app", help="Process name scoped to this task"),
    cmd: list[str] = typer.Argument(..., help="Command to run (no shell). Example: python -m http.server 8000"),
) -> None:
    orch = Orchestrator.for_repo(repo)
    orch.init_repo_state()
    task = orch.log.get_task(task_id)
    if task is None:
        raise typer.BadParameter("unknown task_id")
    wt = orch.workspace.worktree_path(task_id)
    if not wt.exists():
        raise typer.BadParameter("worktree does not exist for task_id")
    orch.policy.validate_command(cmd, kind="process", task_type=task.task_type)
    mp = start_managed_process(
        repo_state_dir=orch.paths.state_dir,
        artifacts_dir=orch.paths.artifacts_dir,
        task_id=task_id,
        name=name,
        cmd=cmd,
        cwd=wt,
    )
    orch.log.append(
        Event(
            task_id=task_id,
            type="PROCESS_STARTED",
            payload={"name": name, "pid": mp.pid, "pgid": mp.pgid, "cmd": cmd, "cwd": str(wt), "log_path": mp.log_path},
        )
    )
    print(json.dumps({"started": mp.model_dump()}, indent=2))


@app.command("task-process-list")
def task_process_list(
    repo: Path = typer.Option(..., exists=True, file_okay=False, dir_okay=True),
    task_id: str = typer.Option(...),
) -> None:
    orch = Orchestrator.for_repo(repo)
    orch.init_repo_state()
    procs = [p.model_dump() for p in list_managed_processes(repo_state_dir=orch.paths.state_dir, task_id=task_id)]
    print(json.dumps(procs, indent=2))


@app.command("task-process-stop")
def task_process_stop(
    repo: Path = typer.Option(..., exists=True, file_okay=False, dir_okay=True),
    task_id: str = typer.Option(...),
    name: str = typer.Option("app"),
    timeout_seconds: float = typer.Option(2.0),
    force: bool = typer.Option(False, "--force", help="Stop even if PID identity checks fail."),
) -> None:
    orch = Orchestrator.for_repo(repo)
    orch.init_repo_state()
    res = stop_managed_process(
        repo_state_dir=orch.paths.state_dir,
        task_id=task_id,
        name=name,
        timeout_seconds=float(timeout_seconds),
        force=bool(force),
    )
    orch.log.append(Event(task_id=task_id, type="PROCESS_STOPPED", payload={"name": name, **res}))
    print(json.dumps(res, indent=2))


@app.command("task-process-logs")
def task_process_logs(
    repo: Path = typer.Option(..., exists=True, file_okay=False, dir_okay=True),
    task_id: str = typer.Option(...),
    name: str = typer.Option("app"),
    tail_chars: int = typer.Option(8000),
) -> None:
    orch = Orchestrator.for_repo(repo)
    orch.init_repo_state()
    mp = load_managed_process(repo_state_dir=orch.paths.state_dir, task_id=task_id, name=name)
    if mp is None:
        raise typer.BadParameter("unknown process name for task")
    # Safety: only allow reading logs under artifacts/<TASK_ID>/processes/.
    expected_root = (orch.paths.artifacts_dir / task_id / "processes").resolve()
    lp = Path(mp.log_path).resolve()
    try:
        lp.relative_to(expected_root)
    except Exception:
        raise typer.BadParameter("refusing to read log_path outside task artifacts")
    txt = read_log_tail(log_path=lp, tail_chars=int(tail_chars))
    print(txt)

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
    act_on_pass: bool = typer.Option(
        False,
        "--act-on-pass",
        help="If baseline verification passes, still call an agent to attempt accomplishing the objective (useful for docs/chore tasks).",
    ),
    export_artifacts_dir: Optional[Path] = typer.Option(None, help="Optional directory to export task artifacts (CI-friendly)"),
    promote_mode: str = typer.Option("merge", help="Promotion mode: merge|pr"),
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
        act_on_pass=act_on_pass,
        export_artifacts_dir=export_artifacts_dir,
        promote_mode=promote_mode,
    )
    print(json.dumps(result.model_dump(mode="json"), indent=2))
    raise typer.Exit(code=0 if result.status == "PASS" else 1)


@app.command("agent-list")
def agent_list() -> None:
    reg = AgentRegistry()
    print(json.dumps([a.__dict__ for a in reg.list()], indent=2))


@app.command("planner-list")
def planner_list() -> None:
    reg = PlannerRegistry()
    print(json.dumps([p.__dict__ for p in reg.list()], indent=2))


@app.command("task-plan")
def task_plan(
    repo: Path = typer.Option(..., exists=True, file_okay=False, dir_okay=True),
    task_id: str = typer.Option(...),
    verify_profile: str = typer.Option("default", help="Default verification profile for plan nodes"),
    max_repairs: int = typer.Option(5, help="Default max repair budget per node"),
    planner: str = typer.Option("mock_planner", help="Planner agent name (mock_planner|openai_compat_planner)"),
    planner_param: Optional[list[str]] = typer.Option(None, help="Planner param(s) as key=value (repeatable)"),
    plan_path: Optional[Path] = typer.Option(None, exists=True, help="Optional JSON plan file to load instead of calling a planner agent"),
    overwrite: bool = typer.Option(False, help="Overwrite an existing stored plan"),
) -> None:
    orch = Orchestrator.for_repo(repo)
    orch.init_repo_state()
    if plan_path is not None:
        raw = json.loads(plan_path.read_text(encoding="utf-8"))
        plan = TaskPlan.model_validate(raw)
        plan.task_id = task_id
        orch.set_plan(task_id=task_id, plan=plan)
        print(json.dumps(plan.model_dump(mode="json"), indent=2))
        return
    params: dict[str, str] = {}
    for item in planner_param or []:
        if "=" not in item:
            raise typer.BadParameter("planner-param must be key=value")
        k, v = item.split("=", 1)
        params[k] = v
    plan = orch.plan_task(
        task_id=task_id,
        planner=planner,
        planner_params=params or None,
        verify_profile=verify_profile,
        max_repairs=max_repairs,
        overwrite=overwrite,
    )
    print(json.dumps(plan.model_dump(mode="json"), indent=2))


@app.command("task-run-dag")
def task_run_dag(
    repo: Path = typer.Option(..., exists=True, file_okay=False, dir_okay=True),
    task_id: str = typer.Option(...),
    verify_profile: str = typer.Option("default", help="Final verification profile (also used by default plans)"),
    target_branch: str = typer.Option("main", help="Branch to promote into on success"),
    max_repairs: int = typer.Option(5, help="Default max repairs for a default plan (and for planners that use it)"),
    agent: Optional[str] = typer.Option(None, help="Optional work agent to generate proposals (mock|openai_compat)"),
    agent_param: Optional[list[str]] = typer.Option(None, help="Agent param override(s) as key=value (repeatable)."),
    act_on_pass: bool = typer.Option(
        False,
        "--act-on-pass",
        help="If node baseline verification passes, still call an agent to attempt accomplishing the objective (useful for docs/chore tasks).",
    ),
    export_artifacts_dir: Optional[Path] = typer.Option(None, help="Optional directory to export task artifacts (CI-friendly)"),
    promote_mode: str = typer.Option("merge", help="Promotion mode: merge|pr"),
) -> None:
    orch = Orchestrator.for_repo(repo)
    params: dict[str, str] = {}
    for item in agent_param or []:
        if "=" not in item:
            raise typer.BadParameter("agent-param must be key=value")
        k, v = item.split("=", 1)
        params[k] = v
    result = orch.run_task_dag(
        task_id=task_id,
        verify_profile=verify_profile,
        target_branch=target_branch,
        max_repairs=max_repairs,
        agent=agent,
        agent_params=params or None,
        act_on_pass=act_on_pass,
        export_artifacts_dir=export_artifacts_dir,
        promote_mode=promote_mode,
    )
    print(json.dumps(result.model_dump(mode="json"), indent=2))
    raise typer.Exit(code=0 if result.status == "PASS" else 1)

@app.command("agent-stats")
def agent_stats(
    repo: Path = typer.Option(..., exists=True, file_okay=False, dir_okay=True),
) -> None:
    orch = Orchestrator.for_repo(repo)
    orch.init_repo_state()
    print(json.dumps(orch.log.list_agent_stats(), indent=2))

@app.command("metrics")
def metrics(
    repo: Path = typer.Option(..., exists=True, file_okay=False, dir_okay=True),
    task_id: Optional[str] = typer.Option(None, help="If set, compute metrics for a single task"),
) -> None:
    """
    Compute lightweight metrics from the event log (best-effort).
    """
    orch = Orchestrator.for_repo(repo)
    orch.init_repo_state()
    if task_id:
        tm = compute_task_metrics(log=orch.log, task_id=task_id)
        print(json.dumps(tm.model_dump(), indent=2))
        return
    rm = compute_repo_metrics(log=orch.log)
    print(json.dumps(rm, indent=2))

@app.command("budget")
def budget(
    repo: Path = typer.Option(..., exists=True, file_okay=False, dir_okay=True),
) -> None:
    """
    Show today's spend vs configured daily limit (best-effort).
    """
    orch = Orchestrator.for_repo(repo)
    orch.init_repo_state()
    db_path = orch.paths.db_path
    spent = spent_usd_today(db_path=db_path)
    limit = daily_budget_usd()
    print(json.dumps({"day_budget_usd": limit, "spent_usd_today": spent, "remaining_usd": max(0.0, limit - spent)}, indent=2))


@app.command("ci-matrix")
def ci_matrix(
    os: list[str] = typer.Option(["ubuntu-latest"], help="OS list for CI matrix (repeatable): --os ubuntu-latest --os macos-latest"),
    python: list[str] = typer.Option(["3.12"], help="Python version list for CI matrix (repeatable): --python 3.12"),
    node: list[str] = typer.Option(["20"], help="Node version list for CI matrix (repeatable): --node 20"),
    verify_profile: list[str] = typer.Option(["default"], help="Verify profile list (repeatable): --verify-profile default"),
) -> None:
    """
    Emit a GitHub-Actions-friendly matrix JSON object.

    Each job should:
    - checkout the repo
    - setup-python to matrix.python (and setup-node to matrix.node)
    - run `code-assist task-run` or `code-assist task-run-dag` with matrix.verify_profile
    """
    include: list[dict[str, str]] = []
    for o in os:
        for py in python:
            for nd in node:
                for vp in verify_profile:
                    include.append({"os": str(o), "python": str(py), "node": str(nd), "verify_profile": str(vp)})
    print(json.dumps({"include": include}, indent=2))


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

@app.command("task-open")
def task_open(
    repo: Path = typer.Option(..., exists=True, file_okay=False, dir_okay=True),
    task_id: str = typer.Option(...),
) -> None:
    """
    Print the worktree path + branch + last verdict summary for a task.
    """
    orch = Orchestrator.for_repo(repo)
    orch.init_repo_state()
    wt = orch.workspace.worktree_path(task_id)
    verdict_path = orch.paths.artifacts_dir / task_id / "verdict.json"
    verdict = json.loads(verdict_path.read_text(encoding="utf-8")) if verdict_path.exists() else None
    branch = f"task/{task_id}"
    print(
        json.dumps(
            {
                "task_id": task_id,
                "worktree_path": str(wt),
                "branch": branch,
                "verdict": verdict,
            },
            indent=2,
        )
    )


@app.command("task-logs")
def task_logs(
    repo: Path = typer.Option(..., exists=True, file_okay=False, dir_okay=True),
    task_id: str = typer.Option(...),
    gate: Optional[str] = typer.Option(None, help="Gate name (e.g. pytest). If omitted, prints verdict.json."),
    tail_chars: int = typer.Option(8000, help="How many characters from the end of the log to print"),
    follow: bool = typer.Option(False, "--follow", help="Follow the log output (best-effort)"),
    poll_seconds: float = typer.Option(0.25, help="Polling interval for --follow"),
) -> None:
    orch = Orchestrator.for_repo(repo)
    orch.init_repo_state()
    if gate is None:
        verdict_path = orch.paths.artifacts_dir / task_id / "verdict.json"
        if not follow:
            if not verdict_path.exists():
                raise typer.BadParameter("No verdict.json found for task_id")
            print(verdict_path.read_text(encoding="utf-8"))
            return
        last = ""
        while True:
            if verdict_path.exists():
                txt = verdict_path.read_text(encoding="utf-8", errors="replace")
                if txt != last:
                    last = txt
                    if len(txt) > tail_chars:
                        txt = txt[-tail_chars:]
                    print(txt)
            time.sleep(max(0.05, float(poll_seconds)))
    log_path = orch.paths.artifacts_dir / task_id / "gates" / f"{gate}.log"
    if not follow:
        if not log_path.exists():
            raise typer.BadParameter(f"No log found for gate {gate!r}")
        txt = log_path.read_text(encoding="utf-8", errors="replace")
        if len(txt) > tail_chars:
            txt = txt[-tail_chars:]
        print(txt)
        return

    # Follow gate log (note: verification writes logs at gate completion today, so this is best-effort).
    pos = 0
    while True:
        if log_path.exists():
            with log_path.open("r", encoding="utf-8", errors="replace") as f:
                f.seek(pos)
                chunk = f.read()
                pos = f.tell()
            if chunk:
                # Keep output bounded in case a single write is huge.
                if len(chunk) > tail_chars:
                    chunk = chunk[-tail_chars:]
                print(chunk, end="")
        time.sleep(max(0.05, float(poll_seconds)))


@app.command("task-prune")
def task_prune(
    repo: Path = typer.Option(..., exists=True, file_okay=False, dir_okay=True),
    keep_last: int = typer.Option(25, help="Keep the most recent N task worktrees/artifacts"),
    delete_branches: bool = typer.Option(False, help="Also delete task/<TASK_ID> branches for pruned tasks"),
    compress_logs: bool = typer.Option(True, help="Gzip gate logs for kept tasks"),
) -> None:
    """
    Cleanup old worktrees + artifacts with conservative defaults.
    """
    orch = Orchestrator.for_repo(repo)
    orch.init_repo_state()

    # Determine ordering by artifact mtime (acts as "last touched" heuristic).
    artifacts_dir = orch.paths.artifacts_dir
    task_dirs = [p for p in artifacts_dir.iterdir() if p.is_dir() and p.name.startswith("T-")] if artifacts_dir.exists() else []
    task_dirs.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    keep = {p.name for p in task_dirs[: max(0, int(keep_last))]}
    prune = [p.name for p in task_dirs if p.name not in keep]

    # Prune worktrees/artifacts.
    deleted_worktrees = 0
    deleted_artifacts = 0
    deleted_branches_n = 0
    for tid in prune:
        wt = orch.workspace.worktree_path(tid)
        if wt.exists():
            orch.workspace.remove_worktree(tid)
            deleted_worktrees += 1
        ad = orch.paths.artifacts_dir / tid
        if ad.exists():
            import shutil

            shutil.rmtree(ad, ignore_errors=True)
            deleted_artifacts += 1
        if delete_branches:
            orch.workspace.delete_task_branch(tid)
            deleted_branches_n += 1

    # Compress logs for kept tasks (best-effort).
    if compress_logs:
        from code_assist.orchestrator.retention import compress_gate_logs

        for tid in keep:
            compress_gate_logs(artifacts_dir=orch.paths.artifacts_dir, task_id=tid)

    print(
        json.dumps(
            {
                "kept": sorted(list(keep)),
                "pruned": prune,
                "deleted_worktrees": deleted_worktrees,
                "deleted_artifacts": deleted_artifacts,
                "deleted_branches": deleted_branches_n,
            },
            indent=2,
        )
    )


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

@app.command("artifact-prune")
def artifact_prune(
    repo: Path = typer.Option(..., exists=True, file_okay=False, dir_okay=True),
    keep_last: int = typer.Option(25, help="Keep the most recent N task artifact directories"),
    max_age_days: Optional[int] = typer.Option(None, help="Also remove artifact directories older than N days"),
    compress_logs: bool = typer.Option(True, help="Gzip gate logs for kept tasks"),
) -> None:
    orch = Orchestrator.for_repo(repo)
    orch.init_repo_state()
    res = prune_artifacts(
        artifacts_dir=orch.paths.artifacts_dir,
        keep_last=keep_last,
        max_age_days=max_age_days,
        compress_logs=compress_logs,
    )
    print(json.dumps(res.model_dump(), indent=2))


@app.command("worker-enqueue")
def worker_enqueue(
    repo: Path = typer.Option(..., exists=True, file_okay=False, dir_okay=True),
    task_id: str = typer.Option(...),
    type: str = typer.Option("task-run", help="task-run|task-run-dag"),
    verify_profile: str = typer.Option("default"),
    target_branch: str = typer.Option("main"),
    max_repairs: int = typer.Option(5),
    agent: Optional[str] = typer.Option(None),
    act_on_pass: bool = typer.Option(False, "--act-on-pass"),
) -> None:
    orch = Orchestrator.for_repo(repo)
    orch.init_repo_state()
    q = FileWorkerQueue(repo / ".code_assist" / "queue.jsonl")
    q.enqueue(
        WorkItem(
            repo=str(repo),
            task_id=task_id,
            type=type,  # type: ignore[arg-type]
            verify_profile=verify_profile,
            target_branch=target_branch,
            max_repairs=max_repairs,
            agent=agent,
            act_on_pass=act_on_pass,
        )
    )
    print(json.dumps({"enqueued": task_id, "queue_path": str(q.path)}, indent=2))


@app.command("worker-run-next")
def worker_run_next(
    repo: Path = typer.Option(..., exists=True, file_okay=False, dir_okay=True),
) -> None:
    orch = Orchestrator.for_repo(repo)
    orch.init_repo_state()
    q = FileWorkerQueue(repo / ".code_assist" / "queue.jsonl")
    item = q.dequeue()
    if item is None:
        print(json.dumps({"ran": False, "reason": "queue_empty"}, indent=2))
        raise typer.Exit(code=0)
    wrepo = Path(item.repo)
    orch2 = Orchestrator.for_repo(wrepo, agent=item.agent)
    orch2.init_repo_state()
    if item.type == "task-run-dag":
        v = orch2.run_task_dag(
            task_id=item.task_id,
            verify_profile=item.verify_profile,
            target_branch=item.target_branch,
            max_repairs=item.max_repairs,
            agent=item.agent,
            act_on_pass=item.act_on_pass,
        )
    else:
        v = orch2.run_task(
            task_id=item.task_id,
            verify_profile=item.verify_profile,
            target_branch=item.target_branch,
            max_repairs=item.max_repairs,
            agent=item.agent,
            act_on_pass=item.act_on_pass,
        )
    print(json.dumps({"ran": True, "item": item.model_dump(), "verdict": v.model_dump(mode="json")}, indent=2))
    raise typer.Exit(code=0 if v.status == "PASS" else 1)

def main() -> None:
    app()


if __name__ == "__main__":
    main()


