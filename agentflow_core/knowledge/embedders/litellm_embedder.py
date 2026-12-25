"""Tenant-scoped embeddings with exact declared vector/request capabilities and mandatory accounting.

Native OpenRouter and LiteLLM transports share the code-owned capability catalog and explicit extension declarations.
Unknown model names cannot infer dimensions or query/document input types from another provider's spelling.
"""

import asyncio
from collections import OrderedDict
from collections.abc import Callable
from datetime import datetime, timezone
import time
from typing import Any
import uuid

from agentflow_core.budget.provider_dispatch_attempt import ProviderDispatchAttempt
from agentflow_core.context.tool_context import get_tenant_id
from agentflow_core.llm.billing.dispatch_admission import arm_provider_dispatch_accounting
from agentflow_core.llm.billing.errors import LLMUsageAccountingError, ModelPricingMissingError
from agentflow_core.llm.billing.provider_charge_plan import ProviderChargePlan, capture_provider_charge_plan
from agentflow_core.llm.billing.provider_receipts import requires_exact_provider_cost_receipt
from agentflow_core.llm.billing.provider_usage_recording import record_raw_embedding_usage
from agentflow_core.llm.billing.usage_recording import (
    record_llm_usage_event,
    record_provider_attempt_failure,
    require_provider_execution_accounting,
)
from agentflow_core.llm.embedding_dimensions import (
    embedding_model_accepts_dimensions,
    embedding_model_capabilities,
    embedding_model_dimension,
)
from agentflow_core.llm.litellm_errors import is_litellm_exception
from agentflow_core.llm.litellm_service import (
    admit_llm_request,
    attach_provider_request_correlation,
)
from agentflow_core.llm.providers.embeddings import aembedding_with_exact_provider_receipt
from agentflow_core.llm.providers.errors import interactive_retryable_errors, provider_rejection_proves_no_spend
from agentflow_core.llm.retry_manager import RetryManager, RetryStrategy
from agentflow_core.llm.tenant_llm_types import ResolvedLiteLLMCredentials
from agentflow_core.llm.tenant_model_policy import TenantModelPolicy
from agentflow_core.llm.tenant_resolution import (
    ResolvedTenantModel,
    resolve_tenant_litellm_credentials,
    validate_tenant_embedding_model,
)
from agentflow_core.llm.usage_helpers import embedding_input_cost_per_token
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.observability.metrics import safe_increment
from agentflow_core.security.redaction import exception_log_data
from agentflow_core.utils.async_tasks import await_cancellation_safe, bounded_gather

logger = get_logger()


