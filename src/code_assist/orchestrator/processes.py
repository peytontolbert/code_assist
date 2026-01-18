from __future__ import annotations

import json
import os
import signal
import subprocess
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional


@dataclass(frozen=True)
class ManagedProcess:
    task_id: str
    name: str
    pid: int
    pgid: int | None
    cmd: list[str]
    cwd: str
    log_path: str
    started_at: str

    def model_dump(self) -> dict[str, Any]:
        return {
            "task_id": self.task_id,
            "name": self.name,
            "pid": int(self.pid),
            "pgid": int(self.pgid) if self.pgid is not None else None,
            "cmd": list(self.cmd),
            "cwd": self.cwd,
            "log_path": self.log_path,
            "started_at": self.started_at,
            "running": bool(is_pid_running(self.pid)),
        }


def _state_dir(repo_state_dir: Path) -> Path:
    return repo_state_dir / "processes"

def _safe_name(name: str) -> str:
    # Prevent path traversal and odd filenames; keep deterministic.
    safe = "".join([c for c in str(name) if c.isalnum() or c in {"-", "_", "."}]).strip(".")
    return safe or "proc"


def _task_dir(repo_state_dir: Path, task_id: str) -> Path:
    return _state_dir(repo_state_dir) / task_id


def _state_path(repo_state_dir: Path, task_id: str, name: str) -> Path:
    safe = _safe_name(name)
    return _task_dir(repo_state_dir, task_id) / f"{safe}.json"


def _expected_log_path(*, artifacts_dir: Path, task_id: str, name: str) -> Path:
    safe = _safe_name(name)
    return artifacts_dir / task_id / "processes" / f"{safe}.log"

def _atomic_write_text(path: Path, text: str, *, encoding: str = "utf-8") -> None:
    """
    Atomic replace of a small text file within the same directory.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding=encoding) as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    finally:
        try:
            os.unlink(tmp)
        except Exception:
            pass


def _open_log_append_no_symlink(path: Path):
    """
    Open a log file for append, refusing to follow symlinks.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    # Quick explicit check (helpful error message). Still keep O_NOFOLLOW defense-in-depth.
    if path.exists() and path.is_symlink():
        raise RuntimeError("Refusing to open log_path that is a symlink")
    flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW  # type: ignore[attr-defined]
    fd = os.open(str(path), flags, 0o600)
    return os.fdopen(fd, "ab", closefd=True)


def is_pid_running(pid: int) -> bool:
    if pid <= 1:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        # Process exists but is owned by someone else; treat as running.
        return True
    return True


def _proc_cmdline(pid: int) -> list[str]:
    """
    Best-effort /proc cmdline reader (Linux). Returns [] if unavailable.
    """
    try:
        raw = Path(f"/proc/{int(pid)}/cmdline").read_bytes()
    except Exception:
        return []
    parts = [p.decode("utf-8", errors="replace") for p in raw.split(b"\x00") if p]
    return parts


def _proc_cwd(pid: int) -> str | None:
    try:
        return str(Path(f"/proc/{int(pid)}/cwd").resolve())
    except Exception:
        return None


def _looks_like_same_process(mp: ManagedProcess) -> bool:
    """
    Safety check: ensure we're stopping the process we started, not an arbitrary PID.
    """
    cwd = _proc_cwd(mp.pid)
    if cwd is not None and mp.cwd and Path(cwd) != Path(mp.cwd).resolve():
        return False
    cmdline = _proc_cmdline(mp.pid)
    if not cmdline:
        return False
    # Compare basename of executable + trailing args.
    if mp.cmd:
        if Path(cmdline[0]).name != Path(mp.cmd[0]).name:
            return False
        if len(mp.cmd) > 1:
            if len(cmdline) < len(mp.cmd):
                return False
            if cmdline[-(len(mp.cmd) - 1) :] != mp.cmd[1:]:
                return False
    return True


