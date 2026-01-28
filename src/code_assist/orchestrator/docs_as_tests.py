from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

try:
    import yaml  # type: ignore
except Exception:  # pragma: no cover
    yaml = None


TAG_RE = re.compile(r"^(?P<tag>ACCEPTANCE|INVARIANT):\s*(?P<id>[A-Za-z0-9_.-]+)\s*$")
FENCE_START_RE = re.compile(r"^```(?P<lang>[A-Za-z0-9_+-]*)\s*$")
FENCE_END_RE = re.compile(r"^```\s*$")


@dataclass(frozen=True)
class SpecBlock:
    tag: str
    block_id: str
    source_path: str
    start_line: int
    end_line: int
    python_snippets: list[str]
    javascript_snippets: list[str]
    state_machine_specs: list[str]

    def model_dump(self) -> dict[str, object]:
        return {
            "tag": self.tag,
            "id": self.block_id,
            "source_path": self.source_path,
            "start_line": self.start_line,
            "end_line": self.end_line,
            "python_snippets": list(self.python_snippets),
            "javascript_snippets": list(self.javascript_snippets),
            "state_machine_specs": list(self.state_machine_specs),
        }


@dataclass(frozen=True)
class CompileResult:
    blocks: list[SpecBlock]
    generated_files: list[str]

    def model_dump(self) -> dict[str, object]:
        return {
            "blocks": [b.model_dump() for b in self.blocks],
            "generated_files": list(self.generated_files),
        }


def _iter_md_files(root: Path) -> list[Path]:
    if not root.exists() or not root.is_dir():
        return []
    return sorted([p for p in root.rglob("*.md") if p.is_file()])


def _extract_blocks_from_markdown(*, md_path: Path, allowed_tags: set[str]) -> list[SpecBlock]:
    text = md_path.read_text(encoding="utf-8", errors="replace")
    lines = text.splitlines()

    blocks: list[SpecBlock] = []
    cur_tag: str | None = None
    cur_id: str | None = None
    cur_start: int | None = None
    cur_py: list[str] = []
    cur_js: list[str] = []
    cur_sm: list[str] = []

    in_fence = False
    fence_lang = ""
    fence_buf: list[str] = []

    def _flush_block(end_line: int) -> None:
        nonlocal cur_tag, cur_id, cur_start, cur_py, cur_js, cur_sm
        if cur_tag is None or cur_id is None or cur_start is None:
            return
        blocks.append(
            SpecBlock(
                tag=cur_tag,
                block_id=cur_id,
                source_path=str(md_path),
                start_line=int(cur_start),
                end_line=int(end_line),
                python_snippets=list(cur_py),
                javascript_snippets=list(cur_js),
                state_machine_specs=list(cur_sm),
            )
        )
        cur_tag = None
        cur_id = None
        cur_start = None
        cur_py = []
        cur_js = []
        cur_sm = []

    for i, line in enumerate(lines, start=1):
        mtag = TAG_RE.match(line.strip())
        if not in_fence and mtag and mtag.group("tag") in allowed_tags:
            # Starting a new block: flush previous (if any)
            if cur_tag is not None and cur_start is not None:
                _flush_block(i - 1)
            cur_tag = mtag.group("tag")
            cur_id = mtag.group("id")
            cur_start = i
            continue

        mfence = FENCE_START_RE.match(line.strip())
        if not in_fence and mfence:
            in_fence = True
            fence_lang = (mfence.group("lang") or "").strip().lower()
            fence_buf = []
            continue

        if in_fence and FENCE_END_RE.match(line.strip()):
            in_fence = False
            if cur_tag is not None and fence_lang in {"py", "python"}:
                cur_py.append("\n".join(fence_buf).rstrip() + "\n")
            if cur_tag is not None and fence_lang in {"js", "javascript"}:
                cur_js.append("\n".join(fence_buf).rstrip() + "\n")
            if cur_tag is not None and fence_lang in {"state_machine", "stateful", "model"}:
                cur_sm.append("\n".join(fence_buf).rstrip() + "\n")
            fence_lang = ""
            fence_buf = []
            continue

        if in_fence:
            fence_buf.append(line)

    if cur_tag is not None and cur_start is not None:
        _flush_block(len(lines))
    return blocks


def _safe_py_ident(s: str) -> str:
    out = re.sub(r"[^A-Za-z0-9_]+", "_", s or "").strip("_")
    if not out:
        return "x"
    if out[0].isdigit():
        out = f"_{out}"
    return out


