from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class FailureClass:
    kind: str
    detail: str | None = None

    def model_dump(self) -> dict[str, object]:
        return {"kind": self.kind, "detail": self.detail}


def classify_failure(primary_error: str | None) -> FailureClass:
    """
    Very small heuristic classifier to route prompts/agents later.
    """
    txt = (primary_error or "").lower()
    if not txt.strip():
        return FailureClass(kind="unknown", detail=None)
    if "module not found" in txt or "modulenotfounderror" in txt or "importerror" in txt:
        return FailureClass(kind="import", detail=None)
    if "mypy" in txt or "type error" in txt:
        return FailureClass(kind="type", detail=None)
    if "assert" in txt or "failed" in txt or "pytest" in txt:
        return FailureClass(kind="test", detail=None)
    if "timeout" in txt:
        return FailureClass(kind="timeout", detail=None)
    if "flake" in txt or "flaky" in txt:
        return FailureClass(kind="flaky", detail=None)
    return FailureClass(kind="other", detail=None)


