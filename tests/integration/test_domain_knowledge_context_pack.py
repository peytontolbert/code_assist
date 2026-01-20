from __future__ import annotations

import json
import subprocess
from pathlib import Path

from code_assist.orchestrator.orchestrator import Orchestrator


def _run(cmd: list[str], cwd: Path) -> None:
    subprocess.run(cmd, cwd=str(cwd), check=True, capture_output=True, text=True)


def _write(p: Path, s: str) -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(s, encoding="utf-8")


def _init_repo_with_docs(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    _run(["git", "init", "-b", "main"], repo)
    _run(["git", "config", "user.email", "test@example.com"], repo)
    _run(["git", "config", "user.name", "Test User"], repo)

    _write(repo / "README.md", "# Demo\n")
    _write(repo / "docs" / "spec" / "math.md", "ACCEPTANCE: add\n- add(2,3)=5\n")
    _write(repo / "docs" / "adr" / "0001.md", "DECISION: no redis\nRATIONALE: keep deps minimal\n")
    _write(repo / "requirements.txt", "pytest==8.0.0\n")

    # Minimal python package + test so default pytest gate passes quickly.
    _write(repo / "demo" / "__init__.py", "")
    _write(repo / "demo" / "math.py", "def add(a: int, b: int) -> int:\n    return a + b\n")
    _write(repo / "tests" / "test_math.py", "from demo.math import add\n\n\ndef test_add():\n    assert add(2, 3) == 5\n")

    _run(["git", "add", "-A"], repo)
    _run(["git", "commit", "-m", "init"], repo)


def test_domain_knowledge_docs_and_dependency_manifests_in_context_pack(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo_with_docs(repo)

    # Use JSON config to avoid requiring PyYAML in test environments.
    cfg_path = repo / ".code_assist" / "config.json"
    _write(
        cfg_path,
        json.dumps(
            {
                "domain_knowledge": {
                    "enabled": True,
                    "always_include_globs": ["docs/spec/**/*.md"],
                    "include_globs": ["docs/**/*.md", "spec/**/*.md"],
                    "include_dependency_manifests": True,
                    "top_k_snippets": 5,
                }
            },
            indent=2,
        ),
    )

    orch = Orchestrator.for_repo(repo, agent="mock")
    orch.init_repo_state()

    t = orch.create_task(objective="Run baseline and compile context pack", task_type="bugfix")
    v = orch.run_task(task_id=t.task_id, target_branch="main", max_repairs=0, act_on_pass=False)
    assert v.status == "PASS"

    pack_path = repo / ".code_assist" / "artifacts" / t.task_id / "context_pack.json"
    pack = json.loads(pack_path.read_text(encoding="utf-8"))

    dk = pack.get("domain_knowledge")
    assert isinstance(dk, dict)
    assert dk.get("enabled") is True

    pinned = dk.get("pinned_docs")
    assert isinstance(pinned, list)
    assert any(isinstance(x, dict) and x.get("path") == "docs/spec/math.md" for x in pinned)

    manifests = dk.get("dependency_manifests")
    assert isinstance(manifests, list)
    assert any(isinstance(x, dict) and x.get("path") == "requirements.txt" for x in manifests)

    adr = dk.get("adr_rfc")
    assert isinstance(adr, dict)
    assert "inferred_forbidden_terms" in adr
    assert "redis" in (adr.get("inferred_forbidden_terms") or [])


