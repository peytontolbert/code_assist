from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Optional

import typer
from rich import print as rich_print

from code_assist.agents.registry import AgentRegistry
from code_assist.agents.planner_registry import PlannerRegistry
from code_assist.orchestrator.orchestrator import Orchestrator
from code_assist.orchestrator.models import Event, SandboxSpec, TaskPlan
from code_assist.orchestrator.metrics import compute_repo_metrics, compute_task_metrics
from code_assist.orchestrator.retention import prune_artifacts
from code_assist.orchestrator.venv_retention import prune_venvs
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

_RUNNER_ENV_VAR = "CODE_ASSIST_RUNNER_PYTHON"


def _apply_configured_runner_python_env(*, repo: Path) -> None:
    """
    DRY helper: if repo config sets hf_local.runner_python, export it for this process.
    """
    try:
        from code_assist.orchestrator.config import load_config

        cfg, _ = load_config(repo)
        rp = getattr(getattr(cfg, "hf_local", None), "runner_python", None)
        if rp:
            os.environ[_RUNNER_ENV_VAR] = str(rp)
    except Exception:
        pass

def _echo_json(obj: object, *, indent: int | None = 2, ensure_ascii: bool = False) -> None:
    """
    Emit JSON without terminal wrapping.

    Important: rich's print can wrap long lines, which corrupts JSON output (breaking CLI consumers/tests).
    """
    typer.echo(json.dumps(obj, indent=indent, ensure_ascii=ensure_ascii))


def _python_can_import(python_exe: str, modules: list[str], *, timeout_seconds: float = 12.0) -> bool:
    """
    Best-effort probe used to select a background runner interpreter for optional-dep agents.
    Avoids getting stuck in long model loads; only checks imports.
    """
    if not python_exe:
        return False
    try:
        cmd = [python_exe, "-c", "import " + ", ".join(modules)]
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout_seconds)
        return p.returncode == 0
    except Exception:
        return False


def _pick_background_python(*, agent: str, planner: str) -> str:
    """
    Pick an interpreter for detached runs.

    Motivation: users may have `code-assist` installed into a lightweight env (no torch),
    but want background runs to use `hf_local`/`hf_local_planner` which require torch+transformers.
    """
    requested = (os.environ.get(_RUNNER_ENV_VAR) or "").strip()
    if requested:
        return requested

    # Default: current interpreter.
    candidates: list[str] = [sys.executable]

    # Heuristic: if running under conda base, check for a sibling env
    # `envs/code_assist_runtime/bin/python` first, then `envs/ai/bin/python`.
    try:
        root = Path(sys.executable).resolve().parents[1]  # e.g. ~/miniconda3
        ai = (root / "envs" / "ai" / "bin" / "python").resolve()
        runtime = (root / "envs" / "code_assist_runtime" / "bin" / "python").resolve()
        # Prefer code_assist_runtime over ai if both exist.
        if ai.exists():
            candidates.insert(0, str(ai))
        if runtime.exists():
            candidates.insert(0, str(runtime))
    except Exception:
        pass

    need_hf = (agent or "").strip() == "hf_local" or (planner or "").strip() == "hf_local_planner"
    if not need_hf:
        return candidates[0]

    for py in candidates:
        # transformers/torch import is the real requirement for hf_local stacks.
        if _python_can_import(py, ["torch", "transformers"]):
            return py
    return candidates[0]


@app.command()
def init(
    repo: Path = typer.Option(..., exists=True, file_okay=False, dir_okay=True, help="Path to git repo"),
) -> None:
    """Initialize .code_assist state inside a repo (db, default profiles, directories)."""
    orch = Orchestrator.for_repo(repo)
    orch.init_repo_state()
    rich_print(f"[green]Initialized[/green] orchestrator state in {repo}")


@app.command("config-show")
def config_show(
    repo: Path = typer.Option(..., exists=True, file_okay=False, dir_okay=True),
) -> None:
    orch = Orchestrator.for_repo(repo)
    orch.init_repo_state()
    from code_assist.orchestrator.config import load_config

    cfg, path = load_config(repo)
    _echo_json({"path": str(path) if path else None, "config": cfg.model_dump(mode="json")})