def _generate_state_machine_test(*, block_id: str, spec_text: str) -> str:
    """
    Generate a Hypothesis RuleBasedStateMachine test from a YAML-ish spec.

    Spec schema (MVP):
      name: Optional[str]
      init: {var: "<python expr>", ...}
      rules:
        - name: str
          pre: Optional["<python expr>"]
          updates: {var: "<python expr>", ...}
      invariants: ["<python expr>", ...]
      settings: Optional[{max_examples:int, stateful_step_count:int}]
    """
    if yaml is None:
        raise RuntimeError("PyYAML is required for state_machine specs")
    obj = yaml.safe_load(spec_text)  # type: ignore[call-arg]
    if obj is None:
        obj = {}
    if not isinstance(obj, dict):
        raise ValueError("state_machine spec must be a mapping")

    name = str(obj.get("name") or f"StateMachine_{block_id}")
    cls_name = _safe_py_ident(name)

    init = obj.get("init") if isinstance(obj.get("init"), dict) else {}
    init_items: list[tuple[str, str]] = []
    for k, v in init.items():
        if not isinstance(k, str) or not k.strip():
            continue
        init_items.append((k.strip(), str(v)))
    init_items.sort(key=lambda x: x[0])

    rules_obj = obj.get("rules")
    rules: list[dict[str, Any]] = []
    if isinstance(rules_obj, list):
        for r in rules_obj:
            if isinstance(r, dict):
                rules.append(r)
    elif isinstance(rules_obj, dict):
        # Allow mapping form: {rule_name: {pre, updates}}
        for rk, rv in rules_obj.items():
            if not isinstance(rk, str) or not rk.strip():
                continue
            d: dict[str, Any] = {"name": rk}
            if isinstance(rv, dict):
                d.update(rv)
            rules.append(d)
    rules.sort(key=lambda d: str(d.get("name") or ""))

    invs_obj = obj.get("invariants")
    invs: list[str] = []
    if isinstance(invs_obj, list):
        for it in invs_obj:
            if isinstance(it, str) and it.strip():
                invs.append(it.strip())

    settings_obj = obj.get("settings") if isinstance(obj.get("settings"), dict) else {}
    max_examples = int(settings_obj.get("max_examples") or 25)
    step_count = int(settings_obj.get("stateful_step_count") or 20)

    # Deterministic template (no f-string evaluation of user content).
    lines: list[str] = []
    lines.append("from __future__ import annotations\n")
    lines.append("\n")
    lines.append("from hypothesis import settings\n")
    lines.append("from hypothesis.stateful import RuleBasedStateMachine, invariant, precondition, rule\n")
    lines.append("\n\n")
    lines.append(f"class {cls_name}(RuleBasedStateMachine):\n")
    lines.append("    def __init__(self):\n")
    lines.append("        super().__init__()\n")
    if init_items:
        for var, expr in init_items:
            lines.append(f"        self.{_safe_py_ident(var)} = {expr}\n")
    else:
        lines.append("        pass\n")
    lines.append("\n")

    # Rules
    for r in rules:
        rname = str(r.get("name") or "rule")
        mname = _safe_py_ident(rname)
        pre = r.get("pre")
        updates = r.get("updates") if isinstance(r.get("updates"), dict) else {}
        lines.append("    ")
        # Settings placed on each rule method so Hypothesis picks it up reliably.
        lines.append(f"@settings(max_examples={max_examples}, stateful_step_count={step_count}, deadline=None)\n")
        if isinstance(pre, str) and pre.strip():
            lines.append("    ")
            lines.append(f"@precondition(lambda self: {pre.strip()})\n")
        lines.append("    @rule()\n")
        lines.append(f"    def {mname}(self):\n")
        if updates:
            for k in sorted([str(x) for x in updates.keys()]):
                expr = updates.get(k)
                if expr is None:
                    continue
                lines.append(f"        self.{_safe_py_ident(k)} = {str(expr)}\n")
        else:
            lines.append("        pass\n")
        lines.append("\n")

    # Invariants
    for idx, expr in enumerate(invs):
        lines.append("    @invariant()\n")
        lines.append(f"    def invariant_{idx}(self):\n")
        lines.append(f"        assert {expr}\n")
        lines.append("\n")

    lines.append(f"Test{cls_name} = {cls_name}.TestCase\n")
    return "".join(lines)


