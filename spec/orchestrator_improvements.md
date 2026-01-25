# Orchestrator workflow improvements (2026-01)

This document captures small but high-leverage improvements to the orchestrator’s
default workflow, based on observed behavior in baseline runs.

## Goals

- Make baseline verification faster for **spec-only failures**.
- Make “docs-ish” objectives enforce **docs-only patches** consistently and with clear errors.

## Non-goals

- Redesign the full verification/profile model (e.g., per-gate setup isolation).
- Change the semantic policy requirements for production code (tests/specs), except where
  we improve error clarity for docs-only tasks.

## Improvements

### 1) SpecLint preflight (run before setup)

ACCEPTANCE: speclint_preflight_short_circuit

- Given a verify profile that includes:
  - at least one `spec_lint` gate (hard)
  - at least one setup step (e.g., creating a venv or installing deps)
- And the `spec_lint` gate would FAIL
- Then verification MUST:
  - run `spec_lint` before setup
  - short-circuit without running any setup steps
  - return a FAIL verdict whose `setup_results` are empty

Rationale: `spec_lint` is a pure repo-content lint and does not require environment setup.

```python
import shutil
import subprocess
import tempfile
from pathlib import Path

from code_assist.orchestrator.models import GateSpec, SetupSpec, SpecLintGateSpec, VerifyProfile
from code_assist.orchestrator.verification import VerificationRunner


def _run(cmd: list[str], *, cwd: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(cmd, cwd=str(cwd), check=True, capture_output=True, text=True)


def test_speclint_preflight_runs_before_setup_and_short_circuits() -> None:
    repo = Path(tempfile.mkdtemp(prefix="code-assist-spec-preflight-")).resolve()
    try:
        _run(["git", "init", "-b", "main"], cwd=repo)
        _run(["git", "config", "user.email", "docs-as-tests@example.com"], cwd=repo)
        _run(["git", "config", "user.name", "Docs As Tests"], cwd=repo)
        (repo / "README.md").write_text("temp repo\n", encoding="utf-8")

        # Create a tiny repo whose SpecLint will FAIL deterministically:
        # it contains a spec file with a tagged block but *no* markdown table,
        # which violates MISSING_EDGE_CASE_TABLE (default SpecLint config).
        (repo / "spec").mkdir(parents=True, exist_ok=True)
        (repo / "spec" / "x.md").write_text("INVARIANT: i1\nassert True\n", encoding="utf-8")

        _run(["git", "add", "-A"], cwd=repo)
        _run(["git", "commit", "--no-gpg-sign", "-m", "init"], cwd=repo)

        artifacts = repo / ".tmp_artifacts"
        runner = VerificationRunner(artifacts)

        # Setup step should *not* run if spec_lint fails hard in preflight.
        sentinel = repo / "setup_ran.txt"
        profile = VerifyProfile(
            name="preflight_demo",
            setup=[
                SetupSpec(
                    name="touch_sentinel",
                    cmd=["python", "-c", f"open({str(sentinel)!r}, 'w').write('ran')"],
                )
            ],
            gates=[
                GateSpec(
                    name="spec_lint",
                    cmd=[],
                    type="spec_lint",
                    hard=True,
                    spec_lint=SpecLintGateSpec(spec_dirs=["spec"], auto_questions=False, blocking_questions=False),
                )
            ],
        )

        verdict = runner.run(task_id="T-0001", profile=profile, cwd=repo, run_key="baseline")
        assert verdict.status == "FAIL"
        assert verdict.setup_results == []
        assert not sentinel.exists()
    finally:
        shutil.rmtree(repo, ignore_errors=True)
```

### 2) Docs-ish objective guardrail (always enforce docs-only patches)

ACCEPTANCE: docsish_guardrail_always

