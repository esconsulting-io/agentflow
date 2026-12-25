# pyright: reportOptionalIterable=false
"""Learned reranking through the tenant's exact eligible model and captured prices."""

import asyncio
from datetime import datetime, timezone
from decimal import Decimal
import math
import time
from typing import Any
import uuid

from agentflow_core.budget.provider_dispatch_attempt import ProviderDispatchAttempt
from agentflow_core.context.tool_context import get_tenant_id
from agentflow_core.knowledge.base import Document
from agentflow_core.knowledge_errors import VectorDBError
from agentflow_core.llm.billing.dispatch_admission import arm_provider_dispatch_accounting
from agentflow_core.llm.billing.errors import LLMUsageAccountingError, ModelPricingMissingError
from agentflow_core.llm.billing.pricing import CostBreakdown
from agentflow_core.llm.billing.provider_charge_plan import ProviderChargePlan, capture_provider_charge_plan
from agentflow_core.llm.billing.provider_rate_cards import price_provider_rate_card
from agentflow_core.llm.billing.provider_usage_pricing import (
    apply_estimated_ceiling,
    captured_rate_card_dimensions,
    estimated_ceiling_breakdown,
    rate_card_accounting_model_name,
    response_model_name,
)
from agentflow_core.llm.billing.usage_recording import (
    record_llm_usage_event,
    record_provider_attempt_failure,
    require_provider_execution_accounting,
)
from agentflow_core.llm.litellm_service import (
    admit_llm_request,
    attach_provider_request_correlation,
)
from agentflow_core.llm.operation_catalog import DEFAULT_RERANKER_MODEL
from agentflow_core.llm.providers.errors import provider_rejection_proves_no_spend
from agentflow_core.llm.tenant_resolution import resolve_tenant_litellm_credentials, resolve_tenant_model
from agentflow_core.llm.usage_helpers import rerank_input_pricing, usage_field, usage_int
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.usage_contracts.execution_charges import BillableLineItem, ExecutionCharge
from agentflow_core.utils.async_tasks import await_cancellation_safe

logger = get_logger()


def _rerank_ceiling(
    requested_model: str,
    charge_plan: ProviderChargePlan | None,
    *,
    input_tokens: int,
    model: str,
    tenant_id: str | None,
):
    """Bound a performed rerank whose served model has no exact price, instead of raising after the spend."""
    return apply_estimated_ceiling(
        estimated_ceiling_breakdown(
            requested_model_name=requested_model,
            charge_plan=charge_plan,
            input_tokens=input_tokens,
        ),
        exc=ModelPricingMissingError(model),
        model=model,
        tenant_id=tenant_id,
        operation="rerank",
    )


