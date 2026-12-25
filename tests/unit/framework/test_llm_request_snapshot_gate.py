"""The fidelity a request snapshot reports for each capture-time verdict.

Captures themselves are exercised against real Postgres in
``tests/integration/test_llm_request_snapshot_capture_reason.py``.
"""

from __future__ import annotations

import pytest

from agentflow_core.request_snapshots import llm_request_snapshot_service as snapshot_service


@pytest.mark.parametrize(
    ("capture_reason", "matches_now", "expected"),
    [
        (None, True, "unknown"),
        (None, False, "unknown"),
        ("delegated", True, "unknown"),
        ("continuation", True, "unknown"),
        ("checkpointed", True, "unknown"),
        ("mid_turn", True, "unknown"),
        # The actionable absence still makes no fidelity claim.
        ("rebuild_error", True, "unknown"),
        ("verified", True, "verified_at_capture"),
        ("verified", False, "conversation_advanced"),
        ("mismatch", True, "mismatch_at_capture"),
    ],
)
def test_snapshot_fidelity_does_not_turn_unknown_into_conversation_advanced(capture_reason, matches_now, expected):
    assert snapshot_service._snapshot_fidelity(capture_reason=capture_reason, matches_now=matches_now) == expected
