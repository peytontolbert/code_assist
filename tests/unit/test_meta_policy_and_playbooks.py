from __future__ import annotations

import pytest

from code_assist.orchestrator.meta_playbooks import preferred_source_from_playbooks
from code_assist.orchestrator.meta_policy import candidate_playbook_boost


pytestmark = pytest.mark.unit


def test_preferred_source_from_playbooks_extracts_winning_source() -> None:
    playbooks = [
        {
            "playbook_id": "pb1",
            "repair_sequence": {"winning_source": {"source_type": "inbox", "source_name": "user"}},
        }
    ]
    pid, st, sn = preferred_source_from_playbooks(playbooks)
    assert pid == "pb1"
    assert st == "inbox"
    assert sn == "user"


def test_candidate_playbook_boost_matches_source_type_only() -> None:
    boost = candidate_playbook_boost(preferred_source_type="inbox", candidate_source={"source_type": "inbox"})
    assert boost > 0.0
    boost2 = candidate_playbook_boost(preferred_source_type="inbox", candidate_source={"source_type": "agent"})
    assert boost2 == 0.0

