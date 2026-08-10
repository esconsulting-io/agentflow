from __future__ import annotations

from datetime import timedelta
from unittest.mock import AsyncMock, patch

import pytest

from app.endpoints import conversations
from framework.database.base import ConversationRunData
from framework.services.conversation_service import (
    STALE_CONVERSATION_RUN_AFTER,
    is_stale_conversation_run,
)
from framework.utils.datetime_utils import utc_now_naive


def _run(**overrides) -> ConversationRunData:
    now = utc_now_naive()
    data = {
        "id": "run-1",
        "conversation_id": "conv-1",
        "message_id": "msg-1",
        "root_call_id": "root-1",
        "user_id": "user-1",
        "status": "running",
        "started_at": now,
        "updated_at": now,
    }
    data.update(overrides)
    return ConversationRunData(**data)


def test_open_conversation_run_is_stale_after_timeout() -> None:
    run = _run(updated_at=utc_now_naive() - STALE_CONVERSATION_RUN_AFTER - timedelta(seconds=1))

    assert is_stale_conversation_run(run) is True


def test_terminal_conversation_run_is_not_stale() -> None:
    run = _run(
        status="completed",
        updated_at=utc_now_naive() - STALE_CONVERSATION_RUN_AFTER - timedelta(days=1),
    )

    assert is_stale_conversation_run(run) is False


def test_waiting_for_user_conversation_run_is_not_stale() -> None:
    run = _run(
        status="waiting_for_user",
        updated_at=utc_now_naive() - STALE_CONVERSATION_RUN_AFTER - timedelta(days=1),
    )

    assert is_stale_conversation_run(run) is False


def test_long_running_run_is_not_stale_while_it_heartbeats() -> None:
    """Duration alone must never make a run stale — only missed liveness stamps.

    Started hours ago, stamped a moment ago: this is the legitimately-long agent
    run that a naive ``started_at`` check would wrongly kill mid-flight.
    """
    run = _run(
        started_at=utc_now_naive() - timedelta(hours=3),
        updated_at=utc_now_naive() - timedelta(seconds=30),
    )

    assert is_stale_conversation_run(run) is False


@pytest.mark.asyncio
async def test_stale_inactive_guardrail_settlement_is_terminalized() -> None:
    evaluated_at = (utc_now_naive() - conversations.STALE_GUARDRAIL_SETTLEMENT_AFTER - timedelta(seconds=1)).isoformat()
    run = _run(
        status="completed",
        metadata={"guardrails": {"evaluation": {"status": "block_pending", "evaluated_at": evaluated_at}}},
    )
    compare_and_set = AsyncMock(return_value=run)

    with (
        patch("framework.cancellation.wait_for_call_inactive", new=AsyncMock(return_value=True)),
        patch.object(
            conversations.ConversationService,
            "update_guardrail_evaluation_if_status",
            new=compare_and_set,
        ),
    ):
        recovered = await conversations._recover_stale_pending_guardrail_settlement(run)

    assert recovered is True
    assert compare_and_set.await_args.kwargs == {
        "expected_status": "block_pending",
        "evaluation_updates": {
            "status": "blocked_not_applied",
            "error_type": "GuardrailSettlementInterrupted",
            "error_message": "Guardrail settlement was interrupted after cancellation and could not be resumed.",
            "recovered_at": compare_and_set.await_args.kwargs["evaluation_updates"]["recovered_at"],
        },
    }


@pytest.mark.asyncio
async def test_stale_claimed_guardrail_application_is_terminalized_from_exact_state() -> None:
    apply_started_at = (
        utc_now_naive() - conversations.STALE_GUARDRAIL_SETTLEMENT_AFTER - timedelta(seconds=1)
    ).isoformat()
    run = _run(
        status="completed",
        metadata={"guardrails": {"evaluation": {"status": "block_applying", "apply_started_at": apply_started_at}}},
    )
    compare_and_set = AsyncMock(return_value=run)

    with (
        patch("framework.cancellation.wait_for_call_inactive", new=AsyncMock(return_value=True)),
        patch.object(
            conversations.ConversationService,
            "update_guardrail_evaluation_if_status",
            new=compare_and_set,
        ),
    ):
        recovered = await conversations._recover_stale_pending_guardrail_settlement(run)

    assert recovered is True
    assert compare_and_set.await_args.kwargs["expected_status"] == "block_applying"


