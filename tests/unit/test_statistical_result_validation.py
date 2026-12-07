from __future__ import annotations

import pytest

from agent_evals.statistics.drift import ChangePointCandidate, ChangePointResult
from agent_evals.statistics.sequential import ConfidenceSequencePoint


@pytest.mark.parametrize(
    ("field", "value", "message"),
    [
        ("attempt_index", 0, "attempt_index"),
        ("resolved_index", True, "resolved_index"),
        ("passes", -1, "passes"),
        ("resolved_index", 2, "resolved_index must equal"),
        ("blocked", 1, "attempt_index must equal"),
        ("lower", float("nan"), "lower"),
        ("upper", True, "upper"),
        ("lower", 0.9, "interval must lie"),
        ("allocated_alpha", 1.0, "allocated_alpha must lie"),
    ],
)
def test_confidence_sequence_point_refuses_invalid_evidence(
    field: str, value: object, message: str
) -> None:
    values = {
        "attempt_index": 1,
        "resolved_index": 1,
        "passes": 1,
        "failures": 0,
        "blocked": 0,
        "inconclusive": 0,
        "lower": 0.0,
        "upper": 0.8,
        "allocated_alpha": 0.01,
    }
    values[field] = value
    with pytest.raises(ValueError, match=message):
        ConfidenceSequencePoint(**values)


@pytest.mark.parametrize(
    ("field", "value", "message"),
    [
        ("split_index", 0, "split_index"),
        ("reference_trials", True, "reference_trials"),
        ("current_success_rate", float("inf"), "current_success_rate"),
        ("raw_p_upper_bound", -0.1, "raw_p_upper_bound"),
        ("delta", True, "delta"),
        ("delta", 1.1, "delta"),
    ],
)
def test_change_point_candidate_refuses_invalid_evidence(
    field: str, value: object, message: str
) -> None:
    values = {
        "split_index": 2,
        "reference_trials": 2,
        "current_trials": 2,
        "reference_success_rate": 1.0,
        "current_success_rate": 0.0,
        "delta": -1.0,
        "raw_p_upper_bound": 0.02,
        "adjusted_p_upper_bound": 0.03,
    }
    values[field] = value
    with pytest.raises(ValueError, match=message):
        ChangePointCandidate(**values)


@pytest.mark.parametrize(
    ("detected", "scanned", "message"),
    [
        (1, 1, "detected must be an exact bool"),
        (False, 0, "scanned_splits"),
        (True, 1, "detected must agree"),
    ],
)
def test_change_point_result_refuses_invalid_evidence(
    detected: bool, scanned: int, message: str
) -> None:
    with pytest.raises(ValueError, match=message):
        ChangePointResult(detected=detected, scanned_splits=scanned, candidate=None)