- Given a task objective that is “docs-ish” (contains “docs”, “readme”, etc.)
- When evaluating any candidate patch (agent-generated or inbox):
  - If the patch does not touch `docs/` or `README.md`, it MUST be rejected with a clear policy error:
    - `Docs objective requires touching docs/ or README.md; touched=[...]`
  - This rejection MUST happen even if baseline verification is currently FAILing.

Rationale: For docs tasks, we should not propose code changes to fix unrelated failures; instead we should
produce a docs patch that resolves the docs-related gate failures.

```python
import shutil
import subprocess
import tempfile
from pathlib import Path

from code_assist.orchestrator.orchestrator import Orchestrator


def _run(cmd: list[str], *, cwd: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(cmd, cwd=str(cwd), check=True, capture_output=True, text=True)


def test_docsish_objective_rejects_non_docs_patch_even_if_baseline_fails() -> None:
    repo = Path(tempfile.mkdtemp(prefix="code-assist-docsish-guardrail-")).resolve()
    try:
        _run(["git", "init", "-b", "main"], cwd=repo)
        _run(["git", "config", "user.email", "docs-as-tests@example.com"], cwd=repo)
        _run(["git", "config", "user.name", "Docs As Tests"], cwd=repo)

        (repo / "README.md").write_text("temp repo\n", encoding="utf-8")
        (repo / "src").mkdir(parents=True, exist_ok=True)
        (repo / "src" / "demo.py").write_text("def api(x: int) -> int:\n    return x\n", encoding="utf-8")
        _run(["git", "add", "-A"], cwd=repo)
        _run(["git", "commit", "--no-gpg-sign", "-m", "init"], cwd=repo)

        orch = Orchestrator.for_repo(repo, agent="mock")
        orch.init_repo_state()
        task = orch.create_task(objective="Update docs and README", task_type="bugfix")

        # Make a patch that touches src/ only.
        (repo / "src" / "demo.py").write_text("def api(x: int) -> int:\n    return x + 1\n", encoding="utf-8")
        diff = subprocess.run(["git", "diff"], cwd=str(repo), check=True, capture_output=True, text=True).stdout
        assert diff.strip()
        patch_path = (repo / "patch.diff").resolve()
        patch_path.write_text(diff, encoding="utf-8")

        out = orch._evaluate_candidate_patch(
            task=task,
            worktree=repo,
            proposal_key="example",
            proposal={},
            patch_path=patch_path,
            baseline_status="FAIL",
            stuck=False,
            require_evidence_patch=False,
            max_loc_delta=None,
            node_id=None,
            context_pack_path=None,
            primary_error="baseline failing",
            failed_gates=["spec_lint"],
        )
        assert out["policy"]["ok"] is False
        assert "Docs objective requires touching docs/ or README.md" in str(out["policy"]["reason"])
    finally:
        shutil.rmtree(repo, ignore_errors=True)
```

## Edge cases

| Scenario | Expected behavior |
|---|---|
| Docs-ish objective + patch touches `src/` only | Reject with docs-only error (not “touch tests/”) |
| Docs-ish objective + patch touches `README.md` only | Accept (subject to other policy checks) |
| Non-doc objective + patch touches `src/` only | Normal policy applies |
| `spec_lint` fails hard early | Setup steps are skipped; gate logs/report still written |

## Threat model

This spec includes the word “api” (e.g., example function names) but the behavior described here is **local-only** orchestrator logic.

- **Assets**: repository contents; task/event logs under `.code_assist/`; verification artifacts.
- **Trust boundaries**: untrusted patch text / repo content; untrusted markdown in `spec/` (compiled into tests); subprocess execution.
- **Threats**:
  - Malicious or surprising patches trying to escape the repo root or run arbitrary commands.
  - Specs/tests that try to read/modify files outside the temporary repo used in acceptance snippets.
- **Mitigations**:
  - Keep “docs-as-tests” snippets operating on temporary directories and avoid network calls.
  - Enforcement happens via existing policy checks (e.g., touched-path guardrails) and sandboxed command execution in verification.


