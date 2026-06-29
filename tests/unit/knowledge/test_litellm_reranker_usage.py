import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import litellm
import pytest

from framework.knowledge.rerankers import litellm_reranker as reranker_module
from framework.knowledge.rerankers.litellm_reranker import LiteLLMReranker

pytestmark = pytest.mark.unit


@pytest.fixture
def budget_reservations(monkeypatch):
    from framework.llm import litellm_service

    async def _budget_cap(_tenant_id: str) -> float:
        return 100.0

    async def _recorded_spend(_tenant_id: str, _user_id: str | None = None) -> float:
        return 0.0

    tenant_token = litellm_service._tenant_budget_reservations.set(())
    user_token = litellm_service._user_budget_reservations.set(())
    litellm_service._budget_reservation_balances.clear()
    litellm_service._budget_locks.clear()

    monkeypatch.setattr(litellm_service, "_get_budget_redis", lambda: None)
    monkeypatch.setattr(litellm_service, "_effective_budget_cap", _budget_cap)
    monkeypatch.setattr(litellm_service, "_recorded_monthly_usage_spend", _recorded_spend)
    monkeypatch.setattr(litellm_service, "_alert_inmemory_budget_fallback", lambda **_kwargs: None)
    monkeypatch.setattr(litellm_service, "LLM_RATE_LIMIT_RPM_PER_TENANT", 0)
    monkeypatch.setattr(litellm_service, "LLM_RATE_LIMIT_RPM_PER_USER", 0)

    try:
        yield litellm_service
    finally:
        litellm_service._budget_reservation_balances.clear()
        litellm_service._budget_locks.clear()
        litellm_service._user_budget_reservations.reset(user_token)
        litellm_service._tenant_budget_reservations.reset(tenant_token)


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
    settle_reservations = AsyncMock()
    record_usage = AsyncMock()
    monkeypatch.setattr(reranker_module, "settle_budget_reservations_after_usage", settle_reservations)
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

    settle_reservations.assert_awaited_once_with(
        tenant_id="tenant-a",
        user_id="user-a",
        cost=0.004,
        model="rerank-query-priced",
        operation="rerank",
    )
    assert record_usage.await_args.kwargs["input_cost_usd"] == 0.004
    assert record_usage.await_args.kwargs["pricing_basis"]["pricing_source"] == "litellm.model_cost"
    assert record_usage.await_args.kwargs["pricing_basis"]["rate_key"] == "input_cost_per_query"
    assert record_usage.await_args.kwargs["pricing_basis"]["billable_units"] == 2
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
    settle_reservations = AsyncMock()
    record_usage = AsyncMock()
    monkeypatch.setattr(reranker_module, "settle_budget_reservations_after_usage", settle_reservations)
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

    settle_reservations.assert_awaited_once_with(
        tenant_id="tenant-a",
        user_id="user-a",
        cost=0.0005,
        model="rerank-token-priced",
        operation="rerank",
    )
    assert record_usage.await_args.kwargs["metadata"]["pricing_basis"] == "token"
    assert record_usage.await_args.kwargs["pricing_basis"]["rate_key"] == "input_cost_per_token"
    assert record_usage.await_args.kwargs["pricing_basis"]["billable_units"] == 500


@pytest.mark.asyncio
async def test_rerank_usage_recorder_rejects_success_without_pricing(monkeypatch):
    from framework.llm.litellm_service import ModelPricingMissingError

    settle_reservations = AsyncMock()
    record_usage = AsyncMock()
    monkeypatch.setattr(reranker_module, "settle_budget_reservations_after_usage", settle_reservations)
    monkeypatch.setattr(reranker_module, "record_llm_usage_event", record_usage)

    response = SimpleNamespace(usage={"prompt_tokens": 500})
    reranker = LiteLLMReranker(model="custom/unpriced-reranker")

    with pytest.raises(ModelPricingMissingError):
        await reranker._record_rerank_usage(
            tenant_id="tenant-a",
            resolved_model="custom/unpriced-reranker",
            response=response,
            document_count=8,
            duration_ms=12,
            success=True,
        )

    record_usage.assert_not_awaited()
    settle_reservations.assert_not_awaited()


