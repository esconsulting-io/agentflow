"""API tests for /api/v1/models and the /api/v1/agents mount.

A duplicate app-level mount or a renamed router prefix makes these fail.
"""

from __future__ import annotations

from unittest.mock import AsyncMock

from httpx import ASGITransport, AsyncClient
import pytest

from app.asgi import app
from app.endpoints.shared import set_agent_registry
from app.middleware.auth0_middleware import get_current_user
from app.middleware.public_routes import public_docs_enabled
from framework.database.connection import set_current_tenant
from framework.extensions.contributions import (
    extension_contribution_registry,
    register_extension_platform_model_policy,
)
from framework.llm.model_registry import (
    ModelSpec,
    get_supported_model_ids,
    set_catalog_model_specs,
)
from framework.services.tenant_llm_service import (
    SUPPORTED_PROVIDER_IDS,
    ResolvedModelPricing,
    ResolvedTenantModel,
    TenantLLMService,
    TenantModelPolicy,
    _TenantModelPolicyState,
)
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id
from tests.fixtures.tenant_model_policy import (
    helper_assignments,
    platform_model_policy,
    use_platform_provider_keys,
    use_tenant_model_policy,
)

pytestmark = [pytest.mark.api]


@pytest.fixture(autouse=True)
def _tenant_model_policy(monkeypatch: pytest.MonkeyPatch) -> None:
    use_tenant_model_policy(monkeypatch, platform_model_policy(enabled={"openai/gpt-5.4", "openai/gpt-5.4-mini"}))


class _StubRegistry:
    async def list_active_agents(self) -> list:
        return []

    async def get_agent_count(self) -> int:
        return 0

    def get_cache_stats(self) -> dict:
        return {"hits": 0, "misses": 0}

    async def get_agent_by_id(self, *args, **kwargs):  # noqa: ARG002
        return None


class _StubTenantLLMService:
    policy = TenantModelPolicy("platform", SUPPORTED_PROVIDER_IDS, frozenset())

    async def get_model_configuration_snapshot(  # noqa: ARG002
        self,
        tenant_id: str,
    ) -> tuple[list, TenantModelPolicy, dict[str, str | None]]:
        return [], self.policy, helper_assignments("openai/gpt-5.4-mini")

    async def resolve_model(
        self,
        tenant_id: str | None,  # noqa: ARG002
        model: str,
        *,
        allow_fallback: bool = True,  # noqa: ARG002
        require_vision: bool = False,  # noqa: ARG002
    ) -> ResolvedTenantModel:
        if self.policy.uses_byo and model not in self.policy.allowed_models:
            fallback = sorted(self.policy.allowed_models)[0]
            return ResolvedTenantModel(model=fallback, policy=self.policy, was_remapped=True)
        return ResolvedTenantModel(model=model, policy=self.policy)

    async def resolve_model_pricing_details(self, tenant_id, model_ids, *, credential_mode):  # noqa: ARG002
        return {model_id: ResolvedModelPricing(priceable=True) for model_id in model_ids}

    async def get_bedrock_accessible_model_ids(  # noqa: ARG002
        self,
        tenant_id,
        *,
        model_ids,
        credential_mode,
        provider_snapshot,
        deadline_s,
    ):
        return frozenset(model_id for model_id in get_supported_model_ids() if model_id.startswith("bedrock/"))


