from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from code_assist.agents.openai_compat import OpenAICompatAgent
from code_assist.agents.openai_compat_planner import OpenAICompatPlannerAgent
from code_assist.orchestrator.policy import PolicyEngine, PolicyError
from code_assist.orchestrator.verification import VerificationRunner
from code_assist.orchestrator.models import GateSpec, SandboxSpec, SetupSpec, VerifyProfile
from code_assist.orchestrator.context_pack import ContextPackCompiler
from code_assist.orchestrator.models import Task
from code_assist.orchestrator.orchestrator import Orchestrator
from code_assist.orchestrator.metrics import compute_repo_metrics, compute_task_metrics
from code_assist.orchestrator.retention import prune_artifacts
from code_assist.orchestrator.ci import export_task_artifacts
from code_assist.orchestrator.worker_queue import FileWorkerQueue, WorkItem
from code_assist.orchestrator.config import ensure_repo_config, load_config


def test_policy_blocks_binary_patch() -> None:
    pe = PolicyEngine()
    with pytest.raises(PolicyError):
        pe.validate_patch_text("GIT binary patch\nliteral 0\n")


def test_policy_blocks_denied_paths() -> None:
    pe = PolicyEngine()
    patch = (
        "diff --git a/.env b/.env\n"
        "new file mode 100644\n"
        "index 0000000..1111111\n"
        "--- /dev/null\n"
        "+++ b/.env\n"
        "@@ -0,0 +1 @@\n"
        "+SECRET=1\n"
    )
    with pytest.raises(PolicyError):
        pe.validate_patch_text(patch)


def test_policy_requires_tests_for_prod_logic_changes() -> None:
    pe = PolicyEngine()
    patch = (
        "diff --git a/src/demo.py b/src/demo.py\n"
        "index 1111111..2222222 100644\n"
        "--- a/src/demo.py\n"
        "+++ b/src/demo.py\n"
        "@@ -1,1 +1,2 @@\n"
        "-def add(a,b):\n"
        "+def add(a, b):\n"
        "+    return a + b\n"
    )
    with pytest.raises(PolicyError, match="Prod logic changes require a test change"):
        pe.validate_patch_text(patch, task_type="bugfix")


def test_policy_requires_spec_for_public_api_changes() -> None:
    pe = PolicyEngine()
    patch = (
        "diff --git a/src/api.py b/src/api.py\n"
        "index 1111111..2222222 100644\n"
        "--- a/src/api.py\n"
        "+++ b/src/api.py\n"
        "@@ -0,0 +1,2 @@\n"
        "+def PublicThing(x: int) -> int:\n"
        "+    return x\n"
        "diff --git a/tests/test_api.py b/tests/test_api.py\n"
        "new file mode 100644\n"
        "index 0000000..3333333\n"
        "--- /dev/null\n"
        "+++ b/tests/test_api.py\n"
        "@@ -0,0 +1,2 @@\n"
        "+def test_public():\n"
        "+    assert True\n"
    )
    with pytest.raises(PolicyError, match="Public API changes require a spec update"):
        pe.validate_patch_text(patch, task_type="bugfix")


def test_policy_blocks_deleting_critical_files() -> None:
    pe = PolicyEngine()
    patch = (
        "diff --git a/pyproject.toml b/pyproject.toml\n"
        "deleted file mode 100644\n"
        "index 1111111..0000000\n"
        "--- a/pyproject.toml\n"
        "+++ /dev/null\n"
        "@@ -1 +0,0 @@\n"
        "-[project]\n"
    )
    with pytest.raises(PolicyError, match="deletes critical file"):
        pe.validate_patch_text(patch, task_type="bugfix")


