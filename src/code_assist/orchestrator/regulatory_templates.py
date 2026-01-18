from __future__ import annotations

import json
import importlib.resources as ilr
from typing import Any


def load_regulatory_template(name: str) -> dict[str, Any]:
    """
    Load a packaged regulatory evidence template by name.

    Templates live under `code_assist/resources/regulatory_templates/<name>.json`.
    """
    n = (name or "").strip()
    if not n:
        raise ValueError("template_name is empty")
    rel = f"regulatory_templates/{n}.json"
    try:
        txt = ilr.files("code_assist.resources").joinpath(rel).read_text(encoding="utf-8")
    except Exception as e:
        raise FileNotFoundError(f"regulatory template not found: {rel}") from e
    obj = json.loads(txt)
    if not isinstance(obj, dict):
        raise ValueError("template must be a JSON object")
    return obj