@pytest.fixture
def client_with_stub_registry(monkeypatch):
    # Surgical teardown: pop only the override we installed so we don't
    # clobber module/session-scoped overrides from sibling tests, and
    # reset the tenant registry to None (tests/api/ has no autouse
    # fixture that does this — tests/unit/conftest.py does).
    set_agent_registry(_StubRegistry())
    set_current_tenant("contoso")
    monkeypatch.setattr("app.endpoints.meta.get_tenant_llm_service", lambda: _StubTenantLLMService())
    from framework.llm.provider_model_access import ProviderModelAccess

    async def allow_provider_access(*, model_ids, **_kwargs):
        return {model_id: ProviderModelAccess(accessible=True) for model_id in model_ids}

    monkeypatch.setattr("framework.llm.provider_model_access.resolve_provider_model_access", allow_provider_access)
    monkeypatch.setattr("app.endpoints.agents.list_agent_catalog", AsyncMock(return_value=[]))
    app.dependency_overrides[get_current_user] = lambda: authenticated_principal_fixture(
        user_id=canonical_test_user_id("auth0|test"),
        email="test@example.com",
        tenant_name="contoso",
    )
    try:
        yield AsyncClient(transport=ASGITransport(app=app), base_url="http://test")
    finally:
        app.dependency_overrides.pop(get_current_user, None)
        set_current_tenant(None)
        set_agent_registry(None)


@pytest.mark.asyncio
async def test_agents_list_mounted_under_api_v1(client_with_stub_registry):
    async with client_with_stub_registry as client:
        r = await client.get("/api/v1/agents")
        assert r.status_code == 200
        assert r.json() == []


@pytest.mark.asyncio
async def test_models_mounted_under_api_v1(client_with_stub_registry):
    async with client_with_stub_registry as client:
        r = await client.get("/api/v1/models")
        assert r.status_code == 200
        # Model registry is populated via settings; list shape is stable
        # even if the actual entries vary across environments.
        assert isinstance(r.json(), list)


@pytest.mark.asyncio
async def test_models_annotates_provider_access_without_removing_models(
    client_with_stub_registry,
    monkeypatch,
):
    from framework.llm.provider_model_access import ProviderModelAccess

    monkeypatch.setattr(
        _StubTenantLLMService,
        "policy",
        TenantModelPolicy(
            "platform",
            SUPPORTED_PROVIDER_IDS,
            frozenset(),
            enabled_models=frozenset(
                {
                    "openai/gpt-5.4-mini",
                    "openrouter/poolside/laguna-s-2.1",
                    "xai/grok-4.3",
                }
            ),
        ),
    )
    resolve_access = AsyncMock(
        return_value={
            "openai/gpt-5.4-mini": ProviderModelAccess(accessible=True),
            "xai/grok-4.3": ProviderModelAccess(accessible=False, reason="credential rejected"),
        }
    )
    monkeypatch.setattr("framework.llm.provider_model_access.resolve_provider_model_access", resolve_access)

    async with client_with_stub_registry as client:
        response = await client.get("/api/v1/models")

    assert response.status_code == 200
    models = {model["id"]: model for model in response.json()}
    assert set(models) == {
        "openai/gpt-5.4-mini",
        "openrouter/poolside/laguna-s-2.1",
        "xai/grok-4.3",
    }
    assert models["openai/gpt-5.4-mini"]["providerAccessible"] is True
    assert models["openrouter/poolside/laguna-s-2.1"]["providerAccessible"] is None
    assert models["xai/grok-4.3"]["providerAccessible"] is False
    assert models["xai/grok-4.3"]["providerAccessReason"] == "credential rejected"
    assert models["openai/gpt-5.4-mini"]["available"] is True
    assert models["openrouter/poolside/laguna-s-2.1"]["available"] is False
    assert models["openrouter/poolside/laguna-s-2.1"]["availabilityReason"]
    assert models["xai/grok-4.3"]["available"] is False
    resolve_access.assert_awaited_once()


