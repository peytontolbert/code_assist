from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any


@dataclass
class DiscoveryState:
    proposal_key: str
    max_reward: float = 0.0
    visits: int = 0
    last_reward: float = 0.0


@dataclass
class DiscoveryBuffer:
    task_id: str
    node_id: str | None = None
    c: float = 1.0
    total_expansions: int = 0
    states: dict[str, DiscoveryState] = field(default_factory=dict)

    def _prior_from_ranks(self, candidates: list[dict[str, Any]]) -> dict[str, float]:
        scores: list[tuple[str, float]] = []
        for ev in candidates:
            key = str(ev.get("proposal_key") or "")
            if not key:
                continue
            scores.append((key, float(ev.get("judge_score") or 0.0)))
        if not scores:
            return {}
        # Rank by judge score (desc). Map to (0,1].
        scores.sort(key=lambda x: (-x[1], x[0]))
        n = len(scores)
        priors: dict[str, float] = {}
        for i, (k, _s) in enumerate(scores):
            # Higher rank => higher prior. Avoid zero.
            priors[k] = float((n - i) / n)
        return priors

    def update_from_candidates(self, candidates: list[dict[str, Any]]) -> None:
        for ev in candidates:
            key = str(ev.get("proposal_key") or "")
            if not key:
                continue
            reward = float(ev.get("judge_score") or 0.0)
            st = self.states.get(key)
            if st is None:
                st = DiscoveryState(proposal_key=key, max_reward=reward, last_reward=reward)
                self.states[key] = st
            else:
                st.last_reward = reward
                if reward > st.max_reward:
                    st.max_reward = reward

    def score_candidates(self, candidates: list[dict[str, Any]]) -> dict[str, float]:
        priors = self._prior_from_ranks(candidates)
        out: dict[str, float] = {}
        T = max(1, self.total_expansions)
        for ev in candidates:
            key = str(ev.get("proposal_key") or "")
            if not key:
                continue
            st = self.states.get(key)
            q = float(st.max_reward if st else (ev.get("judge_score") or 0.0))
            n = int(st.visits if st else 0)
            p = float(priors.get(key, 0.0))
            u = self.c * p * math.sqrt(T) / (1.0 + n)
            out[key] = q + u
        return out

    def record_selected(self, proposal_key: str) -> None:
        if not proposal_key:
            return
        st = self.states.get(proposal_key)
        if st is None:
            st = DiscoveryState(proposal_key=proposal_key, max_reward=0.0, last_reward=0.0)
            self.states[proposal_key] = st
        st.visits += 1
        self.total_expansions += 1

    def record_outcome(self, proposal_key: str, reward: float) -> None:
        if not proposal_key:
            return
        st = self.states.get(proposal_key)
        if st is None:
            st = DiscoveryState(proposal_key=proposal_key, max_reward=reward, last_reward=reward)
            self.states[proposal_key] = st
        else:
            st.last_reward = reward
            if reward > st.max_reward:
                st.max_reward = reward

    def to_dict(self) -> dict[str, Any]:
        return {
            "task_id": self.task_id,
            "node_id": self.node_id,
            "c": self.c,
            "total_expansions": self.total_expansions,
            "states": {
                k: {"max_reward": v.max_reward, "visits": v.visits, "last_reward": v.last_reward}
                for k, v in self.states.items()
            },
        }
