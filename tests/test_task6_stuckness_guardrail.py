from __future__ import annotations

from code_assist.orchestrator.stuckness import AttemptSignals, StucknessGovernor, is_evidence_patch, patch_loc_delta


def test_stuckness_same_failure_signature_trigger() -> None:
    gov = StucknessGovernor(settings={"enabled": True, "same_failure_signature_attempts": 3})
    hist = [
        AttemptSignals(attempt=1, failure_sig="x", confidence_score=None, evidence_count=None, flakey_gates=None, patch_touched_paths=[]),
        AttemptSignals(attempt=2, failure_sig="x", confidence_score=None, evidence_count=None, flakey_gates=None, patch_touched_paths=[]),
        AttemptSignals(attempt=3, failure_sig="x", confidence_score=None, evidence_count=None, flakey_gates=None, patch_touched_paths=[]),
    ]
    dec = gov.decision(hist)
    assert dec.stuck is True
    assert any("same_failure_signature_streak" in r for r in dec.reasons)


def test_stuckness_confidence_plateau_trigger() -> None:
    gov = StucknessGovernor(settings={"enabled": True, "confidence_plateau_attempts": 3, "confidence_epsilon": 0.01})
    hist = [
        AttemptSignals(attempt=1, failure_sig="a", confidence_score=0.10, evidence_count=None, flakey_gates=None, patch_touched_paths=[]),
        AttemptSignals(attempt=2, failure_sig="b", confidence_score=0.105, evidence_count=None, flakey_gates=None, patch_touched_paths=[]),
        AttemptSignals(attempt=3, failure_sig="c", confidence_score=0.106, evidence_count=None, flakey_gates=None, patch_touched_paths=[]),
    ]
    dec = gov.decision(hist)
    assert dec.stuck is True
    assert any("confidence_plateau" in r for r in dec.reasons)


def test_stuckness_no_new_evidence_trigger_requires_non_evidence_patches() -> None:
    gov = StucknessGovernor(settings={"enabled": True, "no_new_evidence_attempts": 3})
    hist = [
        AttemptSignals(attempt=1, failure_sig="a", confidence_score=None, evidence_count=1, flakey_gates=None, patch_touched_paths=["src/app.py"]),
        AttemptSignals(attempt=2, failure_sig="b", confidence_score=None, evidence_count=1, flakey_gates=None, patch_touched_paths=["src/app.py"]),
        AttemptSignals(attempt=3, failure_sig="c", confidence_score=None, evidence_count=1, flakey_gates=None, patch_touched_paths=["src/app.py"]),
    ]
    dec = gov.decision(hist)
    assert dec.stuck is True
    assert any("no_new_evidence_streak" in r for r in dec.reasons)


def test_stuckness_flake_streak_trigger() -> None:
    gov = StucknessGovernor(settings={"enabled": True, "flake_streak_attempts": 3})
    hist = [
        AttemptSignals(attempt=1, failure_sig="a", confidence_score=None, evidence_count=None, flakey_gates=1, patch_touched_paths=[]),
        AttemptSignals(attempt=2, failure_sig="b", confidence_score=None, evidence_count=None, flakey_gates=2, patch_touched_paths=[]),
        AttemptSignals(attempt=3, failure_sig="c", confidence_score=None, evidence_count=None, flakey_gates=1, patch_touched_paths=[]),
    ]
    dec = gov.decision(hist)
    assert dec.stuck is True
    assert any("flake_streak" in r for r in dec.reasons)


def test_is_evidence_patch() -> None:
    assert is_evidence_patch(["tests/test_x.py"]) is True
    assert is_evidence_patch(["docs/spec/thing.md"]) is True
    assert is_evidence_patch(["src/main.py"]) is False


def test_patch_loc_delta_counts_adds_and_deletes() -> None:
    patch = "\n".join(
        [
            "diff --git a/x.py b/x.py",
            "--- a/x.py",
            "+++ b/x.py",
            "@@",
            "-old",
            "+new",
            "+more",
            "",
        ]
    )
    assert patch_loc_delta(patch) == 3


