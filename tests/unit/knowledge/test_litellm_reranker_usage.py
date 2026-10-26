import asyncio
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock

from litellm.types.rerank import RerankResponse
import pytest

from framework.knowledge.base import Document
from framework.knowledge.rerankers import litellm_reranker as reranker_module
from framework.knowledge.rerankers.litellm_reranker import LiteLLMReranker
from framework.llm.litellm_service import LLMUsageAccountingError, _BudgetReservationBundle
from framework.llm.operation_catalog import OperationPrice
from framework.services.tenant_llm_service import ResolvedLiteLLMCredentials

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def no_dispatch_database(monkeypatch):
    monkeypatch.setattr(reranker_module, "arm_provider_dispatch_accounting", AsyncMock(return_value=None))


@pytest.fixture(autouse=True)
def provider_billing_identity(monkeypatch):
    credentials = ResolvedLiteLLMCredentials(
        billing_scope_id="billing-scope-test",
        credential_version_id="credential-version-test",
        billing_scope_kind="platform",
    )
    monkeypatch.setattr(
        reranker_module,
        "resolve_tenant_litellm_credentials",
        AsyncMock(return_value=credentials),
    )
    monkeypatch.setattr(
        reranker_module,
        "capture_provider_charge_plan",
        AsyncMock(
            return_value=SimpleNamespace(
                installation_id="installation-test",
                billing_scope_id=credentials.billing_scope_id,
                credential_version_id=credentials.credential_version_id,
                provider="cohere",
                operation="rerank",
                rate_card_id=None,
                rate_card=None,
            )
        ),
    )


@pytest.fixture
def no_budget(monkeypatch):
    monkeypatch.setattr(
        reranker_module,
        "check_and_reserve_tenant_capacity",
        AsyncMock(return_value=_BudgetReservationBundle()),
    )
    monkeypatch.setattr(reranker_module, "_release_budget_reservation_bundle", AsyncMock())


@pytest.mark.asyncio
@pytest.mark.parametrize("usage", [None, {}, {"search_units": 0}])
async def test_query_priced_success_cannot_assume_one_search_when_receipt_omits_usage(monkeypatch, usage):
    monkeypatch.setitem(
        operation_prices,
        "cohere/rerank-v4.0-fast",
        OperationPrice("rerank", "search_queries", "query", Decimal("1000"), Decimal("2.00"), "test-fixture"),
    )
    record_usage = AsyncMock(return_value=True)
    monkeypatch.setattr(reranker_module, "record_llm_usage_event", record_usage)
    with pytest.raises(LLMUsageAccountingError, match="omitted billable search units"):
        await LiteLLMReranker()._record_rerank_usage(
            tenant_id="tenant-a",
            resolved_model="cohere/rerank-v4.0-fast",
            response=SimpleNamespace(usage=usage),
            document_count=101,
            duration_ms=12,
            success=True,
        )
    record_usage.assert_not_awaited()


@pytest.mark.asyncio
async def test_native_cohere_receipt_prices_actual_search_units_and_returns_provider_order(monkeypatch, no_budget):
    model = "cohere/rerank-v4.0-fast"
    monkeypatch.setitem(
        operation_prices,
        model,
        OperationPrice("rerank", "search_queries", "query", Decimal("1000"), Decimal("2.00"), "test-fixture"),
    )
    monkeypatch.setattr(reranker_module, "get_tenant_id", lambda: "tenant-a")
    resolve = AsyncMock(return_value=SimpleNamespace(model=model))
    monkeypatch.setattr(reranker_module, "resolve_tenant_model", resolve)
    provider = AsyncMock(
        return_value=RerankResponse(
            results=[{"index": 1, "relevance_score": 0.9}, {"index": 0, "relevance_score": 0.1}],
            meta={"billed_units": {"search_units": 2}},
        )
    )
    monkeypatch.setattr(reranker_module.litellm, "arerank", provider)
    record_usage = AsyncMock(return_value=True)
    monkeypatch.setattr(reranker_module, "record_llm_usage_event", record_usage)
    output = await LiteLLMReranker().rerank(
        "Is the Core a checklist?",
        [
            Document(content="General framework overview"),
            Document(content="The Core is not a checklist of actions to perform."),
        ],
        top_n=2,
    )
    assert [document.content for document in output] == [
        "The Core is not a checklist of actions to perform.",
        "General framework overview",
    ]
    assert record_usage.await_args.kwargs["total_cost_usd"] == Decimal("0.004")
    assert record_usage.await_args.kwargs["pricing_basis"]["search_units"] == 2
    resolve.assert_awaited_once_with("tenant-a", model, allow_fallback=False)
    assert provider.await_args.kwargs["num_retries"] == 0