@pytest.mark.asyncio
async def test_rerank_releases_budget_reservation_when_usage_recording_fails(monkeypatch, budget_reservations):
    from framework.knowledge.base.document import Document

    monkeypatch.setitem(
        litellm.model_cost,
        "rerank-token-priced",
        {
            "input_cost_per_token": 0.000001,
            "mode": "rerank",
        },
    )
    monkeypatch.setattr(reranker_module, "get_tenant_id", lambda: "tenant-a")
    monkeypatch.setattr(
        reranker_module,
        "resolve_tenant_model",
        AsyncMock(return_value=SimpleNamespace(model="rerank-token-priced")),
    )
    monkeypatch.setattr(reranker_module, "resolve_tenant_api_key", AsyncMock(return_value=None))
    monkeypatch.setattr(
        reranker_module,
        "settle_budget_reservations_after_usage",
        AsyncMock(side_effect=RuntimeError("usage write failed")),
    )
    record_usage = AsyncMock()
    monkeypatch.setattr(reranker_module, "record_llm_usage_event", record_usage)
    monkeypatch.setattr(reranker_module, "resolve_usage_user_id", lambda: "user-a")

    response = SimpleNamespace(
        usage={"prompt_tokens": 500},
        results=[SimpleNamespace(index=0, relevance_score=0.9)],
    )
    monkeypatch.setattr(reranker_module.litellm, "arerank", AsyncMock(return_value=response))

    reranked = await LiteLLMReranker(model="rerank-token-priced").rerank("query", [Document(content="doc 1")])

    assert [doc.content for doc in reranked] == ["doc 1"]
    record_usage.assert_awaited_once()
    assert record_usage.await_args.kwargs["success"] is True
    budget_key = budget_reservations._budget_key("tenant-a")
    assert budget_reservations._budget_reservation_balances.get(budget_key, 0.0) == 0.0


@pytest.mark.asyncio
async def test_rerank_releases_budget_reservation_after_success(monkeypatch, budget_reservations):
    from framework.knowledge.base.document import Document

    monkeypatch.setitem(
        litellm.model_cost,
        "rerank-token-priced",
        {
            "input_cost_per_token": 0.000001,
            "mode": "rerank",
        },
    )
    monkeypatch.setattr(reranker_module, "get_tenant_id", lambda: "tenant-a")
    monkeypatch.setattr(
        reranker_module,
        "resolve_tenant_model",
        AsyncMock(return_value=SimpleNamespace(model="rerank-token-priced")),
    )
    monkeypatch.setattr(reranker_module, "resolve_tenant_api_key", AsyncMock(return_value=None))
    monkeypatch.setattr(reranker_module, "record_llm_usage_event", AsyncMock())
    monkeypatch.setattr(reranker_module, "resolve_usage_user_id", lambda: "user-a")

    response = SimpleNamespace(
        usage={"prompt_tokens": 500},
        results=[SimpleNamespace(index=0, relevance_score=0.9)],
    )
    monkeypatch.setattr(reranker_module.litellm, "arerank", AsyncMock(return_value=response))

    reranked = await LiteLLMReranker(model="rerank-token-priced").rerank("query", [Document(content="doc 1")])

    assert [doc.content for doc in reranked] == ["doc 1"]
    budget_key = budget_reservations._budget_key("tenant-a")
    user_budget_key = budget_reservations._user_budget_key("tenant-a", "user-a")
    assert budget_reservations._budget_reservation_balances.get(budget_key, 0.0) == pytest.approx(0.0)
    assert budget_reservations._budget_reservation_balances.get(user_budget_key, 0.0) == pytest.approx(0.0)


@pytest.mark.asyncio
async def test_rerank_releases_budget_reservation_when_api_key_resolution_fails(monkeypatch, budget_reservations):
    from framework.knowledge.base.document import Document

    monkeypatch.setitem(
        litellm.model_cost,
        "rerank-token-priced",
        {
            "input_cost_per_token": 0.000001,
            "mode": "rerank",
        },
    )
    monkeypatch.setattr(reranker_module, "get_tenant_id", lambda: "tenant-a")
    monkeypatch.setattr(
        reranker_module,
        "resolve_tenant_model",
        AsyncMock(return_value=SimpleNamespace(model="rerank-token-priced")),
    )
    monkeypatch.setattr(
        reranker_module,
        "resolve_tenant_api_key",
        AsyncMock(side_effect=RuntimeError("No key for provider")),
    )
    arerank = AsyncMock()
    log_warning = MagicMock()
    monkeypatch.setattr(reranker_module.litellm, "arerank", arerank)
    monkeypatch.setattr(reranker_module.logger, "warning", log_warning)
    monkeypatch.setattr(
        reranker_module,
        "resolve_usage_user_id",
        MagicMock(side_effect=RuntimeError("user unavailable")),
    )

    with pytest.raises(RuntimeError, match="No key for provider"):
        await LiteLLMReranker(model="rerank-token-priced").rerank("query", [Document(content="doc 1")])

    arerank.assert_not_awaited()
    assert any(call.kwargs.get("event") == "rerank.api_key_resolution_failed" for call in log_warning.call_args_list)
    assert any(call.kwargs.get("event") == "rerank.usage_user_resolution_failed" for call in log_warning.call_args_list)
    budget_key = budget_reservations._budget_key("tenant-a")
    assert budget_reservations._budget_reservation_balances.get(budget_key, 0.0) == 0.0