@pytest.mark.asyncio
async def test_models_requires_exact_bedrock_profile_inventory_even_when_generic_access_is_positive(
    client_with_stub_registry,
    monkeypatch,
):
    from framework.llm.provider_model_access import ProviderModelAccess

    profile_id = "bedrock/us.anthropic.claude-sonnet-4-6"
    set_catalog_model_specs(
        overrides={},
        discovered={
            profile_id: ModelSpec(
                "Bedrock Claude Sonnet 4.6",
                1_000_000,
                "bedrock",
                supports_tools=True,
                released_at="2026-02-17",
                catalog_source="bedrock_inventory",
            )
        },
        available_model_ids={profile_id},
        snapshot_id="catalog:bedrock-profile",
    )
    monkeypatch.setattr(
        _StubTenantLLMService,
        "policy",
        TenantModelPolicy(
            "platform",
            SUPPORTED_PROVIDER_IDS,
            frozenset(),
            enabled_models=frozenset({profile_id}),
        ),
    )
    monkeypatch.setattr(
        _StubTenantLLMService,
        "get_bedrock_accessible_model_ids",
        AsyncMock(return_value=frozenset()),
        raising=False,
    )
    monkeypatch.setattr(
        "framework.llm.provider_model_access.resolve_provider_model_access",
        AsyncMock(return_value={profile_id: ProviderModelAccess(accessible=True)}),
    )

    async with client_with_stub_registry as client:
        response = await client.get("/api/v1/models")

    assert response.status_code == 200
    model = response.json()[0]
    assert model["id"] == profile_id
    assert model["available"] is False
    assert model["providerAccessible"] is False
    assert "exact inference target" in model["providerAccessReason"]


@pytest.mark.asyncio
async def test_bedrock_probe_timeout_returns_retryable_error_then_recovers(
    client_with_stub_registry,
    monkeypatch,
):
    from framework.services.bedrock_llm import BedrockModelDiscoveryError

    profile_id = "bedrock/us.anthropic.claude-sonnet-4-6"
    set_catalog_model_specs(
        overrides={},
        discovered={
            profile_id: ModelSpec(
                "Bedrock Claude Sonnet 4.6",
                1_000_000,
                "bedrock",
                supports_tools=True,
                released_at="2026-02-17",
                catalog_source="bedrock_inventory",
            )
        },
        available_model_ids={profile_id},
        snapshot_id="catalog:bedrock-retry",
    )
    monkeypatch.setattr(
        _StubTenantLLMService,
        "policy",
        TenantModelPolicy(
            "platform",
            SUPPORTED_PROVIDER_IDS,
            frozenset(),
            enabled_models=frozenset({profile_id}),
        ),
    )
    monkeypatch.setattr(
        _StubTenantLLMService,
        "get_bedrock_accessible_model_ids",
        AsyncMock(
            side_effect=[BedrockModelDiscoveryError("Provider inventory timed out"), frozenset({profile_id})],
        ),
    )
    async with client_with_stub_registry as client:
        failed = await client.get("/api/v1/models")
        recovered = await client.get("/api/v1/models")
    assert failed.status_code == 503
    assert failed.headers["retry-after"] == "2"
    assert "temporarily unavailable" in failed.text
    assert recovered.status_code == 200
    assert recovered.json()[0]["id"] == profile_id
    assert recovered.json()[0]["providerAccessible"] is True


