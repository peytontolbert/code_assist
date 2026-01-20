from __future__ import annotations

import json
from pathlib import Path
from typing import Optional, Tuple

from code_assist.orchestrator.models import Proposal


class ProposalInbox:
    def __init__(self, inbox_dir: Path):
        self.inbox_dir = inbox_dir

    def task_inbox(self, task_id: str) -> Path:
        return self.inbox_dir / task_id

    def list_proposals(self, task_id: str, *, is_consumed, prefix: str = "proposal-") -> list[Tuple[str, Proposal, Optional[Path]]]:
        """
        List available (unconsumed) proposals for a task in deterministic order.

        Returns [(proposal_key, proposal, patch_path_or_none), ...].
        """
        tdir = self.task_inbox(task_id)
        if not tdir.exists():
            return []
        out: list[Tuple[str, Proposal, Optional[Path]]] = []
        for proposal_path in sorted(tdir.glob(f"{prefix}*.json")):
            proposal_key = proposal_path.stem
            if is_consumed(task_id, proposal_key):
                continue
            data = json.loads(proposal_path.read_text(encoding="utf-8"))
            proposal = Proposal.model_validate(data)
            patch_path: Optional[Path] = None
            if proposal.patch_path:
                patch_path = (proposal_path.parent / proposal.patch_path).resolve()
                if not patch_path.exists():
                    raise FileNotFoundError(f"Proposal {proposal_path} references missing patch {patch_path}")
            out.append((proposal_key, proposal, patch_path))
        return out

    def next_proposal(self, task_id: str, *, is_consumed, prefix: str = "proposal-") -> Optional[Tuple[str, Proposal, Optional[Path]]]:
        """
        Find the next proposal for a task.

        Returns (proposal_key, proposal, patch_path_or_none).
        """
        tdir = self.task_inbox(task_id)
        if not tdir.exists():
            return None

        candidates = sorted(tdir.glob(f"{prefix}*.json"))
        for proposal_path in candidates:
            proposal_key = proposal_path.stem  # e.g. proposal-0001
            if is_consumed(task_id, proposal_key):
                continue
            data = json.loads(proposal_path.read_text(encoding="utf-8"))
            proposal = Proposal.model_validate(data)
            patch_path: Optional[Path] = None
            if proposal.patch_path:
                patch_path = (proposal_path.parent / proposal.patch_path).resolve()
                if not patch_path.exists():
                    raise FileNotFoundError(f"Proposal {proposal_path} references missing patch {patch_path}")
            return proposal_key, proposal, patch_path
        return None


