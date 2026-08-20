"""
LiteLLM Embedder - Multi-provider embeddings via LiteLLM

Supports 100+ embedding providers through LiteLLM:
- OpenAI (text-embedding-3-small, text-embedding-ada-002)
- Cohere (embed-english-v3.0, embed-multilingual-v3.0)
- AWS Bedrock (amazon.titan-embed-text-v1)
- Azure OpenAI (custom deployments)
- Vertex AI (textembedding-gecko)
- Voyage AI (voyage-01, voyage-02)
- And many more...

Benefits:
- Consistent API across all supported providers
- Better embedding quality (state-of-the-art models)
- No local model downloads
- Automatic retry and error handling
- Cost tracking built-in
"""

import asyncio
from collections import OrderedDict
from decimal import Decimal
import time
from typing import TYPE_CHECKING, Any
import uuid

import litellm

from framework.budget.attempts import maximum_unit_priced_attempt_cost_usd
from framework.context.tool_context import get_tenant_id
from framework.knowledge.base import BaseEmbedder
from framework.llm.litellm_errors import is_litellm_exception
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
from framework.llm.usage_helpers import (
    embedding_input_cost_per_token,
    embedding_input_pricing,
    model_cost_candidates,
    usage_int,
)
from framework.logging.enhanced_logger import get_logger
from framework.services.tenant_llm_service import resolve_tenant_api_key, resolve_tenant_model

if TYPE_CHECKING:
    from framework.services.tenant_llm_service import ResolvedTenantModel

logger = get_logger()


