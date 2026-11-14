from __future__ import annotations

from dataclasses import replace
from math import sqrt
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

import config.settings as config_settings
from config.settings import DEFAULT_EMBEDDING_MODEL
from framework.memory import embedding
from framework.services.tenant_llm_service import SUPPORTED_PROVIDER_IDS

pytestmark = pytest.mark.unit


@pytest.mark.asyncio
async def test_memory_vectors_use_tenant_model_and_preserve_cosine_in_existing_storage(monkeypatch):
    from framework.services import tenant_llm_service

    titan = "bedrock/amazon.titan-embed-text-v2:0"
    policy = tenant_llm_service.TenantModelPolicy(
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


@pytest.mark.asyncio
@pytest.mark.parametrize("dimension", [1023, 1025, 1536])
async def test_memory_rejects_malformed_provider_vectors_before_padding(monkeypatch, dimension):
    monkeypatch.setattr(embedding.LiteLLMEmbedder, "embed_documents", AsyncMock(return_value=[[0.0] * dimension]))
    with pytest.raises(RuntimeError, match=f"dimension {dimension}, expected 1024"):
        await embedding.embed_memory_contents(["fact"], model="bedrock/amazon.titan-embed-text-v2:0")


@pytest.mark.asyncio
async def test_existing_openai_vectors_remain_unchanged(monkeypatch):
    native = [1.0] + [0.0] * 1535
    monkeypatch.setattr(embedding.LiteLLMEmbedder, "embed_documents", AsyncMock(return_value=[native]))
    assert await embedding.embed_memory_contents(["fact"], model="openai/text-embedding-3-small") == [native]


@pytest.mark.asyncio
@pytest.mark.parametrize("embedding_priced", [True, False])
async def test_memory_preflight_uses_materialized_embedding_card_without_paid_dispatch(monkeypatch, embedding_priced):
    from framework.llm import litellm_service, model_catalog

    snapshot = model_catalog.CatalogSnapshot(
        snapshot_id="memory-pricing-test",
        fetched_at="2026-09-07T00:00:00+00:00",
        facts={},
        provenance={},
        available_model_ids=frozenset({"openai/gpt-5.4-mini"}),
    )
    cards = model_catalog._provider_rate_cards_for_snapshot(snapshot, overrides={})
    card = next(card for card in cards if card.provider == "openai")
    if not embedding_priced:
        # Reproduce the deployed card: chat priced, memory embedding absent.
        card = replace(card, entries=tuple(entry for entry in card.entries if entry.operation != "embedding"))
    credentials = SimpleNamespace(params={}, billing_scope_id="memory-scope", credential_version_id="memory-key")
    resolve = AsyncMock(return_value=credentials)
    lookup = MagicMock(return_value=card)
    dispatch = AsyncMock()
    reserve = AsyncMock()
    monkeypatch.setattr(embedding, "resolve_tenant_litellm_credentials", resolve)
    monkeypatch.setattr(
        embedding,
        "resolve_memory_embedding_model",
        AsyncMock(return_value=DEFAULT_EMBEDDING_MODEL),
        raising=False,
    )
    monkeypatch.setattr(litellm_service, "_code_catalog_rate_card", lookup)
    monkeypatch.setattr(config_settings, "AGENTFLOW_CONTROL_DATABASE_URL", "postgresql://test")
    monkeypatch.setattr(litellm_service, "arm_provider_dispatch_accounting", dispatch)
    monkeypatch.setattr(litellm_service, "admit_llm_request", reserve)

    if embedding_priced:
        await embedding.validate_memory_embedding_pricing("memory-tenant")
    else:
        with pytest.raises(litellm_service.ModelPricingMissingError, match="text-embedding-3-small"):
            await embedding.validate_memory_embedding_pricing("memory-tenant")

    resolve.assert_awaited_once_with("memory-tenant", "openai/text-embedding-3-small")
    assert lookup.call_args.kwargs["operation"] == "embedding"
    assert lookup.call_args.kwargs["provider"] == "openai"
    dispatch.assert_not_awaited()
    reserve.assert_not_awaited()
