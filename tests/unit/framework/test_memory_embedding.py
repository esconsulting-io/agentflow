from __future__ import annotations

from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from framework.memory import embedding

pytestmark = pytest.mark.unit


def test_memory_embedder_stays_on_the_pinned_default_model(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(embedding, "_embedder", None)

    embedder = embedding.get_memory_embedder()

    assert embedder.model == embedding.DEFAULT_EMBEDDING_MODEL
    assert embedder.resolve_tenant_model_policy is False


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
    monkeypatch.setattr(litellm_service, "_code_catalog_rate_card", lookup)
    monkeypatch.setattr(litellm_service.config_settings, "AGENTFLOW_CONTROL_DATABASE_URL", "postgresql://test")
    monkeypatch.setattr(litellm_service.config_settings, "AGENTFLOW_INSTALLATION_ID", "memory-installation")
    monkeypatch.setattr(litellm_service, "arm_provider_dispatch_accounting", dispatch)
    monkeypatch.setattr(litellm_service, "check_and_reserve_tenant_capacity", reserve)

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
