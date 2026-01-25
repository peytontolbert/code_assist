from __future__ import annotations

import ast
import random
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable


@dataclass(frozen=True)
class Mutation:
    """
    A single, deterministic mutation: replace the AST node at (lineno, col_offset) with `replacement_src`.
    """

    path: Path
    lineno: int
    col: int
    kind: str
    replacement_src: str


def _parse_py(path: Path) -> ast.AST | None:
    try:
        return ast.parse(path.read_text(encoding="utf-8", errors="replace"))
    except Exception:
        return None


def _iter_candidates(tree: ast.AST) -> list[tuple[str, int, int, str]]:
    """
    Return candidate mutation sites as tuples:
      (kind, lineno, col_offset, replacement_src)
    """
    out: list[tuple[str, int, int, str]] = []
    for node in ast.walk(tree):
        ln = int(getattr(node, "lineno", 0) or 0)
        col = int(getattr(node, "col_offset", 0) or 0)
        if ln <= 0:
            continue

        # --- boolean constants ---
        if isinstance(node, ast.Constant):
            if node.value is True:
                out.append(("const_bool", ln, col, "False"))
            elif node.value is False:
                out.append(("const_bool", ln, col, "True"))
            elif isinstance(node.value, (int, float)):
                # Very small numeric tweaks.
                if node.value == 0:
                    out.append(("const_num", ln, col, "1"))
                elif node.value == 1:
                    out.append(("const_num", ln, col, "0"))

        # --- unary not ---
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
            # Remove the not.
            out.append(("unary_not", ln, col, ast.unparse(node.operand) if hasattr(ast, "unparse") else "True"))

        # --- comparisons ---
        if isinstance(node, ast.Compare) and node.ops:
            op0 = node.ops[0]
            if isinstance(op0, ast.Eq):
                out.append(("cmp", ln, col, "False"))
            elif isinstance(op0, ast.NotEq):
                out.append(("cmp", ln, col, "True"))
            elif isinstance(op0, (ast.Lt, ast.LtE, ast.Gt, ast.GtE)):
                # Invert by flipping to a different comparison.
                out.append(("cmp", ln, col, "True"))

        # --- binary operators ---
        if isinstance(node, ast.BinOp):
            if isinstance(node.op, ast.Add):
                out.append(("binop", ln, col, ast.unparse(ast.BinOp(left=node.left, op=ast.Sub(), right=node.right)) if hasattr(ast, "unparse") else "0"))
            elif isinstance(node.op, ast.Sub):
                out.append(("binop", ln, col, ast.unparse(ast.BinOp(left=node.left, op=ast.Add(), right=node.right)) if hasattr(ast, "unparse") else "0"))
            elif isinstance(node.op, ast.Mult):
                out.append(("binop", ln, col, ast.unparse(ast.BinOp(left=node.left, op=ast.Add(), right=node.right)) if hasattr(ast, "unparse") else "0"))

    # De-dupe by (lineno,col,kind,replacement).
    seen: set[tuple[int, int, str, str]] = set()
    uniq: list[tuple[str, int, int, str]] = []
    for kind, ln, col, rep in out:
        key = (int(ln), int(col), str(kind), str(rep))
        if key in seen:
            continue
        seen.add(key)
        uniq.append((kind, ln, col, rep))
    return uniq


def enumerate_mutations(*, paths: Iterable[Path], seed: int, max_mutations: int) -> list[Mutation]:
    """
    Deterministically enumerate up to max_mutations from candidate sites across paths.
    """
    cands: list[Mutation] = []
    for p in sorted([Path(x) for x in paths], key=lambda x: str(x)):
        tree = _parse_py(p)
        if tree is None:
            continue
        for kind, ln, col, rep in _iter_candidates(tree):
            cands.append(Mutation(path=p, lineno=int(ln), col=int(col), kind=str(kind), replacement_src=str(rep)))

    # Deterministic shuffle so we don't starve earlier files; seed pinned by config.
    rnd = random.Random(int(seed))
    rnd.shuffle(cands)
    return cands[: max(0, int(max_mutations))]


class _NodeRewriter(ast.NodeTransformer):
    def __init__(self, *, lineno: int, col: int, replacement: ast.AST):
        self.lineno = int(lineno)
        self.col = int(col)
        self.replacement = replacement
        self.applied = False

    def generic_visit(self, node):
        if not self.applied:
            ln = int(getattr(node, "lineno", 0) or 0)
            col = int(getattr(node, "col_offset", 0) or 0)
            if ln == self.lineno and col == self.col:
                self.applied = True
                return ast.copy_location(self.replacement, node)
        return super().generic_visit(node)


def apply_mutation(*, source: str, mutation: Mutation) -> tuple[str, bool]:
    """
    Apply the mutation to a Python source string; returns (new_source, applied_ok).
    """
    try:
        tree = ast.parse(source)
    except Exception:
        return source, False
    try:
        repl = ast.parse(str(mutation.replacement_src)).body
        if not repl:
            return source, False
        replacement_node = repl[0]
        # If it's a statement, use its value when possible.
        if isinstance(replacement_node, ast.Expr):
            replacement_node = replacement_node.value
    except Exception:
        return source, False

    rw = _NodeRewriter(lineno=mutation.lineno, col=mutation.col, replacement=replacement_node)  # type: ignore[arg-type]
    new_tree = rw.visit(tree)
    try:
        ast.fix_missing_locations(new_tree)
        if not rw.applied:
            return source, False
        out = ast.unparse(new_tree) if hasattr(ast, "unparse") else source
        if not out.endswith("\n"):
            out += "\n"
        return out, True
    except Exception:
        return source, False


