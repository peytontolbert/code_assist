from __future__ import annotations

from pathlib import Path

import pytest

from code_assist.orchestrator.docs_as_tests import compile_docs_as_tests
from code_assist.orchestrator.models import DocsAsTestsGateSpec, GateSpec, VerifyProfile
from code_assist.orchestrator.verification import VerificationRunner


def _write(p: Path, s: str) -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(s, encoding="utf-8")


def test_docs_as_tests_compiler_extracts_blocks_and_generates_pytest_files(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _write(
        repo / "docs" / "spec" / "demo.md",
        "\n".join(
            [
                "# Demo",
                "",
                "ACCEPTANCE: demo_pass",
                "",
                "```python",
                "def test_demo_pass():",
                "    assert 1 + 1 == 2",
                "```",
                "",
            ]
        )
        + "\n",
    )

    out_dir = repo / ".code_assist" / "oracle" / "docs_as_tests" / "generated"
    res = compile_docs_as_tests(repo_root=repo, spec_dirs=["docs/spec"], out_dir=out_dir, tags=["ACCEPTANCE"])
    assert len(res.blocks) == 1
    assert res.blocks[0].block_id == "demo_pass"
    assert len(res.generated_files) == 1
    gen = Path(res.generated_files[0])
    assert gen.exists()
    assert "def test_demo_pass" in gen.read_text(encoding="utf-8")

def test_docs_as_tests_compiler_can_generate_node_test_files(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _write(
        repo / "docs" / "spec" / "demo.md",
        "\n".join(
            [
                "# Demo",
                "",
                "ACCEPTANCE: demo_js",
                "",
                "```javascript",
                "const test = require('node:test');",
                "const assert = require('node:assert/strict');",
                "test('demo_js', () => {",
                "  assert.equal(1 + 1, 2);",
                "});",
                "```",
                "",
            ]
        )
        + "\n",
    )
    out_dir = repo / ".code_assist" / "oracle" / "docs_as_tests" / "generated_js"
    res = compile_docs_as_tests(repo_root=repo, spec_dirs=["docs/spec"], out_dir=out_dir, tags=["ACCEPTANCE"], language="javascript")
    assert len(res.blocks) == 1
    assert len(res.generated_files) == 1
    gen = Path(res.generated_files[0])
    assert gen.exists()
    assert gen.name.endswith(".test.js")
    assert "node:test" in gen.read_text(encoding="utf-8")


def _node_test_available() -> bool:
    import shutil
    import subprocess

    if shutil.which("node") is None:
        return False
    try:
        p = subprocess.run(["node", "-e", "require('node:test'); console.log('ok')"], capture_output=True, text=True, timeout=3)
        return p.returncode == 0
    except Exception:
        return False


def test_verification_docs_as_tests_gate_runs_pytest_and_writes_oracle_artifacts(tmp_path: Path) -> None:
    artifacts = tmp_path / "artifacts"
    runner = VerificationRunner(artifacts)

    repo = tmp_path / "repo"
    repo.mkdir()

    # Passing case: has a python snippet.
    _write(
        repo / "docs" / "spec" / "demo.md",
        "\n".join(
            [
                "ACCEPTANCE: ok",
                "```python",
                "def test_ok():",
                "    assert True",
                "```",
                "",
            ]
        )
        + "\n",
    )
    profile = VerifyProfile(
        name="oracle_acceptance",
        gates=[
            GateSpec(
                name="acceptance",
                cmd=[],
                type="docs_as_tests",
                docs_as_tests=DocsAsTestsGateSpec(spec_dirs=["docs/spec"], out_dir=".code_assist/oracle/docs_as_tests/generated"),
            )
        ],
    )
    verdict = runner.run(task_id="T-0001", profile=profile, cwd=repo)
    assert verdict.status == "PASS"
    junit = artifacts / "T-0001" / "oracle" / "docs_as_tests" / "acceptance" / "junit.xml"
    assert junit.exists()

    # Failing case: missing snippet -> compiler generates a failing test.
    repo2 = tmp_path / "repo2"
    repo2.mkdir()
    _write(repo2 / "docs" / "spec" / "demo.md", "ACCEPTANCE: missing\n\n(no snippet)\n")
    verdict2 = runner.run(task_id="T-0002", profile=profile, cwd=repo2)
    assert verdict2.status == "FAIL"
    assert "acceptance" in verdict2.failed_gates


def test_verification_docs_as_tests_gate_runs_node_test_for_javascript(tmp_path: Path) -> None:
    if not _node_test_available():
        pytest.skip("node:test not available")

    artifacts = tmp_path / "artifacts"
    runner = VerificationRunner(artifacts)
    repo = tmp_path / "repo"
    repo.mkdir()
    _write(
        repo / "docs" / "spec" / "demo.md",
        "\n".join(
            [
                "ACCEPTANCE: ok_js",
                "```javascript",
                "const test = require('node:test');",
                "const assert = require('node:assert/strict');",
                "test('ok_js', () => {",
                "  assert.equal(2 + 2, 4);",
                "});",
                "```",
                "",
            ]
        )
        + "\n",
    )
    profile = VerifyProfile(
        name="oracle_acceptance_js",
        gates=[
            GateSpec(
                name="acceptance_js",
                cmd=[],
                type="docs_as_tests",
                docs_as_tests=DocsAsTestsGateSpec(
                    spec_dirs=["docs/spec"],
                    out_dir=".code_assist/oracle/docs_as_tests/generated_js",
                    language="javascript",
                ),
                skip_if_missing=True,
            )
        ],
    )
    verdict = runner.run(task_id="T-0003", profile=profile, cwd=repo)
    assert verdict.status == "PASS"


