from types import SimpleNamespace
from unittest.mock import AsyncMock

import litellm
import pytest

from framework.budget.context import budget_context_scope
from framework.budget.providers import tenant_budget_context
from framework.knowledge.rerankers import litellm_reranker as reranker_module
from framework.knowledge.rerankers.litellm_reranker import LiteLLMReranker
from framework.llm.litellm_service import _BudgetReservationBundle

pytestmark = pytest.mark.unit


@pytest.fixture
def no_budget(monkeypatch):
    monkeypatch.setattr(
        reranker_module,
        "check_and_reserve_tenant_capacity",
        AsyncMock(return_value=_BudgetReservationBundle()),
    )
    monkeypatch.setattr(reranker_module, "_release_budget_reservation_bundle", AsyncMock())
    monkeypatch.setattr(
        reranker_module,
        "prepare_provider_budget_attempt_with_reservation",
        AsyncMock(return_value=SimpleNamespace()),
    )
    monkeypatch.setattr(reranker_module, "mark_provider_budget_attempt_started", AsyncMock())
    with budget_context_scope(tenant_budget_context("tenant-a")):
        yield


@pytest.mark.asyncio
async def test_rerank_usage_charges_query_priced_models_per_search_unit(monkeypatch):
    monkeypatch.setitem(
        litellm.model_cost,
        "rerank-query-priced",
        {"input_cost_per_token": 0.0, "input_cost_per_query": 0.002, "mode": "rerank"},
    )
    record_usage = AsyncMock(return_value=True)
    monkeypatch.setattr(reranker_module, "record_llm_usage_event", record_usage)

    await LiteLLMReranker(model="rerank-query-priced")._record_rerank_usage(
        tenant_id="tenant-a",
        resolved_model="rerank-query-priced",
        response=SimpleNamespace(usage={"prompt_tokens": 500, "search_units": 2}),
        document_count=8,
        duration_ms=12,
        success=True,
        budget_reservations=_BudgetReservationBundle(),
    )

    assert record_usage.await_args.kwargs["total_cost_usd"] == 0.004
    assert record_usage.await_args.kwargs["pricing_basis"]["billable_units"] == 2


@pytest.mark.asyncio
async def test_rerank_usage_charges_token_priced_models_by_input_tokens(monkeypatch):
    monkeypatch.setitem(
        litellm.model_cost,
        "rerank-token-priced",
        {"input_cost_per_token": 0.000001, "input_cost_per_query": 0.002, "mode": "rerank"},
    )
    record_usage = AsyncMock(return_value=True)
    monkeypatch.setattr(reranker_module, "record_llm_usage_event", record_usage)

    await LiteLLMReranker(model="rerank-token-priced")._record_rerank_usage(
        tenant_id="tenant-a",
        resolved_model="rerank-token-priced",
        response=SimpleNamespace(usage={"prompt_tokens": 500, "search_units": 2}),
        document_count=8,
        duration_ms=12,
        success=True,
        budget_reservations=_BudgetReservationBundle(),
    )

    assert record_usage.await_args.kwargs["total_cost_usd"] == 0.0005
    assert record_usage.await_args.kwargs["pricing_basis"]["billable_units"] == 500


@pytest.mark.asyncio
async def test_rerank_releases_explicit_bundle_on_provider_failure(monkeypatch, no_budget):
    from framework.knowledge.base.document import Document

    monkeypatch.setitem(litellm.model_cost, "rerank-token-priced", {"input_cost_per_token": 0.000001, "mode": "rerank"})
    monkeypatch.setattr(reranker_module, "get_tenant_id", lambda: "tenant-a")
    monkeypatch.setattr(
        reranker_module,
        "resolve_tenant_model",
        AsyncMock(return_value=SimpleNamespace(model="rerank-token-priced")),
    )
    monkeypatch.setattr(reranker_module, "resolve_tenant_api_key", AsyncMock(side_effect=RuntimeError("No key")))
    release = reranker_module._release_budget_reservation_bundle

    with pytest.raises(RuntimeError, match="No key"):
        await LiteLLMReranker(model="rerank-token-priced").rerank("query", [Document(content="doc")])

    release.assert_awaited_once()


