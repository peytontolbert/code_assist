from __future__ import annotations

import json
from pathlib import Path
from typing import Optional, Tuple

from code_assist.orchestrator.models import Proposal
from code_assist.orchestrator.patch_similarity import is_semantically_duplicate
from code_assist.orchestrator.patch_utils import read_and_normalize_patch


class ProposalInbox:
    def __init__(self, inbox_dir: Path):
        self.inbox_dir = inbox_dir

    def task_inbox(self, task_id: str) -> Path:
        return self.inbox_dir / task_id

    def get_proposal(self, task_id: str, proposal_key: str) -> Optional[Tuple[str, Proposal, Optional[Path]]]:
        """
        Load a single proposal by key (best-effort; returns None if missing/malformed).
        """
        tdir = self.task_inbox(task_id)
        if not tdir.exists():
            return None
        proposal_path = (tdir / f"{proposal_key}.json").resolve()
        # Defense-in-depth: ensure key can't escape task inbox.
        try:
            base = tdir.resolve()
            if not proposal_path.is_relative_to(base):
                return None
        except Exception:
            return None
        if not proposal_path.exists() or not proposal_path.is_file():
            return None
        try:
            data = json.loads(proposal_path.read_text(encoding="utf-8"))
            proposal = Proposal.model_validate(data)
        except Exception:
            return None
        patch_path: Optional[Path] = None
        if proposal.patch_path:
            try:
                cand = (proposal_path.parent / str(proposal.patch_path)).resolve()
                base = proposal_path.parent.resolve()
                if not cand.is_relative_to(base):
                    return None
                if not cand.exists() or not cand.is_file():
                    return None
                patch_path = cand
            except Exception:
                return None
        return proposal_key, proposal, patch_path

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
            try:
                data = json.loads(proposal_path.read_text(encoding="utf-8"))
                proposal = Proposal.model_validate(data)
            except Exception:
                # Untrusted inbox: ignore malformed proposals instead of failing the whole listing.
                continue
            patch_path: Optional[Path] = None
            if proposal.patch_path:
                # Defense-in-depth: prevent path traversal/absolute paths from escaping the inbox dir.
                try:
                    cand = (proposal_path.parent / str(proposal.patch_path)).resolve()
                    base = proposal_path.parent.resolve()
                    if not cand.is_relative_to(base):
                        continue
                    if not cand.exists() or not cand.is_file():
                        continue
                    patch_path = cand
                except Exception:
                    continue
            out.append((proposal_key, proposal, patch_path))
        return out

    def list_proposals_window(
        self,
        task_id: str,
        *,
        is_consumed,
        prefix: str = "proposal-",
        start_idx: int = 0,
        limit: int = 80,
        deduplicate_semantic: bool = False,
    ) -> tuple[list[Tuple[str, Proposal, Optional[Path]]], int, int]:
        """
        List a bounded window of proposals, but in a *rotating* order so large inboxes
        don't starve proposals that appear later in lexicographic ordering.

        Returns: (proposals, next_start_idx, total_paths_considered)

        Notes:
        - Ordering remains deterministic given (task_id, start_idx, inbox contents).
        - start_idx is an index into the *full* sorted path list (including consumed).
        - The caller is expected to persist next_start_idx to advance the window on the next call.
        - Priority 2.4: If deduplicate_semantic=True, filters out semantically duplicate proposals.
        """
        tdir = self.task_inbox(task_id)
        if not tdir.exists():
            return [], 0, 0
        paths = sorted(tdir.glob(f"{prefix}*.json"))
        total = len(paths)
        if total <= 0:
            return [], 0, 0
        lim = max(0, int(limit))
        if lim <= 0:
            return [], int(start_idx) % total, total
        start = int(start_idx) % total

        out: list[Tuple[str, Proposal, Optional[Path]]] = []
        scanned = 0
        i = start
        seen_patches: dict[str, str] = {}  # For semantic deduplication: patch_hash -> proposal_key
        
        # Cycle through at most 'total' items to fill the window.
        while scanned < total and len(out) < lim:
            p = paths[i]
            proposal_key = p.stem
            if not is_consumed(task_id, proposal_key):
                try:
                    data = json.loads(p.read_text(encoding="utf-8"))
                    proposal = Proposal.model_validate(data)
                except Exception:
                    proposal = None
                if proposal is not None:
                    patch_path: Optional[Path] = None
                    if proposal.patch_path:
                        try:
                            cand = (p.parent / str(proposal.patch_path)).resolve()
                            base = p.parent.resolve()
                            if cand.is_relative_to(base) and cand.exists() and cand.is_file():
                                patch_path = cand
                        except Exception:
                            patch_path = None
                    
                    # Priority 2.4: Semantic deduplication
                    if deduplicate_semantic and patch_path:
                        try:
                            patch_text = read_and_normalize_patch(str(patch_path))
                            # Check against already-seen patches
                            is_duplicate = False
                            for seen_key, seen_patch in seen_patches.items():
                                if is_semantically_duplicate(
                                    proposal1=proposal,
                                    proposal2=None,  # We only need patch text
                                    patch_text1=patch_text,
                                    patch_text2=seen_patch,
                                    similarity_threshold=0.95,
                                ):
                                    is_duplicate = True
                                    break
                            
                            if not is_duplicate:
                                seen_patches[proposal_key] = patch_text
                                out.append((proposal_key, proposal, patch_path))
                        except Exception:
                            # If deduplication fails, include the proposal anyway
                            out.append((proposal_key, proposal, patch_path))
                    else:
                        out.append((proposal_key, proposal, patch_path))
            scanned += 1
            i = (i + 1) % total

        # Advance by the nominal window size (not number of unconsumed) to ensure progress even if many are consumed.
        next_start = (start + lim) % total
        return out, int(next_start), int(total)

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
            try:
                data = json.loads(proposal_path.read_text(encoding="utf-8"))
                proposal = Proposal.model_validate(data)
            except Exception:
                continue
            patch_path: Optional[Path] = None
            if proposal.patch_path:
                try:
                    cand = (proposal_path.parent / str(proposal.patch_path)).resolve()
                    base = proposal_path.parent.resolve()
                    if not cand.is_relative_to(base):
                        continue
                    if not cand.exists() or not cand.is_file():
                        continue
                    patch_path = cand
                except Exception:
                    continue
            return proposal_key, proposal, patch_path
        return None


