from __future__ import annotations

from math import sqrt
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from agentflow_core.config.settings import DEFAULT_EMBEDDING_MODEL
from agentflow_core.llm.billing.errors import ModelPricingMissingError
from agentflow_core.llm.tenant_model_policy import TenantModelPolicy
from agentflow_core.memory import embedding
from agentflow_core.tenant_models.model_settings import SUPPORTED_PROVIDER_IDS


async def test_memory_vectors_use_tenant_model_and_preserve_cosine_in_existing_storage(monkeypatch):
    from agentflow_core.tenant_models import tenant_llm_service

    titan = "bedrock/amazon.titan-embed-text-v2:0"
    policy = TenantModelPolicy(
        mode="platform",
        configured_providers=SUPPORTED_PROVIDER_IDS,
        allowed_models=frozenset(),
        enabled_embedding_models=frozenset({titan}),
    )
    service = tenant_llm_service.TenantLLMService()
    monkeypatch.setattr(service, "get_model_policy", AsyncMock(return_value=policy))
    monkeypatch.setattr(service, "_require_provider_model_entitlement", AsyncMock())
    monkeypatch.setattr(tenant_llm_service, "get_tenant_llm_service", lambda: service)
    monkeypatch.setattr(embedding, "get_current_tenant", lambda: "bedrock-tenant", raising=False)
    native = [[3.0, 4.0] + [0.0] * 1022, [4.0, 3.0] + [0.0] * 1022]
    documents = AsyncMock(return_value=native)
    query = AsyncMock(return_value=native[0])
    monkeypatch.setattr(embedding.LiteLLMEmbedder, "embed_documents", documents)
    monkeypatch.setattr(embedding.LiteLLMEmbedder, "embed_query", query)

    model = await embedding.resolve_memory_embedding_model()
    vectors = await embedding.embed_memory_contents(["first", "second"], model=model)
    query_vector = await embedding.embed_memory_query("first", model=model)

    assert model == titan
    assert vectors == [vector + [0.0] * 512 for vector in native]
    assert query_vector == vectors[0]
    cosine = sum(a * b for a, b in zip(*vectors, strict=True)) / sqrt(
        sum(a * a for a in vectors[0]) * sum(b * b for b in vectors[1])
    )
    assert cosine == pytest.approx(0.96)
    service.get_model_policy.assert_awaited_once_with("bedrock-tenant")
    documents.assert_awaited_once_with(["first", "second"])


@pytest.mark.parametrize("dimension", [1023, 1025, 1536])
async def test_memory_rejects_malformed_provider_vectors_before_padding(monkeypatch, dimension):
    monkeypatch.setattr(embedding.LiteLLMEmbedder, "embed_documents", AsyncMock(return_value=[[0.0] * dimension]))
    with pytest.raises(RuntimeError, match=f"dimension {dimension}, expected 1024"):
        await embedding.embed_memory_contents(["fact"], model="bedrock/amazon.titan-embed-text-v2:0")


async def test_existing_openai_vectors_remain_unchanged(monkeypatch):
    native = [1.0] + [0.0] * 1535
    monkeypatch.setattr(embedding.LiteLLMEmbedder, "embed_documents", AsyncMock(return_value=[native]))
    assert await embedding.embed_memory_contents(["fact"], model="openai/text-embedding-3-small") == [native]


@pytest.mark.parametrize("embedding_priced", [True, False])
async def test_memory_preflight_uses_materialized_embedding_card_without_paid_dispatch(
    monkeypatch, embedding_priced, recorded_admission
):
    from agentflow_core.llm.billing.code_pricing import code_catalog_rate_card

    card = (
        code_catalog_rate_card(model=DEFAULT_EMBEDDING_MODEL, provider="openai", operation="embedding")
        if embedding_priced
        # A chat-only card: the memory embedding model has no price on it.
        else code_catalog_rate_card(model="openai/gpt-5.4-mini", provider="openai")
    )
    credentials = SimpleNamespace(params={}, billing_scope_id="memory-scope", credential_version_id="memory-key")
    resolve = AsyncMock(return_value=credentials)
    lookup = MagicMock(return_value=card)
    dispatch = AsyncMock()
    monkeypatch.setattr(embedding, "resolve_tenant_litellm_credentials", resolve)
    monkeypatch.setattr(
        embedding,
        "resolve_memory_embedding_model",
        AsyncMock(return_value=DEFAULT_EMBEDDING_MODEL),
        raising=False,
    )
    monkeypatch.setattr("agentflow_core.llm.billing.provider_charge_plan.code_catalog_rate_card", lookup)
    monkeypatch.setattr("agentflow_core.llm.billing.dispatch_admission.arm_provider_dispatch_accounting", dispatch)
    # A tenant RPM limit is on, so an admission would reserve a slot in the recorded counter Redis.
    monkeypatch.setattr("agentflow_core.config.settings.LLM_RATE_LIMIT_RPM_PER_TENANT", 1_000_000)

    if embedding_priced:
        await embedding.validate_memory_embedding_pricing("memory-tenant")
    else:
        with pytest.raises(ModelPricingMissingError, match="text-embedding-3-small"):
            await embedding.validate_memory_embedding_pricing("memory-tenant")

    resolve.assert_awaited_once_with("memory-tenant", "openai/text-embedding-3-small")
    assert lookup.call_args.kwargs["operation"] == "embedding"
    assert lookup.call_args.kwargs["provider"] == "openai"
    dispatch.assert_not_awaited()
    assert recorded_admission.reservations == []


async def test_repeated_facts_are_embedded_once_without_changing_vector_order_or_aliasing(monkeypatch):
    first = [1.0] + [0.0] * 1535
    second = [0.0, 1.0] + [0.0] * 1534
    documents = AsyncMock(return_value=[first, second])
    monkeypatch.setattr(embedding.LiteLLMEmbedder, "embed_documents", documents)
    vectors = await embedding.embed_memory_contents(
        ["same fact", "different fact", "same fact"], model="openai/text-embedding-3-small"
    )
    documents.assert_awaited_once_with(["same fact", "different fact"])
    assert vectors == [first, second, first]
    vectors[0][0] = 0.5
    assert vectors[2][0] == 1.0
