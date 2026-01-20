# Production contracts (executable)

This spec is the canonical “production contract pack” for the orchestrator. It’s intentionally **executable** via the `docs_as_tests` gate: each `ACCEPTANCE:` block contains Python snippets that create an isolated temporary git repository and then exercise orchestrator entrypoints deterministically.

| Contract | Why it matters | How we verify |
|---|---|---|
| Repo init seeds production profiles | Strong default verification should exist in any managed repo | `orch.init_repo_state()` writes `general_strict` + `docs_strict` profiles |
| Default plan is always multi-node | All tasks run as “plan + DAG” even without a planner model | `orch.ensure_plan(...)` yields retrieve/implement/finalize nodes |
| DAG execution emits node events | Observability + resumability require durable node lifecycle events | `orch.run_task_dag(...)` writes `NODE_STARTED` events to `events.jsonl` |

ACCEPTANCE: production_contract_init_seeds_profiles

```python
import contextlib
import json
import subprocess
import shutil
import tempfile
from pathlib import Path

from code_assist.orchestrator.orchestrator import Orchestrator


def _run(cmd: list[str], *, cwd: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(cmd, cwd=str(cwd), check=True, capture_output=True, text=True)


@contextlib.contextmanager
def _temp_git_repo() -> Path:
    repo = Path(tempfile.mkdtemp(prefix="code-assist-contract-")).resolve()
    _run(["git", "init", "-b", "main"], cwd=repo)
    _run(["git", "config", "user.email", "docs-as-tests@example.com"], cwd=repo)
    _run(["git", "config", "user.name", "Docs As Tests"], cwd=repo)
    (repo / "README.md").write_text("temp repo\n", encoding="utf-8")
    # Ensure the production default profile (general_strict → pytest) has something to run.
    # Pytest exits non-zero if no tests are collected; keep this deterministic and passing.
    (repo / "tests").mkdir(parents=True, exist_ok=True)
    (repo / "tests" / "test_smoke.py").write_text(
        "def test_smoke() -> None:\n"
        "    assert True\n",
        encoding="utf-8",
    )
    _run(["git", "add", "-A"], cwd=repo)
    _run(["git", "commit", "--no-gpg-sign", "-m", "init"], cwd=repo)
    try:
        yield repo
    finally:
        shutil.rmtree(repo, ignore_errors=True)


def test_init_repo_state_seeds_general_and_docs_profiles() -> None:
    with _temp_git_repo() as repo:
        orch = Orchestrator.for_repo(repo)
        orch.init_repo_state()

        profiles = repo / ".code_assist" / "profiles"
        assert (profiles / "general_strict.json").exists()
        assert (profiles / "docs_strict.json").exists()

        # Basic JSON sanity: ensure profile file parses and has a matching name.
        for name in ["general_strict", "docs_strict"]:
            obj = json.loads((profiles / f"{name}.json").read_text(encoding="utf-8"))
            assert obj.get("name") == name
```

ACCEPTANCE: production_contract_default_plan_is_multinode

```python
import contextlib
import subprocess
import shutil
import tempfile
from pathlib import Path

from code_assist.orchestrator.orchestrator import Orchestrator


def _run(cmd: list[str], *, cwd: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(cmd, cwd=str(cwd), check=True, capture_output=True, text=True)


@contextlib.contextmanager
def _temp_git_repo() -> Path:
    repo = Path(tempfile.mkdtemp(prefix="code-assist-contract-")).resolve()
    _run(["git", "init", "-b", "main"], cwd=repo)
    _run(["git", "config", "user.email", "docs-as-tests@example.com"], cwd=repo)
    _run(["git", "config", "user.name", "Docs As Tests"], cwd=repo)
    (repo / "README.md").write_text("temp repo\n", encoding="utf-8")
    _run(["git", "add", "README.md"], cwd=repo)
    _run(["git", "commit", "--no-gpg-sign", "-m", "init"], cwd=repo)
    try:
        yield repo
    finally:
        shutil.rmtree(repo, ignore_errors=True)


def test_ensure_plan_is_deterministic_three_node_dag() -> None:
    with _temp_git_repo() as repo:
        orch = Orchestrator.for_repo(repo)
        orch.init_repo_state()

        t = orch.create_task(objective="Do a small change.")
        plan = orch.ensure_plan(
            task_id=t.task_id,
            verify_profile="default",
            max_repairs=2,
            agent=None,
            agent_params=None,
        )

        ids = [n.node_id for n in plan.nodes]
        assert ids == ["retrieve", "implement", "finalize"]
        assert plan.node_map()["retrieve"].verify_profile == "no_gates"
        assert plan.node_map()["implement"].verify_profile == "default"
        assert plan.node_map()["finalize"].verify_profile == "default"
        assert plan.node_map()["retrieve"].acceptance_criteria
        assert plan.node_map()["implement"].acceptance_criteria
        assert plan.node_map()["finalize"].acceptance_criteria
```

ACCEPTANCE: production_contract_run_task_dag_emits_node_events

```python
import contextlib
import json
import subprocess
import shutil
import tempfile
from pathlib import Path

from code_assist.orchestrator.orchestrator import Orchestrator


def _run(cmd: list[str], *, cwd: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(cmd, cwd=str(cwd), check=True, capture_output=True, text=True)


@contextlib.contextmanager
def _temp_git_repo() -> Path:
    repo = Path(tempfile.mkdtemp(prefix="code-assist-contract-")).resolve()
    _run(["git", "init", "-b", "main"], cwd=repo)
    _run(["git", "config", "user.email", "docs-as-tests@example.com"], cwd=repo)
    _run(["git", "config", "user.name", "Docs As Tests"], cwd=repo)
    (repo / "README.md").write_text("temp repo\n", encoding="utf-8")
    _run(["git", "add", "README.md"], cwd=repo)
    _run(["git", "commit", "--no-gpg-sign", "-m", "init"], cwd=repo)
    try:
        yield repo
    finally:
        shutil.rmtree(repo, ignore_errors=True)


def test_run_task_dag_writes_node_events_jsonl() -> None:
    with _temp_git_repo() as repo:
        orch = Orchestrator.for_repo(repo)
        orch.init_repo_state()

        t = orch.create_task(objective="No-op task for contract testing.")
        verdict = orch.run_task_dag(
            task_id=t.task_id,
            # Use default to exercise the production profile resolution path:
            # default → general_strict (non-docs objective).
            verify_profile="default",
            max_repairs=0,
            agent=None,
            agent_params=None,
            act_on_pass=False,
        )
        assert verdict.task_id == t.task_id

        events_path = repo / ".code_assist" / "artifacts" / t.task_id / "events.jsonl"
        assert events_path.exists()

        lines = [json.loads(ln) for ln in events_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
        types = [x.get("type") for x in lines]
        assert "NODE_STARTED" in types
        assert "NODE_FINISHED" in types
```


