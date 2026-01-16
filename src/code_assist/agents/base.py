from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
from pathlib import Path

from code_assist.orchestrator.models import Proposal


@dataclass(frozen=True)
class GeneratedProposal:
    proposal: Proposal
    patch_text: str


class WorkAgent(ABC):
    """
    Work agents produce *untrusted* proposals.

    The orchestrator is responsible for deterministic verification and promotion.
    """

    name: str

    @abstractmethod
    def propose_fix(
        self,
        *,
        task_id: str,
        repo_root: Path,
        worktree: Path,
        context_pack_path: Path,
        attempt: int,
    ) -> GeneratedProposal: ...


