# pyright: reportOptionalIterable=false
"""Learned reranking through the tenant's exact eligible model and captured prices."""

import asyncio
from datetime import datetime, timezone
from decimal import Decimal
import time
from typing import Any
import uuid

import litellm

from framework.billing.execution_charges import BillableLineItem, ExecutionCharge
from framework.billing.provider_dispatch_attempt import ProviderDispatchAttempt
from framework.billing.provider_rate_cards import price_provider_rate_card
from framework.context.tool_context import get_tenant_id
from framework.knowledge.base import Document
from framework.knowledge.exceptions import VectorDBError
from framework.llm.litellm_service import (
    CostBreakdown,
    LLMUsageAccountingError,
    ModelPricingMissingError,
    ProviderChargePlan,
    _apply_estimated_ceiling,
    _BudgetReservationBundle,
    _captured_rate_card_dimensions,
    _estimated_ceiling_breakdown,
    _rate_card_accounting_model_name,
    _release_budget_reservation_bundle,
    _response_model_name,
    arm_provider_dispatch_accounting,
    attach_provider_request_correlation,
    capture_provider_charge_plan,
    check_and_reserve_tenant_capacity,
    provider_rejection_proves_no_spend,
    record_llm_usage_event,
    record_provider_attempt_failure,
    require_provider_execution_accounting,
)
from framework.llm.operation_catalog import DEFAULT_RERANKER_MODEL
from framework.llm.usage_helpers import rerank_input_pricing, usage_field, usage_int
from framework.logging.enhanced_logger import get_logger
from framework.services.tenant_llm_service import resolve_tenant_litellm_credentials, resolve_tenant_model
from framework.utils.async_tasks import await_cancellation_safe

logger = get_logger()


