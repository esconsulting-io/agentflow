"""A fresh platform-mode tenant with exactly one installation provider key can chat.

Runs against a freshly migrated tenant database. Only AWS (Secrets Manager and the
default credential chain) and the provider model-list HTTP probe are replaced.
"""

from __future__ import annotations

from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
import pytest

from agentflow_core.app.endpoints import llm
from agentflow_core.llm.helper_models import AgentFlowLLMHelper
from agentflow_core.llm.model_registry import get_model_provider
from agentflow_core.llm.provider_model_access import ProviderModelAccess
from agentflow_core.llm.tenant_model_policy import TenantModelPolicyError
from agentflow_core.tenant_models.tenant_llm_service import TenantLLMService
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id
from tests.fixtures.tenant_model_policy import use_platform_provider_keys

pytestmark = [pytest.mark.integration, pytest.mark.database]


def _client(tenant: str) -> AsyncClient:
    app = FastAPI()
    app.include_router(llm.router)
    principal = authenticated_principal_fixture(
        user_id=canonical_test_user_id("auth0|one-key-admin"),
        email="admin@example.com",
        tenant_name=tenant,
        principal_type="user",
        token_scopes=["agentflow:admin"],
    )
    app.dependency_overrides[llm.get_current_principal] = lambda: principal
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


@pytest.fixture
def provider_lists_every_model(monkeypatch: pytest.MonkeyPatch) -> None:
    async def resolve_access(*, model_ids, **_kwargs):
        return {model_id: ProviderModelAccess(accessible=True) for model_id in model_ids}

    monkeypatch.setattr("agentflow_core.llm.tenant_resolution.resolve_provider_model_access", resolve_access)


async def test_one_anthropic_key_lists_and_resolves_only_anthropic_models(
    owned_tenant: str, monkeypatch: pytest.MonkeyPatch, provider_lists_every_model: None
) -> None:
    use_platform_provider_keys(monkeypatch, "ANTHROPIC_API_KEY")
    service = TenantLLMService()

    async with _client(owned_tenant) as client:
        response = await client.get("/llm/config")

    assert response.status_code == 200
    body = response.json()
    assert body["mode"] == "platform"
    assert body["available_chat_models"]
    assert {get_model_provider(model) for model in body["available_chat_models"]} == {"anthropic"}
    assert [option["provider"] for option in body["provider_options"] if option["platform_configured"]] == ["anthropic"]
    assert body["helper_models"] == {}

    chat = await service.resolve_model(owned_tenant, None, task="a chat turn", require_tools=True)
    assert get_model_provider(chat.model) == "anthropic"
    assert body["resolved_default_model"] == (await service.resolve_model(owned_tenant, None, task="a call")).model

    title = await service.resolve_helper_model(owned_tenant, AgentFlowLLMHelper.CONVERSATION_TITLE)
    assert title is not None
    assert body["resolved_helper_models"]["conversation_title"] == title.model
    assert get_model_provider(title.model) == "anthropic"

    with pytest.raises(ValueError, match="not available in this tenant"):
        await service.set_default_model(owned_tenant, "openai/gpt-5.4-mini", updated_by="one-key-admin")


async def test_no_provider_key_fails_loudly(owned_tenant: str, monkeypatch: pytest.MonkeyPatch) -> None:
    use_platform_provider_keys(monkeypatch)

    with pytest.raises(TenantModelPolicyError, match="No chat model can run a chat turn"):
        await TenantLLMService().resolve_model(owned_tenant, None, task="a chat turn")
