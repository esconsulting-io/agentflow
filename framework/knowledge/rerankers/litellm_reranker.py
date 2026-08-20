# pyright: reportOptionalIterable=false
"""
LiteLLM Reranker - Multi-provider reranking via LiteLLM

Supports multiple reranking providers:
- Cohere: cohere/rerank-english-v3.0
- Together AI: together_ai/rerank models
- Azure AI: azure_ai rerank models
- NVIDIA: hosted via infinity
- LiteLLM Proxy: Custom deployments

Replaces the no-op reranker with actual learned reranking.
"""

from decimal import Decimal
import time
import uuid

import litellm

from framework.budget.attempts import maximum_unit_priced_attempt_cost_usd
from framework.context.tool_context import get_tenant_id
from framework.knowledge.base import Document
from framework.knowledge.exceptions import VectorDBError
from framework.llm.litellm_service import (
    LLMUsageAccountingError,
    ModelPricingMissingError,
    _BudgetReservationBundle,
    _ProviderBudgetAttempt,
    _release_budget_reservation_bundle,
    check_and_reserve_tenant_capacity,  # noqa: F401 - temporary compatibility seam for legacy unit fixtures
    check_llm_rate_limit,
    mark_provider_budget_attempt_started,
    prepare_provider_budget_attempt_with_reservation,
    record_llm_usage_event,
)
from framework.llm.usage_helpers import rerank_input_pricing, usage_int
from framework.logging.enhanced_logger import get_logger
from framework.services.tenant_llm_service import resolve_tenant_api_key, resolve_tenant_model

logger = get_logger()