def _durable_pricing_basis(
    *,
    ceiling,
    charge_plan: ProviderChargePlan | None,
    pricing,
    billable_units: int,
    meter: str,
    document_count: int,
    search_units: int,
) -> dict:
    """The pricing basis stored with a rerank usage event: estimated ceiling, captured rate card, catalog or missing."""
    return (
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


def _rerank_charge(
    *,
    success: bool,
    pricing,
    pricing_basis: str,
    charge_plan: ProviderChargePlan | None,
    accounting_model: str,
    requested_model: str,
    tenant_id: str | None,
    usage,
    input_tokens: int,
    search_units: int,
    ceiling,
):
    """Price one rerank: cost, charge, rate card, meter and billable units, and the ceiling when no meter prices it."""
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
            ceiling = _rerank_ceiling(
                requested_model, charge_plan, input_tokens=input_tokens, model=accounting_model, tenant_id=tenant_id
            )
        else:
            meter = card_meter
            execution_charge = price_provider_rate_card(
                rate_card=charge_plan.rate_card,
                model=accounting_model,
                operation=charge_plan.operation,
                request_dimensions=captured_rate_card_dimensions(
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
    return cost, execution_charge, rate_card_id, meter, billable_units, ceiling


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
        provider_outcome_uncertain: bool = False,
        usage_event_key: str | None = None,
        provider_dispatch_attempt: ProviderDispatchAttempt | None = None,
        charge_plan: ProviderChargePlan | None = None,
    ) -> None:
        requested_model = requested_model or self.model
        served_model = response_model_name(response, resolved_model) if response is not None else resolved_model
        accounting_model = (
            rate_card_accounting_model_name(served_model, charge_plan=charge_plan)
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
            ceiling = _rerank_ceiling(
                requested_model, charge_plan, input_tokens=input_tokens, model=accounting_model, tenant_id=tenant_id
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
        cost, execution_charge, rate_card_id, meter, billable_units, ceiling = _rerank_charge(
            success=success,
            pricing=pricing,
            pricing_basis=pricing_basis,
            charge_plan=charge_plan,
            accounting_model=accounting_model,
            requested_model=requested_model,
            tenant_id=tenant_id,
            usage=usage,
            input_tokens=input_tokens,
            search_units=search_units,
            ceiling=ceiling,
        )

        metadata = {
            "operation": "rerank",
            "document_count": document_count,
            "pricing_basis": pricing_basis,
            "search_units": search_units,
        }
        durable_pricing_basis = _durable_pricing_basis(
            ceiling=ceiling,
            charge_plan=charge_plan,
            pricing=pricing,
            billable_units=billable_units,
            meter=meter,
            document_count=document_count,
            search_units=search_units,
        )
        if provider_outcome_uncertain:
            await record_provider_attempt_failure(
                tenant_id=tenant_id,
                context=None,
                model=resolved_model,
                operation="rerank",
                usage_event_key=usage_event_key or f"llm_usage_{uuid.uuid4().hex}",
                duration_ms=duration_ms,
                no_spend_proven=False,
                error_type=error_type or "ProviderOutcomeUncertain",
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
            raise LLMUsageAccountingError("Rerank usage could not be durably recorded")

    async def _safe_record_rerank_usage(self, **kwargs) -> None:
        try:
            await self._record_rerank_usage(**kwargs)
        except LLMUsageAccountingError:
            raise
        except Exception as exc:  # noqa: BLE001 — non-budget usage tracking remains best-effort
            if kwargs.get("success") or kwargs.get("provider_outcome_uncertain"):
                raise LLMUsageAccountingError("Rerank usage could not be durably recorded") from exc
            logger.warning(
                f"Rerank usage recording failed ({type(exc).__name__})",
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

        await admit_llm_request(tenant_id)
        rerank_kwargs: dict = {
            "model": resolved_model_name,
            "query": query,
            "documents": doc_texts,
            "top_n": top_n,
            "return_documents": self.return_documents,
        }

        try:
            credentials = await resolve_tenant_litellm_credentials(tenant_id, resolved_model_name)
        except Exception as exc:
            logger.warning(
                f"Rerank API key resolution failed for {resolved_model_name} ({type(exc).__name__})",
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
                    {"region": str(rerank_kwargs["aws_region_name"])} if rerank_kwargs.get("aws_region_name") else {}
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
        from agentflow_core.llm.providers.litellm_transport import (  # noqa: PLC0415  # LAYER-1[optional-sdk]: load LiteLLM only when a rerank request is sent
            send_rerank,
        )

        provider_dispatch_attempt: ProviderDispatchAttempt | None = None
        try:
            provider_dispatch_attempt = await arm_provider_dispatch_accounting(
                tenant_id=tenant_id,
                model=resolved_model_name,
                usage_event_key=usage_event_key,
                operation="rerank",
                provider_request_id=provider_request_id,
                charge_plan=charge_plan,
                request_params=rerank_kwargs,
                requested_model_name=self.model,
                resolved_model_name=resolved_model_name,
            )
            provider_started = True
            response: Any = await send_rerank(rerank_kwargs)
        except (asyncio.CancelledError, Exception) as exc:
            provider_outcome_uncertain = provider_started and not provider_rejection_proves_no_spend(exc)
            logger.warning(
                f"Rerank provider call failed for {resolved_model_name} ({type(exc).__name__})",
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
                provider_outcome_uncertain=provider_outcome_uncertain,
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
                usage_event_key=usage_event_key,
                provider_dispatch_attempt=provider_dispatch_attempt,
                charge_plan=charge_plan,
            )
        )

        reranked_docs = self._apply_rerank_results(response, documents)

        logger.info(f"Reranked {len(documents)} → {len(reranked_docs)} documents using {self.model}")

        return reranked_docs

    def _apply_rerank_results(self, response: Any, documents: list[Document]) -> list[Document]:
        """Validate every returned index and score, then order the documents and stamp their rerank metadata."""
        # Map reranked results back to original documents
        ranked_results: list[tuple[int, float | int]] = []
        seen_indices: set[int] = set()

        for result in response.results:
            index = usage_field(result, "index")
            relevance_score = usage_field(result, "relevance_score")
            if type(index) is not int or not (0 <= index < len(documents)):
                raise VectorDBError(
                    message=(
                        f"Rerank model {self.model} returned an invalid document index "
                        f"(expected 0 <= index < {len(documents)})"
                    ),
                    operation="rerank",
                )
            if index in seen_indices:
                raise VectorDBError(
                    message=f"Rerank model {self.model} returned a duplicate document index",
                    operation="rerank",
                )
            if type(relevance_score) not in (int, float) or not -math.inf < relevance_score < math.inf:
                raise VectorDBError(
                    message=f"Rerank model {self.model} returned an invalid relevance score",
                    operation="rerank",
                )
            seen_indices.add(index)
            ranked_results.append((index, relevance_score))

        # Validate the complete response before changing shared candidate metadata.
        reranked_docs = []
        for index, relevance_score in ranked_results:
            original_doc = documents[index]

            # Update score in metadata (metadata is now always a dict)
            if isinstance(original_doc.metadata, dict):
                original_doc.metadata["rerank_score"] = relevance_score
                original_doc.metadata["rerank_index"] = index

            reranked_docs.append(original_doc)
        return reranked_docs


__all__ = ["LiteLLMReranker"]