@pytest.mark.asyncio
async def test_fabrikam_extension_candidates_intersect_exact_bedrock_inventory(
    client_with_stub_registry,
    monkeypatch,
):
    from framework.llm.provider_model_access import ProviderModelAccess

    sonnet_id = "bedrock/us.anthropic.claude-sonnet-4-6"
    haiku_id = "bedrock/us.anthropic.claude-haiku-4-5-20251001-v1:0"
    nova_pro_id = "bedrock/us.amazon.nova-pro-v1:0"
    nova_lite_id = "bedrock/us.amazon.nova-lite-v1:0"
    embed_id = "bedrock/us.cohere.embed-v4:0"
    model_ids = {sonnet_id, haiku_id, nova_pro_id, nova_lite_id, embed_id}
    snapshot = extension_contribution_registry.snapshot()
    try:
        register_extension_platform_model_policy(
            "fabrikam-static-catalog-test",
            model_specs={
                model_id: ModelSpec(
                    name=model_id.rsplit("/", 1)[-1],
                    context_window=200_000,
                    provider="bedrock",
                    cost_per_1k_tokens={
                        "input": "0.001",
                        "output": "0.005",
                        "cached": "0.0001",
                        "cache_write": "0.00125",
                    },
                    max_tokens=64_000,
                    supports_tools=not model_id.endswith("embed-v4:0"),
                    released_at="2026-09-03",
                )
                for model_id in model_ids
            },
            platform_model_replacements={},
        )
        monkeypatch.setattr(
            _StubTenantLLMService,
            "policy",
            TenantModelPolicy("platform", SUPPORTED_PROVIDER_IDS, frozenset(), enabled_models=frozenset(model_ids)),
        )
        monkeypatch.setattr(
            _StubTenantLLMService,
            "get_bedrock_accessible_model_ids",
            AsyncMock(return_value=frozenset({sonnet_id, haiku_id})),
            raising=False,
        )
        monkeypatch.setattr(
            "framework.llm.provider_model_access.resolve_provider_model_access",
            AsyncMock(return_value={model_id: ProviderModelAccess(accessible=True) for model_id in model_ids}),
        )

        async with client_with_stub_registry as client:
            response = await client.get("/api/v1/models")

        assert response.status_code == 200
        assert model_ids <= set(get_supported_model_ids())
        models = {model["id"]: model for model in response.json()}
        assert set(models) == model_ids - {embed_id}
        assert {model_id for model_id, model in models.items() if model["available"]} == {sonnet_id, haiku_id}
        assert all(
            models[model_id]["providerAccessible"] is False
            and "exact inference target" in models[model_id]["providerAccessReason"]
            for model_id in {nova_pro_id, nova_lite_id}
        )
    finally:
        extension_contribution_registry.restore(snapshot)


@pytest.mark.asyncio
async def test_models_rejects_unknown_scope(client_with_stub_registry):
    async with client_with_stub_registry as client:
        response = await client.get("/api/v1/models", params={"scope": "catalogue"})

    assert response.status_code == 422


@pytest.mark.asyncio
async def test_models_reflects_external_availability_write_without_policy_cache_delay(
    client_with_stub_registry,
    monkeypatch,
):
    use_platform_provider_keys(monkeypatch, "OPENAI_API_KEY", "XAI_API_KEY")
    service = TenantLLMService()
    service._load_model_policy_inputs = AsyncMock(
        side_effect=[
            (
                _TenantModelPolicyState(
                    mode="platform",
                    disabled_providers=frozenset(),
                    enabled_models=frozenset({"openai/gpt-5.4-mini"}),
                    disabled_models=frozenset(),
                    enabled_embedding_models=frozenset(),
                ),
                [],
                helper_assignments(None),
                None,
                None,
                None,
            ),
            (
                _TenantModelPolicyState(
                    mode="platform",
                    disabled_providers=frozenset(),
                    enabled_models=frozenset({"xai/grok-4.3"}),
                    disabled_models=frozenset(),
                    enabled_embedding_models=frozenset(),
                ),
                [],
                helper_assignments(None),
                None,
                None,
                None,
            ),
        ]
    )
    monkeypatch.setattr("app.endpoints.meta.get_tenant_llm_service", lambda: service)

    async with client_with_stub_registry as client:
        before_write = await client.get("/api/v1/models")
        after_write = await client.get("/api/v1/models")

    assert before_write.status_code == 200
    assert [item["id"] for item in before_write.json()] == ["openai/gpt-5.4-mini"]
    assert after_write.status_code == 200
    assert [item["id"] for item in after_write.json()] == ["xai/grok-4.3"]
    assert service._load_model_policy_inputs.await_count == 2