@app.command("task-create")
def task_create(
    repo: Path = typer.Option(..., exists=True, file_okay=False, dir_okay=True),
    objective: str = typer.Option(..., help="High-level objective for the task"),
    task_type: str = typer.Option("bugfix", help="Task type key (bugfix/refactor/migration/...)"),
    run: bool = typer.Option(
        True,
        "--run/--no-run",
        help="If enabled, start running immediately after creation (DAG runner). Use --no-run to only create.",
    ),
    wait: bool = typer.Option(
        False,
        "--wait/--no-wait",
        help="If running, wait for completion (prints verdict). Default: --no-wait (spawn background run and return immediately).",
    ),
    agent: str = typer.Option("hf_local", help="Work agent for generation (hf_local|openai_compat)"),
    planner: str = typer.Option("hf_local_planner", help="Planner agent for DAG planning (hf_local_planner|openai_compat_planner)"),
    auto_plan: bool = typer.Option(True, "--auto-plan/--no-auto-plan", help="If no stored plan exists, call planner before default plan."),
    act_on_pass: bool = typer.Option(
        True,
        "--act-on-pass/--no-act-on-pass",
        help="If baseline verification passes, still call the agent (recommended for docs/chore tasks).",
    ),
    promote_mode: str = typer.Option(
        "pr",
        help="On PASS, how to promote changes: pr (write PR instructions + branch) | merge (merge to target branch). Default: pr.",
    ),
) -> None:
    orch = Orchestrator.for_repo(repo)
    orch.init_repo_state()
    _apply_configured_runner_python_env(repo=repo)
    task = orch.create_task(objective=objective, task_type=task_type)
    out: dict[str, object] = {"task": task.model_dump(mode="json")}
    if run:
        if wait:
            # If hf_local/hf_local_planner is requested, ensure we use the right Python env
            requested_agent = (agent or "").strip()
            requested_planner = (planner or "").strip()
            # If auto_plan is enabled and no planner specified, check config to see if it would default to hf_local_planner
            might_use_hf_planner = False
            if bool(auto_plan) and not requested_planner:
                # Quick check: if OpenAI is disabled, auto_plan will default to hf_local_planner
                try:
                    from code_assist.orchestrator.config import load_config
                    cfg, _ = load_config(repo)
                    if not cfg.openai.enabled:
                        might_use_hf_planner = True
                except Exception:
                    pass  # If we can't check config, be conservative and assume it might
            
            if requested_agent == "hf_local" or requested_planner == "hf_local_planner" or might_use_hf_planner:
                runner_py = _pick_background_python(agent=requested_agent, planner=requested_planner or ("hf_local_planner" if might_use_hf_planner else ""))
                if runner_py != sys.executable:
                    # Need to re-execute in the correct Python environment
                    cmd = [
                        runner_py,
                        "-m",
                        "code_assist.cli",
                        "task-run-dag",
                        "--repo",
                        str(repo),
                        "--task-id",
                        task.task_id,
                        "--verify-profile",
                        "default",
                        "--target-branch",
                        "main",
                        "--max-repairs",
                        "5",
                        "--auto-plan" if bool(auto_plan) else "--no-auto-plan",
                        "--act-on-pass" if bool(act_on_pass) else "",
                        "--promote-mode",
                        str(promote_mode or "pr"),
                    ]
                    if agent:
                        cmd.extend(["--agent", agent])
                    if planner:
                        cmd.extend(["--planner", planner])
                    cmd = [c for c in cmd if c]
                    result = subprocess.run(cmd, cwd=str(repo), env=os.environ.copy())
                    verdict = orch.log.get_task(task.task_id)
                    if verdict is None:
                        raise typer.Exit(code=1)
                    # Parse verdict from task status
                    verdict_path = orch.paths.artifacts_dir / task.task_id / "verdict.json"
                    if verdict_path.exists():
                        import json
                        verdict_data = json.loads(verdict_path.read_text(encoding="utf-8"))
                        from code_assist.orchestrator.models import Verdict
                        verdict = Verdict.model_validate(verdict_data)
                    else:
                        from code_assist.orchestrator.models import Verdict
                        verdict = Verdict(task_id=task.task_id, status="FAIL" if result.returncode != 0 else "PASS")
                    out["verdict"] = verdict.model_dump(mode="json")
                    try:
                        t2 = orch.log.get_task(task.task_id)
                        if t2 is not None:
                            out["task"] = t2.model_dump(mode="json")
                    except Exception:
                        pass
                    _echo_json(out)
                    raise typer.Exit(code=0 if verdict.status == "PASS" else 1)
            
            verdict = orch.run_task_dag(
                task_id=task.task_id,
                verify_profile="default",
                target_branch="main",
                max_repairs=5,
                agent=(agent.strip() if agent else None),
                act_on_pass=bool(act_on_pass),
                auto_plan=bool(auto_plan),
                planner=(planner.strip() if planner else None),
                planner_params=None,
                promote_mode=str(promote_mode or "pr"),
            )
            out["verdict"] = verdict.model_dump(mode="json")
            # Refresh task after run so CLI output reflects terminal status.
            try:
                t2 = orch.log.get_task(task.task_id)
                if t2 is not None:
                    out["task"] = t2.model_dump(mode="json")
            except Exception:
                pass
        else:
            # Spawn a detached run so the console isn't "stuck" on long local HF inference.
            # Write logs into the task artifacts dir so UI/ops can inspect.
            log_dir = (orch.paths.artifacts_dir / task.task_id).resolve()
            log_dir.mkdir(parents=True, exist_ok=True)
            log_path = log_dir / "run_background.log"
            runner_py = _pick_background_python(agent=str(agent or ""), planner=str(planner or ""))
            cmd = [
                runner_py,
                "-m",
                "code_assist.cli",
                "task-run-dag",
                "--repo",
                str(repo),
                "--task-id",
                task.task_id,
                "--agent",
                (agent.strip() if agent else "hf_local"),
                "--planner",
                (planner.strip() if planner else "hf_local_planner"),
                "--verify-profile",
                "default",
                "--target-branch",
                "main",
                "--max-repairs",
                "5",
                "--auto-plan" if bool(auto_plan) else "--no-auto-plan",
                "--act-on-pass" if bool(act_on_pass) else "",
                "--promote-mode",
                str(promote_mode or "pr"),
            ]
            cmd = [c for c in cmd if c]
            with log_path.open("a", encoding="utf-8") as f:
                env = os.environ.copy()
                # Prefer the 24GB GPUs (0,1) by default; can be overridden via CODE_ASSIST_CUDA_VISIBLE_DEVICES.
                env["CUDA_VISIBLE_DEVICES"] = str(env.get("CODE_ASSIST_CUDA_VISIBLE_DEVICES") or "0,1")
                proc = subprocess.Popen(
                    cmd,
                    cwd=str(repo),
                    stdout=f,
                    stderr=subprocess.STDOUT,
                    env=env,
                    start_new_session=True,
                )
            out["background"] = {"pid": int(proc.pid), "log_path": str(log_path), "cmd": cmd}
    _echo_json(out)