@pytest.mark.asyncio
async def test_stale_guardrail_settlement_waits_while_root_call_is_active() -> None:
    run = _run(
        status="completed",
        metadata={
            "guardrails": {
                "evaluation": {
                    "status": "block_pending",
                    "evaluated_at": (
                        utc_now_naive() - conversations.STALE_GUARDRAIL_SETTLEMENT_AFTER - timedelta(seconds=1)
                    ).isoformat(),
                }
            }
        },
    )
    compare_and_set = AsyncMock()

    with (
        patch("framework.cancellation.wait_for_call_inactive", new=AsyncMock(return_value=False)),
        patch.object(
            conversations.ConversationService,
            "update_guardrail_evaluation_if_status",
            new=compare_and_set,
        ),
    ):
        recovered = await conversations._recover_stale_pending_guardrail_settlement(run)

    assert recovered is False
    compare_and_set.assert_not_awaited()


@pytest.mark.asyncio
async def test_stale_guardrail_recovery_does_not_overwrite_concurrent_terminal_state() -> None:
    run = _run(
        status="completed",
        metadata={
            "guardrails": {
                "evaluation": {
                    "status": "block_pending",
                    "evaluated_at": (
                        utc_now_naive() - conversations.STALE_GUARDRAIL_SETTLEMENT_AFTER - timedelta(seconds=1)
                    ).isoformat(),
                }
            }
        },
    )
    compare_and_set = AsyncMock(return_value=None)

    with (
        patch("framework.cancellation.wait_for_call_inactive", new=AsyncMock(return_value=True)),
        patch.object(
            conversations.ConversationService,
            "update_guardrail_evaluation_if_status",
            new=compare_and_set,
        ),
    ):
        recovered = await conversations._recover_stale_pending_guardrail_settlement(run)

    assert recovered is False
    compare_and_set.assert_awaited_once()


@pytest.mark.asyncio
async def test_stream_run_listing_refreshes_after_guardrail_recovery() -> None:
    pending = _run(
        status="completed",
        metadata={
            "guardrails": {
                "evaluation": {
                    "status": "block_pending",
                    "evaluated_at": (
                        utc_now_naive() - conversations.STALE_GUARDRAIL_SETTLEMENT_AFTER - timedelta(seconds=1)
                    ).isoformat(),
                }
            }
        },
    )
    state = {"metadata": pending.metadata}

    async def fake_list_runs(_conversation_id: str, **kwargs):  # noqa: ANN202
        current = pending.model_copy(update={"metadata": state["metadata"]})
        statuses = kwargs.get("statuses")
        return [] if statuses is not None and current.status not in statuses else [current]

    async def fake_compare_and_set(  # noqa: ANN202
        _run_id: str,
        *,
        expected_status: str,
        evaluation_updates,
    ):
        current_evaluation = state["metadata"]["guardrails"]["evaluation"]
        if current_evaluation["status"] != expected_status:
            return None
        evaluation = {**current_evaluation, **evaluation_updates}
        state["metadata"] = {"guardrails": {"evaluation": evaluation}}
        return pending.model_copy(update={"metadata": state["metadata"]})

    with (
        patch("framework.cancellation.wait_for_call_inactive", new=AsyncMock(return_value=True)),
        patch.object(conversations.ConversationService, "list_runs", new=fake_list_runs),
        patch.object(
            conversations.ConversationService,
            "update_guardrail_evaluation_if_status",
            new=fake_compare_and_set,
        ),
    ):
        runs, active_runs = await conversations._list_conversation_stream_runs("conv-1")

    assert active_runs == []
    assert runs[0].metadata["guardrails"]["evaluation"]["status"] == "blocked_not_applied"
    assert conversations._run_has_pending_guardrail_settlement(runs[0]) is False