def compile_docs_as_tests(
    *,
    repo_root: Path,
    spec_dirs: list[str],
    out_dir: Path,
    tags: list[str] | None = None,
    language: str = "python",
) -> CompileResult:
    """
    MVP docs-as-tests:
    - Find markdown files under spec_dirs (relative to repo_root)
    - Extract blocks starting with 'ACCEPTANCE: <id>' or 'INVARIANT: <id>'
    - For each block, extract ```python fenced snippets and write them into pytest files.
    """
    allowed_tags = set(tags or ["ACCEPTANCE", "INVARIANT"])

    md_files: list[Path] = []
    for d in spec_dirs:
        md_files.extend(_iter_md_files((repo_root / d).resolve()))
    md_files = sorted(set(md_files))

    blocks: list[SpecBlock] = []
    for p in md_files:
        blocks.extend(_extract_blocks_from_markdown(md_path=p, allowed_tags=allowed_tags))

    out_dir.mkdir(parents=True, exist_ok=True)
    generated: list[str] = []

    # Deterministic ordering by (tag, id, source_path, start_line)
    blocks_sorted = sorted(blocks, key=lambda b: (b.tag, b.block_id, b.source_path, b.start_line))
    lang = (language or "python").strip().lower()
    if lang not in {"python", "javascript"}:
        raise ValueError(f"Unsupported language: {language!r}")

    # For Python tests, ensure repo-local `src/` is importable even when the package
    # is not installed (common in CI / worktree sandboxes).
    #
    # Do this via conftest.py so we don't break `from __future__` imports inside
    # generated snippets (future imports must appear first in a module).
    if lang == "python":
        conftest = (
            "from __future__ import annotations\n\n"
            "import sys\n"
            "from pathlib import Path\n\n"
            "def _ensure_src_on_path() -> None:\n"
            "    # Prefer the current working directory when running pytest from a repo root.\n"
            "    root = Path.cwd().resolve()\n"
            "    src = (root / 'src').resolve()\n"
            "    if src.exists() and src.is_dir():\n"
            "        sp = str(src)\n"
            "        if sp not in sys.path:\n"
            "            sys.path.insert(0, sp)\n"
            "        return\n"
            "    # Fallback: walk upwards from the generated test directory.\n"
            "    here = Path(__file__).resolve()\n"
            "    for p in [here.parent, *here.parents]:\n"
            "        src2 = (p / 'src').resolve()\n"
            "        if src2.exists() and src2.is_dir():\n"
            "            sp2 = str(src2)\n"
            "            if sp2 not in sys.path:\n"
            "                sys.path.insert(0, sp2)\n"
            "            return\n\n"
            "_ensure_src_on_path()\n"
        )
        conftest_path = out_dir / "conftest.py"
        conftest_path.write_text(conftest, encoding="utf-8")
        # NOTE: conftest.py is a support file (not a generated test), so keep it out of
        # generated_files to preserve the meaning of "generated test files".

    for b in blocks_sorted:
        safe_id = re.sub(r"[^A-Za-z0-9_]+", "_", b.block_id).strip("_") or "spec"
        fname = f"test_{b.tag.lower()}_{safe_id}.py" if lang == "python" else f"test_{b.tag.lower()}_{safe_id}.test.js"
        out_path = out_dir / fname

        if lang == "python":
            parts: list[str] = []
            if b.python_snippets:
                parts.append("".join(b.python_snippets))
            if b.state_machine_specs:
                for sm in b.state_machine_specs:
                    parts.append(_generate_state_machine_test(block_id=safe_id, spec_text=sm))
            if parts:
                body = "\n\n".join([p.rstrip() for p in parts]).rstrip() + "\n"
            else:
                # No tests provided: generate a failing test so acceptance can't silently pass.
                body = (
                    "def test_docs_as_tests_missing_snippet():\n"
                    f"    raise AssertionError('No python snippet provided for {b.tag}:{b.block_id} in {b.source_path}')\n"
                )
        else:
            if b.javascript_snippets:
                body = "".join(b.javascript_snippets)
            else:
                # Node's built-in test runner supports CommonJS requires reliably.
                msg = f"No javascript snippet provided for {b.tag}:{b.block_id} in {b.source_path}"
                body = (
                    "const test = require('node:test');\n"
                    "const assert = require('node:assert/strict');\n\n"
                    f"test('docs_as_tests_missing_snippet', () => {{\n"
                    f"  assert.fail({msg!r});\n"
                    "});\n"
                )

        content = (
            ("# Generated by code_assist docs-as-tests (MVP)\n" if lang == "python" else "// Generated by code_assist docs-as-tests (MVP)\n")
            + (f"# source: {b.source_path}:{b.start_line}-{b.end_line}\n\n" if lang == "python" else f"// source: {b.source_path}:{b.start_line}-{b.end_line}\n\n")
            + f"{body}"
        )
        out_path.write_text(content, encoding="utf-8")
        generated.append(str(out_path))

    return CompileResult(blocks=blocks_sorted, generated_files=generated)