@pytest.mark.asyncio
async def test_rerank_preserves_original_error_when_budget_release_fails(monkeypatch, budget_reservations):
    from framework.knowledge.base.document import Document

    monkeypatch.setitem(
        litellm.model_cost,
        "rerank-token-priced",
        {
            "input_cost_per_token": 0.000001,
            "mode": "rerank",
        },
    )
    monkeypatch.setattr(reranker_module, "get_tenant_id", lambda: "tenant-a")
    monkeypatch.setattr(
        reranker_module,
        "resolve_tenant_model",
        AsyncMock(return_value=SimpleNamespace(model="rerank-token-priced")),
    )
    monkeypatch.setattr(
        reranker_module,
        "resolve_tenant_api_key",
        AsyncMock(side_effect=RuntimeError("No key for provider")),
    )
    release_budget_reservation = AsyncMock(side_effect=RuntimeError("cleanup failed"))
    log_warning = MagicMock()
    monkeypatch.setattr(reranker_module, "release_budget_reservation", release_budget_reservation)
    monkeypatch.setattr(reranker_module, "resolve_usage_user_id", lambda: "user-a")
    monkeypatch.setattr(reranker_module.logger, "warning", log_warning)

    with pytest.raises(RuntimeError, match="No key for provider"):
        await LiteLLMReranker(model="rerank-token-priced").rerank("query", [Document(content="doc 1")])

    release_budget_reservation.assert_awaited_once_with("tenant-a", "user-a")
    assert any(
        call.kwargs.get("event") == "rerank.budget_reservation_release_failed" for call in log_warning.call_args_list
    )


@pytest.mark.asyncio
async def test_rerank_propagates_budget_release_cancellation(monkeypatch, budget_reservations):
    from framework.knowledge.base.document import Document

    monkeypatch.setitem(
        litellm.model_cost,
        "rerank-token-priced",
        {
            "input_cost_per_token": 0.000001,
            "mode": "rerank",
        },
    )
    monkeypatch.setattr(reranker_module, "get_tenant_id", lambda: "tenant-a")
    monkeypatch.setattr(
        reranker_module,
        "resolve_tenant_model",
        AsyncMock(return_value=SimpleNamespace(model="rerank-token-priced")),
    )
    monkeypatch.setattr(
        reranker_module,
        "resolve_tenant_api_key",
        AsyncMock(side_effect=RuntimeError("No key for provider")),
    )
    release_budget_reservation = AsyncMock(side_effect=asyncio.CancelledError("cleanup cancelled"))
    monkeypatch.setattr(reranker_module, "release_budget_reservation", release_budget_reservation)
    monkeypatch.setattr(reranker_module, "resolve_usage_user_id", lambda: "user-a")

    with pytest.raises(asyncio.CancelledError, match="cleanup cancelled"):
        await LiteLLMReranker(model="rerank-token-priced").rerank("query", [Document(content="doc 1")])

    release_budget_reservation.assert_awaited_once_with("tenant-a", "user-a")


@pytest.mark.parametrize("bad_index", [5, -1, None, "0"])
@pytest.mark.asyncio
async def test_rerank_rejects_invalid_result_index(monkeypatch, budget_reservations, bad_index):
    """A malformed provider response (missing/non-int index, or index out of
    range) must raise a typed VectorDBError naming the model rather than an
    opaque TypeError/IndexError."""
    from framework.knowledge.base.document import Document
    from framework.knowledge.exceptions import VectorDBError

    monkeypatch.setitem(
        litellm.model_cost,
        "rerank-token-priced",
        {
            "input_cost_per_token": 0.000001,
            "mode": "rerank",
        },
    )
    monkeypatch.setattr(reranker_module, "get_tenant_id", lambda: "tenant-a")
    monkeypatch.setattr(
        reranker_module,
        "resolve_tenant_model",
        AsyncMock(return_value=SimpleNamespace(model="rerank-token-priced")),
    )
    monkeypatch.setattr(reranker_module, "resolve_tenant_api_key", AsyncMock(return_value=None))
    monkeypatch.setattr(reranker_module, "record_llm_usage_event", AsyncMock())
    monkeypatch.setattr(reranker_module, "resolve_usage_user_id", lambda: "user-a")

    response = SimpleNamespace(
        usage={"prompt_tokens": 500},
        results=[SimpleNamespace(index=bad_index, relevance_score=0.9)],
    )
    monkeypatch.setattr(reranker_module.litellm, "arerank", AsyncMock(return_value=response))

    with pytest.raises(VectorDBError, match="rerank-token-priced"):
        await LiteLLMReranker(model="rerank-token-priced").rerank("query", [Document(content="doc 1")])

    # The budget reservation must still be released on the index-guard path.
    budget_key = budget_reservations._budget_key("tenant-a")
    assert budget_reservations._budget_reservation_balances.get(budget_key, 0.0) == pytest.approx(0.0)