@app.command("task-list")
def task_list(
    repo: Path = typer.Option(..., exists=True, file_okay=False, dir_okay=True),
) -> None:
    orch = Orchestrator.for_repo(repo)
    orch.init_repo_state()
    tasks = orch.log.list_tasks()
    _echo_json([t.model_dump(mode="json") for t in tasks])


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
        _echo_json([e.model_dump(mode="json") for e in events])
        return

    # Follow mode: print existing events as JSON lines, then stream new ones.
    after_id = 0
    existing = orch.log.list_events_since(task_id, after_id=after_id, limit=limit)
    for eid, e in existing:
        _echo_json({"event_id": eid, **e.model_dump(mode="json")}, indent=None, ensure_ascii=False)
        after_id = max(after_id, eid)
    while True:
        new_events = orch.log.list_events_since(task_id, after_id=after_id)
        if not new_events:
            time.sleep(max(0.05, float(poll_seconds)))
            continue
        for eid, e in new_events:
            _echo_json({"event_id": eid, **e.model_dump(mode="json")}, indent=None, ensure_ascii=False)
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
    _echo_json({"appended": True, "task_id": task_id, "role": role})


@app.command("skill-transfer")
def skill_transfer(
    repo: Path = typer.Option(..., exists=True, file_okay=False, dir_okay=True),
    skill_id: str = typer.Option(..., help="Skill artifact id (e.g. S-xxxx)"),
    target_branch: str = typer.Option("main", help="Base branch to replay skill on (clean worktree)"),
    verify_profile: Optional[str] = typer.Option(None, help="Verify profile name (defaults to skill's verifier_profile or general_strict)"),
    matrix_profile: list[str] = typer.Option(
        [],
        "--matrix-profile",
        help="Repeat to run a transfer matrix across verify profiles: --matrix-profile general_strict --matrix-profile python_strict",
    ),
    sandbox: Optional[str] = typer.Option(
        None,
        "--sandbox",
        help='Override sandbox for this transfer run (local|docker|docker:<image>, e.g. "docker:python:3.12-slim")',
    ),
    matrix_sandbox: list[str] = typer.Option(
        [],
        "--matrix-sandbox",
        help='Repeat to run a transfer matrix across sandboxes: --matrix-sandbox local --matrix-sandbox "docker:python:3.12-slim"',
    ),
    use_skill_regression: bool = typer.Option(
        False,
        "--use-skill-regression",
        help="Run the skill's stored regression suite (transfer_profiles x transfer_sandboxes) instead of an ad-hoc profile/sandbox selection.",
    ),
    force: bool = typer.Option(False, "--force", help="Run even if stored preconditions mismatch"),
) -> None:
    """
    Replay a promoted skill artifact on a clean worktree and record a transfer verification run.
    """
    orch = Orchestrator.for_repo(repo)
    orch.init_repo_state()

    def _parse_sandbox_variant(raw: str | None) -> SandboxSpec | None:
        s = str(raw or "").strip()
        if not s:
            return None
        if s == "local":
            return SandboxSpec(type="local")
        if s == "docker":
            return SandboxSpec(type="docker")
        if s.startswith("docker:"):
            img = s.split(":", 1)[1].strip()
            sb = SandboxSpec(type="docker")
            if img:
                sb.image = img
            return sb
        return SandboxSpec(type="local")

    if use_skill_regression and not (matrix_profile or matrix_sandbox or verify_profile or sandbox):
        res = orch.run_skill_regression(skill_id=skill_id, target_branch=target_branch, force=force)
    elif matrix_profile or matrix_sandbox:
        # Default profile for matrix runs: explicit verify_profile > skill's verifier_profile > general_strict.
        profiles = list(matrix_profile)
        if not profiles:
            base = verify_profile
            if not base:
                if orch.knowledge is None:
                    raise typer.Exit(code=2)
                sk = orch.knowledge.get_skill_artifact(skill_id=skill_id)
                base = str((sk or {}).get("verifier_profile") or "").strip() if isinstance(sk, dict) else ""
            profiles = [base or "general_strict"]
        res = orch.run_skill_transfer_matrix(
            skill_id=skill_id,
            target_branch=target_branch,
            verify_profiles=profiles,
            force=force,
            sandbox_variants=list(matrix_sandbox) if matrix_sandbox else None,
        )
    else:
        res = orch.run_skill_transfer(
            skill_id=skill_id,
            target_branch=target_branch,
            verify_profile=verify_profile,
            force=force,
            sandbox_override=_parse_sandbox_variant(sandbox),
        )
    _echo_json(res, ensure_ascii=False)


