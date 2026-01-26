"""
Search strategy abstractions for better code organization.

This module implements Priority 5.1 (Better Abstractions) from ARCHITECTURAL_IMPROVEMENTS.md.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Any

from code_assist.orchestrator.models import Proposal, Task
from pathlib import Path


class SearchContext:
    """Context for candidate generation."""
    task: Task
    worktree: Path
    attempt: int
    primary_error: str | None
    context_pack_path: Path | None
    node_id: str | None = None


class SearchStrategy(ABC):
    """Abstract base class for search strategies."""
    
    @abstractmethod
    def generate_candidates(
        self,
        context: SearchContext,
        max_candidates: int,
    ) -> list[Proposal]:
        """Generate candidates using this strategy."""
        pass


class AgentSearchStrategy(SearchStrategy):
    """Agent-based candidate generation."""
    
    def __init__(self, agent: Any):
        self.agent = agent
    
    def generate_candidates(
        self,
        context: SearchContext,
        max_candidates: int,
    ) -> list[Proposal]:
        """Generate candidates using the agent."""
        # This would call the agent's propose method
        # For now, this is a placeholder for the abstraction
        return []


class EnumeratorSearchStrategy(SearchStrategy):
    """Enumerator-based candidate generation."""
    
    def __init__(self, orchestrator: Any):
        self.orchestrator = orchestrator
    
    def generate_candidates(
        self,
        context: SearchContext,
        max_candidates: int,
    ) -> list[Proposal]:
        """Generate candidates using the enumerator."""
        # This would call the enumerator methods
        # For now, this is a placeholder for the abstraction
        return []


class HybridSearchStrategy(SearchStrategy):
    """Hybrid strategy combining agent and enumerator."""
    
    def __init__(self, agent_strategy: AgentSearchStrategy, enumerator_strategy: EnumeratorSearchStrategy):
        self.agent_strategy = agent_strategy
        self.enumerator_strategy = enumerator_strategy
    
    def generate_candidates(
        self,
        context: SearchContext,
        max_candidates: int,
    ) -> list[Proposal]:
        """Generate candidates using both strategies."""
        # Allocate between agent and enumerator
        agent_cands = max_candidates // 2
        enum_cands = max_candidates - agent_cands
        
        candidates = []
        candidates.extend(self.agent_strategy.generate_candidates(context, agent_cands))
        candidates.extend(self.enumerator_strategy.generate_candidates(context, enum_cands))
        
        return candidates
