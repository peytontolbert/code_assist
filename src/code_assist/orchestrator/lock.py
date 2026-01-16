from __future__ import annotations

from contextlib import contextmanager
from pathlib import Path
from typing import Iterator


class RepoLockError(RuntimeError):
    pass


@contextmanager
def repo_lock(lock_path: Path) -> Iterator[None]:
    """
    Cross-process lock to serialize orchestrator operations for a repo.

    Uses fcntl.flock on POSIX. The lock is released when the file handle closes.
    """
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    f = lock_path.open("a+", encoding="utf-8")
    try:
        try:
            import fcntl  # type: ignore

            fcntl.flock(f.fileno(), fcntl.LOCK_EX)
        except Exception as e:
            raise RepoLockError(f"Failed to acquire repo lock at {lock_path}: {e}") from e
        yield
    finally:
        try:
            f.close()
        except Exception:
            pass