@pytest.mark.asyncio
async def test_models_equals_tenant_enabled_catalog_subset(client_with_stub_registry, monkeypatch):
    monkeypatch.setattr(
        _StubTenantLLMService,
        "policy",
        TenantModelPolicy(
            "platform",
            SUPPORTED_PROVIDER_IDS,
            frozenset(),
            enabled_models=frozenset(
                {
                    "openai/gpt-5.4-mini",
                    "xai/grok-4.3",
                }
            ),
            disabled_providers=frozenset({"xai"}),
        ),
    )

    async with client_with_stub_registry as client:
        response = await client.get("/api/v1/models")

    assert response.status_code == 200
    body = response.json()
    assert [item["id"] for item in body] == ["openai/gpt-5.4-mini"]
    # An unpublished bucket is stated as null rather than dropped: absence
    # cannot be told apart from a client reading an older response shape.
    assert body[0]["costPer1kTokens"]["cache_write"] is None
    assert body[0]["assignedHelpers"] == [
        "autocomplete",
        "conversation_title",
        "conversation_topics",
        "follow_up_suggestions",
        "welcome_intro",
    ]


@pytest.mark.asyncio
async def test_models_intersects_tenant_approval_with_byo_allowance(client_with_stub_registry, monkeypatch):
    monkeypatch.setattr(
        _StubTenantLLMService,
        "policy",
        TenantModelPolicy(
            "byo",
            frozenset({"openai"}),
            frozenset({"openai/gpt-5.4", "openai/gpt-5.4-mini"}),
            enabled_models=frozenset({"openai/gpt-5.4-mini"}),
        ),
    )

    async with client_with_stub_registry as client:
        response = await client.get("/api/v1/models")

    assert response.status_code == 200
    assert [item["id"] for item in response.json()] == ["openai/gpt-5.4-mini"]


@pytest.mark.asyncio
async def test_models_keeps_new_catalog_models_off_until_tenant_enables_them(
    client_with_stub_registry,
    monkeypatch,
):
    model_id = "openrouter/example/future-model"
    set_catalog_model_specs(
        overrides={},
        discovered={
            model_id: ModelSpec(
                "Future Model",
                128000,
                "openrouter",
                supports_tools=True,
                supported_sampling_params=frozenset(),
                released_at="2026-07-04",
                catalog_source="openrouter",
            )
        },
        snapshot_id="catalog:test",
    )
    monkeypatch.setattr(
        _StubTenantLLMService,
        "policy",
        TenantModelPolicy("platform", SUPPORTED_PROVIDER_IDS, frozenset()),
    )
    async with client_with_stub_registry as client:
        disabled_response = await client.get("/api/v1/models")
        monkeypatch.setattr(
            _StubTenantLLMService,
            "policy",
            TenantModelPolicy(
                "platform",
                SUPPORTED_PROVIDER_IDS,
                frozenset(),
                enabled_models=frozenset({model_id}),
            ),
        )
        enabled_response = await client.get("/api/v1/models")

    assert disabled_response.status_code == 200
    assert not any(item["id"] == model_id for item in disabled_response.json())
    assert enabled_response.status_code == 200
    assert [item["id"] for item in enabled_response.json()] == [model_id]


@pytest.mark.asyncio
async def test_models_applies_runtime_scoped_availability(client_with_stub_registry, monkeypatch):
    monkeypatch.setattr(
        _StubTenantLLMService,
        "policy",
        TenantModelPolicy("platform", SUPPORTED_PROVIDER_IDS, frozenset()),
    )
    app.dependency_overrides[get_current_user] = lambda: authenticated_principal_fixture(
        user_id=canonical_test_user_id("runtime|scoped-user"),
        email="scoped-user@example.com",
        tenant_name="contoso",
        runtime_provider="teams",
        runtime_scope_path=[
            {"provider": "teams", "scopeType": "team", "scopeId": "engineering"},
            {"provider": "teams", "scopeType": "user", "scopeId": "avery"},
        ],
        runtime_effective_config={
            "modelAccess": {
                "disabledProviders": ["xai"],
                "disabledModels": ["openai/gpt-5.4"],
            },
        },
    )

    async with client_with_stub_registry as client:
        response = await client.get("/api/v1/models")

    assert response.status_code == 200
    body = response.json()
    assert not any(item["provider"] == "xai" for item in body)
    assert not any(item["id"] == "openai/gpt-5.4" for item in body)