@app.command("skill-transfer-list")
def skill_transfer_list(
    repo: Path = typer.Option(..., exists=True, file_okay=False, dir_okay=True),
    skill_id: str = typer.Option(...),
    limit: int = typer.Option(25, help="Max transfer runs to return"),
) -> None:
    orch = Orchestrator.for_repo(repo)
    orch.init_repo_state()
    if orch.knowledge is None:
        raise typer.Exit(code=2)
    runs = orch.knowledge.list_skill_transfer_runs(skill_id=skill_id, limit=limit)
    _echo_json(runs, ensure_ascii=False)


@app.command("skill-transfer-groups")
def skill_transfer_groups(
    repo: Path = typer.Option(..., exists=True, file_okay=False, dir_okay=True),
    skill_id: str = typer.Option(...),
    limit: int = typer.Option(25, help="Max transfer groups to return"),
) -> None:
    orch = Orchestrator.for_repo(repo)
    orch.init_repo_state()
    if orch.knowledge is None:
        raise typer.Exit(code=2)
    groups = orch.knowledge.list_skill_transfer_groups(skill_id=skill_id, limit=limit)
    _echo_json(groups, ensure_ascii=False)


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
    orch = Orchestrator.for_repo(repo)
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
    _echo_json({"created": True, "task_id": task.task_id, "artifact_path": artifact_path}, ensure_ascii=False)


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
    _echo_json({"recorded": True, "task_id": task_id, "artifact_path": artifact_path}, ensure_ascii=False)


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
    _echo_json({"recorded": True, "task_id": task_id, "artifact_path": artifact_path}, ensure_ascii=False)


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
    _echo_json({"recorded": True, "task_id": task_id, "artifact_path": artifact_path}, ensure_ascii=False)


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
    _echo_json({"recorded": True, "task_id": task_id, "artifact_path": artifact_path}, ensure_ascii=False)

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
    _echo_json({"recorded": True, "task_id": task_id, "artifact_path": artifact_path}, ensure_ascii=False)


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
    _echo_json({"recorded": True, "task_id": task_id, "artifact_path": artifact_path}, ensure_ascii=False)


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
    # Security: cwd must remain within the repo root.
    try:
        run_cwd.relative_to(repo)
    except Exception:
        raise typer.BadParameter("cwd must be within repo")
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
    _echo_json({"recorded": True, "trace_file": str(out_path), "id": tid}, ensure_ascii=False)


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
    _echo_json(msgs, ensure_ascii=False)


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
    _echo_json({"started": mp.model_dump()})


@app.command("task-process-list")
def task_process_list(
    repo: Path = typer.Option(..., exists=True, file_okay=False, dir_okay=True),
    task_id: str = typer.Option(...),
) -> None:
    orch = Orchestrator.for_repo(repo)
    orch.init_repo_state()
    procs = [p.model_dump() for p in list_managed_processes(repo_state_dir=orch.paths.state_dir, task_id=task_id)]
    _echo_json(procs)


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
    _echo_json(res)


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
    legacy_single_step: bool = typer.Option(
        False,
        "--legacy-single-step/--no-legacy-single-step",
        help="Use legacy single-step executor (orch.run_task) instead of DAG executor (orch.run_task_dag).",
    ),
    agent: Optional[str] = typer.Option(
        None, help="Optional agent to generate proposals when inbox is empty (openai_compat|hf_local)"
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
    promote_mode: str = typer.Option("pr", help="Promotion mode: merge|pr (default: pr; merge requires explicit approval)"),
) -> None:
    # If hf_local is requested, ensure we use the right Python env (e.g., conda "ai")
    requested_agent = (agent or "").strip()
    if requested_agent == "hf_local":
        runner_py = _pick_background_python(agent=requested_agent, planner="")
        if runner_py != sys.executable:
            # Need to re-execute in the correct Python environment
            import subprocess
            import os
            cmd = [
                runner_py,
                "-m",
                "code_assist.cli",
                "task-run",
                "--repo",
                str(repo),
                "--task-id",
                task_id,
                "--verify-profile",
                verify_profile,
                "--target-branch",
                target_branch,
                "--max-repairs",
                str(max_repairs),
                "--act-on-pass" if bool(act_on_pass) else "",
                "--promote-mode",
                str(promote_mode or "pr"),
            ]
            if legacy_single_step:
                cmd.append("--legacy-single-step")
            if agent:
                cmd.extend(["--agent", agent])
            for item in agent_param or []:
                cmd.extend(["--agent-param", item])
            if export_artifacts_dir:
                cmd.extend(["--export-artifacts-dir", str(export_artifacts_dir)])
            cmd = [c for c in cmd if c]
            result = subprocess.run(cmd, cwd=str(repo), env=os.environ.copy())
            sys.exit(result.returncode)
    
    orch = Orchestrator.for_repo(repo)
    params: dict[str, str] = {}
    for item in agent_param or []:
        if "=" not in item:
            raise typer.BadParameter("agent-param must be key=value")
        k, v = item.split("=", 1)
        params[k] = v
    if legacy_single_step:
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
    else:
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
    _echo_json(result.model_dump(mode="json"))
    raise typer.Exit(code=0 if result.status == "PASS" else 1)


