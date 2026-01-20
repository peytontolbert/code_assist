from __future__ import annotations

import pytest

from code_assist.orchestrator.policy import PolicyEngine, PolicyError


pytestmark = pytest.mark.contract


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