def start_managed_process(
    *,
    repo_state_dir: Path,
    artifacts_dir: Path,
    task_id: str,
    name: str,
    cmd: list[str],
    cwd: Path,
    env: Optional[dict[str, str]] = None,
) -> ManagedProcess:
    """
    Start a long-running command and persist enough metadata to stop it later.

    We redirect stdout/stderr directly to a log file so the process can outlive the CLI process.
    """
    if not cmd:
        raise ValueError("cmd is empty")
    safe_name = _safe_name(name)
    tdir = _task_dir(repo_state_dir, task_id)
    tdir.mkdir(parents=True, exist_ok=True)

    log_path = _expected_log_path(artifacts_dir=artifacts_dir, task_id=task_id, name=safe_name)
    log_path.parent.mkdir(parents=True, exist_ok=True)

    # If a prior process exists for this name and is still running, refuse to start a second one.
    existing = load_managed_process(repo_state_dir=repo_state_dir, task_id=task_id, name=safe_name)
    if existing is not None and is_pid_running(existing.pid):
        raise RuntimeError(f"Process {name!r} already running (pid={existing.pid})")

    started_at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    with _open_log_append_no_symlink(log_path) as f:
        f.write(f"\n# START {started_at} cmd={cmd} cwd={str(cwd)}\n".encode("utf-8", errors="replace"))
        f.flush()
        p = subprocess.Popen(
            cmd,
            cwd=str(cwd),
            env={**os.environ, **(env or {})},
            stdout=f,
            stderr=subprocess.STDOUT,
            start_new_session=True,  # ensures a new process group; safe stop via killpg
            text=False,
        )

    pgid: int | None
    try:
        pgid = os.getpgid(p.pid)
    except Exception:
        pgid = None

    mp = ManagedProcess(
        task_id=task_id,
        name=safe_name,
        pid=int(p.pid),
        pgid=pgid,
        cmd=list(cmd),
        cwd=str(cwd),
        log_path=str(log_path),
        started_at=started_at,
    )
    _atomic_write_text(
        _state_path(repo_state_dir, task_id, safe_name),
        json.dumps(mp.model_dump(), indent=2),
        encoding="utf-8",
    )
    return mp


def load_managed_process(*, repo_state_dir: Path, task_id: str, name: str) -> ManagedProcess | None:
    sp = _state_path(repo_state_dir, task_id, _safe_name(name))
    if not sp.exists():
        return None
    obj = json.loads(sp.read_text(encoding="utf-8"))
    return ManagedProcess(
        task_id=str(obj["task_id"]),
        name=str(obj["name"]),
        pid=int(obj["pid"]),
        pgid=(int(obj["pgid"]) if obj.get("pgid") is not None else None),
        cmd=list(obj.get("cmd") or []),
        cwd=str(obj.get("cwd") or ""),
        log_path=str(obj.get("log_path") or ""),
        started_at=str(obj.get("started_at") or ""),
    )


def list_managed_processes(*, repo_state_dir: Path, task_id: str) -> list[ManagedProcess]:
    tdir = _task_dir(repo_state_dir, task_id)
    if not tdir.exists():
        return []
    out: list[ManagedProcess] = []
    for p in sorted(tdir.glob("*.json")):
        try:
            obj = json.loads(p.read_text(encoding="utf-8"))
            out.append(
                ManagedProcess(
                    task_id=str(obj["task_id"]),
                    name=str(obj["name"]),
                    pid=int(obj["pid"]),
                    pgid=(int(obj["pgid"]) if obj.get("pgid") is not None else None),
                    cmd=list(obj.get("cmd") or []),
                    cwd=str(obj.get("cwd") or ""),
                    log_path=str(obj.get("log_path") or ""),
                    started_at=str(obj.get("started_at") or ""),
                )
            )
        except Exception:
            continue
    return out


def stop_managed_process(
    *,
    repo_state_dir: Path,
    task_id: str,
    name: str,
    timeout_seconds: float = 2.0,
    force: bool = False,
) -> dict[str, Any]:
    mp = load_managed_process(repo_state_dir=repo_state_dir, task_id=task_id, name=_safe_name(name))
    if mp is None:
        raise FileNotFoundError(f"No process state for {task_id}/{name}")

    if not is_pid_running(mp.pid):
        return {"stopped": False, "reason": "not_running", "pid": mp.pid}

    if not force and not _looks_like_same_process(mp):
        return {"stopped": False, "reason": "identity_mismatch", "pid": mp.pid, "hint": "use force=true to override"}

    # Prefer stopping the whole group if possible.
    target = ("pgid", mp.pgid) if mp.pgid else ("pid", mp.pid)

    def _kill(sig: int) -> None:
        if target[0] == "pgid" and target[1] is not None:
            os.killpg(int(target[1]), sig)
        else:
            os.kill(int(target[1]), sig)  # type: ignore[arg-type]

    try:
        _kill(signal.SIGTERM)
    except ProcessLookupError:
        return {"stopped": False, "reason": "not_running", "pid": mp.pid}

    deadline = time.time() + max(0.05, float(timeout_seconds))
    while time.time() < deadline:
        if not is_pid_running(mp.pid):
            return {"stopped": True, "signal": "SIGTERM", "pid": mp.pid, "target": target[0]}
        time.sleep(0.05)

    # Escalate.
    try:
        _kill(signal.SIGKILL)
    except ProcessLookupError:
        return {"stopped": True, "signal": "SIGTERM", "pid": mp.pid, "target": target[0]}
    return {"stopped": True, "signal": "SIGKILL", "pid": mp.pid, "target": target[0]}


def read_log_tail(*, log_path: Path, tail_chars: int = 8000) -> str:
    txt = log_path.read_text(encoding="utf-8", errors="replace") if log_path.exists() else ""
    if len(txt) <= tail_chars:
        return txt
    return txt[-tail_chars:]


