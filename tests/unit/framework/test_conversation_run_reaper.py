"""Unit tests for the background conversation-run reaper.

Covers the sweep contract that recovery no longer depends on a caller arriving
to read a wedged run, and that a failed stream notification cannot abandon a
sweep whose durable work already committed.
"""

from __future__ import annotations

from datetime import timedelta
from unittest.mock import AsyncMock, Mock

import pytest

from agentflow_core.conversation_management.conversation_service import (
    ORPHANED_RUN_ERROR_INFO,
    STALE_CONVERSATION_RUN_AFTER,
    ConversationService,
)
from agentflow_core.utils.datetime_utils import utc_now_aware
from agentflow_core.workers import conversation_run_reaper


async def test_reaper_wakes_every_recovered_conversation(monkeypatch: pytest.MonkeyPatch) -> None:
    reap = AsyncMock(return_value=["conv-1", "conv-2"])
    notify = AsyncMock()
    monkeypatch.setattr(ConversationService, "sweep_orphaned_runs", reap)
    monkeypatch.setattr(conversation_run_reaper, "notify_conversation_stream_changed", notify)

    woken = await conversation_run_reaper.poll_tenant("acme")

    assert woken == 2
    assert [call.args[0] for call in notify.await_args_list] == ["conv-1", "conv-2"]


async def test_reaper_is_silent_when_nothing_is_stale(monkeypatch: pytest.MonkeyPatch) -> None:
    """The healthy case must cost one query and wake nobody."""
    notify = AsyncMock()
    monkeypatch.setattr(ConversationService, "sweep_orphaned_runs", AsyncMock(return_value=[]))
    monkeypatch.setattr(conversation_run_reaper, "notify_conversation_stream_changed", notify)

    woken = await conversation_run_reaper.poll_tenant("acme")

    assert woken == 0
    notify.assert_not_awaited()


async def test_reaper_continues_after_a_failed_notification(monkeypatch: pytest.MonkeyPatch) -> None:
    """Rows are already committed when notification runs; one failure must not skip the rest."""
    notify = AsyncMock(side_effect=[RuntimeError("redis down"), None])
    monkeypatch.setattr(ConversationService, "sweep_orphaned_runs", AsyncMock(return_value=["conv-1", "conv-2"]))
    monkeypatch.setattr(conversation_run_reaper, "notify_conversation_stream_changed", notify)

    woken = await conversation_run_reaper.poll_tenant("acme")

    assert woken == 2
    assert notify.await_count == 2


async def test_sweep_orphaned_runs_cuts_off_at_the_heartbeat_window(monkeypatch: pytest.MonkeyPatch) -> None:
    """The sweep must select on missed heartbeats and write the shared recovery shape."""
    fail_stale = AsyncMock(return_value=[])
    monkeypatch.setattr("agentflow_core.conversation_management.conversation_service.get_database", AsyncMock())
    store = Mock(fail_orphaned_conversation_runs=fail_stale)
    monkeypatch.setattr(
        "agentflow_core.conversation_management.conversation_service.conversation_run_store", Mock(return_value=store)
    )

    before = utc_now_aware()
    await ConversationService.sweep_orphaned_runs(limit=25)
    after = utc_now_aware()

    kwargs = fail_stale.await_args.kwargs
    assert kwargs["limit"] == 25
    assert kwargs["error_info"] == ORPHANED_RUN_ERROR_INFO
    assert before - STALE_CONVERSATION_RUN_AFTER <= kwargs["stale_before"] <= after - STALE_CONVERSATION_RUN_AFTER


async def test_sweep_orphaned_runs_rejects_a_non_positive_limit() -> None:
    with pytest.raises(ValueError, match="limit must be > 0"):
        await ConversationService.sweep_orphaned_runs(limit=0)


async def test_reaper_and_targeted_recovery_write_the_same_row_shape(monkeypatch: pytest.MonkeyPatch) -> None:
    """A recovered run must not reveal which path noticed it."""
    from agentflow_core.database.base import ConversationRunData

    single = AsyncMock(return_value=None)
    bulk = AsyncMock(return_value=[])
    monkeypatch.setattr("agentflow_core.conversation_management.conversation_service.get_database", AsyncMock())
    store = Mock(fail_orphaned_conversation_run=single, fail_orphaned_conversation_runs=bulk)
    monkeypatch.setattr(
        "agentflow_core.conversation_management.conversation_service.conversation_run_store", Mock(return_value=store)
    )

    monkeypatch.setattr("agentflow_core.execution.run_recovery.get_database", AsyncMock())
    monkeypatch.setattr("agentflow_core.execution.run_recovery.conversation_run_store", Mock(return_value=store))

    stamped = utc_now_aware() - STALE_CONVERSATION_RUN_AFTER - timedelta(minutes=1)
    run = ConversationRunData(
        id="run-1",
        conversation_id="conv-1",
        message_id="msg-1",
        root_call_id="root-1",
        user_id="user-1",
        status="running",
        started_at=stamped,
        updated_at=stamped,
    )

    await ConversationService.reap_orphaned_run(run)
    await ConversationService.sweep_orphaned_runs()

    assert single.await_args.kwargs["error_info"] == bulk.await_args.kwargs["error_info"]
