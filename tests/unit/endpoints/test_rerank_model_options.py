"""KB rerank selection must not depend on discovery of unrelated chat providers."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
import pytest

from agentflow_core.app.endpoints import llm
from agentflow_core.app.middleware.auth import get_current_principal
from agentflow_core.llm.provider_model_access import ProviderModelAccess
from agentflow_core.llm.tenant_model_policy import TenantModelPolicy, TenantModelPolicyError
from agentflow_core.tenant_models.model_settings import SUPPORTED_PROVIDER_IDS
from agentflow_core.tenant_models.tenant_llm_service import TenantLLMService
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id

pytestmark = [pytest.mark.asyncio]
MODEL = "cohere/rerank-v4.0-fast"


@pytest.mark.parametrize("enabled", [True, False])
async def test_rerank_picker_returns_actual_tenant_availability_without_bedrock_discovery(monkeypatch, enabled):
    policy = TenantModelPolicy(
        mode="platform",
        configured_providers=SUPPORTED_PROVIDER_IDS,
        allowed_models=frozenset(),
        disabled_providers=frozenset() if enabled else frozenset({"cohere"}),
    )
    service = SimpleNamespace(
        get_model_policy=AsyncMock(return_value=policy),
        get_tenant_bedrock_discovered_model_ids=AsyncMock(side_effect=AssertionError("unrelated discovery")),
    )
    monkeypatch.setattr(llm, "get_tenant_llm_service", lambda: service)
    monkeypatch.setattr(llm, "require_tenant_admin_principal", AsyncMock())
    monkeypatch.setattr(
        "agentflow_core.llm.tenant_resolution.resolve_provider_model_access",
        AsyncMock(return_value={MODEL: ProviderModelAccess(accessible=True)}),
    )
    app = FastAPI()
    app.include_router(llm.router)
    app.dependency_overrides[get_current_principal] = lambda: authenticated_principal_fixture(
        tenant_name="contoso", user_id=canonical_test_user_id("rerank-picker-admin")
    )
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/llm/config/model-options?category=rerank")
    assert response.status_code == 200, response.text
    models = response.json()["agentflow_catalog_models"]
    assert [(model["id"], model["name"], model["category"]) for model in models] == [(MODEL, "Rerank 4 Fast", "rerank")]
    assert models[0]["available"] is enabled
    assert models[0]["provider_accessible"] is True
    assert bool(models[0]["availability_reason"]) is not enabled
    service.get_tenant_bedrock_discovered_model_ids.assert_not_awaited()


async def test_reviewed_reranker_resolves_exactly_and_disabled_provider_cannot_remap(monkeypatch):
    service = TenantLLMService()
    monkeypatch.setattr(service, "_require_provider_model_entitlement", AsyncMock())
    policy = TenantModelPolicy("platform", SUPPORTED_PROVIDER_IDS, frozenset())
    monkeypatch.setattr(service, "get_model_policy", AsyncMock(return_value=policy))
    resolved = await service.resolve_model("contoso", MODEL, allow_fallback=False)
    assert resolved.model == MODEL
    assert resolved.was_remapped is False
    disabled = TenantModelPolicy(
        "platform", SUPPORTED_PROVIDER_IDS, frozenset(), disabled_providers=frozenset({"cohere"})
    )
    monkeypatch.setattr(service, "get_model_policy", AsyncMock(return_value=disabled))
    with pytest.raises(TenantModelPolicyError, match="disabled"):
        await service.resolve_model("contoso", MODEL, allow_fallback=False)
