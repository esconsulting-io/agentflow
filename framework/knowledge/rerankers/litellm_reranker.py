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

import litellm

from framework.billing.pricing import PRICING_VERSION
from framework.context.tool_context import get_tenant_id
from framework.knowledge.base import BaseReranker, Document
from framework.llm.litellm_service import (
    ModelPricingMissingError,
    check_and_reserve_tenant_capacity,
    record_llm_usage_event,
    record_tenant_spend,
    record_user_spend,
    resolve_usage_user_id,
)
from framework.logging.enhanced_logger import get_logger

logger = get_logger()


class LiteLLMReranker(BaseReranker):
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

    @staticmethod
    def _usage_int(usage, *keys: str) -> int:
        for key in keys:
            value = usage.get(key) if isinstance(usage, dict) else getattr(usage, key, None)
            if isinstance(value, bool):
                return int(value)
            if isinstance(value, (int, float)):
                return int(value)
        return 0

    @staticmethod
    def _model_cost_candidates(model: str) -> list[str]:
        candidates = [model, model.lower()]
        if "/" in model:
            suffix = model.rsplit("/", 1)[1]
            candidates.extend([suffix, suffix.lower()])
        return list(dict.fromkeys(candidates))

    @classmethod
    def _rerank_pricing(cls, model: str) -> tuple[str, float] | None:
        for candidate in cls._model_cost_candidates(model):
            data = litellm.model_cost.get(candidate, {})
            token_rate = data.get("input_cost_per_token")
            if isinstance(token_rate, (int, float)) and token_rate > 0:
                return "token", float(token_rate)
            for rate_key in ("input_cost_per_query", "input_cost_per_search_unit"):
                query_rate = data.get(rate_key)
                if isinstance(query_rate, (int, float)) and query_rate > 0:
                    return "query", float(query_rate)
            if isinstance(token_rate, (int, float)) and token_rate == 0:
                return "token", 0.0
        return None

    @classmethod
    def _require_rerank_pricing(cls, model: str) -> None:
        if cls._rerank_pricing(model) is None:
            raise ModelPricingMissingError(model)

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
    ) -> None:
        usage = getattr(response, "usage", None) if response is not None else None
        input_tokens = self._usage_int(usage, "prompt_tokens", "input_tokens", "total_tokens") if usage else 0
        search_units = self._usage_int(usage, "search_units", "search_unit", "num_queries") if usage else 0
        pricing = self._rerank_pricing(resolved_model)
        pricing_basis = pricing[0] if pricing else "missing"
        if pricing and pricing[0] == "token":
            cost = input_tokens * pricing[1] if input_tokens > 0 else 0.0
        elif pricing and pricing[0] == "query":
            # Cohere-style rerank pricing is per query/search unit, not per input token.
            billable_search_units = search_units or (1 if success else 0)
            cost = billable_search_units * pricing[1]
        else:
            cost = 0.0

        if pricing is None:
            logger.warning(
                f"Rerank pricing missing for {resolved_model}; recording usage with zero cost.",
                event="rerank.pricing_missing",
                data={"model": resolved_model, "tenant": tenant_id, "input_tokens": input_tokens},
            )

        await record_tenant_spend(tenant_id, cost)
        await record_user_spend(tenant_id, resolve_usage_user_id(), cost)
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
            pricing_version=PRICING_VERSION,
            duration_ms=duration_ms,
            success=success,
            error_type=error_type,
            metadata={
                "operation": "rerank",
                "document_count": document_count,
                "pricing_basis": pricing_basis,
                "search_units": search_units,
            },
        )

    async def _safe_record_rerank_usage(self, **kwargs) -> None:
        try:
            await self._record_rerank_usage(**kwargs)
        except Exception as exc:  # noqa: BLE001 — usage tracking must not break optional reranking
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

        try:
            import time

            start = time.perf_counter()
            # Prepare documents for reranking
            # LiteLLM rerank accepts either strings or dicts with "text" key
            doc_texts = [doc.content for doc in documents]

            from framework.services.tenant_llm_service import resolve_tenant_api_key, resolve_tenant_model

            resolved_model = await resolve_tenant_model(tenant_id, self.model, use_case="rerank")
            self._require_rerank_pricing(resolved_model.model)
            await check_and_reserve_tenant_capacity(tenant_id)

            rerank_kwargs: dict = {
                "model": resolved_model.model,
                "query": query,
                "documents": doc_texts,
                "top_n": top_n,
                "custom_llm_provider": resolved_model.model.split("/", 1)[0],
                "return_documents": self.return_documents,
            }

            api_key = await resolve_tenant_api_key(tenant_id, resolved_model.model)
            if api_key:
                rerank_kwargs["api_key"] = api_key

            try:
                response = await litellm.arerank(**rerank_kwargs)
            except Exception as exc:
                await self._safe_record_rerank_usage(
                    tenant_id=tenant_id,
                    resolved_model=resolved_model.model,
                    response=None,
                    document_count=len(documents),
                    duration_ms=int((time.perf_counter() - start) * 1000),
                    success=False,
                    error_type=type(exc).__name__,
                )
                raise
            await self._safe_record_rerank_usage(
                tenant_id=tenant_id,
                resolved_model=resolved_model.model,
                response=response,
                document_count=len(documents),
                duration_ms=int((time.perf_counter() - start) * 1000),
                success=True,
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

                # result.index points to original document position
                original_doc = documents[index]

                # Update score in metadata (metadata is now always a dict)
                if isinstance(original_doc.metadata, dict):
                    original_doc.metadata["rerank_score"] = relevance_score
                    original_doc.metadata["rerank_index"] = index

                reranked_docs.append(original_doc)

            logger.info(f"Reranked {len(documents)} → {len(reranked_docs)} documents using {self.model}")

            return reranked_docs

        except RuntimeError:
            raise  # BYOK / budget errors must reach the caller
        except Exception as e:  # noqa: BLE001 — reranking is optional; degrade to unreranked results on API failure
            logger.error(f"LiteLLM reranking failed, returning unreranked results: {e}", exc_info=True)
            return documents[:top_n]


__all__ = ["LiteLLMReranker"]