def test_policy_blocks_mass_whitespace_only_reformatting() -> None:
    pe = PolicyEngine()
    # 5+ files with whitespace-only changes (stripped add/del lines match).
    patch = ""
    for i in range(1, 7):
        patch += (
            f"diff --git a/src/f{i}.py b/src/f{i}.py\n"
            "index 1111111..2222222 100644\n"
            f"--- a/src/f{i}.py\n"
            f"+++ b/src/f{i}.py\n"
            "@@ -1,10 +1,10 @@\n"
        )
        for _ in range(20):
            patch += "-x=1\n"
            patch += "+x = 1\n"
    with pytest.raises(PolicyError, match="mass reformatting"):
        pe.validate_patch_text(patch, task_type="bugfix")


def test_verification_docker_sandbox_skips_if_missing(tmp_path: Path) -> None:
    # This test must be portable: if docker isn't installed, it should SKIP gates and not raise.
    artifacts = tmp_path / "artifacts"
    runner = VerificationRunner(artifacts)
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "README.md").write_text("x", encoding="utf-8")

    profile = VerifyProfile(
        name="dock",
        sandbox=SandboxSpec(type="docker", skip_if_missing=True, image="python:3.12-slim", workdir="/repo"),
        gates=[GateSpec(name="noop", cmd=["python", "-c", "print('ok')"], hard=True)],
    )
    verdict = runner.run(task_id="T-0001", profile=profile, cwd=repo)
    # If docker exists, it should PASS; if missing, SKIP (and verdict PASS because no failed_gates).
    assert verdict.status == "PASS"
    assert verdict.gate_results[0].status in {"PASS", "SKIP"}


def test_context_pack_rg_queries_field_present(tmp_path: Path) -> None:
    # Ensure context pack always includes the rg_queries key, even if rg isn't installed.
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-b", "main"], cwd=str(repo), check=True, capture_output=True, text=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=str(repo), check=True, capture_output=True, text=True)
    subprocess.run(["git", "config", "user.name", "Test User"], cwd=str(repo), check=True, capture_output=True, text=True)
    (repo / "x.py").write_text("raise ValueError('boom')\n", encoding="utf-8")
    subprocess.run(["git", "add", "-A"], cwd=str(repo), check=True, capture_output=True, text=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=str(repo), check=True, capture_output=True, text=True)

    artifacts = tmp_path / "artifacts"
    profiles = tmp_path / "profiles"
    profiles.mkdir()
    (profiles / "default.json").write_text(json.dumps({"name": "default", "gates": []}), encoding="utf-8")
    compiler = ContextPackCompiler(repo, artifacts, profiles)
    task = Task(task_id="T-0001", objective="x", task_type="bugfix")
    path = compiler.compile(task=task, verify_profile="default", failure_bundle={"verdict": {"primary_error": "ValueError: boom", "log_refs": []}}, worktree=repo)
    pack = json.loads(path.read_text(encoding="utf-8"))
    assert "rg_queries" in pack
    # Retrieval/memory fields should always be present (may be empty if knowledge store isn't configured).
    assert "retrieval_snippets" in pack
    assert "episodic_memory" in pack


