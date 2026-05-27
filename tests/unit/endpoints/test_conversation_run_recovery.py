from __future__ import annotations

from datetime import timedelta

from app.endpoints import conversations
from framework.database.base import ConversationRunData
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
    run = _run(updated_at=utc_now_naive() - conversations.STALE_CONVERSATION_RUN_AFTER - timedelta(seconds=1))

    assert conversations._is_stale_conversation_run(run) is True


def test_terminal_conversation_run_is_not_stale() -> None:
    run = _run(
        status="completed",
        updated_at=utc_now_naive() - conversations.STALE_CONVERSATION_RUN_AFTER - timedelta(days=1),
    )

    assert conversations._is_stale_conversation_run(run) is False


def test_waiting_for_user_conversation_run_is_not_stale() -> None:
    run = _run(
        status="waiting_for_user",
        updated_at=utc_now_naive() - conversations.STALE_CONVERSATION_RUN_AFTER - timedelta(days=1),
    )

    assert conversations._is_stale_conversation_run(run) is False
