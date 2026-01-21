from __future__ import annotations

import difflib
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any


class TypedOpError(RuntimeError):
    pass


@dataclass(frozen=True)
class TranslateResult:
    patch_text: str
    touched_paths: list[str]


# Match both sync + async defs. We use this for deterministic block finding.
_DEF_RE = re.compile(
    r"^(?P<indent>[ \t]*)(?:async[ \t]+)?def[ \t]+(?P<name>[A-Za-z_][A-Za-z0-9_]*)[ \t]*\(",
    re.MULTILINE,
)
_CLASS_RE = re.compile(r"^(?P<indent>[ \t]*)class[ \t]+(?P<name>[A-Za-z_][A-Za-z0-9_]*)[ \t]*[(:]", re.MULTILINE)


def _unified_diff(*, rel_path: str, old: str, new: str) -> str:
    a = old.splitlines(keepends=True)
    b = new.splitlines(keepends=True)
    # Use git-like headers to keep downstream patch parsing stable.
    diff = difflib.unified_diff(a, b, fromfile=f"a/{rel_path}", tofile=f"b/{rel_path}")
    out = "".join(diff)
    # difflib doesn't add the "diff --git" header; add it for compatibility with patch parsers.
    if out:
        out = f"diff --git a/{rel_path} b/{rel_path}\n" + out
    return out


def _find_function_block(py_text: str, fn_name: str) -> tuple[int, int]:
    """
    Return (start_idx, end_idx) of the function block in the file.
    Heuristic but deterministic: finds 'def fn_name(' at column 0 and takes until next
    top-level def/class (column 0) or EOF.
    """
    # Build a combined list of top-level def/class starts to decide block boundaries.
    # IMPORTANT: Only operate on top-level functions (indent == "") to avoid surprising
    # modifications to nested defs or methods.
    starts: list[tuple[int, str, str]] = []  # (idx, kind, name)
    for m in _DEF_RE.finditer(py_text):
        if m.group("indent") == "":
            starts.append((m.start(), "def", m.group("name")))
    for m in _CLASS_RE.finditer(py_text):
        if m.group("indent") == "":
            starts.append((m.start(), "class", m.group("name")))
    starts.sort(key=lambda x: x[0])

    for i, (idx, kind, name) in enumerate(starts):
        if kind != "def" or name != fn_name:
            continue
        start = idx
        end = len(py_text)
        for (idx2, _k2, _n2) in starts[i + 1 :]:
            end = idx2
            break
        return start, end
    raise TypedOpError(f"function_not_found:{fn_name}")


def _apply_add_function(*, old: str, fn_code: str) -> str:
    txt = old
    if txt and not txt.endswith("\n"):
        txt += "\n"
    if txt and not txt.endswith("\n\n"):
        txt += "\n"
    return txt + fn_code.rstrip() + "\n"


def _apply_modify_function(*, old: str, fn_name: str, new_fn_code: str) -> str:
    start, end = _find_function_block(old, fn_name)
    return old[:start] + new_fn_code.rstrip() + "\n\n" + old[end:].lstrip("\n")


def translate_ops_to_patch(*, worktree: Path, ops: list[dict[str, Any]]) -> TranslateResult:
    """
    Deterministically translate a list of typed ops into a unified diff patch.
    This is intentionally conservative and currently supports Python text edits only.
    """
    patch_parts: list[str] = []
    touched: list[str] = []

    for op in ops:
        if not isinstance(op, dict) or "type" not in op:
            raise TypedOpError("invalid_op_missing_type")
        typ = str(op.get("type") or "").strip()
        if typ not in {
            "AddFunction",
            "ModifyFunction",
            "AddTestCase",
            "TightenInvariant",
            "UpdateDocsAcceptance",
            "RefactorRename",
        }:
            raise TypedOpError(f"unsupported_op:{typ}")

        rel = str(op.get("path") or "").strip().lstrip("/")
        if not rel:
            raise TypedOpError(f"{typ}:path_required")
        abs_path = (worktree / rel).resolve()
        try:
            abs_path.relative_to(worktree.resolve())
        except Exception:
            raise TypedOpError(f"{typ}:path_outside_worktree:{rel}")

        old = abs_path.read_text(encoding="utf-8", errors="replace") if abs_path.exists() else ""
        new = old

        if typ in {"AddFunction", "AddTestCase"}:
            code = str(op.get("code") or "")
            if len(code) > 25_000:
                raise TypedOpError(f"{typ}:code_too_large")
            if not rel.endswith(".py"):
                raise TypedOpError(f"{typ}:only_python_supported")
            abs_path.parent.mkdir(parents=True, exist_ok=True)
            new = _apply_add_function(old=old, fn_code=code)

        elif typ == "ModifyFunction":
            fn = str(op.get("name") or "").strip()
            code = str(op.get("code") or "")
            if not fn:
                raise TypedOpError("ModifyFunction:name_required")
            if len(code) > 30_000:
                raise TypedOpError("ModifyFunction:code_too_large")
            if not rel.endswith(".py"):
                raise TypedOpError("ModifyFunction:only_python_supported")
            new = _apply_modify_function(old=old, fn_name=fn, new_fn_code=code)

        elif typ == "RefactorRename":
            old_name = str(op.get("from") or "").strip()
            new_name = str(op.get("to") or "").strip()
            if not old_name or not new_name:
                raise TypedOpError("RefactorRename:from_to_required")
            if old_name == new_name:
                raise TypedOpError("RefactorRename:no_op")
            if not re.match(r"^[A-Za-z_][A-Za-z0-9_]*$", old_name) or not re.match(r"^[A-Za-z_][A-Za-z0-9_]*$", new_name):
                raise TypedOpError("RefactorRename:invalid_identifier")
            # Bounded, same-file replace (very conservative).
            count = old.count(old_name)
            if count > 50:
                raise TypedOpError("RefactorRename:too_many_occurrences")
            new = old.replace(old_name, new_name)

        elif typ in {"TightenInvariant", "UpdateDocsAcceptance"}:
            text = str(op.get("text") or "")
            if len(text) > 50_000:
                raise TypedOpError(f"{typ}:text_too_large")
            if not rel.endswith(".md"):
                raise TypedOpError(f"{typ}:only_markdown_supported")
            abs_path.parent.mkdir(parents=True, exist_ok=True)
            if old and not old.endswith("\n"):
                old += "\n"
            if old and not old.endswith("\n\n"):
                old += "\n"
            new = old + text.rstrip() + "\n"

        if new != old:
            patch_parts.append(_unified_diff(rel_path=rel, old=old, new=new))
            touched.append(rel)

    return TranslateResult(patch_text="".join(patch_parts), touched_paths=sorted(set(touched)))