class LiteLLMEmbedder:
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
        enforce_tenant_model_policy: bool = True,
        request_timeout_seconds: float | None = None,
        batch_retries: int = 0,
    ):
        """
        Initialize LiteLLM embedder.

        Args:
            model: LiteLLM model identifier (e.g., "openai/text-embedding-3-small")
            dimensions: Optional output dimensions (for models that support it)
            encoding_format: Encoding format ("float" or "base64")
            enforce_tenant_model_policy: Whether every call checks ``model``
                against the tenant's knowledge-base embedding policy
                (``validate_tenant_embedding_model``); a model it does not
                allow raises ``TenantModelPolicyError`` and is never replaced.
                Memory embeddings keep this off because their vector column is
                pinned to the default model.
            request_timeout_seconds: Per-request provider timeout. When set,
                LiteLLM retries are disabled and the OpenAI SDK and HTTP adapters
                dispatch once, so a slow or failing provider fails within this bound;
                retry is left to the caller. ``None`` keeps the provider
                client's own timeout and retry defaults.
            batch_retries: How many times ``embed_documents`` re-sends one
                provider batch after a typed transient error (rate limit,
                connection, timeout, unavailable), with jittered backoff that
                honours a provider ``Retry-After``. Only the failed batch is
                re-sent; batches that already succeeded are kept. Auth,
                malformed-request and budget errors are never retried.
        """
        self.model = model
        self.effective_model = model
        self.dimensions = dimensions
        self.encoding_format = encoding_format
        self.enforce_tenant_model_policy = enforce_tenant_model_policy
        if request_timeout_seconds is not None and request_timeout_seconds <= 0:
            raise ValueError("request_timeout_seconds must be positive")
        self.request_timeout_seconds = request_timeout_seconds
        if type(batch_retries) is not int or batch_retries < 0:
            raise ValueError("batch_retries must be a non-negative integer")
        self._batch_retry_config = RetryManager.configure_retry(
            strategy=RetryStrategy.EXPONENTIAL if batch_retries else RetryStrategy.NONE,
            max_retries=batch_retries,
            retry_on_exceptions=list(interactive_retryable_errors()),
            respect_retry_after=True,
        )
        self._embedding_dim = self._dimension_for_model(model)

        # The shared memory embedder must never reuse another tenant/payer's vectors.
        # Billing identity contains opaque scope/version IDs, not credential material.
        self._query_cache: OrderedDict[tuple[str, str, str, str, str], list[float]] = OrderedDict()

        logger.debug(f"LiteLLMEmbedder initialized with model: {model}")

    async def prepare_model(self, tenant_id: str | None) -> str:
        """Check the model against the tenant policy before a KB search or rebuild."""
        resolved_model = await self._resolve_model(tenant_id)
        self.effective_model = resolved_model.model
        self._embedding_dim = self._dimension_for_model(self.effective_model)
        return self.effective_model

    def _dimension_for_model(self, model: str) -> int | None:
        if self.dimensions and embedding_model_accepts_dimensions(model):
            return self.dimensions
        return embedding_model_dimension(model)

    async def _resolve_model(self, tenant_id: str | None) -> ResolvedTenantModel:
        if self.enforce_tenant_model_policy:
            await validate_tenant_embedding_model(tenant_id, self.model)
        self.effective_model = self.model
        return ResolvedTenantModel(
            model=self.model,
            policy=TenantModelPolicy(mode="platform", configured_providers=frozenset(), allowed_models=frozenset()),
        )

    def _emit_cache_metric(self, *, hit: bool) -> None:
        """Record query-cache outcomes without coupling embeddings to DogStatsD."""

        outcome = "hit" if hit else "miss"
        safe_increment("embedder.query_cache", tags=[f"model:{self.model}", f"outcome:{outcome}"])

    @classmethod
    def _require_embedding_pricing(cls, model: str) -> None:
        if embedding_input_cost_per_token(model) is None and not requires_exact_provider_cost_receipt(model):
            raise ModelPricingMissingError(model)

    async def _record_embedding_usage(
        self,
        *,
        tenant_id: str | None,
        resolved_model: str,
        requested_model: str | None = None,
        response: Any | None,
        input_count: int,
        input_type: str | None,
        duration_ms: int,
        success: bool,
        error_type: str | None = None,
        charge_plan: ProviderChargePlan | None = None,
        provider_outcome_uncertain: bool = False,
        usage_event_key: str | None = None,
        provider_dispatch_attempt: ProviderDispatchAttempt | None = None,
    ) -> None:
        """Durably record the exact spend for the model the provider served."""
        requested_model = requested_model or self.model
        metadata = {
            "operation": "embedding",
            "embedding_input_count": input_count,
            "input_type": input_type,
            "dimensions": self.dimensions if type(self.dimensions) is int else None,
        }
        if success and response is not None:
            await record_raw_embedding_usage(
                tenant_id=tenant_id,
                context=None,
                model=resolved_model,
                requested_model_name=requested_model,
                resolved_model_name=resolved_model,
                response=response,
                duration_ms=duration_ms,
                charge_plan=charge_plan,
                metadata=metadata,
                usage_event_key=usage_event_key,
                provider_dispatch_attempt=provider_dispatch_attempt,
            )
            return

        if provider_outcome_uncertain:
            await record_provider_attempt_failure(
                tenant_id=tenant_id,
                context=None,
                model=resolved_model,
                operation="embedding",
                usage_event_key=usage_event_key or f"llm_usage_{uuid.uuid4().hex}",
                duration_ms=duration_ms,
                no_spend_proven=False,
                error_type=error_type or "ProviderOutcomeUncertain",
                provider_dispatch_attempt=provider_dispatch_attempt,
                billing_provider=getattr(charge_plan, "provider", None),
                requested_model_name=requested_model,
                resolved_model_name=resolved_model,
                served_model_name=resolved_model,
            )
            return
        await record_llm_usage_event(
            tenant_id=tenant_id,
            context=None,
            model=resolved_model,
            input_tokens=0,
            output_tokens=0,
            cached_tokens=0,
            cache_write_tokens=0,
            duration_ms=duration_ms,
            success=success,
            error_type=error_type,
            metadata=metadata,
            usage_event_key=usage_event_key,
            provider_dispatch_attempt=provider_dispatch_attempt,
            billing_provider=getattr(charge_plan, "provider", None),
            requested_model_name=requested_model,
            resolved_model_name=resolved_model,
            served_model_name=resolved_model,
        )

    async def _safe_record_embedding_usage(
        self,
        *,
        tenant_id: str | None,
        resolved_model: str,
        requested_model: str | None = None,
        response: Any | None,
        input_count: int,
        input_type: str | None,
        duration_ms: int,
        success: bool,
        error_type: str | None = None,
        charge_plan: ProviderChargePlan | None = None,
        provider_outcome_uncertain: bool = False,
        usage_event_key: str | None = None,
        provider_dispatch_attempt: ProviderDispatchAttempt | None = None,
    ) -> None:
        """Never return a billed success unless its accounting intent is durable."""
        try:
            await self._record_embedding_usage(
                tenant_id=tenant_id,
                resolved_model=resolved_model,
                requested_model=requested_model,
                response=response,
                input_count=input_count,
                input_type=input_type,
                duration_ms=duration_ms,
                success=success,
                error_type=error_type,
                charge_plan=charge_plan,
                provider_outcome_uncertain=provider_outcome_uncertain,
                usage_event_key=usage_event_key,
                provider_dispatch_attempt=provider_dispatch_attempt,
            )
        except LLMUsageAccountingError:
            raise
        except Exception as exc:  # noqa: BLE001 - preserve the provider error on failed calls
            if success or provider_outcome_uncertain:
                raise LLMUsageAccountingError("Embedding usage could not be durably recorded") from exc
            logger.warning(
                "Failed embedding attempt could not be recorded (non-fatal)",
                event="embedding.usage_recording_failed",
                data={"model": resolved_model, "tenant": tenant_id, **exception_log_data(exc)},
            )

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
        if type(batch_size) is not int or batch_size <= 0:
            raise ValueError("batch_size must be a positive integer")

        try:
            tenant_id = get_tenant_id()
            # Resolve the BYO-policy model once per request — `_embed_batch`
            # consumes the result so an N-batch fan-out doesn't replay the
            # tenant lookup N times. Keeps batches in lockstep with whatever
            # model the policy actually picks. Resolve *before* the pricing
            # guard so a BYO remap to an unpriced model is rejected at
            # preflight (the post-call cost recorder uses the resolved name).
            resolved_model = await self._resolve_model(tenant_id)
            self.effective_model = resolved_model.model
            # One shared RPM slot covers the logical request, however many
            # provider batches it fans out to.
            await admit_llm_request(tenant_id)
            batches = [documents[i : i + batch_size] for i in range(0, len(documents), batch_size)]

            if len(batches) == 1:
                return await self._embed_batch(
                    batches[0],
                    tenant_id=tenant_id,
                    resolved_model=resolved_model,
                )

            batch_results = await bounded_gather(
                *[
                    self._embed_batch(
                        batch,
                        tenant_id=tenant_id,
                        resolved_model=resolved_model,
                    )
                    for batch in batches
                ],
                max_concurrent=5,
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
            # Preserve the original exception type so the caller's error
            # classification can act: typed litellm provider errors
            # (RateLimitError / ServiceUnavailableError / AuthenticationError /
            # Timeout) and framework budget errors (BudgetLimitReached etc.,
            # which subclass RuntimeError) must reach the caller unchanged.
            # Transient errors were already retried per batch in _embed_batch.
            logger.error(
                "LiteLLM embedding failed",
                event="kb.embed.failed",
                data={"model": self.model, **exception_log_data(e)},
                exc_info=True,
            )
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
        """Embed a single batch of documents, re-sending only this batch on a typed transient error.

        The caller resolves the model and consumes the logical request's RPM
        slot once. Each attempt is a separate provider dispatch and is accounted
        for on its own, so a retried batch never hides a billed attempt.
        """

        async def attempt() -> Any:
            kwargs = self._document_embedding_kwargs(resolved_model.model, documents)
            self._apply_request_timeout(kwargs)
            return await self._dispatch_embedding(
                kwargs,
                tenant_id=tenant_id,
                resolved_model=resolved_model,
                input_count=len(documents),
            )

        response = await RetryManager.execute_with_retry(attempt, self._batch_retry_config)
        return [item["embedding"] for item in response.data]

    async def _dispatch_embedding(
        self,
        kwargs: dict[str, Any],
        *,
        tenant_id: str | None,
        resolved_model: "ResolvedTenantModel",
        input_count: int,
        credentials: ResolvedLiteLLMCredentials | None = None,
        on_provider_dispatch: Callable[[], None] | None = None,
    ) -> Any:
        """Send one embedding request and durably account for its outcome.

        Resolves tenant credentials and the provider charge plan, arms dispatch
        accounting, calls the provider once, and records the attempt as billed,
        failed, or outcome-uncertain before returning or re-raising. The caller
        builds ``kwargs`` and consumes the logical request's RPM slot.
        """

        require_provider_execution_accounting(enabled=True, tenant_id=tenant_id)
        request_start = time.perf_counter()
        provider_started = False
        provider_request_id = attach_provider_request_correlation(kwargs, resolved_model.model)
        usage_event_key = f"llm_usage_{uuid.uuid4().hex}"
        provider_dispatch_attempt: ProviderDispatchAttempt | None = None
        charge_plan: ProviderChargePlan | None = None
        try:
            if credentials is None:
                credentials = await resolve_tenant_litellm_credentials(tenant_id, resolved_model.model)
            kwargs.update(credentials.params)
            charge_plan = (
                await capture_provider_charge_plan(
                    model=resolved_model.model,
                    operation="embedding",
                    credentials=credentials,
                    effective_at=datetime.now(timezone.utc),
                    request_dimensions=(
                        {"region": str(kwargs["aws_region_name"])} if kwargs.get("aws_region_name") else {}
                    ),
                )
                if tenant_id is not None
                else None
            )
            if charge_plan is None or charge_plan.rate_card is None:
                self._require_embedding_pricing(resolved_model.model)

            provider_dispatch_attempt = await arm_provider_dispatch_accounting(
                tenant_id=tenant_id,
                model=resolved_model.model,
                usage_event_key=usage_event_key,
                operation="embedding",
                provider_request_id=provider_request_id,
                charge_plan=charge_plan,
                request_params=kwargs,
                requested_model_name=self.model,
                resolved_model_name=resolved_model.model,
            )
            provider_started = True
            if on_provider_dispatch is not None:
                on_provider_dispatch()
            response = await aembedding_with_exact_provider_receipt(
                single_attempt=self.request_timeout_seconds is not None, **kwargs
            )
        except (asyncio.CancelledError, Exception) as exc:
            provider_outcome_uncertain = provider_started and not provider_rejection_proves_no_spend(exc)
            accounting = self._safe_record_embedding_usage(
                tenant_id=tenant_id,
                resolved_model=resolved_model.model,
                requested_model=self.model,
                response=None,
                input_count=input_count,
                input_type=kwargs.get("input_type"),
                duration_ms=int((time.perf_counter() - request_start) * 1000),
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
            self._safe_record_embedding_usage(
                tenant_id=tenant_id,
                resolved_model=resolved_model.model,
                requested_model=self.model,
                response=response,
                input_count=input_count,
                input_type=kwargs.get("input_type"),
                duration_ms=int((time.perf_counter() - request_start) * 1000),
                success=True,
                charge_plan=charge_plan,
                usage_event_key=usage_event_key,
                provider_dispatch_attempt=provider_dispatch_attempt,
            )
        )
        return response

    def _embedding_kwargs(self, resolved_model: str, inputs: list[str]) -> dict[str, Any]:
        kwargs: dict[str, Any] = {
            "model": resolved_model,
            "input": inputs,
            "encoding_format": self.encoding_format,
        }

        if self.dimensions and embedding_model_accepts_dimensions(resolved_model):
            kwargs["dimensions"] = self.dimensions

        return kwargs

    def _document_embedding_kwargs(self, resolved_model: str, inputs: list[str]) -> dict[str, Any]:
        kwargs = self._embedding_kwargs(resolved_model, inputs)

        capabilities = embedding_model_capabilities(resolved_model)
        if capabilities is not None and capabilities.document_input_type is not None:
            kwargs["input_type"] = capabilities.document_input_type

        return kwargs

    def _query_embedding_kwargs(self, resolved_model: str, inputs: list[str]) -> dict[str, Any]:
        kwargs = self._embedding_kwargs(resolved_model, inputs)

        capabilities = embedding_model_capabilities(resolved_model)
        if capabilities is not None and capabilities.query_input_type is not None:
            kwargs["input_type"] = capabilities.query_input_type
        self._apply_request_timeout(kwargs)
        return kwargs

    def _apply_request_timeout(self, kwargs: dict[str, Any]) -> None:
        if self.request_timeout_seconds is not None:
            kwargs["timeout"] = self.request_timeout_seconds

    @staticmethod
    def _query_cache_key(
        tenant_id: str | None, model: str, credentials: ResolvedLiteLLMCredentials, query: str
    ) -> tuple[str, str, str, str, str] | None:
        if tenant_id is None or credentials.billing_scope_id is None or credentials.credential_version_id is None:
            return None
        return tenant_id, model, credentials.billing_scope_id, credentials.credential_version_id, query

    async def _embed_query_resolved(
        self,
        query: str,
        *,
        tenant_id: str | None,
        resolved_model: "ResolvedTenantModel",
        credentials: ResolvedLiteLLMCredentials | None = None,
        emit_cache_metric: bool = True,
        on_provider_dispatch: Callable[[], None] | None = None,
    ) -> list[float]:
        if not query or not query.strip():
            return []

        if credentials is None:
            credentials = await resolve_tenant_litellm_credentials(tenant_id, resolved_model.model)
        cache_key = self._query_cache_key(tenant_id, resolved_model.model, credentials, query)
        cached = self._query_cache.get(cache_key) if cache_key is not None else None
        if cached is not None:
            assert cache_key is not None
            self._query_cache.move_to_end(cache_key)
            if emit_cache_metric:
                self._emit_cache_metric(hit=True)
            return list(cached)
        if emit_cache_metric:
            self._emit_cache_metric(hit=False)

        await admit_llm_request(tenant_id)
        kwargs = self._query_embedding_kwargs(resolved_model.model, [query])
        response = await self._dispatch_embedding(
            kwargs,
            tenant_id=tenant_id,
            resolved_model=resolved_model,
            input_count=1,
            credentials=credentials,
            on_provider_dispatch=on_provider_dispatch,
        )
        embedding = response.data[0]["embedding"]

        if cache_key is not None:
            self._query_cache[cache_key] = list(embedding)
            if len(self._query_cache) > self._QUERY_CACHE_MAX_SIZE:
                self._query_cache.popitem(last=False)

        logger.debug(
            f"Embedded query via LiteLLM ({self.model})"
            + (f" with input_type={kwargs.get('input_type')}" if "input_type" in kwargs else "")
        )

        return embedding

    async def embed_query(self, query: str, *, on_provider_dispatch: Callable[[], None] | None = None) -> list[float]:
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
            # Revalidate model policy before looking up a tenant/payer-scoped vector.
            # The query helper resolves credentials once for lookup and any dispatch.
            # Hits spend nothing and need no provider rate-limit/admission slot.
            resolved_model = await self._resolve_model(tenant_id)
            self.effective_model = resolved_model.model
            return await self._embed_query_resolved(
                query,
                tenant_id=tenant_id,
                resolved_model=resolved_model,
                on_provider_dispatch=on_provider_dispatch,
            )

        except RuntimeError:
            raise  # BYOK / budget errors must reach the caller
        except Exception as e:
            logger.error(
                "LiteLLM query embedding failed",
                event="kb.embed.query_failed",
                data={"model": self.model, **exception_log_data(e)},
                exc_info=True,
            )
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
        if not any(query and query.strip() for query in queries):
            return [None] * len(queries)
        if len(queries) == 1:
            query = queries[0]
            if not query or not query.strip():
                return [None]
            return [await self.embed_query(query)]

        # Resolve outside the broad try so a resolution failure (DB/policy)
        # surfaces as itself instead of a NameError from the fallback handler
        # referencing names that were never bound.
        tenant_id = get_tenant_id()
        resolved_model = await self._resolve_model(tenant_id)
        self.effective_model = resolved_model.model
        credentials = await resolve_tenant_litellm_credentials(tenant_id, resolved_model.model)

        embeddings: list[list[float] | None] = [None] * len(queries)
        miss_indices: list[int] = []
        miss_queries: list[str] = []

        try:
            for idx, query in enumerate(queries):
                if not query or not query.strip():
                    continue
                cache_key = self._query_cache_key(tenant_id, resolved_model.model, credentials, query)
                cached = self._query_cache.get(cache_key) if cache_key is not None else None
                if cached is not None:
                    assert cache_key is not None
                    self._query_cache.move_to_end(cache_key)
                    self._emit_cache_metric(hit=True)
                    embeddings[idx] = list(cached)
                else:
                    self._emit_cache_metric(hit=False)
                    miss_indices.append(idx)
                    miss_queries.append(query)

            if not miss_queries:
                return embeddings

            await admit_llm_request(tenant_id)
            kwargs = self._query_embedding_kwargs(resolved_model.model, miss_queries)
            response = await self._dispatch_embedding(
                kwargs,
                tenant_id=tenant_id,
                resolved_model=resolved_model,
                input_count=len(miss_queries),
                credentials=credentials,
            )

            for offset, item in enumerate(response.data):
                idx = miss_indices[offset]
                embedding = item["embedding"]
                embeddings[idx] = embedding
                cache_key = self._query_cache_key(tenant_id, resolved_model.model, credentials, queries[idx])
                if cache_key is not None:
                    self._query_cache[cache_key] = list(embedding)
                    if len(self._query_cache) > self._QUERY_CACHE_MAX_SIZE:
                        self._query_cache.popitem(last=False)

            return embeddings

        except RuntimeError:
            raise  # BYOK / budget errors must reach the caller
        except Exception as e:  # noqa: BLE001 — degrade to per-query on ordinary batched-call failures
            if is_litellm_exception(e):
                logger.error(
                    "LiteLLM batched query embedding failed",
                    event="kb.embed.batch_failed",
                    data={"model": self.model, **exception_log_data(e)},
                    exc_info=True,
                )
                raise
            logger.warning(
                "Batched query embedding failed; falling back to per-query",
                event="kb.embed.batch_fallback",
                data={"model": self.model, **exception_log_data(e)},
            )
            fallback_results = await bounded_gather(
                *(
                    self._embed_query_resolved(
                        query,
                        tenant_id=tenant_id,
                        resolved_model=resolved_model,
                        credentials=credentials,
                        emit_cache_metric=False,
                    )
                    for query in miss_queries
                ),
                return_exceptions=True,
            )
            for idx, result in zip(miss_indices, fallback_results, strict=True):
                if isinstance(result, BaseException):
                    if is_litellm_exception(result):
                        logger.error(
                            f"Per-query embedding fallback failed for query index {idx}: {result}",
                            event="kb.embed.per_query_fallback_error",
                        )
                        raise result from e
                    logger.warning(
                        f"Per-query embedding fallback failed for query index {idx}: {result}",
                        event="kb.embed.per_query_fallback_failed",
                    )
                    continue
                embeddings[idx] = result
            return embeddings

    def get_embedding_dimension(self) -> int | None:
        """
        Get embedding dimension for this model.

        Returns:
            The requested output dimension when the model accepts one, else the
            model's native dimension from LiteLLM metadata, else ``None``.
        """
        return self._embedding_dim


__all__ = ["LiteLLMEmbedder"]
