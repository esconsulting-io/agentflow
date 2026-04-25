"""Focused tests for /llm/chat SSE slot accounting."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from fastapi import HTTPException
import pytest

from app.endpoints import llm
from framework.middleware.auth0_middleware import Auth0User

pytestmark = [pytest.mark.core, pytest.mark.unit]


def _user() -> Auth0User:
    return Auth0User(
        auth0_user_id="auth0|u1",
        email="u1@example.com",
        tenant_name="tenant-a",
        name="User One",
    )


async def _empty_stream():
    if False:
        yield {}


@pytest.mark.asyncio
async def test_llm_chat_streaming_acquires_sse_slot_before_response_creation():
    events: list[str] = []

    async def _create_chat_completion(**_kwargs):
        events.append("provider")
        return _empty_stream()

    service = SimpleNamespace(create_chat_completion=AsyncMock(side_effect=_create_chat_completion))

    async def _acquire() -> bool:
        events.append("acquire")
        return True

    def _create_sse_response(_stream):
        events.append("create")
        return SimpleNamespace(headers={})

    with (
        patch.object(llm.ServiceRegistry, "get", Mock(return_value=service)),
        patch.object(llm, "try_acquire_sse_slot", new=_acquire),
        patch.object(llm, "create_sse_response", new=_create_sse_response),
    ):
        response = await llm.llm_chat(llm.LLMChatRequest(prompt="hello", stream=True), current_user=_user())

    assert response.headers["X-Handler-Prep-ms"]
    assert events == ["acquire", "provider", "create"]


@pytest.mark.asyncio
async def test_llm_chat_streaming_rejects_at_capacity_without_creating_sse_response():
    service = SimpleNamespace(create_chat_completion=AsyncMock(return_value=_empty_stream()))

    with (
        patch.object(llm.ServiceRegistry, "get", Mock(return_value=service)),
        patch.object(llm, "try_acquire_sse_slot", new=AsyncMock(return_value=False)),
        patch.object(llm, "create_sse_response", Mock()) as create_sse_response,
        pytest.raises(HTTPException) as exc_info,
    ):
        await llm.llm_chat(llm.LLMChatRequest(prompt="hello", stream=True), current_user=_user())

    assert exc_info.value.status_code == 503
    assert exc_info.value.detail == "Server at streaming capacity"
    service.create_chat_completion.assert_not_awaited()
    create_sse_response.assert_not_called()
