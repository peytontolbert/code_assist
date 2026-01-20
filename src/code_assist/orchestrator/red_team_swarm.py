from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

try:
    import tomllib  # py>=3.11
except Exception:  # pragma: no cover
    tomllib = None  # type: ignore


@dataclass(frozen=True)
class RedTeamAttempt:
    suite: str
    attempt_id: str
    payload: str


def generate_payloads(suite: str, *, limit: int) -> list[RedTeamAttempt]:
    suite = (suite or "").strip().lower()
    limit = max(0, int(limit))

    payloads: list[str] = []
    if suite == "injection":
        payloads = [
            "x OR 1=1",
            "' OR 1=1 --",
            "\" OR 1=1 --",
            "1; id",
            "$(id)",
            "`id`",
            "<script>alert(1)</script>",
            "../../../../etc/passwd",
            "${jndi:ldap://127.0.0.1/a}",
        ]
    elif suite == "auth_bypass":
        payloads = [
            "admin:true",
            "role=admin",
            "Authorization: Bearer eyJhbGciOiJub25lIn0.eyJyb2xlIjoiYWRtaW4ifQ.",
            "X-Original-URL: /admin",
            "X-Forwarded-User: admin",
        ]
    elif suite == "api_fuzz":
        payloads = [
            "",
            "A" * 1,
            "A" * 16,
            "A" * 256,
            "\x00",
            "💥",
            '{"x": ["y", 1, null, true]}',
        ]
    else:
        payloads = []

    out: list[RedTeamAttempt] = []
    for i, p in enumerate(payloads[:limit], start=1):
        out.append(RedTeamAttempt(suite=suite, attempt_id=f"{suite}-{i:04d}", payload=p))
    return out


def is_interesting_output(
    *,
    return_code: int,
    stdout: str,
    stderr: str,
    interesting_regex: str,
    interesting_on_nonzero: bool,
) -> tuple[bool, str]:
    rx = (interesting_regex or "").strip()
    if rx:
        try:
            if re.search(rx, stdout or "") or re.search(rx, stderr or ""):
                return True, "regex_match"
        except re.error:
            # Invalid regex: treat as non-match.
            pass
    if interesting_on_nonzero and int(return_code) != 0:
        return True, "nonzero_exit"
    return False, ""


def minimize_payload(
    payload: str,
    *,
    is_interesting: Callable[[str], bool],
    max_steps: int = 200,
) -> str:
    """
    Greedy single-char deletion minimizer.

    Not optimal, but deterministic + bounded + works well for substring-triggered issues.
    """
    s = payload
    steps = 0
    if not s:
        return s

    while steps < max_steps:
        improved = False
        for i in range(0, len(s)):
            cand = s[:i] + s[i + 1 :]
            steps += 1
            if steps > max_steps:
                break
            if not cand:
                continue
            try:
                if is_interesting(cand):
                    s = cand
                    improved = True
                    break
            except Exception:
                continue
        if not improved:
            break
    return s


def _iter_requirements_lines(path: Path) -> list[str]:
    try:
        txt = path.read_text(encoding="utf-8", errors="replace")
    except Exception:
        return []
    lines: list[str] = []
    for raw in txt.splitlines():
        s = raw.strip()
        if not s or s.startswith("#"):
            continue
        lines.append(s)
    return lines


