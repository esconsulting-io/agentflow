from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from starlette.requests import Request

from app.endpoints import conversations
from framework.services.conversation_title_service import ConversationTitleService
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id

pytestmark = [pytest.mark.unit, pytest.mark.fast]


@pytest.mark.asyncio
@pytest.mark.parametrize("force", [False, True])
async def test_title_endpoint_regenerates_existing_title_only_when_forced(monkeypatch, force):
    service = ConversationTitleService()
    monkeypatch.setattr(conversations, "title_service", service)
    access = AsyncMock()
    monkeypatch.setattr(conversations, "_require_conversation_mutation_access", access)
    monkeypatch.setattr("framework.services.conversation_title_service.get_tenant_id", lambda: "preview")
    monkeypatch.setattr(
        "framework.services.conversation_service.ConversationService.get_conversation",
        AsyncMock(return_value=SimpleNamespace(title="Giraffe Short Story")),
    )
    update = AsyncMock()
    monkeypatch.setattr("framework.services.conversation_service.ConversationService.update_conversation", update)
    # Use the deterministic fallback generator, retaining the actual service,
    # existing-title guard, persistence path and cache behavior.
    monkeypatch.setattr(
        "framework.services.tenant_llm_service.get_tenant_llm_service",
        lambda: SimpleNamespace(resolve_helper_model=AsyncMock(return_value=None)),
    )
    user = authenticated_principal_fixture(user_id=canonical_test_user_id("title-refresh-owner"), tenant_name="preview")
    assert await service.get_title("conv_refresh") == "Giraffe Short Story"
    result = await conversations.generate_conversation_title(
        conversations.ConversationTitleGenerateRequest(seed_message="Elephant habitat", force=force),
        http_request=Request({"type": "http", "headers": []}),
        conversation_id="conv_refresh",
        current_user=user,
    )
    expected = "Elephant habitat" if force else "Giraffe Short Story"
    assert result["title"] == expected
    assert await service.get_title("conv_refresh") == expected
    access.assert_awaited_once_with("conv_refresh", user.user_id, required_access_level="owner")
    if force:
        update.assert_awaited_once_with("conv_refresh", title="Elephant habitat")
    else:
        update.assert_not_awaited()
