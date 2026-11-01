from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from starlette.requests import Request

from app.endpoints import conversations
from framework.services import conversation_title_store
from framework.services.conversation_title_service import ConversationTitleService
from framework.services.conversation_title_store import TitleState
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id

pytestmark = [pytest.mark.unit, pytest.mark.fast]


@pytest.mark.asyncio
@pytest.mark.parametrize("force", [False, True])
async def test_title_endpoint_regenerates_existing_title_only_when_forced(monkeypatch, force):
    async def _title_completion(**kwargs):
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content="Elephant habitat"))])

    service = ConversationTitleService(llm_service=SimpleNamespace(create_chat_completion=_title_completion))  # type: ignore[arg-type]
    monkeypatch.setattr(conversations, "title_service", service)
    access = AsyncMock()
    monkeypatch.setattr(conversations, "_require_conversation_mutation_access", access)
    monkeypatch.setattr("framework.services.conversation_title_service.get_tenant_id", lambda: "preview")
    # The durable title state the store would read from the conversation row; a generated
    # title writes through the same store and is read back from it.
    stored = {"title": "Giraffe Short Story", "state": TitleState(mode="auto")}
    writes: list[str] = []

    async def _read_state(conversation_id: str):
        assert conversation_id == "conv_refresh"
        return stored["title"], stored["state"]

    async def _write_generated_title(conversation_id: str, title: str, *, user_seq=None, claim_token=None) -> bool:
        assert conversation_id == "conv_refresh"
        writes.append(title)
        stored["title"] = title
        return True

    monkeypatch.setattr(conversation_title_store, "read_state", _read_state)
    monkeypatch.setattr(conversations, "read_state", _read_state)
    monkeypatch.setattr(conversation_title_store, "write_generated_title", _write_generated_title)
    # A resolved title model, so a forced regenerate publishes the model's title through the store.
    monkeypatch.setattr(
        "framework.services.tenant_llm_service.get_tenant_llm_service",
        lambda: SimpleNamespace(
            resolve_helper_model=AsyncMock(return_value=SimpleNamespace(model="openai/gpt-4o-mini"))
        ),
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
    assert writes == (["Elephant habitat"] if force else [])
