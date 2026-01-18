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

    @property
    def kernel_version(self) -> str:
        """
        Version string for the agent's "kernel" (prompt/template/logic).

        Used for prompt/kernel versioning in persistent logs.
        """
        return "unknown"

    @property
    def prompt_hash(self) -> str | None:
        """
        Optional stable fingerprint of the effective prompt/template.
        """
        return None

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