def test_events_jsonl_is_written_with_gate_results(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-b", "main"], cwd=str(repo), check=True, capture_output=True, text=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=str(repo), check=True, capture_output=True, text=True)
    subprocess.run(["git", "config", "user.name", "Test User"], cwd=str(repo), check=True, capture_output=True, text=True)
    (repo / "demo").mkdir(parents=True, exist_ok=True)
    (repo / "tests").mkdir(parents=True, exist_ok=True)
    (repo / "demo" / "__init__.py").write_text("", encoding="utf-8")
    (repo / "demo" / "math.py").write_text(
        "def add(a: int, b: int) -> int:\n"
        "    # BUG: should add\n"
        "    return a - b\n",
        encoding="utf-8",
    )
    (repo / "tests" / "test_math.py").write_text(
        "from demo.math import add\n\n\n"
        "def test_add():\n"
        "    assert add(2, 3) == 5\n",
        encoding="utf-8",
    )
    subprocess.run(["git", "add", "-A"], cwd=str(repo), check=True, capture_output=True, text=True)
    subprocess.run(["git", "commit", "-m", "initial buggy demo"], cwd=str(repo), check=True, capture_output=True, text=True)

    orch = Orchestrator.for_repo(repo, agent="mock")
    orch.init_repo_state()
    task = orch.create_task(objective="Fix failing tests", task_type="bugfix")
    verdict = orch.run_task(task_id=task.task_id, target_branch="main", max_repairs=3)
    assert verdict.status == "PASS"

    jsonl_path = repo / ".code_assist" / "artifacts" / task.task_id / "events.jsonl"
    assert jsonl_path.exists()
    lines = [ln for ln in jsonl_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
    assert len(lines) >= 1
    objs = [json.loads(ln) for ln in lines]
    assert all(o.get("task_id") == task.task_id for o in objs)
    # Should include per-gate events for correlation/streaming.
    assert any(o.get("type") == "GATE_RESULT" for o in objs)
    # Discovery buffer updates are emitted when candidates are verified.
    assert any(o.get("type") == "DISCOVERY_BUFFER_UPDATED" for o in objs)


def test_metrics_computation_smoke(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-b", "main"], cwd=str(repo), check=True, capture_output=True, text=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=str(repo), check=True, capture_output=True, text=True)
    subprocess.run(["git", "config", "user.name", "Test User"], cwd=str(repo), check=True, capture_output=True, text=True)
    (repo / "demo").mkdir(parents=True, exist_ok=True)
    (repo / "tests").mkdir(parents=True, exist_ok=True)
    (repo / "demo" / "__init__.py").write_text("", encoding="utf-8")
    (repo / "demo" / "math.py").write_text(
        "def add(a: int, b: int) -> int:\n"
        "    # BUG: should add\n"
        "    return a - b\n",
        encoding="utf-8",
    )
    (repo / "tests" / "test_math.py").write_text(
        "from demo.math import add\n\n\n"
        "def test_add():\n"
        "    assert add(2, 3) == 5\n",
        encoding="utf-8",
    )
    subprocess.run(["git", "add", "-A"], cwd=str(repo), check=True, capture_output=True, text=True)
    subprocess.run(["git", "commit", "-m", "initial buggy demo"], cwd=str(repo), check=True, capture_output=True, text=True)

    orch = Orchestrator.for_repo(repo, agent="mock")
    orch.init_repo_state()
    task = orch.create_task(objective="Fix failing tests", task_type="bugfix")
    verdict = orch.run_task(task_id=task.task_id, target_branch="main", max_repairs=3)
    assert verdict.status == "PASS"

    tm = compute_task_metrics(log=orch.log, task_id=task.task_id).model_dump()
    assert tm["task_id"] == task.task_id
    assert isinstance(tm["attempts"], int)
    assert isinstance(tm["gate_durations_ms"], dict)

    rm = compute_repo_metrics(log=orch.log)
    assert rm["tasks_total"] >= 1
    assert 0.0 <= float(rm["success_rate"]) <= 1.0
    assert isinstance(rm["agent_stats"], list)


def test_verification_setup_steps_run_before_gates(tmp_path: Path) -> None:
    artifacts = tmp_path / "artifacts"
    runner = VerificationRunner(artifacts)
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "README.md").write_text("x", encoding="utf-8")

    profile = VerifyProfile(
        name="setup_then_gate",
        sandbox=SandboxSpec(type="local"),
        setup=[SetupSpec(name="mk", cmd=["python", "-c", "open('setup_ran','w').write('1')"], timeout_seconds=30, skip_if_missing=False)],
        gates=[GateSpec(name="check", cmd=["python", "-c", "import pathlib; assert pathlib.Path('setup_ran').exists()"], hard=True)],
    )
    verdict = runner.run(task_id="T-0001", profile=profile, cwd=repo)
    assert verdict.status == "PASS"
    assert verdict.setup_results and verdict.setup_results[0].status == "PASS"


def test_docker_cmd_includes_cache_network_and_limits(tmp_path: Path) -> None:
    artifacts = tmp_path / "artifacts"
    runner = VerificationRunner(artifacts)
    repo = tmp_path / "repo"
    repo.mkdir()
    env = {"PYTHONDONTWRITEBYTECODE": "1"}
    sandbox = SandboxSpec(
        type="docker",
        skip_if_missing=True,
        image="python:3.12-slim",
        workdir="/repo",
        network="none",
        cpus=1.5,
        memory="256m",
        pip_cache=True,
    )
    cmd = runner._build_docker_cmd(cmd=["python", "-c", "print('ok')"], cwd=repo, env=env, sandbox=sandbox, image=sandbox.image or "", workdir=sandbox.workdir)
    # network/limits
    assert "--network" in cmd and "none" in cmd
    assert "--cpus" in cmd and "1.5" in cmd
    assert "--memory" in cmd and "256m" in cmd
    # pip cache mount + env
    assert "PIP_CACHE_DIR=/pip-cache" in cmd
    assert any(x.endswith(":/pip-cache") for x in cmd if isinstance(x, str))


def test_init_writes_security_profiles_and_configs(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-b", "main"], cwd=str(repo), check=True, capture_output=True, text=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=str(repo), check=True, capture_output=True, text=True)
    subprocess.run(["git", "config", "user.name", "Test User"], cwd=str(repo), check=True, capture_output=True, text=True)
    (repo / "README.md").write_text("x", encoding="utf-8")
    subprocess.run(["git", "add", "-A"], cwd=str(repo), check=True, capture_output=True, text=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=str(repo), check=True, capture_output=True, text=True)

    orch = Orchestrator.for_repo(repo)
    orch.init_repo_state()
    assert (repo / ".code_assist" / "profiles" / "security_strict.json").exists()
    assert (repo / ".code_assist" / "security" / "gitleaks.toml").exists()
    assert (repo / ".code_assist" / "security" / "gitleaksignore").exists()
    assert (repo / ".code_assist" / "security" / "semgrep-rules.yml").exists()
    assert (repo / ".code_assist" / "config.yml").exists() or (repo / ".code_assist" / "config.json").exists()


def test_config_loader_prefers_repo_config_yml(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-b", "main"], cwd=str(repo), check=True, capture_output=True, text=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=str(repo), check=True, capture_output=True, text=True)
    subprocess.run(["git", "config", "user.name", "Test User"], cwd=str(repo), check=True, capture_output=True, text=True)
    (repo / "README.md").write_text("x", encoding="utf-8")
    subprocess.run(["git", "add", "-A"], cwd=str(repo), check=True, capture_output=True, text=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=str(repo), check=True, capture_output=True, text=True)

    path = ensure_repo_config(repo)
    cfg, loaded = load_config(repo)
    assert loaded is not None
    assert loaded.name == path.name
    assert float(cfg.daily_budget_usd) >= 0.0
    assert isinstance(cfg.openai.enabled, bool)


def test_openai_agents_respect_enabled_toggle(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CODE_ASSIST_OPENAI_ENABLED", "0")
    with pytest.raises(RuntimeError, match="OpenAI is disabled"):
        OpenAICompatAgent.from_env_or_params({"api_key": "test"})
    with pytest.raises(RuntimeError, match="OpenAI is disabled"):
        OpenAICompatPlannerAgent.from_env_or_params({"api_key": "test"})


def test_ensure_repo_config_seeds_from_global_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # Ensure we don't touch the real home directory.
    home = tmp_path / "home"
    home.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("HOME", str(home))

    global_dir = home / ".config" / "code_assist"
    global_dir.mkdir(parents=True, exist_ok=True)
    (global_dir / "config.yml").write_text(
        "daily_budget_usd: 1.23\nopenai:\n  enabled: true\n  model: gpt-4o-mini\n",
        encoding="utf-8",
    )

    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-b", "main"], cwd=str(repo), check=True, capture_output=True, text=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=str(repo), check=True, capture_output=True, text=True)
    subprocess.run(["git", "config", "user.name", "Test User"], cwd=str(repo), check=True, capture_output=True, text=True)
    (repo / "README.md").write_text("x", encoding="utf-8")
    subprocess.run(["git", "add", "-A"], cwd=str(repo), check=True, capture_output=True, text=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=str(repo), check=True, capture_output=True, text=True)

    path = ensure_repo_config(repo)
    assert path.exists()
    cfg, loaded = load_config(repo)
    assert loaded is not None
    assert float(cfg.daily_budget_usd) == 1.23
    assert cfg.openai.enabled is True


def test_ensure_repo_config_uses_packaged_default_when_no_global(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # Ensure we don't touch the real home directory (and thus no global config exists).
    home = tmp_path / "home"
    home.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("HOME", str(home))

    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-b", "main"], cwd=str(repo), check=True, capture_output=True, text=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=str(repo), check=True, capture_output=True, text=True)
    subprocess.run(["git", "config", "user.name", "Test User"], cwd=str(repo), check=True, capture_output=True, text=True)
    (repo / "README.md").write_text("x", encoding="utf-8")
    subprocess.run(["git", "add", "-A"], cwd=str(repo), check=True, capture_output=True, text=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=str(repo), check=True, capture_output=True, text=True)

    path = ensure_repo_config(repo)
    assert path.exists()
    cfg, loaded = load_config(repo)
    assert loaded is not None
    # This is the packaged default template value.
    assert float(cfg.daily_budget_usd) == 10.0


def test_artifact_prune_deletes_old_task_dirs(tmp_path: Path) -> None:
    artifacts = tmp_path / "artifacts"
    (artifacts / "T-0001").mkdir(parents=True, exist_ok=True)
    (artifacts / "T-0002").mkdir(parents=True, exist_ok=True)
    (artifacts / "T-0003").mkdir(parents=True, exist_ok=True)
    # Touch mtimes so ordering is stable: 1 oldest -> 3 newest
    (artifacts / "T-0001").touch()
    (artifacts / "T-0002").touch()
    (artifacts / "T-0003").touch()

    res = prune_artifacts(artifacts_dir=artifacts, keep_last=2, max_age_days=None, compress_logs=False)
    assert res.tasks_seen == 3
    assert res.tasks_deleted == 1
    assert (artifacts / "T-0001").exists() is False
    assert (artifacts / "T-0002").exists()
    assert (artifacts / "T-0003").exists()


def test_cli_task_open_and_task_prune_exist() -> None:
    # Smoke test to ensure commands are registered (import side-effect).
    import code_assist.cli  # noqa: F401


def test_ci_export_artifacts_copies_task_dir(tmp_path: Path) -> None:
    artifacts = tmp_path / "artifacts"
    src = artifacts / "T-0001"
    src.mkdir(parents=True, exist_ok=True)
    (src / "verdict.json").write_text("{}", encoding="utf-8")
    out = tmp_path / "export"
    res = export_task_artifacts(artifacts_dir=artifacts, task_id="T-0001", export_dir=out)
    assert res.exported is True
    assert (out / "T-0001" / "verdict.json").exists()


def test_worker_queue_enqueue_dequeue(tmp_path: Path) -> None:
    qpath = tmp_path / "queue.jsonl"
    q = FileWorkerQueue(qpath)
    item = WorkItem(repo="/tmp/repo", task_id="T-0001", type="task-run", verify_profile="default", target_branch="main", max_repairs=1, agent=None)
    q.enqueue(item)
    got = q.dequeue()
    assert got is not None
    assert got.task_id == "T-0001"
    assert q.dequeue() is None

