from __future__ import annotations

import re
from collections import Counter


_TOKEN_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]{1,}")

# Keep this intentionally tiny and deterministic.
_STOP = {
    "the",
    "and",
    "for",
    "with",
    "from",
    "this",
    "that",
    "into",
    "return",
    "true",
    "false",
    "none",
    "null",
    "todo",
}


def token_counts(text: str, *, max_terms: int = 256) -> dict[str, int]:
    """
    Deterministic tokenizer tuned for code-ish text.

    - Lowercase word-ish tokens.
    - Keep snake_case and split into parts too.
    - Return top-N terms by frequency (ties broken lexicographically).
    """
    c: Counter[str] = Counter()
    for raw in _TOKEN_RE.findall(text or ""):
        t = raw.lower()
        if len(t) <= 2 or t in _STOP:
            continue
        c[t] += 1
        if "_" in t:
            for part in t.split("_"):
                if len(part) <= 2 or part in _STOP:
                    continue
                c[part] += 1
    items = sorted(c.items(), key=lambda kv: (-kv[1], kv[0]))
    if max_terms and len(items) > max_terms:
        items = items[:max_terms]
    return dict(items)