@app.command("task-verify")
def task_verify(
    repo: Path = typer.Option(..., exists=True, file_okay=False, dir_okay=True),
    task_id: str = typer.Option(...),
    verify_profile: str = typer.Option("default", help="Verification profile name"),
    run_key: str = typer.Option("verify", help="Run key for artifact partitioning (verdicts/envcapsules/replay)"),
    target_branch: str = typer.Option("main", help="Base branch used to create the task worktree if missing"),
) -> None:
    """
    Run verification only (no agent, no patch apply).

    This is the recommended replay mechanism for task artifacts because it exercises the full
    VerificationRunner stack including special gate types.
    """
    orch = Orchestrator.for_repo(repo)
    orch.init_repo_state()
    task = orch.log.get_task(task_id)
    if task is None:
        raise typer.BadParameter("unknown task_id")
    # Match orchestrator default selection behavior.
    resolved_verify_profile = orch._resolve_verify_profile(verify_profile=verify_profile, objective=task.objective)  # type: ignore[attr-defined]
    profile = orch._load_profile(resolved_verify_profile)  # type: ignore[attr-defined]
    worktree = orch.workspace.ensure_worktree(task_id, base_branch=target_branch)
    profile, extra_env = orch._prepare_profile_for_worktree(profile=profile, worktree=worktree)  # type: ignore[attr-defined]
    v = orch.verify.run(
        task_id=task_id,
        profile=profile,
        cwd=worktree,
        extra_env=extra_env,
        run_key=run_key,
        lvs=orch._lvs_context(task_id=task_id),  # type: ignore[attr-defined]
    )
    _echo_json(v.model_dump(mode="json"))
    raise typer.Exit(code=0 if v.status == "PASS" else 1)


@app.command("agent-list")
def agent_list() -> None:
    reg = AgentRegistry()
    _echo_json([a.__dict__ for a in reg.list()])


@app.command("planner-list")
def planner_list() -> None:
    reg = PlannerRegistry()
    _echo_json([p.__dict__ for p in reg.list()])


@app.command("doctor")
def doctor() -> None:
    """
    Print local runtime/environment info useful for debugging agent dependency issues.

    This is intentionally lightweight and does not mutate anything.
    """
    info: dict[str, object] = {
        "python_executable": sys.executable,
        "python_version": sys.version.split()[0],
        "in_conda": bool("CONDA_PREFIX" in os.environ),
        "conda_prefix": os.environ.get("CONDA_PREFIX"),
    }
    # Best-effort dependency probes.
    try:
        import torch  # type: ignore

        info["torch"] = {"ok": True, "version": getattr(torch, "__version__", None), "cuda_available": bool(torch.cuda.is_available())}  # type: ignore[attr-defined]
    except Exception as e:
        info["torch"] = {"ok": False, "error": str(e)}
    try:
        import transformers  # type: ignore

        info["transformers"] = {"ok": True, "version": getattr(transformers, "__version__", None)}
    except Exception as e:
        info["transformers"] = {"ok": False, "error": str(e)}
    _echo_json(info)


@app.command("task-plan")
def task_plan(
    repo: Path = typer.Option(..., exists=True, file_okay=False, dir_okay=True),
    task_id: str = typer.Option(...),
    verify_profile: str = typer.Option("default", help="Default verification profile for plan nodes"),
    max_repairs: int = typer.Option(5, help="Default max repair budget per node"),
    planner: str = typer.Option("hf_local_planner", help="Planner agent name (hf_local_planner|openai_compat_planner)"),
    planner_param: Optional[list[str]] = typer.Option(None, help="Planner param(s) as key=value (repeatable)"),
    plan_path: Optional[Path] = typer.Option(None, exists=True, help="Optional JSON plan file to load instead of calling a planner agent"),
    lint_plan: bool = typer.Option(True, help="If true, run PlanLint before storing the plan"),
    overwrite: bool = typer.Option(False, help="Overwrite an existing stored plan"),
) -> None:
    orch = Orchestrator.for_repo(repo)
    orch.init_repo_state()
    if plan_path is not None:
        raw = json.loads(plan_path.read_text(encoding="utf-8"))
        plan = TaskPlan.model_validate(raw)
        plan.task_id = task_id
        if lint_plan:
            from code_assist.orchestrator.plan_lint import lint_plan as _lint_plan
            from code_assist.orchestrator.models import Task as TaskModel
            from code_assist.orchestrator.plan_contract import parse_plan_policy

            t = orch.log.get_task(task_id)
            task_model = t if t is not None else TaskModel(task_id=task_id, objective="", task_type="bugfix")
            policy = {}
            obj_contract = (repo / "spec" / "objective_contract.md").resolve()
            if obj_contract.exists():
                try:
                    policy = parse_plan_policy(obj_contract.read_text(encoding="utf-8")) or {}
                except Exception:
                    policy = {}
            res = _lint_plan(task=task_model, plan=plan, profiles_dir=orch.paths.profiles_dir, policy=policy)
            ap = orch._write_artifact_json(task_id=task_id, relpath="plan_lint_import.json", obj=res.model_dump())  # type: ignore[attr-defined]
            orch.log.append(Event(task_id=task_id, type="PLAN_LINT", payload={"ok": bool(res.ok), "artifact_path": str(ap), "source": "task-plan --plan-path"}))
            if not res.ok:
                raise typer.BadParameter("PlanLint failed for imported plan (see artifacts/plan_lint_import.json)")
        orch.set_plan(task_id=task_id, plan=plan)
        _echo_json(plan.model_dump(mode="json"))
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
    _echo_json(plan.model_dump(mode="json"))