@pytest.mark.asyncio
async def test_rerank_usage_charges_query_priced_models_per_search_unit(monkeypatch):
    monkeypatch.setitem(
        operation_prices,
        "rerank-query-priced",
        OperationPrice("rerank", "search_queries", "query", Decimal("1"), Decimal("0.002"), "test-fixture"),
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

    assert record_usage.await_args.kwargs["total_cost_usd"] == Decimal("0.004")
    assert record_usage.await_args.kwargs["pricing_basis"]["billable_units"] == 2


@pytest.mark.asyncio
async def test_rerank_usage_charges_token_priced_models_by_input_tokens(monkeypatch):
    monkeypatch.setitem(
        operation_prices,
        "rerank-token-priced",
        OperationPrice("rerank", "input_tokens", "token", Decimal("1"), Decimal("1e-06"), "test-fixture"),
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

    assert record_usage.await_args.kwargs["total_cost_usd"] == Decimal("0.000500")
    assert record_usage.await_args.kwargs["pricing_basis"]["billable_units"] == 500


@pytest.mark.asyncio
async def test_rerank_usage_prices_served_model_and_preserves_remap_identity(monkeypatch):
    from datetime import datetime, timezone

    from framework.billing.provider_rate_cards import ProviderRateCard, ProviderRateEntry
    from framework.llm.litellm_service import ProviderChargePlan

    requested_model = "cohere/rerank-latest"
    resolved_model = "cohere/rerank-v3.5"
    served_model = "cohere/rerank-v3.5-2026-08-01"
    effective_at = datetime(2026, 8, 22, tzinfo=timezone.utc)
    rate_card = ProviderRateCard(
        rate_card_id="rate-card-cohere-rerank-test",
        billing_scope_id="billing-scope-test",
        provider="cohere",
        source="cohere-pricing",
        source_version="2026-08-22",
        currency="USD",
        effective_from=effective_at,
        entries=(
            ProviderRateEntry(
                model=served_model,
                operation="rerank",
                meter="search_queries",
                unit="query",
                unit_size=Decimal(1),
                unit_price=Decimal("0.002"),
                dimensions={},
            ),
        ),
    )
    charge_plan = ProviderChargePlan(
        installation_id="installation-test",
        billing_scope_id="billing-scope-test",
        credential_version_id="credential-version-test",
        provider="cohere",
        operation="rerank",
        effective_at=effective_at,
        request_dimensions={},
        rate_card=rate_card,
    )
    record_usage = AsyncMock(return_value=True)
    monkeypatch.setattr(reranker_module, "record_llm_usage_event", record_usage)

    await LiteLLMReranker(model=requested_model)._record_rerank_usage(
        tenant_id="tenant-a",
        requested_model=requested_model,
        resolved_model=resolved_model,
        response=SimpleNamespace(
            model="rerank-v3.5-2026-08-01",
            usage={"search_units": 2},
        ),
        document_count=8,
        duration_ms=12,
        success=True,
        budget_reservations=_BudgetReservationBundle(),
        charge_plan=charge_plan,
    )

    payload = record_usage.await_args.kwargs
    assert payload["model"] == served_model
    assert payload["requested_model_name"] == requested_model
    assert payload["resolved_model_name"] == resolved_model
    assert payload["served_model_name"] == served_model
    assert payload["billing_provider"] == "cohere"
    assert payload["total_cost_usd"] == Decimal("0.004")
    assert payload["execution_charge"].lines[0].dimensions == {}


@pytest.mark.asyncio
async def test_rerank_failure_preserves_requested_and_resolved_model_identity(monkeypatch):
    record_usage = AsyncMock(return_value=True)
    monkeypatch.setattr(reranker_module, "record_llm_usage_event", record_usage)
    charge_plan = SimpleNamespace(provider="cohere", rate_card=None)

    await LiteLLMReranker(model="cohere/rerank-latest")._record_rerank_usage(
        tenant_id="tenant-a",
        requested_model="cohere/rerank-latest",
        resolved_model="cohere/rerank-v3.5",
        response=None,
        document_count=8,
        duration_ms=12,
        success=False,
        error_type="AuthenticationError",
        budget_reservations=_BudgetReservationBundle(),
        charge_plan=charge_plan,
    )

    payload = record_usage.await_args.kwargs
    assert payload["model"] == "cohere/rerank-v3.5"
    assert payload["requested_model_name"] == "cohere/rerank-latest"
    assert payload["resolved_model_name"] == "cohere/rerank-v3.5"
    assert payload["served_model_name"] == "cohere/rerank-v3.5"
    assert payload["billing_provider"] == "cohere"


@pytest.mark.asyncio
async def test_token_priced_rerank_rejects_success_without_billable_usage(monkeypatch):
    from framework.llm.litellm_service import LLMUsageAccountingError

    monkeypatch.setitem(
        operation_prices,
        "rerank-token-priced",
        OperationPrice("rerank", "input_tokens", "token", Decimal("1"), Decimal("1e-06"), "test-fixture"),
    )
    record_usage = AsyncMock(return_value=True)
    monkeypatch.setattr(reranker_module, "record_llm_usage_event", record_usage)

    with pytest.raises(LLMUsageAccountingError, match="omitted billable token usage"):
        await LiteLLMReranker(model="rerank-token-priced")._record_rerank_usage(
            tenant_id="tenant-a",
            resolved_model="rerank-token-priced",
            response=SimpleNamespace(usage=None),
            document_count=8,
            duration_ms=12,
            success=True,
            budget_reservations=_BudgetReservationBundle(),
        )

    record_usage.assert_not_awaited()


@pytest.mark.asyncio
async def test_successful_rerank_requires_durable_enqueue(monkeypatch):
    from framework.llm.litellm_service import LLMUsageAccountingError

    monkeypatch.setitem(
        operation_prices,
        "rerank-token-priced",
        OperationPrice("rerank", "input_tokens", "token", Decimal("1"), Decimal("1e-06"), "test-fixture"),
    )
    monkeypatch.setattr(reranker_module, "record_llm_usage_event", AsyncMock(return_value=False))
    reservations = _BudgetReservationBundle()

    with pytest.raises(LLMUsageAccountingError, match="could not be durably recorded"):
        await LiteLLMReranker(model="rerank-token-priced")._record_rerank_usage(
            tenant_id="tenant-a",
            resolved_model="rerank-token-priced",
            response=SimpleNamespace(usage={"prompt_tokens": 5}),
            document_count=8,
            duration_ms=12,
            success=True,
            budget_reservations=reservations,
        )

    assert reservations.accounting_failed is True


@pytest.mark.asyncio
async def test_uncertain_rerank_failure_does_not_manufacture_spend(monkeypatch):
    monkeypatch.setitem(
        operation_prices,
        "rerank-token-priced",
        OperationPrice("rerank", "input_tokens", "token", Decimal("1"), Decimal("1e-06"), "test-fixture"),
    )
    settlement = AsyncMock(return_value=True)
    monkeypatch.setattr(reranker_module, "record_provider_attempt_failure", settlement)
    reservations = _BudgetReservationBundle()

    await LiteLLMReranker(model="cohere/rerank-latest")._record_rerank_usage(
        tenant_id="tenant-a",
        requested_model="cohere/rerank-latest",
        resolved_model="rerank-token-priced",
        response=None,
        document_count=8,
        duration_ms=12,
        success=False,
        error_type="TimeoutError",
        budget_reservations=reservations,
        provider_outcome_uncertain=True,
        charge_plan=SimpleNamespace(provider="cohere", rate_card=None),
    )

    payload = settlement.await_args.kwargs
    assert payload["operation"] == "rerank"
    assert payload["budget_reservations"] is reservations
    assert payload["billing_provider"] == "cohere"
    assert payload["requested_model_name"] == "cohere/rerank-latest"
    assert payload["resolved_model_name"] == "rerank-token-priced"
    assert payload["served_model_name"] == "rerank-token-priced"
    assert "total_cost_usd" not in payload


@pytest.mark.asyncio
async def test_rerank_cancellation_does_not_manufacture_spend(monkeypatch):
    from framework.knowledge.base.document import Document

    requested_model = "cohere/rerank-latest"
    resolved_model = "rerank-token-priced"
    monkeypatch.setitem(
        operation_prices,
        resolved_model,
        OperationPrice("rerank", "input_tokens", "token", Decimal("1"), Decimal("1e-06"), "test-fixture"),
    )
    monkeypatch.setattr(reranker_module, "get_tenant_id", lambda: "tenant-a")
    monkeypatch.setattr(
        reranker_module,
        "resolve_tenant_model",
        AsyncMock(return_value=SimpleNamespace(model=resolved_model)),
    )
    reservations = _BudgetReservationBundle()
    monkeypatch.setattr(
        reranker_module,
        "check_and_reserve_tenant_capacity",
        AsyncMock(return_value=reservations),
    )
    provider_started = asyncio.Event()
    never_complete = asyncio.Event()

    async def _provider(**_kwargs):
        provider_started.set()
        await never_complete.wait()

    monkeypatch.setattr(reranker_module.litellm, "arerank", AsyncMock(side_effect=_provider))
    settlement = AsyncMock(return_value=True)
    monkeypatch.setattr(reranker_module, "record_provider_attempt_failure", settlement)

    task = asyncio.create_task(LiteLLMReranker(model=requested_model).rerank("query", [Document(content="document")]))
    await provider_started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    payload = settlement.await_args.kwargs
    assert payload["error_type"] == "CancelledError"
    assert payload["budget_reservations"] is reservations
    assert payload["requested_model_name"] == requested_model
    assert payload["resolved_model_name"] == resolved_model
    assert payload["served_model_name"] == resolved_model
    assert payload["billing_provider"] == "cohere"


@pytest.mark.asyncio
async def test_rerank_cancellation_after_provider_success_waits_for_accounting(monkeypatch):
    from framework.knowledge.base.document import Document

    monkeypatch.setitem(
        operation_prices,
        "rerank-token-priced",
        OperationPrice("rerank", "input_tokens", "token", Decimal("1"), Decimal("1e-06"), "test-fixture"),
    )
    monkeypatch.setattr(reranker_module, "get_tenant_id", lambda: "tenant-a")
    monkeypatch.setattr(
        reranker_module,
        "resolve_tenant_model",
        AsyncMock(return_value=SimpleNamespace(model="rerank-token-priced")),
    )
    monkeypatch.setattr(
        reranker_module,
        "check_and_reserve_tenant_capacity",
        AsyncMock(return_value=_BudgetReservationBundle()),
    )
    response = SimpleNamespace(
        results=[{"index": 0, "relevance_score": 0.9}],
        usage=SimpleNamespace(prompt_tokens=3),
    )
    monkeypatch.setattr(reranker_module.litellm, "arerank", AsyncMock(return_value=response))
    accounting_started = asyncio.Event()
    finish_accounting = asyncio.Event()
    accounting_finished = False

    async def _record(_self, **_kwargs):
        nonlocal accounting_finished
        accounting_started.set()
        await finish_accounting.wait()
        accounting_finished = True

    monkeypatch.setattr(LiteLLMReranker, "_safe_record_rerank_usage", _record)

    task = asyncio.create_task(
        LiteLLMReranker(model="rerank-token-priced").rerank("query", [Document(content="document")])
    )
    await accounting_started.wait()
    task.cancel()
    await asyncio.sleep(0)
    assert not task.done()
    finish_accounting.set()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert accounting_finished is True


@pytest.mark.asyncio
async def test_rerank_releases_explicit_bundle_on_provider_failure(monkeypatch, no_budget):
    from framework.knowledge.base.document import Document

    monkeypatch.setitem(
        operation_prices,
        "rerank-token-priced",
        OperationPrice("rerank", "input_tokens", "token", Decimal("1"), Decimal("1e-06"), "test-fixture"),
    )
    monkeypatch.setattr(reranker_module, "get_tenant_id", lambda: "tenant-a")
    monkeypatch.setattr(
        reranker_module,
        "resolve_tenant_model",
        AsyncMock(return_value=SimpleNamespace(model="rerank-token-priced")),
    )
    monkeypatch.setattr(
        reranker_module,
        "resolve_tenant_litellm_credentials",
        AsyncMock(side_effect=RuntimeError("No key")),
    )
    release = reranker_module._release_budget_reservation_bundle

    with pytest.raises(RuntimeError, match="No key"):
        await LiteLLMReranker(model="rerank-token-priced").rerank("query", [Document(content="doc")])

    release.assert_awaited_once()


@pytest.mark.asyncio
async def test_rerank_arms_durable_dispatch_before_provider_call(monkeypatch, no_budget):
    from framework.knowledge.base.document import Document

    monkeypatch.setitem(
        operation_prices,
        "rerank-token-priced",
        OperationPrice("rerank", "input_tokens", "token", Decimal("1"), Decimal("1e-06"), "test-fixture"),
    )
    monkeypatch.setattr(reranker_module, "get_tenant_id", lambda: "tenant-a")
    monkeypatch.setattr(
        reranker_module,
        "resolve_tenant_model",
        AsyncMock(return_value=SimpleNamespace(model="rerank-token-priced")),
    )
    attempt = SimpleNamespace()
    arm_dispatch = AsyncMock(return_value=attempt)
    monkeypatch.setattr(reranker_module, "arm_provider_dispatch_accounting", arm_dispatch)
    record_usage = AsyncMock(return_value=True)
    monkeypatch.setattr(reranker_module, "record_llm_usage_event", record_usage)

    async def provider_call(**_kwargs):
        arm_dispatch.assert_awaited_once()
        return SimpleNamespace(
            usage={"prompt_tokens": 3},
            results=[SimpleNamespace(index=0, relevance_score=0.9)],
        )

    monkeypatch.setattr(reranker_module.litellm, "arerank", AsyncMock(side_effect=provider_call))

    await LiteLLMReranker(model="rerank-token-priced").rerank(
        "query",
        [Document(content="document")],
    )

    assert record_usage.await_args.kwargs["provider_dispatch_attempt"] is attempt
    assert record_usage.await_args.kwargs["billing_scope_id"] == "billing-scope-test"
    assert record_usage.await_args.kwargs["credential_version_id"] == "credential-version-test"


@pytest.mark.asyncio
async def test_rerank_pipeline_passes_requested_to_resolved_remap_into_accounting(monkeypatch, no_budget):
    from framework.knowledge.base.document import Document

    requested_model = "cohere/rerank-latest"
    resolved_model = "cohere/rerank-token-priced"
    monkeypatch.setitem(
        operation_prices,
        resolved_model,
        OperationPrice("rerank", "input_tokens", "token", Decimal("1"), Decimal("1e-06"), "test-fixture"),
    )
    monkeypatch.setattr(reranker_module, "get_tenant_id", lambda: "tenant-a")
    monkeypatch.setattr(
        reranker_module,
        "resolve_tenant_model",
        AsyncMock(return_value=SimpleNamespace(model=resolved_model)),
    )
    monkeypatch.setattr(
        reranker_module.litellm,
        "arerank",
        AsyncMock(
            return_value=SimpleNamespace(
                model=resolved_model,
                usage={"prompt_tokens": 3},
                results=[SimpleNamespace(index=0, relevance_score=0.9)],
            )
        ),
    )
    record_usage = AsyncMock(return_value=True)
    monkeypatch.setattr(reranker_module, "record_llm_usage_event", record_usage)
    arm_dispatch = AsyncMock(return_value=None)
    monkeypatch.setattr(reranker_module, "arm_provider_dispatch_accounting", arm_dispatch)

    await LiteLLMReranker(model=requested_model).rerank(
        "query",
        [Document(content="document")],
    )

    payload = record_usage.await_args.kwargs
    assert payload["requested_model_name"] == requested_model
    assert payload["resolved_model_name"] == resolved_model
    assert payload["served_model_name"] == resolved_model
    assert payload["billing_provider"] == "cohere"
    dispatch_evidence = arm_dispatch.await_args.kwargs
    assert dispatch_evidence["requested_model_name"] == requested_model
    assert dispatch_evidence["resolved_model_name"] == resolved_model


@pytest.mark.parametrize("bad_index", [5, -1, None, "0"])
@pytest.mark.asyncio
async def test_rerank_rejects_invalid_result_index(monkeypatch, no_budget, bad_index):
    from framework.knowledge.base.document import Document
    from framework.knowledge.exceptions import VectorDBError

    monkeypatch.setitem(
        operation_prices,
        "rerank-token-priced",
        OperationPrice("rerank", "input_tokens", "token", Decimal("1"), Decimal("1e-06"), "test-fixture"),
    )
    monkeypatch.setattr(reranker_module, "get_tenant_id", lambda: "tenant-a")
    monkeypatch.setattr(
        reranker_module,
        "resolve_tenant_model",
        AsyncMock(return_value=SimpleNamespace(model="rerank-token-priced")),
    )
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


@pytest.mark.asyncio
async def test_production_rerank_rejects_tenantless_dispatch_before_provider(monkeypatch):
    from framework.knowledge.base.document import Document
    from framework.llm import litellm_service

    monkeypatch.setattr(reranker_module, "get_tenant_id", lambda: None)
    provider_call = AsyncMock()
    monkeypatch.setattr(reranker_module.litellm, "arerank", provider_call)

    with pytest.raises(litellm_service.LLMUsageAccountingError, match="requires a tenant_id"):
        await LiteLLMReranker(model="cohere/rerank-v3.5").rerank("query", [Document(content="document")])

    provider_call.assert_not_awaited()


operation_prices = {}


@pytest.fixture(autouse=True)
def reviewed_operation_prices(monkeypatch):
    from framework.billing import code_pricing
    from framework.llm import operation_catalog

    monkeypatch.setattr(operation_catalog, "OPERATION_PRICES", operation_prices)
    monkeypatch.setattr(code_pricing, "OPERATION_PRICES", operation_prices)
    yield
    operation_prices.clear()
