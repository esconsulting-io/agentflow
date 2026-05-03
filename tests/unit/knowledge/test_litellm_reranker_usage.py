from types import SimpleNamespace
from unittest.mock import AsyncMock

import litellm
import pytest

from framework.knowledge.rerankers import litellm_reranker as reranker_module
from framework.knowledge.rerankers.litellm_reranker import LiteLLMReranker

pytestmark = pytest.mark.unit


@pytest.mark.asyncio
async def test_rerank_usage_charges_query_priced_models_per_search_unit(monkeypatch):
    monkeypatch.setitem(
        litellm.model_cost,
        "rerank-query-priced",
        {
            "input_cost_per_token": 0.0,
            "input_cost_per_query": 0.002,
            "mode": "rerank",
        },
    )
    record_tenant_spend = AsyncMock()
    record_user_spend = AsyncMock()
    record_usage = AsyncMock()
    monkeypatch.setattr(reranker_module, "record_tenant_spend", record_tenant_spend)
    monkeypatch.setattr(reranker_module, "record_user_spend", record_user_spend)
    monkeypatch.setattr(reranker_module, "record_llm_usage_event", record_usage)
    monkeypatch.setattr(reranker_module, "resolve_usage_user_id", lambda: "user-a")

    response = SimpleNamespace(usage={"prompt_tokens": 500, "search_units": 2})
    reranker = LiteLLMReranker(model="rerank-query-priced")

    await reranker._record_rerank_usage(
        tenant_id="tenant-a",
        resolved_model="rerank-query-priced",
        response=response,
        document_count=8,
        duration_ms=12,
        success=True,
    )

    record_tenant_spend.assert_awaited_once_with("tenant-a", 0.004)
    record_user_spend.assert_awaited_once_with("tenant-a", "user-a", 0.004)
    assert record_usage.await_args.kwargs["input_cost_usd"] == 0.004
    assert record_usage.await_args.kwargs["metadata"]["pricing_basis"] == "query"
    assert record_usage.await_args.kwargs["metadata"]["search_units"] == 2


@pytest.mark.asyncio
async def test_rerank_usage_charges_token_priced_models_by_input_tokens(monkeypatch):
    monkeypatch.setitem(
        litellm.model_cost,
        "rerank-token-priced",
        {
            "input_cost_per_token": 0.000001,
            "input_cost_per_query": 0.002,
            "mode": "rerank",
        },
    )
    record_tenant_spend = AsyncMock()
    record_user_spend = AsyncMock()
    record_usage = AsyncMock()
    monkeypatch.setattr(reranker_module, "record_tenant_spend", record_tenant_spend)
    monkeypatch.setattr(reranker_module, "record_user_spend", record_user_spend)
    monkeypatch.setattr(reranker_module, "record_llm_usage_event", record_usage)
    monkeypatch.setattr(reranker_module, "resolve_usage_user_id", lambda: "user-a")

    response = SimpleNamespace(usage={"prompt_tokens": 500, "search_units": 2})
    reranker = LiteLLMReranker(model="rerank-token-priced")

    await reranker._record_rerank_usage(
        tenant_id="tenant-a",
        resolved_model="rerank-token-priced",
        response=response,
        document_count=8,
        duration_ms=12,
        success=True,
    )

    record_tenant_spend.assert_awaited_once_with("tenant-a", 0.0005)
    record_user_spend.assert_awaited_once_with("tenant-a", "user-a", 0.0005)
    assert record_usage.await_args.kwargs["metadata"]["pricing_basis"] == "token"
