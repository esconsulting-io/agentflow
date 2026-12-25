"""A claim fence tells a claim a Stop ended from a lost one, and a stopped segment from a failed one."""

from types import SimpleNamespace
from uuid import uuid4

import pytest

from agentflow_core.agents.durable_text_outcome import early_exit_terminal_state
from agentflow_core.cancellation import OperationCancelled
from agentflow_core.database.job_control.job_claim_fence import require_claim_row
from agentflow_core.database.job_control.root_turn_authority import (
    JobClaimStopped,
    recording_own_cancellation,
    stopped_by_claim_cancellation,
)
from agentflow_core.execution_contract import RootTurnAuthorityLost

CLAIM = SimpleNamespace(token=uuid4(), generation=3, owner_id="worker-a")


def _row(**overrides):
    row = {
        "status": "processing",
        "claim_token": CLAIM.token,
        "claim_generation": CLAIM.generation,
        "claim_owner_id": CLAIM.owner_id,
        "live": True,
        "abandonment_reason": None,
    }
    return {**row, **overrides}


STOPPED = {"status": "cancelled", "claim_token": None, "live": None, "abandonment_reason": "cancelled"}


def test_the_current_claim_passes() -> None:
    require_claim_row(_row(), CLAIM, "lost")


def test_a_claim_a_stop_ended_is_stopped_and_records_only_its_own_cancellation() -> None:
    with pytest.raises(JobClaimStopped):
        require_claim_row(_row(**STOPPED), CLAIM, "lost")
    with recording_own_cancellation():
        require_claim_row(_row(**STOPPED), CLAIM, "lost")


@pytest.mark.parametrize(
    "overrides",
    [
        {"claim_token": uuid4()},
        {"live": False},
        {**STOPPED, "claim_generation": 4},
        {**STOPPED, "claim_owner_id": "worker-b"},
        {**STOPPED, "abandonment_reason": "lease_expired"},
        {"status": "failed", "claim_token": None},
    ],
)
def test_any_other_claim_is_lost_even_while_recording_a_cancellation(overrides) -> None:
    with recording_own_cancellation(), pytest.raises(RootTurnAuthorityLost) as raised:
        require_claim_row(_row(**overrides), CLAIM, "lost")
    assert not isinstance(raised.value, JobClaimStopped)


def _caused_by_stop() -> Exception:
    try:
        try:
            raise JobClaimStopped("stopped")
        except JobClaimStopped as stop:
            raise RuntimeError("write failed") from stop
    except RuntimeError as exc:
        return exc


def _fields(exc: BaseException) -> tuple[str, str]:
    return type(exc).__name__, str(exc)


def test_a_segment_ended_by_a_stop_is_cancelled_and_any_other_failure_is_failed() -> None:
    stopped = early_exit_terminal_state(_caused_by_stop(), segment_open=True, error_fields=_fields)
    assert stopped_by_claim_cancellation(_caused_by_stop())
    assert stopped is not None and stopped[0] == "cancelled_partial"
    assert early_exit_terminal_state(OperationCancelled("c"), segment_open=True, error_fields=_fields)[0] == (
        "cancelled_partial"
    )
    assert early_exit_terminal_state(ValueError("x"), segment_open=True, error_fields=_fields) == (
        "failed_partial",
        {"error_message": "x", "error_type": "ValueError"},
    )
    assert early_exit_terminal_state(GeneratorExit(), segment_open=True, error_fields=_fields)[0] == "cancelled_partial"
    assert early_exit_terminal_state(GeneratorExit(), segment_open=False, error_fields=_fields) is None
