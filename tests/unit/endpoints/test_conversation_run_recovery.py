from __future__ import annotations

from datetime import timedelta

from agentflow_core.conversation_management.conversation_service import (
    STALE_CONVERSATION_RUN_AFTER,
    is_stale_conversation_run,
)
from agentflow_core.database.base import ConversationRunData
from agentflow_core.utils.datetime_utils import utc_now_aware


def _run(**overrides) -> ConversationRunData:
    now = utc_now_aware()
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
    run = _run(updated_at=utc_now_aware() - STALE_CONVERSATION_RUN_AFTER - timedelta(seconds=1))

    assert is_stale_conversation_run(run) is True


def test_terminal_conversation_run_is_not_stale() -> None:
    run = _run(
        status="completed",
        updated_at=utc_now_aware() - STALE_CONVERSATION_RUN_AFTER - timedelta(days=1),
    )

    assert is_stale_conversation_run(run) is False


def test_waiting_for_user_conversation_run_is_not_stale() -> None:
    run = _run(
        status="waiting_for_user",
        updated_at=utc_now_aware() - STALE_CONVERSATION_RUN_AFTER - timedelta(days=1),
    )

    assert is_stale_conversation_run(run) is False


def test_long_running_run_is_not_stale_while_it_heartbeats() -> None:
    """Duration alone must never make a run stale — only missed liveness stamps.

    Started hours ago, stamped a moment ago: this is the legitimately-long agent
    run that a naive ``started_at`` check would wrongly kill mid-flight.
    """
    run = _run(
        started_at=utc_now_aware() - timedelta(hours=3),
        updated_at=utc_now_aware() - timedelta(seconds=30),
    )

    assert is_stale_conversation_run(run) is False
