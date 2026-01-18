from __future__ import annotations

import hashlib
import os
import sys
import textwrap
from pathlib import Path
from typing import Iterable

from code_assist.orchestrator.models import SandboxSpec, SetupSpec


_PY_LOCK_FILES = [
    "requirements.txt",
    "requirements-dev.txt",
    "constraints.txt",
    "pyproject.toml",
    "poetry.lock",
    "pdm.lock",
    "Pipfile",
    "Pipfile.lock",
    "setup.cfg",
    "setup.py",
    "uv.lock",
]

_NODE_LOCK_FILES = [
    "package-lock.json",
    "pnpm-lock.yaml",
    "yarn.lock",
]


def _read_bytes_best_effort(path: Path) -> bytes:
    try:
        return path.read_bytes()
    except Exception:
        return b""


def _hash_files(paths: Iterable[Path], *, salt: str) -> str:
    h = hashlib.sha256()
    h.update(salt.encode("utf-8"))
    for p in sorted(paths, key=lambda x: x.as_posix()):
        h.update(p.as_posix().encode("utf-8"))
        h.update(b"\0")
        h.update(_read_bytes_best_effort(p))
        h.update(b"\0")
    return h.hexdigest()


def detect_python_files(repo_root: Path) -> list[Path]:
    hits: list[Path] = []
    for name in _PY_LOCK_FILES:
        p = repo_root / name
        if p.exists():
            hits.append(p)
    return hits


def detect_node_files(repo_root: Path) -> list[Path]:
    hits: list[Path] = []
    # package.json indicates node project; lockfiles refine setup.
    if (repo_root / "package.json").exists():
        hits.append(repo_root / "package.json")
    for name in _NODE_LOCK_FILES:
        p = repo_root / name
        if p.exists():
            hits.append(p)
    return hits


def guess_setup_steps(*, repo_root: Path, sandbox: SandboxSpec | None, venv_root: Path) -> tuple[list[SetupSpec], dict[str, str]]:
    """
    Returns (setup_steps, extra_env) derived from common repo manifests.

    - For local python repos, creates/reuses a shared venv under venv_root keyed by dependency hash.
      The returned extra_env prepends PATH so subsequent gates run inside the venv.
    - For docker, returns install steps but does not attempt persistent venv reuse.
    """
    extra_env: dict[str, str] = {}
    sbox = sandbox or SandboxSpec(type="local")

    py_files = detect_python_files(repo_root)
    node_files = detect_node_files(repo_root)

    # Prefer python when both exist; it's the current orchestrator default.
    if py_files:
        # If we have a requirements file, we can do deterministic-ish installs.
        has_reqs = (repo_root / "requirements.txt").exists()
        if sbox.type == "local":
            py_tag = f"py{sys.version_info.major}.{sys.version_info.minor}"
            deps_hash = _hash_files(py_files, salt=py_tag)
            venv_dir = venv_root / f"{py_tag}-{deps_hash[:16]}"
            venv_python = venv_dir / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
            venv_bin = venv_dir / ("Scripts" if os.name == "nt" else "bin")

            # Only include install steps if we have something concrete to install.
            steps: list[SetupSpec] = []
            steps.append(
                SetupSpec(
                    name="python_venv",
                    cmd=[sys.executable, "-m", "venv", str(venv_dir)],
                    timeout_seconds=180,
                    skip_if_missing=False,
                )
            )
            # Ensure pytest is available for the default verify profiles, even when the repo doesn't
            # ship a requirements.txt. Prefer installing dev extras when available.
            steps.append(
                SetupSpec(
                    name="python_bootstrap_deps",
                    cmd=[
                        str(venv_python),
                        "-c",
                        textwrap.dedent(
                            """
                            import subprocess, sys

                            def run(cmd):
                                return subprocess.run(cmd, cwd=".", capture_output=True, text=True)

                            candidates = [
                                [sys.executable, "-m", "pip", "install", "-e", ".[dev]"],
                                [sys.executable, "-m", "pip", "install", "-e", "."],
                                [sys.executable, "-m", "pip", "install", "pytest"],
                            ]

                            last = None
                            for cmd in candidates:
                                last = run(cmd)
                                if last.returncode == 0:
                                    sys.exit(0)
                            # If all candidates fail, surface the final error.
                            sys.stderr.write((last.stderr or last.stdout or "pip install failed") + "\\n")
                            sys.exit(last.returncode if last is not None else 1)
                            """
                        ).strip(),
                    ],
                    timeout_seconds=1800,
                    skip_if_missing=False,
                )
            )
            if has_reqs:
                steps.append(
                    SetupSpec(
                        name="pip_install",
                        cmd=[str(venv_python), "-m", "pip", "install", "-r", "requirements.txt"],
                        timeout_seconds=1800,
                        # If requirements.txt disappears, don't fail setup.
                        skip_if_missing=True,
                    )
                )

            extra_env["VIRTUAL_ENV"] = str(venv_dir)
            old_path = os.environ.get("PATH", "")
            extra_env["PATH"] = f"{str(venv_bin)}{os.pathsep}{old_path}"
            return steps, extra_env

        # docker: run installs in the container; caching handled via pip cache mount.
        steps = []
        if has_reqs:
            steps.append(
                SetupSpec(
                    name="pip_install",
                    cmd=["python", "-m", "pip", "install", "-r", "requirements.txt"],
                    timeout_seconds=1800,
                    skip_if_missing=True,
                )
            )
        return steps, extra_env

    # Node setup (best-effort; gates may still be python-centric depending on profile).
    if node_files and (repo_root / "package.json").exists():
        if (repo_root / "package-lock.json").exists():
            return (
                [
                    SetupSpec(
                        name="npm_ci",
                        cmd=["npm", "ci"],
                        timeout_seconds=1800,
                        skip_if_missing=True,
                    )
                ],
                extra_env,
            )
        if (repo_root / "pnpm-lock.yaml").exists():
            return (
                [
                    SetupSpec(
                        name="pnpm_install",
                        cmd=["pnpm", "install", "--frozen-lockfile"],
                        timeout_seconds=1800,
                        skip_if_missing=True,
                    )
                ],
                extra_env,
            )
        if (repo_root / "yarn.lock").exists():
            return (
                [
                    SetupSpec(
                        name="yarn_install",
                        cmd=["yarn", "install", "--frozen-lockfile"],
                        timeout_seconds=1800,
                        skip_if_missing=True,
                    )
                ],
                extra_env,
            )
        # Fallback
        return (
            [
                SetupSpec(
                    name="npm_install",
                    cmd=["npm", "install"],
                    timeout_seconds=1800,
                    skip_if_missing=True,
                )
            ],
            extra_env,
        )

    return ([], extra_env)