@pytest.mark.asyncio
async def test_trusted_rerank_uses_escrow_attempt_and_disables_hidden_retries(monkeypatch, no_budget):
    from framework.knowledge.base.document import Document

    monkeypatch.setitem(
        litellm.model_cost,
        "rerank-token-priced",
        {"input_cost_per_token": 0.000001, "mode": "rerank"},
    )
    monkeypatch.setattr(reranker_module, "get_tenant_id", lambda: "tenant-a")
    monkeypatch.setattr(
        reranker_module,
        "resolve_tenant_model",
        AsyncMock(return_value=SimpleNamespace(model="rerank-token-priced")),
    )
    monkeypatch.setattr(reranker_module, "resolve_tenant_api_key", AsyncMock(return_value=None))
    rate_limit = AsyncMock()
    monkeypatch.setattr(reranker_module, "check_llm_rate_limit", rate_limit)
    attempt = SimpleNamespace()
    prepare = AsyncMock(return_value=attempt)
    monkeypatch.setattr(reranker_module, "prepare_provider_budget_attempt_with_reservation", prepare)
    mark_started = AsyncMock()
    monkeypatch.setattr(reranker_module, "mark_provider_budget_attempt_started", mark_started)
    record_usage = AsyncMock(return_value=True)
    monkeypatch.setattr(reranker_module, "record_llm_usage_event", record_usage)
    provider = AsyncMock(
        return_value=SimpleNamespace(
            usage={"prompt_tokens": 10},
            results=[SimpleNamespace(index=0, relevance_score=0.9)],
        )
    )
    monkeypatch.setattr(reranker_module.litellm, "arerank", provider)

    with budget_context_scope(tenant_budget_context("tenant-a")):
        result = await LiteLLMReranker(model="rerank-token-priced").rerank(
            "query",
            [Document(content="doc")],
        )

    assert len(result) == 1
    reranker_module.check_and_reserve_tenant_capacity.assert_not_awaited()
    rate_limit.assert_awaited_once_with("tenant-a")
    prepare.assert_awaited_once()
    assert prepare.await_args.kwargs["reservation_usd"] > 0
    mark_started.assert_awaited_once_with(attempt)
    assert provider.await_args.kwargs["num_retries"] == 0
    assert record_usage.await_args.kwargs["provider_budget_attempt"] is attempt
    assert record_usage.await_args.kwargs["usage_event_key"] == prepare.await_args.kwargs["event_key"]


@pytest.mark.parametrize("bad_index", [5, -1, None, "0"])
@pytest.mark.asyncio
async def test_rerank_rejects_invalid_result_index(monkeypatch, no_budget, bad_index):
    from framework.knowledge.base.document import Document
    from framework.knowledge.exceptions import VectorDBError

    monkeypatch.setitem(litellm.model_cost, "rerank-token-priced", {"input_cost_per_token": 0.000001, "mode": "rerank"})
    monkeypatch.setattr(reranker_module, "get_tenant_id", lambda: "tenant-a")
    monkeypatch.setattr(
        reranker_module,
        "resolve_tenant_model",
        AsyncMock(return_value=SimpleNamespace(model="rerank-token-priced")),
    )
    monkeypatch.setattr(reranker_module, "resolve_tenant_api_key", AsyncMock(return_value=None))
    monkeypatch.setattr(reranker_module, "record_llm_usage_event", AsyncMock(return_value=True))
    monkeypatch.setattr(
        reranker_module.litellm,
        "arerank",
        AsyncMock(
            return_value=SimpleNamespace(
                usage={"prompt_tokens": 500},
                results=[SimpleNamespace(index=bad_index, relevance_score=0.9)],
            )
        ),
    )

    with pytest.raises(VectorDBError, match="rerank-token-priced"):
        await LiteLLMReranker(model="rerank-token-priced").rerank("query", [Document(content="doc")])