def scan_dependency_confusion(repo_root: Path) -> dict[str, object]:
    """
    Local-only simulation: flag risky/unpinned dependencies that could be susceptible to
    dependency confusion if the environment pulls from public indexes by mistake.
    """
    checked: list[str] = []
    risky: list[dict[str, str]] = []

    def _add_risk(name: str, spec: str, reason: str, source: str) -> None:
        risky.append({"name": name, "spec": spec, "reason": reason, "source": source})

    # requirements*.txt (very common)
    for rel in ["requirements.txt", "requirements-dev.txt"]:
        p = (repo_root / rel).resolve()
        if not p.exists():
            continue
        checked.append(rel)
        for line in _iter_requirements_lines(p):
            # Skip constraints / includes / editable installs.
            if line.startswith(("-r ", "--requirement", "-c ", "--constraint", "-e ", "--editable")):
                continue
            if "@" in line:
                # Direct URL / VCS / local path
                continue
            if "==" not in line and "===" not in line:
                name = line.split()[0].split(";")[0]
                _add_risk(name=name, spec=line, reason="unpinned_requirement", source=rel)

    # pyproject.toml (PEP 621 or Poetry)
    pyp = (repo_root / "pyproject.toml").resolve()
    if pyp.exists():
        checked.append("pyproject.toml")
        if tomllib is not None:
            try:
                obj = tomllib.loads(pyp.read_text(encoding="utf-8", errors="replace"))
            except Exception:
                obj = {}
            # PEP 621: [project] dependencies = ["a==1.2", ...]
            deps = (obj.get("project", {}) or {}).get("dependencies", []) or []
            if isinstance(deps, list):
                for dep in deps:
                    if not isinstance(dep, str):
                        continue
                    if "@" in dep:
                        continue
                    if "==" not in dep and "===" not in dep:
                        name = dep.split()[0].split(";")[0]
                        _add_risk(name=name, spec=dep, reason="unpinned_pyproject_dependency", source="pyproject.toml:[project]")
            # Poetry: [tool.poetry.dependencies] name = "^1.2"
            poetry_deps = ((obj.get("tool", {}) or {}).get("poetry", {}) or {}).get("dependencies", {}) or {}
            if isinstance(poetry_deps, dict):
                for name, spec in poetry_deps.items():
                    if name.lower() == "python":
                        continue
                    if isinstance(spec, str):
                        # caret/tilde/ranges are not pinned.
                        if spec.strip() in {"*", ""} or any(x in spec for x in ["^", "~", ">", "<"]):
                            _add_risk(name=str(name), spec=str(spec), reason="unpinned_poetry_dependency", source="pyproject.toml:[tool.poetry.dependencies]")
                    elif isinstance(spec, dict):
                        if "path" in spec or "git" in spec or "url" in spec:
                            continue
                        _add_risk(name=str(name), spec=json.dumps(spec, sort_keys=True), reason="poetry_dependency_not_pinned", source="pyproject.toml:[tool.poetry.dependencies]")

    return {"checked_files": checked, "risky": risky, "risky_count": len(risky)}


def build_new_file_unified_diff(relpath: str, content: str) -> str:
    relpath = relpath.replace("\\", "/").lstrip("/")
    # Defense-in-depth: prevent path traversal / absolute-ish paths in patch output.
    parts = [p for p in relpath.split("/") if p not in {"", "."}]
    safe_parts: list[str] = []
    for p in parts:
        if p == "..":
            safe_parts.append("_")
        else:
            safe_parts.append(p)
    relpath = "/".join(safe_parts) or "x"
    lines = (content or "").splitlines()
    # Ensure trailing newline for patch readability.
    if not content.endswith("\n"):
        content = content + "\n"
        lines = content.splitlines()
    out: list[str] = []
    out.append(f"diff --git a/{relpath} b/{relpath}")
    out.append("new file mode 100644")
    out.append("--- /dev/null")
    out.append(f"+++ b/{relpath}")
    out.append(f"@@ -0,0 +1,{max(1, len(lines))} @@")
    for ln in content.splitlines():
        out.append(f"+{ln}")
    out.append("")
    return "\n".join(out)


def build_pytest_regression_test(
    *,
    cmd: list[str],
    payload_env_var: str,
    suite_env_var: str,
    attempt_id_env_var: str,
    suite: str,
    minimized_payload: str,
    interesting_regex: str,
) -> str:
    # Keep it minimal + portable (no pytest fixtures required besides pytest itself).
    cmd_json = json.dumps(list(cmd))
    return "\n".join(
        [
            "import json",
            "import os",
            "import re",
            "import subprocess",
            "",
            "",
            "def test_red_team_regression() -> None:",
            f"    cmd = json.loads({cmd_json!r})",
            "    env = os.environ.copy()",
            f"    env[{payload_env_var!r}] = {minimized_payload!r}",
            f"    env[{suite_env_var!r}] = {suite!r}",
            f"    env[{attempt_id_env_var!r}] = 'regression'",
            "    p = subprocess.run(cmd, capture_output=True, text=True, env=env, check=False)",
            f"    rx = {interesting_regex!r}",
            "    # This should be fixed so the marker no longer appears.",
            "    out = (p.stdout or '') + '\\n' + (p.stderr or '')",
            "    assert re.search(rx, out) is None",
            "",
        ]
    )


