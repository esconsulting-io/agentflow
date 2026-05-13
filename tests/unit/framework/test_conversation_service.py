"""Unit tests for ``framework.services.conversation_service.ConversationService``."""

from types import SimpleNamespace
from unittest.mock import ANY, AsyncMock, patch

import pytest
from sqlalchemy.exc import IntegrityError

from framework.database.base import SYSTEM_EVENT_PART_TYPE
from framework.services.conversation_service import ConversationService

pytestmark = pytest.mark.unit


@pytest.mark.asyncio
async def test_add_system_event_part_touches_parent_when_updating_existing_part():
    db = AsyncMock()
    db.update_conversation_part.return_value = SimpleNamespace(id="ctx_1")

    with patch("framework.services.conversation_service.get_database", new=AsyncMock(return_value=db)):
        result = await ConversationService.add_system_event_part(
            conversation_id="conv_1",
            content="updated context",
            part_id="ctx_1",
            extra_metadata={"source": "artifact"},
        )

    assert result.id == "ctx_1"
    db.update_conversation_part.assert_awaited_once_with(
        "ctx_1",
        {
            "content": "updated context",
            "extra_metadata": {"source": "artifact"},
            "completed_at": ANY,
        },
        touch_conversation=True,
    )
    db.create_conversation_part.assert_not_awaited()


@pytest.mark.asyncio
async def test_add_system_event_part_creates_system_event_part_type():
    db = AsyncMock()
    db.update_conversation_part.return_value = None
    db.create_conversation_part.side_effect = lambda part: part

    with (
        patch("framework.services.conversation_service.get_database", new=AsyncMock(return_value=db)),
        patch.object(ConversationService, "reserve_seq_block", new=AsyncMock(return_value=42)),
    ):
        result = await ConversationService.add_system_event_part(
            conversation_id="conv_1",
            content="<system_events>created</system_events>",
            part_id="ctx_1",
            extra_metadata={"trigger_type": "artifact_action"},
        )

    assert result.part_type == SYSTEM_EVENT_PART_TYPE
    assert result.seq == 42
    db.create_conversation_part.assert_awaited_once()


@pytest.mark.asyncio
async def test_create_conversation_generates_opaque_server_id():
    """create_conversation never accepts a client-supplied id; the server picks ``conv_<uuid12>``."""
    db = AsyncMock()
    db.create_conversation.side_effect = lambda conversation: conversation

    with patch("framework.services.conversation_service.get_database", new=AsyncMock(return_value=db)):
        first = await ConversationService.create_conversation(user_id="auth0|alice", title="t1")
        second = await ConversationService.create_conversation(user_id="auth0|alice", title="t2")

    assert first.id.startswith("conv_") and len(first.id) == len("conv_") + 12
    assert second.id.startswith("conv_") and len(second.id) == len("conv_") + 12
    # No source_id ⇒ no dedup ⇒ two ids must differ.
    assert first.id != second.id


@pytest.mark.asyncio
async def test_get_or_create_conversation_by_source_returns_existing_match():
    """A second call with the same (user_id, source, source_id) returns the same id."""
    existing = SimpleNamespace(
        id="conv_existing12",
        user_id="auth0|alice",
        source="day-at-a-glance",
        source_id="2026-05-12",
    )
    db = AsyncMock()
    db.find_conversation_by_source.return_value = existing

    with patch("framework.services.conversation_service.get_database", new=AsyncMock(return_value=db)):
        result, was_created = await ConversationService.get_or_create_conversation_by_source(
            user_id="auth0|alice",
            source="day-at-a-glance",
            source_id="2026-05-12",
        )

    assert result is existing
    assert was_created is False
    db.find_conversation_by_source.assert_awaited_once_with(
        user_id="auth0|alice",
        source="day-at-a-glance",
        source_id="2026-05-12",
    )
    db.create_conversation.assert_not_awaited()


@pytest.mark.asyncio
async def test_get_or_create_conversation_by_source_creates_when_no_match():
    """Missing dedup row triggers a normal create with a server-generated id."""
    db = AsyncMock()
    db.find_conversation_by_source.return_value = None
    db.create_conversation.side_effect = lambda conversation: conversation

    with patch("framework.services.conversation_service.get_database", new=AsyncMock(return_value=db)):
        result, was_created = await ConversationService.get_or_create_conversation_by_source(
            user_id="auth0|alice",
            source="day-at-a-glance",
            source_id="2026-05-12",
        )

    assert was_created is True
    assert result.id.startswith("conv_")
    assert result.source == "day-at-a-glance"
    assert result.source_id == "2026-05-12"
    db.create_conversation.assert_awaited_once()


@pytest.mark.asyncio
async def test_get_or_create_conversation_by_source_recovers_from_integrity_race():
    """Two concurrent inserts: the loser catches IntegrityError and falls back to the winner."""
    existing = SimpleNamespace(id="conv_winner12", user_id="auth0|alice", source="day-at-a-glance")

    find_results = iter([None, existing])
    db = AsyncMock()
    db.find_conversation_by_source.side_effect = lambda **_: next(find_results)
    db.create_conversation.side_effect = IntegrityError("INSERT", {}, Exception("dup"))

    with patch("framework.services.conversation_service.get_database", new=AsyncMock(return_value=db)):
        result, was_created = await ConversationService.get_or_create_conversation_by_source(
            user_id="auth0|alice",
            source="day-at-a-glance",
            source_id="2026-05-12",
        )

    assert result is existing
    assert was_created is False
    assert db.find_conversation_by_source.await_count == 2


@pytest.mark.asyncio
async def test_get_or_create_conversation_by_source_always_creates_when_source_id_none():
    """No source_id ⇒ no dedup lookup, always fresh insert."""
    db = AsyncMock()
    db.create_conversation.side_effect = lambda conversation: conversation

    with patch("framework.services.conversation_service.get_database", new=AsyncMock(return_value=db)):
        result, was_created = await ConversationService.get_or_create_conversation_by_source(
            user_id="auth0|alice",
            source="playground",
            source_id=None,
        )

    assert was_created is True
    assert result.id.startswith("conv_")
    db.find_conversation_by_source.assert_not_awaited()
