"""
Candidate Frontier and DAG tracking for improved search efficiency.

This module implements Priority 1.1 (Global Candidate Frontier) and Priority 1.2 (Candidate DAG)
from ARCHITECTURAL_IMPROVEMENTS.md.
"""

from __future__ import annotations

import heapq
from dataclasses import dataclass, field
from typing import Any

from code_assist.orchestrator.models import Proposal


@dataclass
class CandidateNode:
    """A candidate in the frontier with metadata for VOI computation."""
    proposal_key: str
    source: str  # "agent", "enumerator.skill", "enumerator.episodic", etc.
    voi_score: float = 0.0  # Value of Information
    estimated_cost: float = 1.0
    estimated_pass_prob: float = 0.5
    coverage_delta: float | None = None
    confidence_delta: float | None = None
    provenance: dict[str, Any] = field(default_factory=dict)  # "derived_from", "mutates", "refines_contract"
    proposal: Proposal | None = None
    
    def __lt__(self, other: CandidateNode) -> bool:
        """For priority queue: higher VOI = higher priority."""
        return self.voi_score > other.voi_score  # Max heap


@dataclass
class CandidateFrontier:
    """Global priority queue for candidates across attempts/nodes."""
    task_id: str
    node_id: str | None = None
    _heap: list[CandidateNode] = field(default_factory=list)
    _nodes: dict[str, CandidateNode] = field(default_factory=dict)
    
    def add(self, node: CandidateNode) -> None:
        """Add or update a candidate in the frontier."""
        if node.proposal_key in self._nodes:
            # Update existing node
            old_node = self._nodes[node.proposal_key]
            old_node.voi_score = node.voi_score
            old_node.estimated_cost = node.estimated_cost
            old_node.estimated_pass_prob = node.estimated_pass_prob
            old_node.coverage_delta = node.coverage_delta
            old_node.confidence_delta = node.confidence_delta
            # Re-heapify
            heapq.heapify(self._heap)
        else:
            # Add new node
            self._nodes[node.proposal_key] = node
            heapq.heappush(self._heap, node)
    
    def pop(self) -> CandidateNode | None:
        """Pop the highest-VOI candidate."""
        if not self._heap:
            return None
        node = heapq.heappop(self._heap)
        self._nodes.pop(node.proposal_key, None)
        return node
    
    def peek(self) -> CandidateNode | None:
        """Peek at the highest-VOI candidate without removing it."""
        if not self._heap:
            return None
        return self._heap[0]
    
    def get(self, proposal_key: str) -> CandidateNode | None:
        """Get a candidate by key."""
        return self._nodes.get(proposal_key)
    
    def size(self) -> int:
        """Get the number of candidates in the frontier."""
        return len(self._heap)


@dataclass
class CandidateEdge:
    """An edge in the candidate DAG."""
    from_key: str
    to_key: str
    edge_type: str  # "derived_from", "mutates", "refines_contract"
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass
class CandidateDAG:
    """DAG of candidate relationships."""
    task_id: str
    node_id: str | None = None
    nodes: dict[str, CandidateNode] = field(default_factory=dict)
    edges: list[CandidateEdge] = field(default_factory=list)
    
    def add_node(self, node: CandidateNode) -> None:
        """Add a node to the DAG."""
        self.nodes[node.proposal_key] = node
    
    def add_edge(self, edge: CandidateEdge) -> None:
        """Add an edge to the DAG."""
        self.edges.append(edge)
    
    def get_ancestors(self, proposal_key: str) -> list[str]:
        """Get all ancestor proposal keys (candidates this one was derived from)."""
        ancestors = []
        for edge in self.edges:
            if edge.to_key == proposal_key and edge.edge_type == "derived_from":
                ancestors.append(edge.from_key)
                ancestors.extend(self.get_ancestors(edge.from_key))
        return list(set(ancestors))
    
    def get_descendants(self, proposal_key: str) -> list[str]:
        """Get all descendant proposal keys (candidates derived from this one)."""
        descendants = []
        for edge in self.edges:
            if edge.from_key == proposal_key and edge.edge_type == "derived_from":
                descendants.append(edge.to_key)
                descendants.extend(self.get_descendants(edge.to_key))
        return list(set(descendants))
