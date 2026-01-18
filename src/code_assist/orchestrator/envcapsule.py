from __future__ import annotations

import hashlib
import os
import platform
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from code_assist.orchestrator.models import SandboxSpec
from code_assist.orchestrator.redaction import redact_json


def _sha256_bytes(b: bytes) -> str:
    h = hashlib.sha256()
    h.update(b)
    return h.hexdigest()


def _sha256_text(s: str) -> str:
    return _sha256_bytes(s.encode("utf-8", errors="replace"))


def _safe_key(s: str) -> str:
    out = []
    for ch in (s or "").strip():
        if ch.isalnum() or ch in {"-", "_", "."}:
            out.append(ch)
        else:
            out.append("_")
    safe = "".join(out).strip("._-") or "x"
    return safe[:80]


def _best_effort_cmd(*, cmd: list[str], cwd: Path, timeout: float = 3.0) -> dict[str, Any]:
    try:
        p = subprocess.run(cmd, cwd=str(cwd), capture_output=True, text=True, timeout=timeout)
        out = (p.stdout or "").strip()
        err = (p.stderr or "").strip()
        return {"cmd": cmd, "return_code": int(p.returncode), "stdout": out, "stderr": err}
    except FileNotFoundError:
        return {"cmd": cmd, "error": "missing_executable"}
    except subprocess.TimeoutExpired:
        return {"cmd": cmd, "error": "timeout"}
    except Exception as e:  # pragma: no cover
        return {"cmd": cmd, "error": str(e)}


def _lockfile_fingerprints(repo_root: Path) -> list[dict[str, Any]]:
    # Avoid binary lock files (e.g., bun.lockb) for now.
    names = [
        "pyproject.toml",
        "poetry.lock",
        "uv.lock",
        "pdm.lock",
        "requirements.txt",
        "requirements-dev.txt",
        "Pipfile.lock",
        "package-lock.json",
        "pnpm-lock.yaml",
        "yarn.lock",
        "Cargo.lock",
        "go.sum",
    ]
    out: list[dict[str, Any]] = []
    for n in names:
        p = (repo_root / n).resolve()
        if not p.exists() or not p.is_file():
            continue
        try:
            b = p.read_bytes()
            out.append(
                {
                    "path": str(p),
                    "relpath": str(p.relative_to(repo_root)),
                    "bytes": int(len(b)),
                    "sha256": _sha256_bytes(b),
                }
            )
        except Exception:
            out.append({"path": str(p), "relpath": str(p.relative_to(repo_root)), "error": "read_failed"})
    return out


def _git_snapshot(repo_root: Path) -> dict[str, Any]:
    if not (repo_root / ".git").exists():
        return {"is_git_repo": False}
    snap: dict[str, Any] = {"is_git_repo": True}
    head = _best_effort_cmd(cmd=["git", "rev-parse", "HEAD"], cwd=repo_root)
    snap["head"] = head.get("stdout") if isinstance(head, dict) else None
    status = _best_effort_cmd(cmd=["git", "status", "--porcelain"], cwd=repo_root)
    snap["dirty"] = bool(status.get("stdout"))
    diff = _best_effort_cmd(cmd=["git", "diff"], cwd=repo_root, timeout=5.0)
    if isinstance(diff, dict) and isinstance(diff.get("stdout"), str):
        snap["diff_sha256"] = _sha256_text(diff.get("stdout") or "")
    names = _best_effort_cmd(cmd=["git", "diff", "--name-only"], cwd=repo_root)
    if isinstance(names, dict) and isinstance(names.get("stdout"), str):
        snap["diff_paths"] = [ln for ln in (names.get("stdout") or "").splitlines() if ln.strip()][:500]
    return snap


def _env_snapshot(env: dict[str, str]) -> dict[str, Any]:
    """
    Capture a safe subset of env vars (redaction happens at write time too).
    """
    keys = set(env.keys())
    include_prefixes = ("CODE_ASSIST_", "CI", "GITHUB_", "PYTHON", "PIP_", "VIRTUAL_ENV", "PATH", "NODE_", "NPM_")
    include_exact = {
        "PATH",
        "VIRTUAL_ENV",
        "PYTHONPATH",
        "PYTHONHASHSEED",
        "HYPOTHESIS_SEED",
        "FUZZ_SEED",
        "CODE_ASSIST_RERUN_SEED",
    }
    included: dict[str, str] = {}
    for k in sorted(keys):
        if k in include_exact or any(k.startswith(p) for p in include_prefixes):
            included[k] = str(env.get(k, ""))
    return {"included": included, "included_count": len(included), "total_count": len(keys)}


def _docker_image_digests(image: str, *, cwd: Path) -> dict[str, Any]:
    if not image:
        return {}
    # Best-effort. If docker isn't present, caller still gets image string.
    res = _best_effort_cmd(cmd=["docker", "image", "inspect", image, "--format", "{{json .RepoDigests}}"], cwd=cwd, timeout=3.0)
    out = res.get("stdout")
    return {"image": image, "inspect": res, "repo_digests": out}


def write_envcapsule(
    *,
    artifacts_dir: Path,
    task_id: str,
    run_key: str,
    cwd: Path,
    env: dict[str, str],
    sandbox: SandboxSpec | None,
) -> Path:
    """
    Write envcapsule artifact for a verification run.
    Returns the path written.
    """
    safe_run = _safe_key(run_key)
    out = (artifacts_dir / task_id / "envcapsules" / f"{safe_run}.json").resolve()
    out.parent.mkdir(parents=True, exist_ok=True)

    tool_versions = {
        "python": {"executable": sys.executable, "version": sys.version.splitlines()[0]},
        "python_cmd": _best_effort_cmd(cmd=["python", "--version"], cwd=cwd),
        "pip_cmd": _best_effort_cmd(cmd=["python", "-m", "pip", "--version"], cwd=cwd),
        "git_cmd": _best_effort_cmd(cmd=["git", "--version"], cwd=cwd),
        "node_cmd": _best_effort_cmd(cmd=["node", "--version"], cwd=cwd),
        "npm_cmd": _best_effort_cmd(cmd=["npm", "--version"], cwd=cwd),
    }

    capsule: dict[str, Any] = {
        "run_key": run_key,
        "task_id": task_id,
        "cwd": str(cwd),
        "created_at_ms": int(time.time() * 1000),
        "platform": {
            "system": platform.system(),
            "release": platform.release(),
            "version": platform.version(),
            "machine": platform.machine(),
            "python_implementation": platform.python_implementation(),
        },
        "sandbox": sandbox.model_dump(mode="json") if sandbox is not None else None,
        "docker": _docker_image_digests(str(getattr(sandbox, "image", "") or ""), cwd=cwd) if sandbox is not None and sandbox.type == "docker" else None,
        "tool_versions": tool_versions,
        "lockfiles": _lockfile_fingerprints(cwd),
        "git": _git_snapshot(cwd),
        "env": _env_snapshot(env),
        "seeds": {k: env.get(k) for k in ["PYTHONHASHSEED", "HYPOTHESIS_SEED", "FUZZ_SEED", "CODE_ASSIST_RERUN_SEED"] if k in env},
    }

    out.write_text(
        __import__("json").dumps(redact_json(capsule), indent=2, ensure_ascii=False),
        encoding="utf-8",
    )
    return out


