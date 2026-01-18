from __future__ import annotations

import re
from typing import Any

# NOTE: This is best-effort redaction for logs/artifacts. It is not meant to be a
# full secret scanner, but it should prevent common token formats from being
# persisted into `.code_assist/artifacts/*` and the SQLite event log.


_REPLACEMENT = "<REDACTED>"


_TEXT_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    # Private keys (multi-line)
    (
        re.compile(
            r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----",
            flags=re.MULTILINE,
        ),
        "-----BEGIN PRIVATE KEY-----\n<REDACTED>\n-----END PRIVATE KEY-----",
    ),
    # GitHub personal access tokens (classic)
    (re.compile(r"\bghp_[A-Za-z0-9]{20,}\b"), _REPLACEMENT),
    # OpenAI-style keys (common)
    (re.compile(r"\bsk-[A-Za-z0-9]{20,}\b"), _REPLACEMENT),
    # AWS access key id
    (re.compile(r"\bAKIA[0-9A-Z]{16}\b"), _REPLACEMENT),
    # JWTs
    (re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b"), _REPLACEMENT),
    # Bearer tokens
    (re.compile(r"(?i)\bBearer\s+[A-Za-z0-9\-._~+/]+=*"), "Bearer " + _REPLACEMENT),
    # Generic key/value assignments (keep key name, redact value)
    (
        re.compile(r"(?i)\b(password|passwd|secret|token|api[_-]?key)\b\s*[:=]\s*([\"']?)([^\"'\s]{6,})(\2)"),
        r"\1=" + _REPLACEMENT,
    ),
]


def redact_text(text: str) -> str:
    if not text:
        return text
    out = text
    for rx, repl in _TEXT_PATTERNS:
        out = rx.sub(repl, out)
    return out


def redact_json(obj: Any) -> Any:
    """
    Recursively redact secrets from JSON-like structures (dict/list/str).
    """
    if obj is None:
        return None
    if isinstance(obj, str):
        return redact_text(obj)
    if isinstance(obj, list):
        return [redact_json(x) for x in obj]
    if isinstance(obj, dict):
        return {k: redact_json(v) for k, v in obj.items()}
    return obj


