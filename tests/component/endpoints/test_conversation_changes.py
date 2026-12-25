"""An idle visible chat discovers external writes without polling its timeline."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from fastapi import HTTPException
import pytest

from agentflow_core.app.endpoints import conversation_changes as changes, conversation_streams
from agentflow_core.database import conversation_stream_notifications as notifications
from tests.fixtures.principals import authenticated_principal_fixture


@pytest.fixture
def change_token_store(monkeypatch):
    state = {"replay_version": 1, "updated_at": "initial", "runs_updated_at": None, "markers_updated_at": None}
    db = SimpleNamespace(get_conversation_stream_change_token=AsyncMock(side_effect=lambda _: dict(state)))
    monkeypatch.setattr(changes, "ConversationStreamStore", lambda owner: owner)
    monkeypatch.setattr(changes, "get_database", AsyncMock(return_value=db))
    monkeypatch.setattr(changes, "require_conversation_access", AsyncMock())
    monkeypatch.setattr(notifications, "get_shared_redis", AsyncMock(return_value=None))
    # Wake states are per event loop, so each async test starts with none.
    yield state, db


async def _stream():
    return changes.conversation_change_events(
        "conv_external",
        "owner",
        tenant_id="tenant-a",
        cursor=await changes.capture_conversation_stream_wake_cursor("conv_external", tenant_id="tenant-a"),
        revision=await changes.conversation_revision("conv_external"),
    )


async def test_idle_chat_coalesces_fast_external_completion_and_reconnects(change_token_store):
    state, db = change_token_store
    stream = await _stream()
    initial = await anext(stream)
    pending = asyncio.create_task(anext(stream))
    try:
        # The entire external run can finish before the observer next runs.
        state.update(replay_version=3, updated_at="final-text", runs_updated_at="completed")
        for _ in range(30):
            await notifications.notify_conversation_stream_changed("conv_external", tenant_id="tenant-a")
        changed = await asyncio.wait_for(pending, timeout=2)
        assert changed["type"] == "conversation_changed"
        assert set(changed) == {"type", "event_id", "content"}
        assert changed["content"] == {"conversation_id": "conv_external", "revision": changed["event_id"]}
        assert changed["event_id"] != initial["event_id"]
        assert len(changed["event_id"]) == 64
        assert db.get_conversation_stream_change_token.await_count == 2
        changes.require_conversation_access.assert_awaited_once_with("conv_external", "owner")
        reconnected = await _stream()
        try:
            assert await anext(reconnected) == changed
        finally:
            await reconnected.aclose()
    finally:
        pending.cancel()
        await asyncio.gather(pending, return_exceptions=True)
        await stream.aclose()


async def test_missing_hint_recovers_on_bounded_scalar_checks_without_idle_events(change_token_store, monkeypatch):
    state, db = change_token_store
    waits = []

    async def heartbeat(_cursor, *, timeout_seconds):
        waits.append(timeout_seconds)
        if len(waits) == 3:
            # Same parts seq would miss this persisted in-place final update.
            state["updated_at"] = "final-text-update"
        raise asyncio.TimeoutError

    monkeypatch.setattr(changes, "wait_for_conversation_stream_change", heartbeat)
    stream = await _stream()
    try:
        initial = await anext(stream)
        changed = await anext(stream)
        assert changed["event_id"] != initial["event_id"]
        assert waits == [30.0, 30.0, 30.0]
        assert db.get_conversation_stream_change_token.await_count == 4
        changes.require_conversation_access.assert_awaited_once_with("conv_external", "owner")
    finally:
        await stream.aclose()


async def test_revoked_viewer_receives_no_recovered_change(change_token_store, monkeypatch):
    state, _ = change_token_store

    async def missed_hint(_cursor, *, timeout_seconds):
        state["replay_version"] += 1
        raise asyncio.TimeoutError

    monkeypatch.setattr(changes, "wait_for_conversation_stream_change", missed_hint)
    changes.require_conversation_access.side_effect = HTTPException(status_code=404, detail="Conversation not found")
    stream = await _stream()
    await anext(stream)
    with pytest.raises(HTTPException) as error:
        await anext(stream)
    assert error.value.status_code == 404
    assert error.value.detail == "Conversation not found"


async def test_route_authorizes_before_reading_revision_or_acquiring_capacity(monkeypatch):
    denied = AsyncMock(side_effect=HTTPException(status_code=404, detail="Conversation not found"))
    revision = AsyncMock()
    capacity = AsyncMock()
    monkeypatch.setattr(conversation_streams, "require_conversation_access", denied)
    monkeypatch.setattr(conversation_streams, "conversation_revision", revision)
    monkeypatch.setattr(conversation_streams, "acquire_sse_slot_or_503", capacity)
    with pytest.raises(HTTPException) as error:
        await conversation_streams.stream_conversation_changes(
            "conv_private", authenticated_principal_fixture(user_id="auth0|owner", tenant_name="tenant-a")
        )
    assert error.value.status_code == 404
    revision.assert_not_awaited()
    capacity.assert_not_awaited()


async def test_initial_revision_failure_releases_the_observer_capacity(monkeypatch):
    lease = SimpleNamespace(release=Mock())
    monkeypatch.setattr(conversation_streams, "require_conversation_access", AsyncMock())
    monkeypatch.setattr(conversation_streams, "acquire_sse_slot_or_503", AsyncMock(return_value=lease))
    monkeypatch.setattr(conversation_streams, "capture_conversation_stream_wake_cursor", AsyncMock())
    monkeypatch.setattr(
        conversation_streams, "conversation_revision", AsyncMock(side_effect=RuntimeError("Storage unavailable"))
    )
    with pytest.raises(RuntimeError, match="Storage unavailable"):
        await conversation_streams.stream_conversation_changes(
            "conv_external", authenticated_principal_fixture(user_id="auth0|owner", tenant_name="tenant-a")
        )
    lease.release.assert_called_once_with()