@pytest.mark.asyncio
async def test_models_excludes_tenant_allowed_bedrock_models_outside_registry(client_with_stub_registry, monkeypatch):
    monkeypatch.setattr(
        _StubTenantLLMService,
        "policy",
        TenantModelPolicy(
            "byo",
            frozenset({"bedrock"}),
            frozenset({"bedrock/amazon.nova-pro-v1:0"}),
        ),
    )

    async with client_with_stub_registry as client:
        response = await client.get("/api/v1/models")

    assert response.status_code == 200
    assert not any(item["id"] == "bedrock/amazon.nova-pro-v1:0" for item in response.json())


@pytest.mark.asyncio
async def test_models_exposes_default_openrouter_model(client_with_stub_registry):
    async with client_with_stub_registry as client:
        response = await client.get("/api/v1/models")

    assert response.status_code == 200
    models = response.json()
    assert any(item["id"] == "openrouter/meta-llama/llama-3.3-70b-instruct" for item in models)
    laguna = next(item for item in models if item["id"] == "openrouter/poolside/laguna-s-2.1")
    assert laguna["provider"] == "openrouter"
    assert not any(item["id"] == "openai/chat-latest" for item in models)
    for model in models:
        supported_efforts = model["supportedReasoningEfforts"]
        default_effort = model["defaultReasoningEffort"]
        if supported_efforts is None:
            assert default_effort is None
        else:
            # A picker without a provider-declared default is legitimate —
            # effort_support="all" routes publish the full enum and no default.
            # What must never happen is a default outside the published picker.
            assert default_effort is None or default_effort in supported_efforts, model["id"]


@pytest.mark.asyncio
async def test_models_catalog_scope_returns_full_agentflow_catalog(client_with_stub_registry, monkeypatch):
    monkeypatch.setattr(
        _StubTenantLLMService,
        "policy",
        TenantModelPolicy(
            "platform",
            SUPPORTED_PROVIDER_IDS,
            frozenset(),
            enabled_models=frozenset({"openai/gpt-5.4-mini"}),
        ),
    )

    async with client_with_stub_registry as client:
        tenant_response = await client.get("/api/v1/models")
        catalog_response = await client.get("/api/v1/models", params={"scope": "catalog"})

    assert tenant_response.status_code == 200
    assert [item["id"] for item in tenant_response.json()] == ["openai/gpt-5.4-mini"]

    assert catalog_response.status_code == 200
    catalog_ids = [item["id"] for item in catalog_response.json()]
    assert "openai/gpt-5.4-mini" in catalog_ids
    assert "openrouter/meta-llama/llama-3.3-70b-instruct" in catalog_ids
    assert len(catalog_ids) > len(tenant_response.json())


@pytest.mark.asyncio
async def test_models_catalog_scope_keeps_static_candidates_when_dynamic_source_omits_them(client_with_stub_registry):
    model_id = "anthropic/claude-sonnet-4-20250514"
    set_catalog_model_specs(
        overrides={},
        discovered={},
        available_model_ids=set(get_supported_model_ids()) - {model_id},
        snapshot_id="catalog:test",
    )
    async with client_with_stub_registry as client:
        response = await client.get("/api/v1/models", params={"scope": "catalog"})

    assert response.status_code == 200
    assert any(model["id"] == model_id for model in response.json())


@pytest.mark.asyncio
async def test_root_probe_stays_unversioned(monkeypatch: pytest.MonkeyPatch):
    """The root mount remains available outside the versioned API with its contract intact."""
    monkeypatch.setenv("AGENTFLOW_ENABLE_PUBLIC_DOCS", "false")
    public_docs_enabled.cache_clear()
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.get("/")
    finally:
        public_docs_enabled.cache_clear()

    assert response.status_code == 200
    assert response.json() == {
        "status": "ok",
        "message": "AgentFlow API is running",
        "version": "1.0.0",
        "docs_url": None,
        "redoc_url": None,
    }
