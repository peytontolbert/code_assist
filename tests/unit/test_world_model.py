from __future__ import annotations

import json
import subprocess
import time
from pathlib import Path

import pytest

from code_assist.orchestrator.models import Task
from code_assist.orchestrator.orchestrator import Orchestrator
from code_assist.orchestrator.world_model import WorldModelBuilder


pytestmark = pytest.mark.unit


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


def _commit_all(repo: Path, msg: str) -> None:
    _run(["git", "add", "-A"], repo)
    _run(["git", "commit", "-m", msg], repo)


def _head(repo: Path) -> str:
    return subprocess.run(["git", "rev-parse", "HEAD"], cwd=str(repo), check=True, capture_output=True, text=True).stdout.strip()


def test_world_model_persisted_and_cached_by_head(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_git_repo(repo)

    (repo / "src").mkdir(parents=True, exist_ok=True)
    (repo / "tests").mkdir(parents=True, exist_ok=True)
    (repo / "spec").mkdir(parents=True, exist_ok=True)
    (repo / "docs/adr").mkdir(parents=True, exist_ok=True)

    (repo / "src/foo.py").write_text(
        "\n".join(
            [
                "import os",
                "from typing import Any",
                "",
                "def f(x: Any) -> int:",
                "    return 1",
                "",
            ]
        ),
        encoding="utf-8",
    )
    (repo / "tests/test_basic.py").write_text("def test_ok():\n    assert 1 == 1\n", encoding="utf-8")
    (repo / "spec/example.md").write_text(
        "\n".join(
            [
                "ACCEPTANCE: a1",
                "The system should do X.",
                "",
                "INVARIANT: i1",
                "```python",
                "assert True",
                "```",
                "",
            ]
        ),
        encoding="utf-8",
    )
    (repo / "docs/adr/0001.md").write_text("DECISION: no redis\nRATIONALE: keep it simple\n", encoding="utf-8")
    _commit_all(repo, "add files")

    orch = Orchestrator.for_repo(repo)
    orch.init_repo_state()

    task = Task(task_id="T-1000", objective="x", task_type="bugfix")
    p1 = orch.context.compile(task=task, verify_profile="default", failure_bundle=None, worktree=repo, out_name="cp1.json")
    obj1 = json.loads(p1.read_text(encoding="utf-8"))
    wm1 = obj1.get("world_model")
    assert isinstance(wm1, dict)
    assert int(wm1.get("version") or 0) >= 2
    assert str(((wm1.get("git") or {}).get("head") or "")).strip() == _head(repo)
    assert int(((wm1.get("tests") or {}).get("count") or 0)) >= 1
    specs1 = wm1.get("specs") or {}
    assert int(specs1.get("acceptance_blocks") or 0) >= 1
    assert int(specs1.get("invariant_blocks") or 0) >= 1
    built1 = int(wm1.get("built_at_ms") or 0)
    assert built1 > 0

    # Richer world model sections exist.
    assert isinstance(wm1.get("repo_graph"), dict)
    assert isinstance(wm1.get("dependency_graph"), dict)
    assert isinstance(wm1.get("invariants_map"), dict)
    assert isinstance(wm1.get("change_impact_map"), dict)

    # Second compile with unchanged HEAD should reuse stored world model (built_at_ms stable).
    p2 = orch.context.compile(task=task, verify_profile="default", failure_bundle=None, worktree=repo, out_name="cp2.json")
    obj2 = json.loads(p2.read_text(encoding="utf-8"))
    wm2 = obj2.get("world_model")
    assert isinstance(wm2, dict)
    assert int(wm2.get("built_at_ms") or 0) == built1

    # New commit should force rebuild.
    (repo / "src/foo.py").write_text((repo / "src/foo.py").read_text(encoding="utf-8") + "import math\n", encoding="utf-8")
    _commit_all(repo, "change")
    p3 = orch.context.compile(task=task, verify_profile="default", failure_bundle=None, worktree=repo, out_name="cp3.json")
    obj3 = json.loads(p3.read_text(encoding="utf-8"))
    wm3 = obj3.get("world_model")
    assert isinstance(wm3, dict)
    assert str(((wm3.get("git") or {}).get("head") or "")).strip() == _head(repo)
    assert int(wm3.get("built_at_ms") or 0) != built1


def test_world_model_dirty_worktree_not_persisted(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_git_repo(repo)

    (repo / "src").mkdir(parents=True, exist_ok=True)
    (repo / "src/foo.py").write_text("import os\n", encoding="utf-8")
    _commit_all(repo, "add src")

    orch = Orchestrator.for_repo(repo)
    orch.init_repo_state()
    task = Task(task_id="T-2000", objective="x", task_type="bugfix")

    # First compile on clean HEAD should persist.
    p1 = orch.context.compile(task=task, verify_profile="default", failure_bundle=None, worktree=repo, out_name="cp1.json")
    wm1 = json.loads(p1.read_text(encoding="utf-8")).get("world_model")
    assert isinstance(wm1, dict)
    assert bool(((wm1.get("git") or {}).get("dirty") or False)) is False
    built1 = int(wm1.get("built_at_ms") or 0)
    assert built1 > 0

    # Make worktree dirty (no commit): should rebuild each time and not persist/reuse.
    (repo / "src/foo.py").write_text("import os\nimport math\n", encoding="utf-8")
    time.sleep(0.01)
    p2 = orch.context.compile(task=task, verify_profile="default", failure_bundle=None, worktree=repo, out_name="cp2.json")
    wm2 = json.loads(p2.read_text(encoding="utf-8")).get("world_model")
    assert isinstance(wm2, dict)
    assert bool(((wm2.get("git") or {}).get("dirty") or False)) is True
    built2 = int(wm2.get("built_at_ms") or 0)
    assert built2 != built1

    time.sleep(0.01)
    p3 = orch.context.compile(task=task, verify_profile="default", failure_bundle=None, worktree=repo, out_name="cp3.json")
    wm3 = json.loads(p3.read_text(encoding="utf-8")).get("world_model")
    assert isinstance(wm3, dict)
    assert bool(((wm3.get("git") or {}).get("dirty") or False)) is True
    built3 = int(wm3.get("built_at_ms") or 0)
    assert built3 != built2


def test_world_model_corrupt_cache_entry_is_ignored(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_git_repo(repo)

    (repo / "src").mkdir(parents=True, exist_ok=True)
    (repo / "src/foo.py").write_text("import os\n", encoding="utf-8")
    _commit_all(repo, "add src")

    orch = Orchestrator.for_repo(repo)
    orch.init_repo_state()
    task = Task(task_id="T-3000", objective="x", task_type="bugfix")

    # Build once (clean) to establish the expected cache key.
    p1 = orch.context.compile(task=task, verify_profile="default", failure_bundle=None, worktree=repo, out_name="cp1.json")
    wm1 = json.loads(p1.read_text(encoding="utf-8")).get("world_model")
    assert isinstance(wm1, dict)
    head = str(((wm1.get("git") or {}).get("head") or "")).strip()
    assert head
    built1 = int(wm1.get("built_at_ms") or 0)

    # Force a corrupted cache entry for the exact key the compiler would look up.
    bad = dict(wm1)
    bad["git"] = {"head": "BAD_HEAD", "dirty": False}
    orch.knowledge.set_world_model(value=bad, key=f"head:{head}:dirty:0")

    # Compiler should ignore it and rebuild (thus producing correct head and new timestamp).
    time.sleep(0.01)
    p2 = orch.context.compile(task=task, verify_profile="default", failure_bundle=None, worktree=repo, out_name="cp2.json")
    wm2 = json.loads(p2.read_text(encoding="utf-8")).get("world_model")
    assert isinstance(wm2, dict)
    assert str(((wm2.get("git") or {}).get("head") or "")).strip() == head
    assert bool(((wm2.get("git") or {}).get("dirty") or False)) is False
    assert int(wm2.get("built_at_ms") or 0) != built1


def test_world_model_builder_respects_caps(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    (repo / "src").mkdir(parents=True, exist_ok=True)

    # Create multiple python files; cap should include only the first N sorted paths.
    (repo / "src/a.py").write_text("\n".join([f"import m{i}" for i in range(10)]) + "\n", encoding="utf-8")
    (repo / "src/b.py").write_text("\n".join([f"import n{i}" for i in range(10)]) + "\n", encoding="utf-8")
    (repo / "src/c.py").write_text("import os\n", encoding="utf-8")
    _commit_all(repo, "add python files")

    b = WorldModelBuilder(max_python_files=2, max_import_edges=3, max_internal_edges=3, max_file_bytes=200_000)
    wm = b.build(worktree=repo)
    assert isinstance(wm, dict)

    py = wm.get("python") or {}
    assert int(py.get("files_count") or 0) == 2
    assert int(py.get("import_edges_count") or 0) == 3
    edges = py.get("import_edges") or []
    assert isinstance(edges, list)
    assert all(isinstance(e, dict) for e in edges)
    assert all(str((e or {}).get("from") or "").startswith("src/") for e in edges)


def test_world_model_builder_specs_truncation(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    (repo / "spec").mkdir(parents=True, exist_ok=True)

    (repo / "spec/a.md").write_text(
        "\n".join(
            [
                "ACCEPTANCE: a1",
                "ACCEPTANCE: a2",
                "INVARIANT: i1",
                "INVARIANT: i2",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    (repo / "spec/b.md").write_text("\n".join([f"ACCEPTANCE: ax{i}" for i in range(10)]) + "\n", encoding="utf-8")
    _commit_all(repo, "add specs")

    b = WorldModelBuilder(max_spec_files=1, max_spec_blocks=2, max_file_bytes=200_000)
    wm = b.build(worktree=repo)
    specs = wm.get("specs") or {}
    assert int(specs.get("files_count") or 0) == 1
    assert int(specs.get("blocks_total") or 0) == 2
    assert bool(specs.get("truncated")) is True
    blocks_sample = specs.get("blocks_sample") or []
    assert isinstance(blocks_sample, list)
    assert len(blocks_sample) == 2


def test_world_model_builder_skips_large_python_file_for_imports(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    (repo / "src").mkdir(parents=True, exist_ok=True)

    # Ensure this sorts early so it's included in the capped set.
    (repo / "src/aaa_large.py").write_text(("import x\n" * 200) + "\n", encoding="utf-8")
    (repo / "src/z_small.py").write_text("import os\n", encoding="utf-8")
    _commit_all(repo, "add large+small python")

    b = WorldModelBuilder(max_python_files=10, max_import_edges=500, max_file_bytes=50)
    wm = b.build(worktree=repo)
    py = wm.get("python") or {}
    assert int(py.get("files_count") or 0) == 2

    edges = py.get("import_edges") or []
    assert all(str((e or {}).get("from") or "") != "src/aaa_large.py" for e in edges)
    assert any(str((e or {}).get("from") or "") == "src/z_small.py" for e in edges)

