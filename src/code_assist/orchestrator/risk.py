from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Iterable


@dataclass(frozen=True)
class RiskDecision:
    risk_tier: str  # low|med|high|critical
    reasons: list[str]
    public_api_changed: bool = False
    dependency_changed: bool = False
    config_changed: bool = False


_DIFF_FILE_RX = re.compile(r"^diff --git a/(.+?) b/(.+?)\s*$")


def _iter_patch_files_and_added_lines(patch_text: str) -> Iterable[tuple[str, str]]:
    """
    Yield (path, added_line_without_plus) pairs for unified diffs.
    Best-effort; ignores binary patches (which are forbidden elsewhere).
    """
    cur_path: str | None = None
    for ln in (patch_text or "").splitlines():
        m = _DIFF_FILE_RX.match(ln)
        if m:
            # Prefer b/path for edits/adds; fall back to a/path.
            cur_path = m.group(2) or m.group(1)
            continue
        if cur_path is None:
            continue
        if not ln.startswith("+"):
            continue
        if ln.startswith("+++ "):
            continue
        yield cur_path, ln[1:]


def compute_risk_decision(
    *,
    touched_paths: list[str],
    patch_text: str,
    prod_prefixes: Iterable[str] = ("src/", "app/", "lib/"),
) -> RiskDecision:
    """
    Deterministic, conservative heuristic risk classifier.
    Intended to let the orchestrator choose stricter verification bundles for small models.
    """
    touched = [str(p) for p in (touched_paths or []) if str(p)]
    touched_l = [p.lower() for p in touched]

    reasons: list[str] = []

    # Dependency manifests / lockfiles.
    dep_files = {
        "pyproject.toml",
        "requirements.txt",
        "requirements-dev.txt",
        "package.json",
        "package-lock.json",
        "pnpm-lock.yaml",
        "yarn.lock",
        "poetry.lock",
        "uv.lock",
        "pdm.lock",
        "pipfile.lock",
        "cargo.toml",
        "cargo.lock",
        "go.mod",
        "go.sum",
    }
    dep_files_l = {p.lower() for p in dep_files}
    dependency_changed = any((p.lower() in dep_files_l) for p in touched)
    if dependency_changed:
        reasons.append("dependency_change")

    # Config changes (broad but practical).
    config_changed = False
    for p in touched:
        pl = p.lower()
        if pl.endswith((".yml", ".yaml", ".toml", ".ini")):
            config_changed = True
        if pl.endswith(".json") and any(x in pl for x in ["/config", "config/", ".github/workflows"]):
            config_changed = True
    if config_changed:
        reasons.append("config_change")

    # High-risk path families.
    critical_markers = ["payments", "billing", "invoice", "stripe", "card", "pci"]
    high_markers = [
        "auth",
        "session",
        "crypto",
        "oauth",
        "jwt",
        "terraform",
        "k8s",
        "kubernetes",
        "helm",
        "infra",
        "deploy",
        "docker",
        ".github/workflows",
    ]
    is_critical_path = any(any(m in pl for m in critical_markers) for pl in touched_l)
    is_high_path = any(any(m in pl for m in high_markers) for pl in touched_l)
    if is_critical_path:
        reasons.append("critical_paths")
    if is_high_path:
        reasons.append("high_risk_paths")

    # Public API heuristics (best-effort): new top-level exports in prod prefixes.
    public_api_changed = False
    prod_prefs = tuple(str(x) for x in prod_prefixes)
    for path, added in _iter_patch_files_and_added_lines(patch_text):
        # Only consider prod-ish code paths.
        if not any(path.startswith(pref) for pref in prod_prefs):
            continue
        s = (added or "").lstrip()
        # Python: top-level def/class not starting with underscore.
        m = re.match(r"^(def|class)\s+([A-Za-z_][A-Za-z0-9_]*)\b", s)
        if m:
            nm = m.group(2)
            if nm and not nm.startswith("_"):
                public_api_changed = True
                break
        # JS/TS: export ...
        if re.match(r"^export\s+", s):
            public_api_changed = True
            break
    if public_api_changed:
        reasons.append("public_api_change")

    # Risk tier decision (conservative).
    risk_tier = "low"
    if is_critical_path:
        risk_tier = "critical"
    elif is_high_path or dependency_changed:
        risk_tier = "high"
    elif public_api_changed or config_changed:
        risk_tier = "med"

    return RiskDecision(
        risk_tier=risk_tier,
        reasons=reasons,
        public_api_changed=public_api_changed,
        dependency_changed=dependency_changed,
        config_changed=config_changed,
    )


