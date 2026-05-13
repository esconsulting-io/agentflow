"""Direct coverage for ``_resolve_or_create_conversation``.

The chat / direct-tool / direct-sub-agent endpoints all funnel through this
helper. The continuation-vs-creation policy is load-bearing for the new
opaque-id contract, so it has dedicated unit coverage instead of relying on
integration tests that skip without DATABASE_URL.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

from fastapi import HTTPException
import pytest

from app.endpoints import execution as execution_module
from app.middleware.auth0_middleware import Auth0User

pytestmark = [pytest.mark.unit, pytest.mark.fast]


def _user() -> Auth0User:
    return Auth0User(
        auth0_user_id="auth0|alice",
        email="alice@example.com",
        tenant_name="syncly",
    )


@pytest.mark.asyncio
async def test_continuation_returns_existing_conversation(monkeypatch):
    existing = SimpleNamespace(id="conv_abc12345", user_id="auth0|alice")
    monkeypatch.setattr(
        execution_module.ConversationService,
        "get_conversation",
        AsyncMock(return_value=existing),
    )
    monkeypatch.setattr(execution_module, "require_conversation_access", AsyncMock(return_value=None))

    was_created, conversation = await execution_module._resolve_or_create_conversation(
        requested_conversation_id="conv_abc12345",
        current_user=_user(),
        agent_id="MainAgent",
        source="playground",
    )

    assert was_created is False
    assert conversation is existing


@pytest.mark.asyncio
async def test_continuation_with_unknown_id_raises_404(monkeypatch):
    monkeypatch.setattr(
        execution_module.ConversationService,
        "get_conversation",
        AsyncMock(return_value=None),
    )

    with pytest.raises(HTTPException) as exc:
        await execution_module._resolve_or_create_conversation(
            requested_conversation_id="conv_unknown123",
            current_user=_user(),
            agent_id="MainAgent",
            source="playground",
        )

    assert exc.value.status_code == 404
    assert "conv_unknown123" in exc.value.detail


@pytest.mark.asyncio
async def test_creation_with_source_id_dedups_via_source_lookup(monkeypatch):
    dedup_result = SimpleNamespace(id="conv_dedup123456", user_id="auth0|alice")
    dedup_mock = AsyncMock(return_value=(dedup_result, False))
    monkeypatch.setattr(
        execution_module.ConversationService,
        "get_or_create_conversation_by_source",
        dedup_mock,
    )
    monkeypatch.setattr(execution_module, "require_conversation_access", AsyncMock(return_value=None))

    was_created, conversation = await execution_module._resolve_or_create_conversation(
        requested_conversation_id=None,
        current_user=_user(),
        agent_id="MainAgent",
        source="day-at-a-glance",
        source_id="2026-05-12",
    )

    assert was_created is False
    assert conversation is dedup_result
    dedup_mock.assert_awaited_once()
    kwargs: dict[str, Any] = dedup_mock.await_args.kwargs
    assert kwargs["user_id"] == "auth0|alice"
    assert kwargs["source"] == "day-at-a-glance"
    assert kwargs["source_id"] == "2026-05-12"


@pytest.mark.asyncio
async def test_creation_without_source_id_calls_plain_create(monkeypatch):
    fresh = SimpleNamespace(id="conv_fresh123456", user_id="auth0|alice")
    create_mock = AsyncMock(return_value=fresh)
    monkeypatch.setattr(execution_module.ConversationService, "create_conversation", create_mock)

    was_created, conversation = await execution_module._resolve_or_create_conversation(
        requested_conversation_id=None,
        current_user=_user(),
        agent_id="MainAgent",
        source="playground",
    )

    assert was_created is True
    assert conversation is fresh
    create_mock.assert_awaited_once()
    kwargs: dict[str, Any] = create_mock.await_args.kwargs
    assert kwargs["user_id"] == "auth0|alice"
    assert kwargs["source"] == "playground"
    assert kwargs.get("source_id") is None