@app.command("task-run-dag")
def task_run_dag(
    repo: Path = typer.Option(..., exists=True, file_okay=False, dir_okay=True),
    task_id: str = typer.Option(...),
    verify_profile: str = typer.Option("default", help="Final verification profile (also used by default plans)"),
    target_branch: str = typer.Option("main", help="Branch to promote into on success"),
    max_repairs: int = typer.Option(5, help="Default max repairs for a default plan (and for planners that use it)"),
    agent: Optional[str] = typer.Option(None, help="Optional work agent to generate proposals (openai_compat|hf_local)"),
    agent_param: Optional[list[str]] = typer.Option(None, help="Agent param override(s) as key=value (repeatable)."),
    auto_plan: bool = typer.Option(
        True,
        "--auto-plan/--no-auto-plan",
        help="If no stored plan exists, try calling a planner (OpenAI or hf_local_planner) before falling back to the deterministic default plan.",
    ),
    planner: Optional[str] = typer.Option(None, help="Planner agent name (openai_compat_planner|hf_local_planner)"),
    planner_param: Optional[list[str]] = typer.Option(None, help="Planner param override(s) as key=value (repeatable)."),
    act_on_pass: bool = typer.Option(
        False,
        "--act-on-pass",
        help="If node baseline verification passes, still call an agent to attempt accomplishing the objective (useful for docs/chore tasks).",
    ),
    export_artifacts_dir: Optional[Path] = typer.Option(None, help="Optional directory to export task artifacts (CI-friendly)"),
    promote_mode: str = typer.Option("pr", help="Promotion mode: merge|pr (default: pr; merge requires explicit approval)"),
) -> None:
    # If hf_local/hf_local_planner is requested, ensure we use the right Python env (e.g., conda "ai")
    # This ensures torch/transformers work even if the current Python doesn't have them.
    # Also check if auto_plan might use hf_local_planner by default (when OpenAI is disabled)
    _apply_configured_runner_python_env(repo=repo)
    requested_agent = (agent or "").strip()
    requested_planner = (planner or "").strip()
    # If auto_plan is enabled and no planner specified, check config to see if it would default to hf_local_planner
    might_use_hf_planner = False
    if bool(auto_plan) and not requested_planner:
        # Quick check: if OpenAI is disabled, auto_plan will default to hf_local_planner
        try:
            from code_assist.orchestrator.config import load_config
            cfg, _ = load_config(repo)
            if not cfg.openai.enabled:
                might_use_hf_planner = True
        except Exception:
            pass  # If we can't check config, be conservative and assume it might
    
    if requested_agent == "hf_local" or requested_planner == "hf_local_planner" or might_use_hf_planner:
        runner_py = _pick_background_python(agent=requested_agent, planner=requested_planner or ("hf_local_planner" if might_use_hf_planner else ""))
        if runner_py != sys.executable:
            # Need to re-execute in the correct Python environment
            import subprocess
            import os
            cmd = [
                runner_py,
                "-m",
                "code_assist.cli",
                "task-run-dag",
                "--repo",
                str(repo),
                "--task-id",
                task_id,
                "--verify-profile",
                verify_profile,
                "--target-branch",
                target_branch,
                "--max-repairs",
                str(max_repairs),
                "--auto-plan" if bool(auto_plan) else "--no-auto-plan",
                "--act-on-pass" if bool(act_on_pass) else "",
                "--promote-mode",
                str(promote_mode or "pr"),
            ]
            if agent:
                cmd.extend(["--agent", agent])
            if planner:
                cmd.extend(["--planner", planner])
            for item in agent_param or []:
                cmd.extend(["--agent-param", item])
            for item in planner_param or []:
                cmd.extend(["--planner-param", item])
            if export_artifacts_dir:
                cmd.extend(["--export-artifacts-dir", str(export_artifacts_dir)])
            cmd = [c for c in cmd if c]
            result = subprocess.run(cmd, cwd=str(repo), env=os.environ.copy())
            sys.exit(result.returncode)
    
    orch = Orchestrator.for_repo(repo)
    params: dict[str, str] = {}
    for item in agent_param or []:
        if "=" not in item:
            raise typer.BadParameter("agent-param must be key=value")
        k, v = item.split("=", 1)
        params[k] = v
    pparams: dict[str, str] = {}
    for item in planner_param or []:
        if "=" not in item:
            raise typer.BadParameter("planner-param must be key=value")
        k, v = item.split("=", 1)
        pparams[k] = v
    result = orch.run_task_dag(
        task_id=task_id,
        verify_profile=verify_profile,
        target_branch=target_branch,
        max_repairs=max_repairs,
        agent=agent,
        agent_params=params or None,
        auto_plan=bool(auto_plan),
        planner=(str(planner).strip() if planner else None),
        planner_params=pparams or None,
        act_on_pass=act_on_pass,
        export_artifacts_dir=export_artifacts_dir,
        promote_mode=promote_mode,
    )
    _echo_json(result.model_dump(mode="json"))
    raise typer.Exit(code=0 if result.status == "PASS" else 1)