class LiteLLMReranker:
    """
    Reranker using LiteLLM's multi-provider rerank API.

    Usage:
        reranker = LiteLLMReranker(model="cohere/rerank-v4.0-fast")

        reranked = await reranker.rerank(
            query="machine learning",
            documents=search_results,
            top_n=10
        )
    """

    def __init__(
        self,
        model: str = DEFAULT_RERANKER_MODEL,
        top_n: int = 10,
        return_documents: bool = True,
    ):
        """
        Initialize LiteLLM reranker.

        Args:
            model: LiteLLM rerank model identifier
            top_n: Number of top results to return after reranking
            return_documents: Whether to return full documents or just scores
        """
        self.model = model
        self.top_n = top_n
        self.return_documents = return_documents

        logger.debug(f"LiteLLMReranker initialized with model: {model}")

    @classmethod
    def _rerank_pricing(cls, model: str) -> tuple[str, Decimal] | None:
        pricing = rerank_input_pricing(model)
        return (pricing["basis"], pricing["rate"]) if pricing is not None else None

    @classmethod
    def _require_rerank_pricing(cls, model: str) -> None:
        if cls._rerank_pricing(model) is None:
            raise ModelPricingMissingError(model)

    async def _record_rerank_usage(
        self,
        *,
        tenant_id: str | None,
        resolved_model: str,
        requested_model: str | None = None,
        response,
        document_count: int,
        duration_ms: int,
        success: bool,
        error_type: str | None = None,
        budget_reservations: _BudgetReservationBundle | None = None,
        provider_outcome_uncertain: bool = False,
        provider_request_id: str | None = None,
        usage_event_key: str | None = None,
        provider_dispatch_attempt: ProviderDispatchAttempt | None = None,
        charge_plan: ProviderChargePlan | None = None,
    ) -> None:
        requested_model = requested_model or self.model
        served_model = _response_model_name(response, resolved_model) if response is not None else resolved_model
        accounting_model = (
            _rate_card_accounting_model_name(served_model, charge_plan=charge_plan)
            if charge_plan is not None and charge_plan.rate_card is not None
            else served_model
        )
        # LiteLLM preserves Cohere's native meta.billed_units receipt rather
        # than creating a chat-style usage object.
        meta = usage_field(response, "meta") if response is not None else None
        usage = usage_field(meta, "billed_units") if meta is not None else usage_field(response, "usage")
        input_tokens = usage_int(usage, "prompt_tokens", "input_tokens", "total_tokens") if usage else 0
        search_units = usage_int(usage, "search_units", "search_unit", "num_queries") if usage else 0
        pricing = rerank_input_pricing(accounting_model)
        ceiling: CostBreakdown | None = None
        if (
            pricing is None
            and (charge_plan is None or charge_plan.rate_card is None)
            and (input_tokens > 0 or search_units > 0 or success)
        ):
            # The rerank was performed and billed; only its exact price is
            # unavailable for the model the provider served. Bound the charge
            # rather than raising after the spend and losing it. With no basis
            # at all this still re-raises.
            ceiling = _apply_estimated_ceiling(
                _estimated_ceiling_breakdown(
                    requested_model_name=requested_model,
                    charge_plan=charge_plan,
                    budget_reservations=budget_reservations,
                    input_tokens=input_tokens,
                ),
                exc=ModelPricingMissingError(accounting_model),
                model=accounting_model,
                tenant_id=tenant_id,
                operation="rerank",
            )
        pricing_basis = pricing["basis"] if pricing else "missing"
        query_priced = pricing_basis == "query" or (
            charge_plan is not None
            and charge_plan.rate_card is not None
            and any(
                entry.meter == "search_queries"
                for entry in charge_plan.rate_card.entries_for_model_operation(accounting_model, charge_plan.operation)
            )
        )
        if success and query_priced and search_units <= 0:
            raise LLMUsageAccountingError("Successful rerank response omitted billable search units")
        if (
            success
            and pricing_basis == "token"
            and not any(
                usage_field(usage, field) is not None for field in ("prompt_tokens", "input_tokens", "total_tokens")
            )
        ):
            raise LLMUsageAccountingError("Successful rerank response omitted billable token usage")
        billable_units = input_tokens
        if pricing and pricing["basis"] == "token":
            cost = Decimal(input_tokens) * pricing["rate"] if input_tokens > 0 else Decimal(0)
        elif pricing and pricing["basis"] == "query":
            # Cohere-style rerank pricing is per query/search unit, not per input token.
            billable_search_units = search_units
            billable_units = billable_search_units
            cost = Decimal(billable_search_units) * pricing["rate"]
        else:
            cost = Decimal(0)

        execution_charge: ExecutionCharge | None = None
        rate_card_id: str | None = None
        meter = "input_tokens" if pricing_basis == "token" else "search_queries"
        if success and charge_plan is not None and charge_plan.rate_card is not None:
            available_meters = {
                entry.meter
                for entry in charge_plan.rate_card.entries_for_model_operation(accounting_model, charge_plan.operation)
            }
            card_meter: str | None = None
            if "input_tokens" in available_meters and any(
                usage_field(usage, field) is not None for field in ("prompt_tokens", "input_tokens", "total_tokens")
            ):
                card_meter = "input_tokens"
                billable_units = input_tokens
            elif "search_queries" in available_meters:
                card_meter = "search_queries"
                billable_units = search_units
            if card_meter is None:
                # The captured card prices the requested model but carries no
                # meter for the one the provider served. The provider was still
                # paid, so bound the charge instead of raising after the spend.
                ceiling = _apply_estimated_ceiling(
                    _estimated_ceiling_breakdown(
                        requested_model_name=requested_model,
                        charge_plan=charge_plan,
                        budget_reservations=budget_reservations,
                        input_tokens=input_tokens,
                    ),
                    exc=ModelPricingMissingError(accounting_model),
                    model=accounting_model,
                    tenant_id=tenant_id,
                    operation="rerank",
                )
            else:
                meter = card_meter
                execution_charge = price_provider_rate_card(
                    rate_card=charge_plan.rate_card,
                    model=accounting_model,
                    operation=charge_plan.operation,
                    request_dimensions=_captured_rate_card_dimensions(
                        charge_plan=charge_plan,
                        model=accounting_model,
                        service_tier=None,
                        billable_input_tokens=input_tokens,
                        cache_write_tokens=0,
                        cache_write_ttl=None,
                    ),
                    meter_quantities={meter: Decimal(billable_units)},
                )
                cost = execution_charge.total
                rate_card_id = charge_plan.rate_card.rate_card_id
        elif success and pricing is not None:
            execution_charge = ExecutionCharge(
                source="rate_card",
                source_reference=pricing["pricing_version"],
                lines=(
                    BillableLineItem(
                        meter=meter,
                        quantity=Decimal(billable_units),
                        unit="token" if pricing_basis == "token" else "query",
                        unit_size=Decimal(1),
                        unit_price=pricing["rate"],
                        amount=cost,
                        dimensions={"model": accounting_model, "operation": "rerank"},
                    ),
                ),
                total=cost,
            )

        if ceiling is not None:
            cost = ceiling["total_cost_usd"]
            execution_charge = ceiling["execution_charge"]
            rate_card_id = execution_charge.source_reference if execution_charge is not None else None

        metadata = {
            "operation": "rerank",
            "document_count": document_count,
            "pricing_basis": pricing_basis,
            "search_units": search_units,
        }
        durable_pricing_basis = (
            {
                **ceiling["pricing_basis"],
                "billable_units": billable_units,
                "billable_meter": meter,
                "document_count": document_count,
                "search_units": search_units,
                "operation": "rerank",
            }
            if ceiling is not None
            else {
                "pricing_source": "provider_rate_card",
                "pricing_version": charge_plan.rate_card.source_version,
                "rate_card_id": charge_plan.rate_card.rate_card_id,
                "rate_card_source": charge_plan.rate_card.source,
                "rate_card_digest": charge_plan.rate_card.digest,
                "billable_units": billable_units,
                "billable_meter": meter,
                "document_count": document_count,
                "search_units": search_units,
                "operation": "rerank",
            }
            if charge_plan is not None and charge_plan.rate_card is not None
            else (
                {
                    **pricing,
                    "rate": str(pricing["rate"]),
                    "billable_units": billable_units,
                    "document_count": document_count,
                    "search_units": search_units,
                    "operation": "rerank",
                }
                if pricing is not None
                else {
                    "pricing_source": "missing",
                    "document_count": document_count,
                    "search_units": search_units,
                    "operation": "rerank",
                }
            )
        )
        if provider_outcome_uncertain:
            await record_provider_attempt_failure(
                tenant_id=tenant_id,
                context=None,
                model=resolved_model,
                operation="rerank",
                usage_event_key=usage_event_key or f"llm_usage_{uuid.uuid4().hex}",
                duration_ms=duration_ms,
                error_type=error_type or "ProviderOutcomeUncertain",
                budget_reservations=budget_reservations,
                provider_request_id=provider_request_id,
                provider_dispatch_attempt=provider_dispatch_attempt,
                billing_provider=getattr(charge_plan, "provider", None),
                requested_model_name=requested_model,
                resolved_model_name=resolved_model,
                served_model_name=accounting_model,
            )
            return
        recorded = await record_llm_usage_event(
            tenant_id=tenant_id,
            context=None,
            model=accounting_model,
            input_tokens=input_tokens,
            output_tokens=0,
            cached_tokens=0,
            cache_write_tokens=0,
            input_cost_usd=cost,
            total_cost_usd=cost,
            pricing_version=(
                ceiling["pricing_version"]
                if ceiling is not None
                else charge_plan.rate_card.source_version
                if charge_plan is not None and charge_plan.rate_card is not None
                else (pricing["pricing_version"] if pricing is not None else None)
            ),
            pricing_basis=durable_pricing_basis,
            duration_ms=duration_ms,
            success=success,
            error_type=error_type,
            metadata=metadata,
            budget_reservations=budget_reservations,
            usage_event_key=usage_event_key,
            provider_dispatch_attempt=provider_dispatch_attempt,
            execution_charge=execution_charge,
            installation_id=charge_plan.installation_id if charge_plan is not None and success else None,
            billing_scope_id=charge_plan.billing_scope_id if charge_plan is not None and success else None,
            credential_version_id=(charge_plan.credential_version_id if charge_plan is not None and success else None),
            rate_card_id=rate_card_id,
            billing_provider=getattr(charge_plan, "provider", None),
            requested_model_name=requested_model,
            resolved_model_name=resolved_model,
            served_model_name=accounting_model,
        )
        if tenant_id and success and not recorded:
            if budget_reservations is not None:
                budget_reservations.accounting_failed = True
            raise LLMUsageAccountingError("Rerank usage could not be durably recorded")

    async def _safe_record_rerank_usage(self, **kwargs) -> None:
        try:
            await self._record_rerank_usage(**kwargs)
        except LLMUsageAccountingError:
            if (kwargs.get("success") or kwargs.get("provider_outcome_uncertain")) and (
                reservations := kwargs.get("budget_reservations")
            ) is not None:
                reservations.accounting_failed = True
            raise
        except Exception as exc:  # noqa: BLE001 — non-budget usage tracking remains best-effort
            if kwargs.get("success") or kwargs.get("provider_outcome_uncertain"):
                if (reservations := kwargs.get("budget_reservations")) is not None:
                    reservations.accounting_failed = True
                raise LLMUsageAccountingError("Rerank usage could not be durably recorded") from exc
            logger.warning(
                f"Rerank usage recording failed (non-fatal): {exc}",
                event="rerank.usage_recording_failed",
                data={"model": kwargs.get("resolved_model"), "tenant": kwargs.get("tenant_id")},
            )

    async def rerank(
        self,
        query: str,
        documents: list[Document],
        top_n: int | None = None,
    ) -> list[Document]:
        """
        Rerank documents using LiteLLM rerank API.

        Args:
            query: Query text to rerank against
            documents: List of Document objects to rerank
            top_n: Override default top_n

        Returns:
            Reranked documents (top_n best matches)
        """
        if not documents:
            return []

        top_n = top_n or self.top_n
        tenant_id = get_tenant_id()
        require_provider_execution_accounting(enabled=True, tenant_id=tenant_id)

        start = time.perf_counter()
        # Prepare documents for reranking
        # LiteLLM rerank accepts either strings or dicts with "text" key
        doc_texts = [doc.content for doc in documents]

        resolved_model = await resolve_tenant_model(tenant_id, self.model, allow_fallback=False)
        resolved_model_name = resolved_model.model

        # Keep every post-reservation await inside this block so API-key
        # resolution, provider calls, and best-effort usage recording all leave
        # through the reservation cleanup path.
        budget_reservations = _BudgetReservationBundle()
        try:
            budget_reservations = await check_and_reserve_tenant_capacity(tenant_id)
            rerank_kwargs: dict = {
                "model": resolved_model_name,
                "query": query,
                "documents": doc_texts,
                "top_n": top_n,
                "custom_llm_provider": resolved_model_name.split("/", 1)[0],
                "return_documents": self.return_documents,
                "num_retries": 0,
            }

            try:
                credentials = await resolve_tenant_litellm_credentials(tenant_id, resolved_model_name)
            except Exception as exc:
                logger.warning(
                    f"Rerank API key resolution failed for {resolved_model_name}: {exc}",
                    event="rerank.api_key_resolution_failed",
                    data={"model": resolved_model_name, "tenant": tenant_id},
                )
                raise
            rerank_kwargs.update(credentials.params)
            charge_plan = (
                await capture_provider_charge_plan(
                    model=resolved_model_name,
                    operation="rerank",
                    credentials=credentials,
                    effective_at=datetime.now(timezone.utc),
                    request_dimensions=(
                        {"region": str(rerank_kwargs["aws_region_name"])}
                        if rerank_kwargs.get("aws_region_name")
                        else {}
                    ),
                )
                if tenant_id is not None
                else None
            )
            if charge_plan is None or charge_plan.rate_card is None:
                self._require_rerank_pricing(resolved_model_name)

            provider_started = False
            provider_request_id = attach_provider_request_correlation(rerank_kwargs, resolved_model_name)
            usage_event_key = f"llm_usage_{uuid.uuid4().hex}"
            provider_dispatch_attempt: ProviderDispatchAttempt | None = None
            try:
                provider_dispatch_attempt = await arm_provider_dispatch_accounting(
                    tenant_id=tenant_id,
                    model=resolved_model_name,
                    usage_event_key=usage_event_key,
                    budget_reservations=budget_reservations,
                    operation="rerank",
                    provider_request_id=provider_request_id,
                    charge_plan=charge_plan,
                    request_params=rerank_kwargs,
                    requested_model_name=self.model,
                    resolved_model_name=resolved_model_name,
                )
                provider_started = True
                response: Any = await litellm.arerank(**rerank_kwargs)
            except (asyncio.CancelledError, Exception) as exc:
                provider_outcome_uncertain = provider_started and not provider_rejection_proves_no_spend(
                    type(exc).__name__
                )
                logger.warning(
                    f"Rerank provider call failed for {resolved_model_name}: {exc}",
                    event="rerank.provider_call_failed",
                    data={
                        "model": resolved_model_name,
                        "tenant": tenant_id,
                        "error_type": type(exc).__name__,
                    },
                )
                # Record the failed usage event, then re-raise so callers see a
                # misconfigured rerank model (typo, wrong provider) instead of
                # silently dropping back to the unreranked fusion ordering.
                accounting = self._safe_record_rerank_usage(
                    tenant_id=tenant_id,
                    resolved_model=resolved_model_name,
                    requested_model=self.model,
                    response=None,
                    document_count=len(documents),
                    duration_ms=int((time.perf_counter() - start) * 1000),
                    success=False,
                    error_type=type(exc).__name__,
                    budget_reservations=budget_reservations,
                    provider_outcome_uncertain=provider_outcome_uncertain,
                    provider_request_id=provider_request_id,
                    usage_event_key=usage_event_key,
                    provider_dispatch_attempt=provider_dispatch_attempt,
                    charge_plan=charge_plan,
                )
                if isinstance(exc, asyncio.CancelledError):
                    await await_cancellation_safe(accounting)
                else:
                    await accounting
                raise
            await await_cancellation_safe(
                self._safe_record_rerank_usage(
                    tenant_id=tenant_id,
                    resolved_model=resolved_model_name,
                    requested_model=self.model,
                    response=response,
                    document_count=len(documents),
                    duration_ms=int((time.perf_counter() - start) * 1000),
                    success=True,
                    budget_reservations=budget_reservations,
                    usage_event_key=usage_event_key,
                    provider_dispatch_attempt=provider_dispatch_attempt,
                    charge_plan=charge_plan,
                )
            )
        except BaseException:
            await _release_budget_reservation_bundle(
                budget_reservations,
                model=resolved_model_name,
                operation="rerank",
                raise_on_exhaustion=False,
            )
            raise

        await _release_budget_reservation_bundle(
            budget_reservations,
            model=resolved_model_name,
            operation="rerank",
            raise_on_exhaustion=False,
        )

        # Map reranked results back to original documents
        reranked_docs = []

        for result in response.results:
            # Handle both object and dict responses
            if isinstance(result, dict):
                index = result.get("index")
                relevance_score = result.get("relevance_score")
            else:
                index = result.index
                relevance_score = result.relevance_score

            # result.index points to original document position. A malformed or
            # partial provider response (missing/non-int index, or index out of
            # range) must surface as a typed error naming the model rather than
            # an opaque TypeError/IndexError, mirroring the provider-call
            # failure path above.
            if not isinstance(index, int) or not (0 <= index < len(documents)):
                logger.warning(
                    f"Rerank response returned invalid document index {index!r} for {self.model}",
                    event="rerank.invalid_result_index",
                    data={"model": self.model, "index": index, "document_count": len(documents)},
                )
                raise VectorDBError(
                    message=(
                        f"Rerank model {self.model} returned an invalid document index "
                        f"{index!r} (expected 0 <= index < {len(documents)})"
                    ),
                    operation="rerank",
                )
            original_doc = documents[index]

            # Update score in metadata (metadata is now always a dict)
            if isinstance(original_doc.metadata, dict):
                original_doc.metadata["rerank_score"] = relevance_score
                original_doc.metadata["rerank_index"] = index

            reranked_docs.append(original_doc)

        logger.info(f"Reranked {len(documents)} → {len(reranked_docs)} documents using {self.model}")

        return reranked_docs


__all__ = ["LiteLLMReranker"]
