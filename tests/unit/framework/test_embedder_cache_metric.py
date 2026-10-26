"""Unit tests for the LiteLLM embedder's per-query LRU cache metric.

Each call to ``embed_query`` should increment ``embedder.query_cache`` with
an ``outcome:hit`` or ``outcome:miss`` tag so we can graph the hit rate in
DataDog and verify the in-memory LRU is earning its keep.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from framework.knowledge.embedders.litellm_embedder import LiteLLMEmbedder

pytestmark = pytest.mark.unit


@pytest.fixture()
def _mock_metrics_client():
    """Patch MetricsClient.get() to return a MagicMock whose ``increment``
    we can inspect after the call.
    """
    client = MagicMock()
    with patch("framework.observability.metrics.MetricsClient.get", return_value=client):
        yield client


@pytest.fixture()
def _mock_budget():
    with patch(
        "framework.knowledge.embedders.litellm_embedder.check_and_reserve_tenant_capacity",
        new=MagicMock(return_value=None),
    ) as m:
        # check_and_reserve_tenant_capacity is async — wrap the return to be awaitable.
        async def _noop(_tenant_id):
            return None

        m.side_effect = _noop
        yield m


def _build_embedder() -> LiteLLMEmbedder:
    return LiteLLMEmbedder(model="openai/text-embedding-3-small")


@pytest.mark.asyncio
async def test_embed_query_cache_miss_emits_miss_metric(admitted_budget_context, _mock_metrics_client, _mock_budget):
    embedder = _build_embedder()

    async def _fake_aembedding(**_kwargs):
        return MagicMock(data=[{"embedding": [0.1, 0.2, 0.3]}])

    async def _noop_resolve(_tenant, _model):
        return None

    with (
        patch(
            "framework.knowledge.embedders.litellm_embedder.litellm.aembedding",
            side_effect=_fake_aembedding,
        ),
        patch(
            "framework.services.tenant_llm_service.resolve_tenant_api_key",
            side_effect=_noop_resolve,
        ),
        patch(
            "framework.knowledge.embedders.litellm_embedder.record_raw_embedding_usage",
            new=AsyncMock(return_value=True),
        ),
    ):
        result = await embedder.embed_query("first call")

    assert result == [0.1, 0.2, 0.3]

    # Exactly one increment with outcome:miss (first call is a cold miss).
    miss_calls = [
        call
        for call in _mock_metrics_client.increment.call_args_list
        if call.args and call.args[0] == "embedder.query_cache"
    ]
    assert len(miss_calls) == 1
    tags = miss_calls[0].kwargs.get("tags", [])
    assert "outcome:miss" in tags
    assert "model:openai/text-embedding-3-small" in tags


@pytest.mark.asyncio
async def test_embed_query_cache_hit_emits_hit_metric(_mock_metrics_client, _mock_budget):
    embedder = _build_embedder()
    embedder._query_cache[(embedder.model, "warm query")] = [0.5, 0.6, 0.7]

    # Guard: aembedding should NOT be called on a cache hit.
    async def _should_not_be_called(**_kwargs):
        raise AssertionError("aembedding should not be invoked on cache hit")

    with patch(
        "framework.knowledge.embedders.litellm_embedder.litellm.aembedding",
        side_effect=_should_not_be_called,
    ):
        result = await embedder.embed_query("warm query")

    assert result == [0.5, 0.6, 0.7]

    hit_calls = [
        call
        for call in _mock_metrics_client.increment.call_args_list
        if call.args and call.args[0] == "embedder.query_cache"
    ]
    assert len(hit_calls) == 1
    tags = hit_calls[0].kwargs.get("tags", [])
    assert "outcome:hit" in tags
    assert "model:openai/text-embedding-3-small" in tags


@pytest.mark.asyncio
async def test_embed_query_empty_input_skips_cache_metric(_mock_metrics_client, _mock_budget):
    """Empty/whitespace-only queries short-circuit before the cache path —
    no metric should fire on pure no-op calls.
    """
    embedder = _build_embedder()
    result = await embedder.embed_query("   ")
    assert result == []

    cache_calls = [
        call
        for call in _mock_metrics_client.increment.call_args_list
        if call.args and call.args[0] == "embedder.query_cache"
    ]
    assert cache_calls == []


@pytest.mark.asyncio
async def test_emit_cache_metric_swallows_metrics_client_errors(_mock_budget):
    """A broken MetricsClient must not break embedding calls — the emit
    helper swallows every narrow exception path.
    """
    embedder = _build_embedder()
    with patch(
        "framework.observability.metrics.MetricsClient.get",
        side_effect=RuntimeError("datadog down"),
    ):
        # Direct call; must not raise.
        embedder._emit_cache_metric(hit=False)
        embedder._emit_cache_metric(hit=True)