@app.command("agent-stats")
def agent_stats(
    repo: Path = typer.Option(..., exists=True, file_okay=False, dir_okay=True),
) -> None:
    orch = Orchestrator.for_repo(repo)
    orch.init_repo_state()
    _echo_json(orch.log.list_agent_stats())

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
        _echo_json(tm.model_dump())
        return
    rm = compute_repo_metrics(log=orch.log)
    _echo_json(rm)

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
    _echo_json({"day_budget_usd": limit, "spent_usd_today": spent, "remaining_usd": max(0.0, limit - spent)})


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
    _echo_json({"include": include})


@app.command("profile-list")
def profile_list(
    repo: Path = typer.Option(..., exists=True, file_okay=False, dir_okay=True),
) -> None:
    orch = Orchestrator.for_repo(repo)
    orch.init_repo_state()
    profiles = sorted(p.stem for p in orch.paths.profiles_dir.glob("*.json"))
    _echo_json(profiles)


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


@app.command("task-force-stop")
def task_force_stop(
    repo: Path = typer.Option(..., exists=True, file_okay=False, dir_okay=True),
    task_id: list[str] = typer.Option(
        ...,
        "--task-id",
        help="Task id to force-stop (repeatable: --task-id A --task-id B)",
    ),
    status: str = typer.Option(
        "FAILED",
        help="Terminal status to set (FAILED|CANCELLED|DONE). This is a manual override for stuck tasks.",
    ),
    reason: Optional[str] = typer.Option(None, help="Optional reason to record in the event log"),
    only_if_live: bool = typer.Option(
        True,
        "--only-if-live/--no-only-if-live",
        help="If enabled, skip tasks already in DONE/FAILED/CANCELLED/WAITING_HUMAN",
    ),
) -> None:
    """
    Force-stop one or more tasks that are stuck showing as 'running' in the dashboard.

    This updates the task status in the repo SQLite log (.code_assist/db.sqlite3) and appends a TASK_FORCE_STOPPED event.
    """
    orch = Orchestrator.for_repo(repo)
    orch.init_repo_state()

    desired = str(status or "").strip().upper()
    allowed = {"FAILED", "CANCELLED", "DONE"}
    if desired not in allowed:
        raise typer.BadParameter(f"status must be one of: {', '.join(sorted(allowed))}")

    stopped = {"DONE", "FAILED", "CANCELLED", "WAITING_HUMAN"}
    results: list[dict[str, object]] = []
    for tid in task_id:
        tid = str(tid).strip()
        if not tid:
            continue
        task = orch.log.get_task(tid)
        if task is None:
            results.append({"task_id": tid, "ok": False, "error": "unknown_task"})
            continue
        prev = str(task.status)
        if bool(only_if_live) and prev in stopped:
            results.append({"task_id": tid, "ok": True, "updated": False, "status": prev})
            continue

        task.status = desired  # type: ignore[assignment]
        orch.log.upsert_task(task)
        try:
            orch.log.append(
                Event(
                    task_id=tid,
                    type="TASK_FORCE_STOPPED",
                    payload={"from": prev, "to": desired, "reason": (str(reason) if reason is not None else None)},
                )
            )
        except Exception:
            pass
        results.append({"task_id": tid, "ok": True, "updated": True, "from": prev, "to": desired})

    _echo_json({"repo": str(repo), "results": results})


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

    # Determine ordering by "last touched" heuristic across artifacts + worktrees.
    #
    # Important: users can independently delete/prune artifacts, leaving worktrees behind.
    # If we only look at artifacts_dir, those orphaned worktrees will never be pruned.
    def _task_id_from_dirname(name: str) -> str | None:
        s = str(name or "").strip()
        return s if (s.startswith("T-") and len(s) >= 4) else None

    def _safe_mtime(p: Path) -> float:
        try:
            return float(p.stat().st_mtime)
        except Exception:
            return 0.0

    touched: dict[str, float] = {}
    artifacts_dir = orch.paths.artifacts_dir
    if artifacts_dir.exists():
        for p in artifacts_dir.iterdir():
            if not p.is_dir():
                continue
            tid = _task_id_from_dirname(p.name)
            if not tid:
                continue
            touched[tid] = max(touched.get(tid, 0.0), _safe_mtime(p))

    worktrees_dir = getattr(orch.workspace, "worktrees_dir", None)
    if isinstance(worktrees_dir, Path) and worktrees_dir.exists():
        for p in worktrees_dir.iterdir():
            if not p.is_dir():
                continue
            tid = _task_id_from_dirname(p.name)
            if not tid:
                continue
            touched[tid] = max(touched.get(tid, 0.0), _safe_mtime(p))

    ordered = sorted(touched.items(), key=lambda kv: kv[1], reverse=True)
    keep = {tid for (tid, _mt) in ordered[: max(0, int(keep_last))]}
    prune = [tid for (tid, _mt) in ordered if tid not in keep]

    # Prune worktrees/artifacts.
    deleted_worktrees = 0
    deleted_artifacts = 0
    deleted_branches_n = 0
    for tid in prune:
        wt = orch.workspace.worktree_path(tid)
        if wt.exists():
            # Best-effort: remove via git first, then ensure the directory is gone.
            try:
                orch.workspace.remove_worktree(tid)
            except Exception:
                pass
            if wt.exists():
                import shutil

                shutil.rmtree(wt, ignore_errors=True)
            if not wt.exists():
                deleted_worktrees += 1
        ad = orch.paths.artifacts_dir / tid
        if ad.exists():
            import shutil

            shutil.rmtree(ad, ignore_errors=True)
            deleted_artifacts += 1
        if delete_branches:
            orch.workspace.delete_task_branch(tid)
            deleted_branches_n += 1

    # Best-effort: clean stale git worktree metadata (can accumulate after force-removals).
    try:
        from code_assist.orchestrator.git_ops import git as _git

        _git(repo, ["worktree", "prune"], cwd=repo)
    except Exception:
        pass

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
    _echo_json(result.model_dump(mode="json"))
    raise typer.Exit(code=0 if result.status == "PASS" else 1)


