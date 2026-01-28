from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional

from code_assist.orchestrator.stuckness import failure_signature


@dataclass(frozen=True)
class MinedPlaybook:
    playbook_id: str
    task_type: str
    failure_sig: str
    failure_pattern: dict[str, Any]
    repair_sequence: dict[str, Any]


def _sha256(s: str) -> str:
    return hashlib.sha256((s or "").encode("utf-8", errors="replace")).hexdigest()


def _read_json(p: Path) -> dict[str, Any] | None:
    try:
        obj = json.loads(p.read_text(encoding="utf-8", errors="replace"))
        return obj if isinstance(obj, dict) else None
    except Exception:
        return None


def mine_playbook_from_task(*, artifacts_dir: Path, task_id: str, task_type: str, log) -> MinedPlaybook | None:
    """
    Best-effort mining:
    - Use the last FAIL verdict (if any) as the failure signature.
    - Use decision records to extract the attempted proposal sequence and winning proposal.
    """
    ttype = str(task_type or "").strip().lower() or "unknown"

    verdicts_dir = (artifacts_dir / task_id / "verdicts").resolve()
    last_fail: dict[str, Any] | None = None
    if verdicts_dir.exists():
        # Deterministic order: sort by filename.
        for p in sorted(verdicts_dir.glob("*.json")):
            v = _read_json(p)
            if not v:
                continue
            if str(v.get("status") or "").upper() == "FAIL":
                last_fail = v
    if not last_fail:
        return None

    primary_error = str(last_fail.get("primary_error") or "") or None
    failed_gates = list(last_fail.get("failed_gates") or [])
    fsig = failure_signature(primary_error=primary_error, failed_gates=failed_gates)

    # Decision records capture proposal selection order.
    decisions_root = (artifacts_dir / task_id / "decisions").resolve()
    decisions: list[dict[str, Any]] = []
    if decisions_root.exists():
        for p in sorted(decisions_root.rglob("attempt-*.json")):
            obj = _read_json(p)
            if not obj:
                continue
            obj["_path"] = str(p)
            decisions.append(obj)

    # Prefer deterministic order by attempt number when possible.
    def _attempt(d: dict[str, Any]) -> int:
        try:
            return int(d.get("attempt") or 0)
        except Exception:
            return 0

    decisions = sorted(decisions, key=lambda d: (_attempt(d), str(d.get("_path") or "")))

    selected_keys: list[str] = []
    for d in decisions:
        try:
            sel = d.get("selected") if isinstance(d.get("selected"), dict) else {}
            k = str(sel.get("proposal_key") or "")
            if k:
                selected_keys.append(k)
        except Exception:
            continue

    winning_key = selected_keys[-1] if selected_keys else None
    winning_source: dict[str, Any] = {}
    if winning_key:
        try:
            src = log.get_proposal_source(task_id=task_id, proposal_key=winning_key)
            if src is not None and len(src) >= 1:
                winning_source = {"source_type": src[0], "source_name": (src[1] if len(src) > 1 else None)}
        except Exception:
            winning_source = {}

    failure_pattern = {
        "task_type": ttype,
        "failure_sig": fsig,
        "failed_gates": list(failed_gates),
        "primary_error": primary_error,
    }
    repair_sequence = {
        "selected_proposal_keys": list(selected_keys),
        "winning_proposal_key": winning_key,
        "winning_source": winning_source,
    }
    playbook_id = _sha256(f"{ttype}|{fsig}")[:48]
    return MinedPlaybook(
        playbook_id=playbook_id,
        task_type=ttype,
        failure_sig=fsig,
        failure_pattern=failure_pattern,
        repair_sequence=repair_sequence,
    )


def store_mined_playbook(*, knowledge, mined: MinedPlaybook) -> None:
    knowledge.upsert_playbook(
        playbook_id=mined.playbook_id,
        task_type=mined.task_type,
        failure_sig=mined.failure_sig,
        failure_pattern=mined.failure_pattern,
        repair_sequence=mined.repair_sequence,
        success_delta=1,
        failure_delta=0,
    )


def preferred_source_from_playbooks(playbooks: list[dict[str, Any]]) -> tuple[str | None, str | None, str | None]:
    """
    Returns: (playbook_id, source_type, source_name)
    """
    if not playbooks:
        return None, None, None
    pb = playbooks[0]
    rid = str(pb.get("playbook_id") or "") or None
    seq = pb.get("repair_sequence") if isinstance(pb.get("repair_sequence"), dict) else {}
    win = seq.get("winning_source") if isinstance(seq.get("winning_source"), dict) else {}
    st = str(win.get("source_type") or "") or None
    sn = str(win.get("source_name") or "") or None
    return rid, st, sn