class LiteLLMReranker:
    """
    Reranker using LiteLLM's multi-provider rerank API.

    Usage:
        reranker = LiteLLMReranker(model="cohere/rerank-english-v3.0")

        reranked = await reranker.rerank(
            query="machine learning",
            documents=search_results,
            top_n=10
        )
    """

    def __init__(
        self,
        model: str = "cohere/rerank-english-v3.0",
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

        # Extract provider for custom_llm_provider parameter
        self.provider = None
        if "cohere" in model:
            self.provider = "cohere"
        elif "together" in model:
            self.provider = "together_ai"
        elif "azure" in model:
            self.provider = "azure_ai"

        logger.debug(f"LiteLLMReranker initialized with model: {model}")

    @classmethod
    def _rerank_pricing(cls, model: str) -> tuple[str, float] | None:
        pricing = rerank_input_pricing(model)
        return (pricing["basis"], pricing["rate"]) if pricing is not None else None

    @classmethod
    def _require_rerank_pricing(cls, model: str) -> None:
        if cls._rerank_pricing(model) is None:
            raise ModelPricingMissingError(model)

    @staticmethod
    def _input_token_upper_bound(query: str, documents: list[str]) -> int:
        values = [query, *documents]
        return sum(max(1, len(value.encode("utf-8"))) + 64 for value in values)

    @classmethod
    def _rerank_reservation_usd(cls, model: str, query: str, documents: list[str]) -> Decimal | None:
        pricing = rerank_input_pricing(model)
        if pricing is None:
            raise ModelPricingMissingError(model)
        if pricing["rate"] == 0:
            return None
        units = 1 if pricing["basis"] == "query" else cls._input_token_upper_bound(query, documents)
        return maximum_unit_priced_attempt_cost_usd(
            billable_units_upper_bound=units,
            cost_per_unit_usd=pricing["rate"],
        )

    async def _prepare_rerank_attempt(
        self,
        *,
        tenant_id: str | None,
        resolved_model: str,
        query: str,
        documents: list[str],
        event_key: str,
    ) -> _ProviderBudgetAttempt | None:
        reservation = self._rerank_reservation_usd(resolved_model, query, documents)
        if reservation is None:
            return None
        pricing = rerank_input_pricing(resolved_model)
        if pricing is None:
            raise ModelPricingMissingError(resolved_model)
        return await prepare_provider_budget_attempt_with_reservation(
            tenant_id=tenant_id,
            context=None,
            event_key=event_key,
            requested_model=self.model,
            resolved_model=resolved_model,
            reservation_usd=reservation,
            operation="rerank",
            service_tier=None,
            pricing_version=pricing["pricing_version"],
        )

    async def _record_rerank_usage(
        self,
        *,
        tenant_id: str | None,
        resolved_model: str,
        response,
        document_count: int,
        duration_ms: int,
        success: bool,
        error_type: str | None = None,
        budget_reservations: _BudgetReservationBundle | None = None,
        usage_event_key: str | None = None,
        provider_budget_attempt: _ProviderBudgetAttempt | None = None,
    ) -> None:
        usage = getattr(response, "usage", None) if response is not None else None
        input_tokens = usage_int(usage, "prompt_tokens", "input_tokens", "total_tokens") if usage else 0
        search_units = usage_int(usage, "search_units", "search_unit", "num_queries") if usage else 0
        pricing = rerank_input_pricing(resolved_model)
        if pricing is None and (input_tokens > 0 or search_units > 0 or success):
            raise ModelPricingMissingError(resolved_model)
        pricing_basis = pricing["basis"] if pricing else "missing"
        billable_units = input_tokens
        if pricing and pricing["basis"] == "token":
            cost = input_tokens * pricing["rate"] if input_tokens > 0 else 0.0
        elif pricing and pricing["basis"] == "query":
            # Cohere-style rerank pricing is per query/search unit, not per input token.
            billable_search_units = search_units or (1 if success else 0)
            billable_units = billable_search_units
            cost = billable_search_units * pricing["rate"]
        else:
            cost = 0.0

        await record_llm_usage_event(
            tenant_id=tenant_id,
            context=None,
            model=resolved_model,
            input_tokens=input_tokens,
            output_tokens=0,
            cached_tokens=0,
            cache_write_tokens=0,
            input_cost_usd=cost,
            total_cost_usd=cost,
            pricing_version=pricing["pricing_version"] if pricing is not None else None,
            pricing_basis={
                **pricing,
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
            },
            duration_ms=duration_ms,
            usage_event_key=usage_event_key,
            success=success,
            error_type=error_type,
            metadata={
                "operation": "rerank",
                "document_count": document_count,
                "pricing_basis": pricing_basis,
                "search_units": search_units,
            },
            budget_reservations=budget_reservations,
            provider_budget_attempt=provider_budget_attempt,
        )

    async def _safe_record_rerank_usage(self, **kwargs) -> None:
        try:
            await self._record_rerank_usage(**kwargs)
        except LLMUsageAccountingError:
            raise
        except Exception as exc:  # noqa: BLE001 — non-budget usage tracking remains best-effort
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

        start = time.perf_counter()
        # Prepare documents for reranking
        # LiteLLM rerank accepts either strings or dicts with "text" key
        doc_texts = [doc.content for doc in documents]

        resolved_model = await resolve_tenant_model(tenant_id, self.model)
        resolved_model_name = resolved_model.model
        self._require_rerank_pricing(resolved_model_name)

        # Keep every post-reservation await inside this block so API-key
        # resolution, provider calls, and best-effort usage recording all leave
        # through the reservation cleanup path.
        budget_reservations = _BudgetReservationBundle()
        try:
            await check_llm_rate_limit(tenant_id)
            rerank_kwargs: dict = {
                "model": resolved_model_name,
                "query": query,
                "documents": doc_texts,
                "top_n": top_n,
                "custom_llm_provider": resolved_model_name.split("/", 1)[0],
                "return_documents": self.return_documents,
            }

            try:
                api_key = await resolve_tenant_api_key(tenant_id, resolved_model_name)
            except Exception as exc:
                logger.warning(
                    f"Rerank API key resolution failed for {resolved_model_name}: {exc}",
                    event="rerank.api_key_resolution_failed",
                    data={"model": resolved_model_name, "tenant": tenant_id},
                )
                raise
            if api_key:
                rerank_kwargs["api_key"] = api_key

            usage_event_key = f"llm_usage_{uuid.uuid4().hex}"
            provider_budget_attempt = await self._prepare_rerank_attempt(
                tenant_id=tenant_id,
                resolved_model=resolved_model_name,
                query=query,
                documents=doc_texts,
                event_key=usage_event_key,
            )
            await mark_provider_budget_attempt_started(provider_budget_attempt)

            try:
                response = await litellm.arerank(**rerank_kwargs, num_retries=0)
            except Exception as exc:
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
                await self._safe_record_rerank_usage(
                    tenant_id=tenant_id,
                    resolved_model=resolved_model_name,
                    response=None,
                    document_count=len(documents),
                    duration_ms=int((time.perf_counter() - start) * 1000),
                    success=False,
                    error_type=type(exc).__name__,
                    budget_reservations=budget_reservations,
                    usage_event_key=usage_event_key,
                    provider_budget_attempt=provider_budget_attempt,
                )
                raise
            await self._safe_record_rerank_usage(
                tenant_id=tenant_id,
                resolved_model=resolved_model_name,
                response=response,
                document_count=len(documents),
                duration_ms=int((time.perf_counter() - start) * 1000),
                success=True,
                budget_reservations=budget_reservations,
                usage_event_key=usage_event_key,
                provider_budget_attempt=provider_budget_attempt,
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
