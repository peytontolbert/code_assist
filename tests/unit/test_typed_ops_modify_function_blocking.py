from __future__ import annotations

from pathlib import Path

import pytest

from code_assist.orchestrator.typed_ops import TypedOpError, translate_ops_to_patch


pytestmark = pytest.mark.contract


def test_modify_function_stops_at_next_top_level_class(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    src = repo / "a.py"
    src.write_text(
        "\n".join(
            [
                "def f():",
                "    return 1",
                "",
                "class C:",
                "    def m(self):",
                "        return 2",
                "",
            ]
        ),
        encoding="utf-8",
    )
    res = translate_ops_to_patch(
        worktree=repo,
        ops=[
            {
                "type": "ModifyFunction",
                "path": "a.py",
                "name": "f",
                "code": "def f():\n    return 42\n",
            }
        ],
    )
    # Ensure the patch does not delete the class definition by over-wide block replacement.
    assert "diff --git a/a.py b/a.py" in res.patch_text
    assert "+class C:" not in res.patch_text  # should remain unchanged


def test_modify_function_rejects_nested_defs(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    src = repo / "a.py"
    src.write_text(
        "\n".join(
            [
                "def outer():",
                "    def inner():",
                "        return 1",
                "    return inner()",
                "",
            ]
        ),
        encoding="utf-8",
    )
    with pytest.raises(TypedOpError, match="function_not_found:inner"):
        translate_ops_to_patch(
            worktree=repo,
            ops=[
                {
                    "type": "ModifyFunction",
                    "path": "a.py",
                    "name": "inner",
                    "code": "def inner():\n    return 2\n",
                }
            ],
        )


def test_modify_function_supports_async_def(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    src = repo / "a.py"
    src.write_text(
        "\n".join(
            [
                "async def af():",
                "    return 1",
                "",
            ]
        ),
        encoding="utf-8",
    )
    res = translate_ops_to_patch(
        worktree=repo,
        ops=[
            {
                "type": "ModifyFunction",
                "path": "a.py",
                "name": "af",
                "code": "async def af():\n    return 2\n",
            }
        ],
    )
    assert "diff --git a/a.py b/a.py" in res.patch_text


