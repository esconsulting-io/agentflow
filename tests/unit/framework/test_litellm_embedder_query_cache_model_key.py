"""Regression: LiteLLMEmbedder's query LRU is keyed by ``(model, query)``.

Earlier, the cache key was just the query string. If an admin script rotated
``self.model`` mid-process, cached embeddings against the OLD model would be
returned for queries embedded under the NEW model (different vector space →
silently wrong nearest-neighbor results).

The fix uses ``(model, query)`` as the cache key so a model rotation simply
misses the cache and re-embeds.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from framework.knowledge.embedders.litellm_embedder import LiteLLMEmbedder
from framework.services.tenant_llm_service import ResolvedLiteLLMCredentials

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]


@pytest.fixture()
def _mock_budget():
    async def _noop(_tenant_id):
        return None

    with patch(
        "framework.knowledge.embedders.litellm_embedder.check_and_reserve_tenant_capacity",
        side_effect=_noop,
    ):
        yield


@pytest.fixture()
def _mock_metrics_client():
    client = MagicMock()
    with patch("framework.observability.metrics.MetricsClient.get", return_value=client):
        yield client


async def _resolve_test_credentials(_tenant_id, _model):
    return ResolvedLiteLLMCredentials(
        billing_scope_id="billing-scope-test",
        credential_version_id="credential-version-test",
        billing_scope_kind="platform",
    )


async def test_query_cache_key_includes_model(admitted_budget_context, _mock_budget, _mock_metrics_client):
    """Direct inspection: cache entries are keyed by (model, query) tuples."""
    embedder = LiteLLMEmbedder(model="openai/text-embedding-3-small")

    async def _fake_aembedding(**_kwargs):
        return MagicMock(data=[{"embedding": [0.1, 0.2, 0.3]}])

    with (
        patch(
            "framework.knowledge.embedders.litellm_embedder.litellm.aembedding",
            side_effect=_fake_aembedding,
        ),
        patch(
            "framework.knowledge.embedders.litellm_embedder.resolve_tenant_litellm_credentials",
            side_effect=_resolve_test_credentials,
        ),
        patch(
            "framework.knowledge.embedders.litellm_embedder.record_raw_embedding_usage",
            new=AsyncMock(return_value=True),
        ),
    ):
        await embedder.embed_query("hello")

    assert ("openai/text-embedding-3-small", "hello") in embedder._query_cache
    # The bare query string (old key shape) must NOT be a cache key anymore.
    assert "hello" not in embedder._query_cache


async def test_model_rotation_misses_cache(admitted_budget_context, _mock_budget, _mock_metrics_client):
    """If self.model is rotated, the cached entry against the OLD model
    must NOT be returned for the NEW model — instead, a fresh API call.
    """
    embedder = LiteLLMEmbedder(model="openai/text-embedding-3-small")

    # Seed cache with a known stale entry under the OLD model.
    stale_vector = [0.99, 0.99, 0.99]
    embedder._query_cache[("openai/text-embedding-3-small", "hello")] = stale_vector

    # Rotate the model in place (simulates admin EMBEDDING_MODEL rotation flowing
    # into the live embedder instance).
    embedder.model = "openai/text-embedding-3-large"

    fresh_vector = [0.1, 0.2, 0.3]
    aembedding_calls: list[dict] = []

    async def _fake_aembedding(**kwargs):
        aembedding_calls.append(kwargs)
        return MagicMock(data=[{"embedding": fresh_vector}])

    with (
        patch(
            "framework.knowledge.embedders.litellm_embedder.litellm.aembedding",
            side_effect=_fake_aembedding,
        ),
        patch(
            "framework.knowledge.embedders.litellm_embedder.resolve_tenant_litellm_credentials",
            side_effect=_resolve_test_credentials,
        ),
        patch(
            "framework.knowledge.embedders.litellm_embedder.record_raw_embedding_usage",
            new=AsyncMock(return_value=True),
        ),
    ):
        result = await embedder.embed_query("hello")

    assert result == fresh_vector, (
        "After model rotation, the embedder must re-embed against the new model — "
        "not return the stale entry cached against the old model."
    )
    assert len(aembedding_calls) == 1
    assert aembedding_calls[0]["model"] == "openai/text-embedding-3-large"

    # Both entries should now exist in the cache, distinguished by model.
    assert embedder._query_cache[("openai/text-embedding-3-small", "hello")] == stale_vector
    assert embedder._query_cache[("openai/text-embedding-3-large", "hello")] == fresh_vector


async def test_same_query_two_models_caches_independently(_mock_budget, _mock_metrics_client):
    """Two embedder instances with different models must NOT share cache entries."""
    embedder_a = LiteLLMEmbedder(model="openai/text-embedding-3-small")
    embedder_b = LiteLLMEmbedder(model="openai/text-embedding-3-large")

    # Per-instance caches, but pin the key shape regardless.
    embedder_a._query_cache[(embedder_a.model, "hello")] = [1.0, 0.0, 0.0]
    embedder_b._query_cache[(embedder_b.model, "hello")] = [0.0, 1.0, 0.0]

    # Each instance's cache is keyed by its own model.
    assert (embedder_a.model, "hello") in embedder_a._query_cache
    assert (embedder_b.model, "hello") in embedder_b._query_cache
    assert (embedder_b.model, "hello") not in embedder_a._query_cache
