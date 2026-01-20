# Architecture docs are enforced

This spec checks that `docs/architecture/ARCHITECTURE.md` stays aligned with the codebase.

| Claim type | Example | Verification |
|---|---|---|
| Class/module references | `code_assist.orchestrator.orchestrator.Orchestrator` | import and attribute existence |
| Key data paths | `.code_assist/db.sqlite3` | doc mentions expected paths |

ACCEPTANCE: architecture_doc_references_real_symbols

```python
import importlib


def test_architecture_doc_references_real_symbols() -> None:
    # The doc references these canonical objects; ensure they exist and are importable.
    mod = importlib.import_module("code_assist.orchestrator.orchestrator")
    assert hasattr(mod, "Orchestrator")

    mod = importlib.import_module("code_assist.orchestrator.verification")
    assert hasattr(mod, "VerificationRunner")

    mod = importlib.import_module("code_assist.orchestrator.policy")
    assert hasattr(mod, "PolicyEngine")
```

ACCEPTANCE: architecture_doc_mentions_expected_state_paths

```python
from pathlib import Path


def test_architecture_doc_mentions_expected_state_paths() -> None:
    doc = (Path(".") / "docs" / "architecture" / "ARCHITECTURE.md").read_text(encoding="utf-8")

    # Keep these in sync with the Architecture doc's “Key data paths” section.
    for needle in [
        ".code_assist/db.sqlite3",
        ".code_assist/inbox/<TASK_ID>/",
        ".code_assist/artifacts/<TASK_ID>/",
        ".code_assist/profiles/*.json",
    ]:
        assert needle in doc, f"ARCHITECTURE.md missing expected key path: {needle}"
```

ACCEPTANCE: architecture_doc_mentions_production_contracts

```python
from pathlib import Path


def test_architecture_doc_mentions_production_contracts_pack() -> None:
    doc = (Path(".") / "docs" / "architecture" / "ARCHITECTURE.md").read_text(encoding="utf-8")
    assert "docs/spec/production_contracts.md" in doc
    assert "contracts_strict" in doc
```


