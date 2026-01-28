from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from code_assist.agents.openai_compat import OpenAICompatAgent
from code_assist.agents.openai_compat_planner import OpenAICompatPlannerAgent
from code_assist.orchestrator.config import ensure_repo_config, load_config
from code_assist.orchestrator.orchestrator import Orchestrator


pytestmark = pytest.mark.contract


def _run(cmd: list[str], cwd: Path) -> None:
    subprocess.run(cmd, cwd=str(cwd), check=True, capture_output=True, text=True)


def test_init_writes_security_profiles_and_configs(git_repo: Path) -> None:
    orch = Orchestrator.for_repo(git_repo)
    orch.init_repo_state()
    assert (git_repo / ".code_assist" / "profiles" / "security_strict.json").exists()
    assert (git_repo / ".code_assist" / "profiles" / "general_strict.json").exists()
    assert (git_repo / ".code_assist" / "profiles" / "contracts_strict.json").exists()
    assert (git_repo / ".code_assist" / "security" / "gitleaks.toml").exists()
    assert (git_repo / ".code_assist" / "security" / "gitleaksignore").exists()
    assert (git_repo / ".code_assist" / "security" / "semgrep-rules.yml").exists()
    assert (git_repo / ".code_assist" / "config.yml").exists() or (git_repo / ".code_assist" / "config.json").exists()


def test_config_loader_prefers_repo_config_yml(git_repo: Path) -> None:
    path = ensure_repo_config(git_repo)
    cfg, loaded = load_config(git_repo)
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
    _run(["git", "init", "-b", "main"], repo)
    _run(["git", "config", "user.email", "test@example.com"], repo)
    _run(["git", "config", "user.name", "Test User"], repo)
    (repo / "README.md").write_text("x", encoding="utf-8")
    _run(["git", "add", "-A"], repo)
    _run(["git", "commit", "-m", "init"], repo)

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
    _run(["git", "init", "-b", "main"], repo)
    _run(["git", "config", "user.email", "test@example.com"], repo)
    _run(["git", "config", "user.name", "Test User"], repo)
    (repo / "README.md").write_text("x", encoding="utf-8")
    _run(["git", "add", "-A"], repo)
    _run(["git", "commit", "-m", "init"], repo)

    path = ensure_repo_config(repo)
    assert path.exists()
    cfg, loaded = load_config(repo)
    assert loaded is not None
    # This is the packaged default template value.
    assert float(cfg.daily_budget_usd) == 10.0
    assert isinstance(cfg.path_risk, list)
    assert len(cfg.path_risk) >= 1