class LiteLLMEmbedder(BaseEmbedder):
    """
    Embedder using LiteLLM for multi-provider support.

    Usage:
        # OpenAI (default)
        embedder = LiteLLMEmbedder()

        # Cohere
        embedder = LiteLLMEmbedder(model="cohere/embed-english-v3.0")

        # Bedrock
        embedder = LiteLLMEmbedder(model="bedrock/amazon.titan-embed-text-v1")
    """

    _QUERY_CACHE_MAX_SIZE = 2048

    def __init__(
        self,
        model: str = "openai/text-embedding-3-small",
        dimensions: int | None = None,
        encoding_format: str = "float",
    ):
        """
        Initialize LiteLLM embedder.

        Args:
            model: LiteLLM model identifier (e.g., "openai/text-embedding-3-small")
            dimensions: Optional output dimensions (for models that support it)
            encoding_format: Encoding format ("float" or "base64")
        """
        self.model = model
        self.dimensions = dimensions
        self.encoding_format = encoding_format
        self._embedding_dim = dimensions or self._default_dimension(model)

        # Detect if model supports asymmetric embeddings
        self.supports_input_type = self._check_input_type_support(model)

        # LRU cache for query embeddings, keyed by (model, query). Including
        # the model in the key keeps stale entries from being returned if the
        # embedder's model attribute is rotated in place — entries cached
        # against the old model simply won't match the new key and sit
        # unused until LRU eviction clears them.
        self._query_cache: OrderedDict[tuple[str, str], list[float]] = OrderedDict()

        logger.debug(f"LiteLLMEmbedder initialized with model: {model}")

    def _emit_cache_metric(self, *, hit: bool) -> None:
        """Emit a hit/miss counter for the per-embedder query LRU cache.

        Fire-and-forget: any failure in the metrics pipeline must not break
        an embedding call, so every exception path is swallowed. Tagged with
        the configured model so dashboards can split hit rate by provider.
        """
        try:
            from framework.observability.metrics import MetricsClient

            outcome = "hit" if hit else "miss"
            MetricsClient.get().increment(
                "embedder.query_cache",
                tags=[f"model:{self.model}", f"outcome:{outcome}"],
            )
        except Exception:  # noqa: BLE001 — fire-and-forget: a broken metrics client must never break embeddings
            pass

    def _check_input_type_support(self, model: str) -> bool:
        """
        Check if model supports input_type parameter for asymmetric embeddings.

        Providers that support it:
        - Cohere: input_type="search_document" | "search_query"
        - Voyage AI: input_type="document" | "query"
        - Some others

        Providers that don't:
        - OpenAI: Symmetric only
        - Bedrock Titan: Symmetric only
        """
        model_lower = model.lower()

        return bool("cohere" in model_lower or "voyage" in model_lower)

    @classmethod
    def _require_embedding_pricing(cls, model: str) -> None:
        if embedding_input_cost_per_token(model) is None:
            raise ModelPricingMissingError(model)

    @staticmethod
    def _input_token_upper_bound(inputs: list[str]) -> int:
        """Bound provider tokenization by UTF-8 bytes plus item framing."""

        return sum(max(1, len(value.encode("utf-8"))) + 64 for value in inputs)

    @classmethod
    def _embedding_reservation_usd(cls, model: str, inputs: list[str]) -> Decimal | None:
        pricing = embedding_input_pricing(model)
        if pricing is None:
            raise ModelPricingMissingError(model)
        if pricing["rate"] == 0:
            return None
        return maximum_unit_priced_attempt_cost_usd(
            billable_units_upper_bound=cls._input_token_upper_bound(inputs),
            cost_per_unit_usd=pricing["rate"],
        )

    async def _prepare_embedding_attempt(
        self,
        *,
        tenant_id: str | None,
        resolved_model: str,
        inputs: list[str],
        event_key: str,
    ) -> _ProviderBudgetAttempt | None:
        reservation = self._embedding_reservation_usd(resolved_model, inputs)
        if reservation is None:
            return None
        pricing = embedding_input_pricing(resolved_model)
        if pricing is None:  # Defensive parity with the reservation helper.
            raise ModelPricingMissingError(resolved_model)
        return await prepare_provider_budget_attempt_with_reservation(
            tenant_id=tenant_id,
            context=None,
            event_key=event_key,
            requested_model=self.model,
            resolved_model=resolved_model,
            reservation_usd=reservation,
            operation="embedding",
            service_tier=None,
            pricing_version=pricing["pricing_version"],
        )

    async def _record_embedding_usage(
        self,
        *,
        tenant_id: str | None,
        resolved_model: str,
        response: Any | None,
        input_count: int,
        input_type: str | None,
        duration_ms: int,
        success: bool,
        error_type: str | None = None,
        budget_reservations: _BudgetReservationBundle | None = None,
        usage_event_key: str | None = None,
        provider_budget_attempt: _ProviderBudgetAttempt | None = None,
    ) -> None:
        """Record spend + emit a usage event. Best-effort: callers wrap in
        try/except so a transient Redis/DB blip can't discard a successful
        embedding result.

        Cost and the recorded model name are pinned to ``resolved_model`` so
        BYO tenant policy remaps are billed against the model the provider
        actually served, not the one the caller requested."""
        usage = getattr(response, "usage", None) if response is not None else None
        input_tokens = usage_int(usage, "prompt_tokens", "input_tokens", "total_tokens") if usage else 0
        pricing = embedding_input_pricing(resolved_model)
        if input_tokens > 0 and pricing is None:
            raise ModelPricingMissingError(resolved_model)
        rate = pricing["rate"] if pricing is not None else None
        cost = input_tokens * rate if rate is not None and input_tokens > 0 else 0.0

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
                "billable_units": input_tokens,
                "embedding_input_count": input_count,
                "input_type": input_type,
                "operation": "embedding",
            }
            if pricing is not None
            else {
                "pricing_source": "missing",
                "embedding_input_count": input_count,
                "input_type": input_type,
                "operation": "embedding",
            },
            duration_ms=duration_ms,
            usage_event_key=usage_event_key,
            success=success,
            error_type=error_type,
            metadata={
                "operation": "embedding",
                "embedding_input_count": input_count,
                "input_type": input_type,
                "dimensions": self.dimensions,
                "pricing_source": "litellm.model_cost",
            },
            budget_reservations=budget_reservations,
            provider_budget_attempt=provider_budget_attempt,
        )

    async def _safe_record_embedding_usage(
        self,
        *,
        tenant_id: str | None,
        resolved_model: str,
        response: Any | None,
        input_count: int,
        input_type: str | None,
        duration_ms: int,
        success: bool,
        error_type: str | None = None,
        budget_reservations: _BudgetReservationBundle | None = None,
        usage_event_key: str | None = None,
        provider_budget_attempt: _ProviderBudgetAttempt | None = None,
    ) -> None:
        """Swallow usage-tracking failures on the success path so a
        transient spend/Redis error never discards a valid embedding
        result. The chat-completion path applies the same guard around
        `record_llm_usage_event`; mirror it here."""
        try:
            await self._record_embedding_usage(
                tenant_id=tenant_id,
                resolved_model=resolved_model,
                response=response,
                input_count=input_count,
                input_type=input_type,
                duration_ms=duration_ms,
                success=success,
                error_type=error_type,
                budget_reservations=budget_reservations,
                usage_event_key=usage_event_key,
                provider_budget_attempt=provider_budget_attempt,
            )
        except LLMUsageAccountingError:
            raise
        except Exception as exc:  # noqa: BLE001 — non-budget usage tracking remains best-effort
            logger.warning(
                f"Embedding usage recording failed (non-fatal): {exc}",
                event="embedding.usage_recording_failed",
                data={"model": resolved_model, "tenant": tenant_id},
            )

    @staticmethod
    def _default_dimension(model: str) -> int:
        """Return the known embedding dimension for a model, or a safe default.

        Prefer LiteLLM's model metadata when available to avoid stale hardcoded
        mappings as providers add new embedding model variants.
        """
        # Prefer LiteLLM metadata first (works for provider-prefixed model ids too).
        for candidate in model_cost_candidates(model):
            data = litellm.model_cost.get(candidate, {})
            output_vector_size = data.get("output_vector_size")
            if isinstance(output_vector_size, int) and output_vector_size > 0:
                return output_vector_size

        m = model.lower()
        if "text-embedding-3-large" in m:
            return 3072
        if "text-embedding-3-small" in m or "text-embedding-ada-002" in m:
            return 1536
        if "cohere" in m:
            return 1024
        if "voyage" in m:
            return 1024
        if "titan-embed-text-v2" in m:
            return 1024
        if "titan-embed-image-v1" in m:
            return 1024
        if "titan-embed" in m:
            return 1536
        return 768

    async def initialize(self) -> None:
        """Initialize embedder (no-op — dimension is resolved from model name)."""

    async def embed_documents(self, documents: list[str], batch_size: int = 256) -> list[list[float]]:
        """
        Embed a list of documents using LiteLLM with automatic batching.

        Uses input_type="search_document" for asymmetric embedding models (Cohere, Voyage).
        Large document lists are split into batches to avoid API payload limits
        (OpenAI max: 2048 items per call).

        Args:
            documents: List of text documents to embed
            batch_size: Max documents per API call (default: 256)

        Returns:
            List of embedding vectors
        """
        if not documents:
            return []

        try:
            tenant_id = get_tenant_id()
            # Resolve the BYO-policy model once per request — `_embed_batch`
            # consumes the result so an N-batch fan-out doesn't replay the
            # tenant lookup N times. Keeps batches in lockstep with whatever
            # model the policy actually picks. Resolve *before* the pricing
            # guard so a BYO remap to an unpriced model is rejected at
            # preflight (the post-call cost recorder uses the resolved name).
            resolved_model = await resolve_tenant_model(tenant_id, self.model)
            # Reserve budget + RPM capacity once per logical request, not per
            # provider batch. Per-batch reservation would consume one shared
            # rate-limit slot per chunk, so a single ``embed_documents`` call
            # that splits into N batches would burn N RPM tokens and trip the
            # tenant cap ~N× sooner than the chat-completion path. The chat
            # path also gates once at the top of the request — mirror it here.
            self._require_embedding_pricing(resolved_model.model)
            await check_llm_rate_limit(tenant_id)
            budget_reservations = _BudgetReservationBundle()
            try:
                # Split into batches to avoid API payload limits
                batches = [documents[i : i + batch_size] for i in range(0, len(documents), batch_size)]

                if len(batches) == 1:
                    return await self._embed_batch(batches[0], tenant_id=tenant_id, resolved_model=resolved_model)

                # Multiple batches — run concurrently with bounded parallelism
                from framework.knowledge.internals.concurrency import semaphore_gather

                batch_results = await semaphore_gather(
                    *[self._embed_batch(b, tenant_id=tenant_id, resolved_model=resolved_model) for b in batches],
                    max_concurrent=5,
                )
            finally:
                await _release_budget_reservation_bundle(
                    budget_reservations,
                    model=resolved_model.model,
                    operation="embedding",
                    raise_on_exhaustion=False,
                )

            # Flatten results preserving order
            embeddings: list[list[float]] = []
            for batch_embs in batch_results:
                embeddings.extend(batch_embs)

            logger.debug(f"Embedded {len(documents)} documents in {len(batches)} batches via LiteLLM ({self.model})")

            return embeddings

        except RuntimeError:
            raise  # BYOK / budget errors must reach the caller
        except Exception as e:
            # Preserve the original exception type so downstream
            # classification + retry can act: typed litellm provider errors
            # (RateLimitError / ServiceUnavailableError / AuthenticationError /
            # Timeout) and framework budget errors (TenantBudgetExceeded etc.,
            # which subclass RuntimeError) must reach the caller unchanged.
            # Flattening to a bare RuntimeError makes retry_manager's
            # retry_if_exception_type miss the transient-error types.
            logger.error(f"LiteLLM embedding failed: {e}", exc_info=True)
            if is_litellm_exception(e):
                raise
            raise RuntimeError(f"Failed to generate embeddings with {self.model}: {e}") from e

    async def _embed_batch(
        self,
        documents: list[str],
        *,
        tenant_id: str | None,
        resolved_model: "ResolvedTenantModel",
    ) -> list[list[float]]:
        """Embed a single batch of documents.

        Budget + rate-limit reservation and tenant-model resolution are
        performed by the caller (``embed_documents``) once per logical
        request, so that an N-batch call doesn't consume N rate-limit slots
        or fan out N redundant model-resolution lookups.
        """

        kwargs = {
            "model": resolved_model.model,
            "input": documents,
            "encoding_format": self.encoding_format,
        }

        if self.dimensions:
            kwargs["dimensions"] = self.dimensions

        # Add input_type for asymmetric models (improves recall 10-15%)
        if self.supports_input_type:
            if "cohere" in resolved_model.model.lower():
                kwargs["input_type"] = "search_document"
            elif "voyage" in resolved_model.model.lower():
                kwargs["input_type"] = "document"

        request_start = time.perf_counter()
        tenant_api_key = await resolve_tenant_api_key(tenant_id, resolved_model.model)
        if tenant_api_key:
            kwargs["api_key"] = tenant_api_key
        usage_event_key = f"llm_usage_{uuid.uuid4().hex}"
        provider_budget_attempt = await self._prepare_embedding_attempt(
            tenant_id=tenant_id,
            resolved_model=resolved_model.model,
            inputs=documents,
            event_key=usage_event_key,
        )
        await mark_provider_budget_attempt_started(provider_budget_attempt)
        try:
            response = await litellm.aembedding(**kwargs, num_retries=0)
        except Exception as exc:
            await self._safe_record_embedding_usage(
                tenant_id=tenant_id,
                resolved_model=resolved_model.model,
                response=None,
                input_count=len(documents),
                input_type=kwargs.get("input_type"),
                duration_ms=int((time.perf_counter() - request_start) * 1000),
                success=False,
                error_type=type(exc).__name__,
                usage_event_key=usage_event_key,
                provider_budget_attempt=provider_budget_attempt,
            )
            raise
        await self._safe_record_embedding_usage(
            tenant_id=tenant_id,
            resolved_model=resolved_model.model,
            response=response,
            input_count=len(documents),
            input_type=kwargs.get("input_type"),
            duration_ms=int((time.perf_counter() - request_start) * 1000),
            success=True,
            usage_event_key=usage_event_key,
            provider_budget_attempt=provider_budget_attempt,
        )
        return [item["embedding"] for item in response.data]

    def _query_embedding_kwargs(self, resolved_model: str, inputs: list[str]) -> dict[str, Any]:
        kwargs: dict[str, Any] = {
            "model": resolved_model,
            "input": inputs,
            "encoding_format": self.encoding_format,
        }

        if self.dimensions:
            kwargs["dimensions"] = self.dimensions

        if self.supports_input_type:
            if "cohere" in resolved_model.lower():
                kwargs["input_type"] = "search_query"
            elif "voyage" in resolved_model.lower():
                kwargs["input_type"] = "query"

        return kwargs

    async def _embed_query_resolved(
        self,
        query: str,
        *,
        tenant_id: str | None,
        resolved_model: "ResolvedTenantModel",
        emit_cache_metric: bool = True,
        reserve_budget: bool = True,
    ) -> list[float]:
        if not query or not query.strip():
            return []

        cache_key = (resolved_model.model, query)
        cached = self._query_cache.get(cache_key)
        if cached is not None:
            self._query_cache.move_to_end(cache_key)
            if emit_cache_metric:
                self._emit_cache_metric(hit=True)
            return list(cached)
        if emit_cache_metric:
            self._emit_cache_metric(hit=False)

        if reserve_budget:
            self._require_embedding_pricing(resolved_model.model)
            await check_llm_rate_limit(tenant_id)
            budget_reservations = _BudgetReservationBundle()
        else:
            budget_reservations = _BudgetReservationBundle()

        kwargs = self._query_embedding_kwargs(resolved_model.model, [query])

        request_start = time.perf_counter()
        usage_event_key = f"llm_usage_{uuid.uuid4().hex}"
        provider_budget_attempt: _ProviderBudgetAttempt | None = None
        try:
            tenant_api_key = await resolve_tenant_api_key(tenant_id, resolved_model.model)
            if tenant_api_key:
                kwargs["api_key"] = tenant_api_key
            provider_budget_attempt = await self._prepare_embedding_attempt(
                tenant_id=tenant_id,
                resolved_model=resolved_model.model,
                inputs=[query],
                event_key=usage_event_key,
            )
            await mark_provider_budget_attempt_started(provider_budget_attempt)
        except BaseException as exc:
            await self._safe_record_embedding_usage(
                tenant_id=tenant_id,
                resolved_model=resolved_model.model,
                response=None,
                input_count=1,
                input_type=kwargs.get("input_type"),
                duration_ms=int((time.perf_counter() - request_start) * 1000),
                success=False,
                error_type=type(exc).__name__,
                budget_reservations=budget_reservations,
                usage_event_key=usage_event_key,
            )
            if reserve_budget:
                await _release_budget_reservation_bundle(
                    budget_reservations,
                    model=resolved_model.model,
                    operation="embedding",
                    raise_on_exhaustion=False,
                )
            raise
        try:
            response = await litellm.aembedding(**kwargs, num_retries=0)
        except Exception as exc:
            await self._safe_record_embedding_usage(
                tenant_id=tenant_id,
                resolved_model=resolved_model.model,
                response=None,
                input_count=1,
                input_type=kwargs.get("input_type"),
                duration_ms=int((time.perf_counter() - request_start) * 1000),
                success=False,
                error_type=type(exc).__name__,
                budget_reservations=budget_reservations,
                usage_event_key=usage_event_key,
                provider_budget_attempt=provider_budget_attempt,
            )
            raise
        else:
            await self._safe_record_embedding_usage(
                tenant_id=tenant_id,
                resolved_model=resolved_model.model,
                response=response,
                input_count=1,
                input_type=kwargs.get("input_type"),
                duration_ms=int((time.perf_counter() - request_start) * 1000),
                success=True,
                budget_reservations=budget_reservations,
                usage_event_key=usage_event_key,
                provider_budget_attempt=provider_budget_attempt,
            )
        finally:
            if reserve_budget:
                await _release_budget_reservation_bundle(
                    budget_reservations,
                    model=resolved_model.model,
                    operation="embedding",
                    raise_on_exhaustion=False,
                )
        embedding = response.data[0]["embedding"]

        self._query_cache[cache_key] = list(embedding)
        if len(self._query_cache) > self._QUERY_CACHE_MAX_SIZE:
            self._query_cache.popitem(last=False)

        logger.debug(
            f"Embedded query via LiteLLM ({self.model})"
            + (f" with input_type={kwargs.get('input_type')}" if self.supports_input_type else "")
        )

        return embedding

    async def embed_query(self, query: str) -> list[float]:
        """
        Embed a single query using LiteLLM.

        Results are cached in an instance-level LRU cache so repeated queries
        (e.g., multi-KB searches, follow-up messages) avoid redundant API calls.

        Uses input_type="search_query" for asymmetric embedding models (Cohere, Voyage).

        Args:
            query: Query text to embed

        Returns:
            Embedding vector
        """
        if not query or not query.strip():
            return []

        try:
            tenant_id = get_tenant_id()
            # Resolve first so the cache key reflects the actual model the
            # request will hit (BYO policy can rewrite `self.model` to a
            # different effective model). Cache hits skip the rest of the
            # request — including budget reservation, since no provider
            # spend will occur.
            resolved_model = await resolve_tenant_model(tenant_id, self.model)
            return await self._embed_query_resolved(
                query,
                tenant_id=tenant_id,
                resolved_model=resolved_model,
            )

        except RuntimeError:
            raise  # BYOK / budget errors must reach the caller
        except Exception as e:
            logger.error(f"LiteLLM query embedding failed: {e}", exc_info=True)
            if is_litellm_exception(e):
                raise
            raise RuntimeError(f"Failed to embed query with {self.model}: {e}") from e

    async def embed_queries(self, queries: list[str]) -> list[list[float] | None]:
        """Embed K queries in a single ``aembedding`` call.

        Collapses the K-call fan-out the search orchestrator does for
        expansion/HyDE queries into one provider round trip while keeping
        the query-side ``input_type`` (asymmetric models) and the per-query
        LRU cache. Already-cached queries are served from the cache and only
        the misses are sent to the provider. If the single batched call
        fails, fall back to per-query ``embed_query`` so one bad input can't
        sink the whole search.
        """
        if not queries:
            return []
        if len(queries) == 1:
            query = queries[0]
            if not query or not query.strip():
                return [None]
            return [await self.embed_query(query)]

        # Resolve outside the broad try so a resolution failure (DB/policy)
        # surfaces as itself instead of a NameError from the fallback handler
        # referencing names that were never bound.
        tenant_id = get_tenant_id()
        resolved_model = await resolve_tenant_model(tenant_id, self.model)

        embeddings: list[list[float] | None] = [None] * len(queries)
        miss_indices: list[int] = []
        miss_queries: list[str] = []

        try:
            for idx, query in enumerate(queries):
                if not query or not query.strip():
                    continue
                cache_key = (resolved_model.model, query)
                cached = self._query_cache.get(cache_key)
                if cached is not None:
                    self._query_cache.move_to_end(cache_key)
                    self._emit_cache_metric(hit=True)
                    embeddings[idx] = list(cached)
                else:
                    self._emit_cache_metric(hit=False)
                    miss_indices.append(idx)
                    miss_queries.append(query)

            if not miss_queries:
                return embeddings

            self._require_embedding_pricing(resolved_model.model)
            await check_llm_rate_limit(tenant_id)
            budget_reservations = _BudgetReservationBundle()
            try:
                kwargs = self._query_embedding_kwargs(resolved_model.model, miss_queries)

                tenant_api_key = await resolve_tenant_api_key(tenant_id, resolved_model.model)
                if tenant_api_key:
                    kwargs["api_key"] = tenant_api_key

                request_start = time.perf_counter()
                usage_event_key = f"llm_usage_{uuid.uuid4().hex}"
                provider_budget_attempt = await self._prepare_embedding_attempt(
                    tenant_id=tenant_id,
                    resolved_model=resolved_model.model,
                    inputs=miss_queries,
                    event_key=usage_event_key,
                )
                await mark_provider_budget_attempt_started(provider_budget_attempt)
                try:
                    response = await litellm.aembedding(**kwargs, num_retries=0)
                except Exception as exc:
                    await self._safe_record_embedding_usage(
                        tenant_id=tenant_id,
                        resolved_model=resolved_model.model,
                        response=None,
                        input_count=len(miss_queries),
                        input_type=kwargs.get("input_type"),
                        duration_ms=int((time.perf_counter() - request_start) * 1000),
                        success=False,
                        error_type=type(exc).__name__,
                        budget_reservations=budget_reservations,
                        usage_event_key=usage_event_key,
                        provider_budget_attempt=provider_budget_attempt,
                    )
                    raise
                await self._safe_record_embedding_usage(
                    tenant_id=tenant_id,
                    resolved_model=resolved_model.model,
                    response=response,
                    input_count=len(miss_queries),
                    input_type=kwargs.get("input_type"),
                    duration_ms=int((time.perf_counter() - request_start) * 1000),
                    success=True,
                    budget_reservations=budget_reservations,
                    usage_event_key=usage_event_key,
                    provider_budget_attempt=provider_budget_attempt,
                )

                for offset, item in enumerate(response.data):
                    idx = miss_indices[offset]
                    embedding = item["embedding"]
                    embeddings[idx] = embedding
                    cache_key = (resolved_model.model, queries[idx])
                    self._query_cache[cache_key] = list(embedding)
                    if len(self._query_cache) > self._QUERY_CACHE_MAX_SIZE:
                        self._query_cache.popitem(last=False)

                return embeddings
            finally:
                await _release_budget_reservation_bundle(
                    budget_reservations,
                    model=resolved_model.model,
                    operation="embedding",
                    raise_on_exhaustion=False,
                )

        except RuntimeError:
            raise  # BYOK / budget errors must reach the caller
        except Exception as e:  # noqa: BLE001 — degrade to per-query on ordinary batched-call failures
            if is_litellm_exception(e):
                logger.error(f"LiteLLM batched query embedding failed: {e}", exc_info=True)
                raise
            logger.warning(f"Batched query embedding failed ({self.model}); falling back to per-query: {e}")
            fallback_results = await asyncio.gather(
                *(
                    self._embed_query_resolved(
                        query,
                        tenant_id=tenant_id,
                        resolved_model=resolved_model,
                        emit_cache_metric=False,
                        reserve_budget=True,
                    )
                    for query in miss_queries
                ),
                return_exceptions=True,
            )
            for idx, result in zip(miss_indices, fallback_results, strict=True):
                if isinstance(result, Exception):
                    if is_litellm_exception(result):
                        logger.error(f"Per-query embedding fallback failed for query index {idx}: {result}")
                        raise result from e
                    logger.warning(f"Per-query embedding fallback failed for query index {idx}: {result}")
                    continue
                embeddings[idx] = result
            return embeddings

    def get_embedding_dimension(self) -> int | None:
        """
        Get embedding dimension for this model.

        Returns:
            Embedding dimension or None if not yet determined
        """
        return self._embedding_dim


__all__ = ["LiteLLMEmbedder"]