@app.command("task-rollback")
def task_rollback(
    repo: Path = typer.Option(..., exists=True, file_okay=False, dir_okay=True),
    task_id: str = typer.Option(...),
    no_edit: bool = typer.Option(True, help="Use --no-edit on git revert"),
) -> None:
    orch = Orchestrator.for_repo(repo)
    merge_commit = orch.rollback_task(task_id=task_id, no_edit=no_edit)
    _echo_json({"rolled_back": merge_commit})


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
    _echo_json({"cleaned": task_id, "deleted_branch": delete_branch})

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
    _echo_json(res.model_dump())


@app.command("venv-prune")
def venv_prune(
    repo: Path = typer.Option(..., exists=True, file_okay=False, dir_okay=True),
    keep_last_per_python: int = typer.Option(8, help="Keep the most recent N cached venvs per python version"),
    max_age_days: Optional[int] = typer.Option(None, help="Also remove cached venvs older than N days"),
) -> None:
    """
    Prune cached local venvs under .code_assist/venvs.
    """
    orch = Orchestrator.for_repo(repo)
    orch.init_repo_state()
    venv_root = (orch.paths.state_dir / "venvs").resolve()
    res = prune_venvs(venv_root=venv_root, keep_last_per_python=keep_last_per_python, max_age_days=max_age_days)
    _echo_json(res.model_dump())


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
    auto_plan: bool = typer.Option(True, "--auto-plan/--no-auto-plan"),
    planner: Optional[str] = typer.Option(None),
    planner_param: Optional[list[str]] = typer.Option(None, help="Planner param override(s) as key=value (repeatable)."),
) -> None:
    orch = Orchestrator.for_repo(repo)
    orch.init_repo_state()
    q = FileWorkerQueue(repo / ".code_assist" / "queue.jsonl")
    pparams: dict[str, str] = {}
    for item in planner_param or []:
        if "=" not in item:
            raise typer.BadParameter("planner-param must be key=value")
        k, v = item.split("=", 1)
        pparams[k] = v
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
            auto_plan=bool(auto_plan),
            planner=(str(planner).strip() if planner else None),
            planner_params=pparams or None,
        )
    )
    _echo_json({"enqueued": task_id, "queue_path": str(q.path)})


@app.command("worker-run-next")
def worker_run_next(
    repo: Path = typer.Option(..., exists=True, file_okay=False, dir_okay=True),
) -> None:
    orch = Orchestrator.for_repo(repo)
    orch.init_repo_state()
    q = FileWorkerQueue(repo / ".code_assist" / "queue.jsonl")
    item = q.dequeue()
    if item is None:
        _echo_json({"ran": False, "reason": "queue_empty"})
        raise typer.Exit(code=0)
    wrepo = Path(item.repo)
    
    # Check if we need hf_local/hf_local_planner and verify Python environment
    requested_agent = (getattr(item, "agent") or "").strip()
    requested_planner = (getattr(item, "planner") or "").strip()
    might_use_hf_planner = bool(getattr(item, "auto_plan", True)) and not requested_planner
    if requested_agent == "hf_local" or requested_planner == "hf_local_planner" or might_use_hf_planner:
        runner_py = _pick_background_python(agent=requested_agent, planner=requested_planner or ("hf_local_planner" if might_use_hf_planner else ""))
        if runner_py != sys.executable:
            # Log a warning but continue - worker processes are already running so we can't re-execute
            orch.log.append(
                Event(
                    task_id=item.task_id,
                    type="WORKER_ENV_WARNING",
                    payload={
                        "message": f"Worker running in {sys.executable} but hf_local/hf_local_planner may need {runner_py}. Consider setting {_RUNNER_ENV_VAR}={runner_py}",
                        "current_python": sys.executable,
                        "recommended_python": runner_py,
                    },
                )
            )
    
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
            auto_plan=bool(getattr(item, "auto_plan", True)),
            planner=getattr(item, "planner", None),
            planner_params=getattr(item, "planner_params", None),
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
    _echo_json({"ran": True, "item": item.model_dump(), "verdict": v.model_dump(mode="json")})
    raise typer.Exit(code=0 if v.status == "PASS" else 1)

def main() -> None:
    app()


if __name__ == "__main__":
    main()
