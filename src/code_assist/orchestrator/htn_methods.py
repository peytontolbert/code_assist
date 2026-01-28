from __future__ import annotations

"""
HTN method stubs (CAAM L2).

In this codebase, templates are the primary deterministic planning mechanism.
These methods provide a place to grow structured decompositions beyond templates.
"""

from dataclasses import dataclass


@dataclass(frozen=True)
class HTNMethod:
    method_id: str
    description: str


BUILTIN_METHODS: list[HTNMethod] = [
    HTNMethod(method_id="fix_bug", description="reproduce → localize → patch → regression → gates"),
    HTNMethod(method_id="add_feature", description="spec → contract → implement → tests → docs → gates"),
    HTNMethod(method_id="refactor", description="invariants/traces → transform → equivalence tests → gates"),
    HTNMethod(method_id="migration", description="compat matrix → staged transform → dual-run tests → gates"),
]

