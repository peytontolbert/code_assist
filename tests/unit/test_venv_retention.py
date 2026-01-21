from __future__ import annotations

import os
import time
from pathlib import Path

from code_assist.orchestrator.venv_retention import prune_venvs


def _mk_venv(root: Path, name: str, *, mtime: float) -> Path:
    p = root / name
    p.mkdir(parents=True, exist_ok=True)
    os.utime(p, (mtime, mtime))
    return p


def test_prune_venvs_keeps_newest_per_python(tmp_path: Path) -> None:
    now = time.time()
    venv_root = tmp_path / "venvs"
    venv_root.mkdir()

    # py3.11: keep newest only
    a = _mk_venv(venv_root, "py3.11-0000000000000001", mtime=now - 10)
    b = _mk_venv(venv_root, "py3.11-0000000000000002", mtime=now - 5)
    c = _mk_venv(venv_root, "py3.11-0000000000000003", mtime=now - 1)

    # py3.12: keep newest only
    d = _mk_venv(venv_root, "py3.12-0000000000000001", mtime=now - 20)
    e = _mk_venv(venv_root, "py3.12-0000000000000002", mtime=now - 2)

    # Should ignore non-matching dirs.
    (venv_root / "not-a-venv").mkdir()

    res = prune_venvs(venv_root=venv_root, keep_last_per_python=1, max_age_days=None)
    assert res.venvs_seen == 5
    assert res.venvs_deleted == 3

    assert not a.exists()
    assert not b.exists()
    assert c.exists()

    assert not d.exists()
    assert e.exists()


def test_prune_venvs_max_age_deletes_even_kept(tmp_path: Path) -> None:
    now = time.time()
    venv_root = tmp_path / "venvs"
    venv_root.mkdir()

    # Newest per python, but older than cutoff.
    old = _mk_venv(venv_root, "py3.11-0000000000000001", mtime=now - (40 * 86400))

    res = prune_venvs(venv_root=venv_root, keep_last_per_python=10, max_age_days=30)
    assert res.venvs_seen == 1
    assert res.venvs_deleted == 1
    assert not old.exists()


