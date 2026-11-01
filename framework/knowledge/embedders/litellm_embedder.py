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
from collections.abc import Callable
import contextlib
from datetime import datetime, timezone
import time
from typing import Any
import uuid

import litellm
from litellm.llms.custom_httpx.http_handler import AsyncHTTPHandler
from openai import AsyncOpenAI

from framework.billing.bedrock_billing_dimensions import BedrockBillingDimensionError, bedrock_pricing_model_id
from framework.billing.provider_dispatch_attempt import ProviderDispatchAttempt
from framework.billing.provider_receipts import (
    PROVIDER_COST_RECEIPT_HIDDEN_KEY,
    ProviderCostReceipt,
    openrouter_embedding_receipt_from_response,
    provider_for_model,
    requires_exact_provider_cost_receipt,
)
from framework.context.tool_context import get_tenant_id
from framework.knowledge.base import BaseEmbedder
from framework.knowledge.internals.concurrency import semaphore_gather
from framework.llm.litellm_errors import is_litellm_exception
from framework.llm.litellm_service import (
    LLMUsageAccountingError,
    ModelPricingMissingError,
    ProviderChargePlan,
    _BudgetReservationBundle,
    _release_budget_reservation_bundle,
    arm_provider_dispatch_accounting,
    attach_provider_request_correlation,
    capture_provider_charge_plan,
    check_and_reserve_tenant_capacity,
    provider_rejection_proves_no_spend,
    record_llm_usage_event,
    record_provider_attempt_failure,
    record_raw_embedding_usage,
    require_provider_execution_accounting,
    reserve_tenant_budget_capacity,
)
from framework.llm.usage_helpers import embedding_input_cost_per_token, model_cost_candidates
from framework.logging.enhanced_logger import get_logger
from framework.services.tenant_llm_service import (
    ResolvedTenantModel,
    TenantModelPolicy,
    resolve_tenant_litellm_credentials,
    resolve_tenant_model,
)
from framework.utils.async_tasks import await_cancellation_safe

logger = get_logger()


class _SingleAttemptAsyncOpenAI(AsyncOpenAI):
    """OpenAI SDK client that sends each request exactly once.

    LiteLLM's OpenAI embedding path resolves ``max_retries`` as ``max_retries or DEFAULT_MAX_RETRIES``, so an
    explicit ``0`` becomes the SDK default of 2 retries, and it writes that value onto any client it is handed. The
    retry count is therefore pinned here and LiteLLM's assignment is ignored.
    """

    @property
    def max_retries(self) -> int:
        return 0

    @max_retries.setter
    def max_retries(self, _value: int) -> None:
        return None


class _SingleAttemptAsyncHTTPHandler(AsyncHTTPHandler):
    """Keep LiteLLM's HTTP embedding adapters without its connection-error redispatch."""

    async def post(self, url: str, **kwargs: Any) -> Any:
        kwargs.pop("logging_obj", None)
        stream = kwargs.pop("stream", False)
        data = kwargs.pop("data", None)
        if isinstance(data, (str, bytes)):
            kwargs["content"] = data
        elif data is not None:
            kwargs["data"] = data
        if kwargs.get("timeout") is None:
            kwargs["timeout"] = self.timeout
        request = self.client.build_request("POST", url, **kwargs)
        response = await self.client.send(request, stream=stream)
        response.raise_for_status()
        return response


async def _aembedding_single_attempt(**kwargs: Any) -> Any:
    provider = provider_for_model(kwargs["model"])
    if provider != "openai":
        raise ValueError(f"single-attempt embedding dispatch supports only OpenAI models, not {provider}")
    shared_http_client = litellm.aclient_session
    client = _SingleAttemptAsyncOpenAI(
        api_key=kwargs.get("api_key"), base_url=kwargs.get("api_base"), http_client=shared_http_client
    )
    try:
        return await litellm.aembedding(client=client, **kwargs)
    finally:
        if shared_http_client is None:
            await client.close()


async def aembedding_with_exact_provider_receipt(*, single_attempt: bool, **kwargs: Any) -> Any:
    """Use LiteLLM while retaining OpenRouter's raw decimal embedding charge.

    ``single_attempt`` disables LiteLLM retries and pins the OpenAI SDK and HTTP adapters to one attempt.
    """
    provider = provider_for_model(kwargs["model"])
    if single_attempt:
        kwargs["num_retries"] = 0
    if single_attempt and provider == "openai":
        return await _aembedding_single_attempt(**kwargs)
    if not single_attempt and provider != "openrouter":
        return await litellm.aembedding(**kwargs)

    exact_receipt: ProviderCostReceipt | None = None

    async def capture_raw_receipt(response: Any) -> None:
        nonlocal exact_receipt
        await response.aread()
        if provider == "openrouter":
            exact_receipt = openrouter_embedding_receipt_from_response(response.content)

    handler = _SingleAttemptAsyncHTTPHandler if single_attempt else AsyncHTTPHandler
    http_client = handler(event_hooks={"response": [capture_raw_receipt]})
    try:
        response = await litellm.aembedding(client=http_client, **kwargs)
    finally:
        await http_client.close()
    if exact_receipt is not None:
        hidden_params = getattr(response, "_hidden_params", None)
        if not isinstance(hidden_params, dict):
            hidden_params = {}
            response._hidden_params = hidden_params
        hidden_params[PROVIDER_COST_RECEIPT_HIDDEN_KEY] = exact_receipt
    return response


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
        resolve_tenant_model_policy: bool = True,
        request_timeout_seconds: float | None = None,
    ):
        """
        Initialize LiteLLM embedder.

        Args:
            model: LiteLLM model identifier (e.g., "openai/text-embedding-3-small")
            dimensions: Optional output dimensions (for models that support it)
            encoding_format: Encoding format ("float" or "base64")
            resolve_tenant_model_policy: Whether to remap the model through the
                tenant KB embedding selection. Memory embeddings keep this off
                because their vector column is pinned to the default model.
            request_timeout_seconds: Per-request provider timeout. When set,
                LiteLLM retries are disabled and the OpenAI SDK and HTTP adapters
                dispatch once, so a slow or failing provider fails within this bound;
                retry is left to the caller. ``None`` keeps the provider
                client's own timeout and retry defaults.
        """
        self.model = model
        self.effective_model = model
        self.dimensions = dimensions
        self.encoding_format = encoding_format
        self.resolve_tenant_model_policy = resolve_tenant_model_policy
        if request_timeout_seconds is not None and request_timeout_seconds <= 0:
            raise ValueError("request_timeout_seconds must be positive")
        self.request_timeout_seconds = request_timeout_seconds
        self._embedding_dim = self._dimension_for_model(model)

        # Detect if model supports asymmetric embeddings
        self.supports_input_type = self._check_input_type_support(model)

        # LRU cache for query embeddings, keyed by (model, query). Including
        # the model in the key keeps stale entries from being returned if the
        # embedder's model attribute is rotated in place — entries cached
        # against the old model simply won't match the new key and sit
        # unused until LRU eviction clears them.
        self._query_cache: OrderedDict[tuple[str, str], list[float]] = OrderedDict()

        logger.debug(f"LiteLLMEmbedder initialized with model: {model}")

    async def prepare_model(self, tenant_id: str | None) -> str:
        """Resolve the tenant-selected model before KB cache validation."""
        resolved_model = await self._resolve_model(tenant_id)
        self.effective_model = resolved_model.model
        self._embedding_dim = self._dimension_for_model(self.effective_model)
        return self.effective_model

    def _dimension_for_model(self, model: str) -> int:
        if self.dimensions and self._supports_dimensions(model):
            return self.dimensions
        return self._default_dimension(model)

    async def _resolve_model(self, tenant_id: str | None) -> ResolvedTenantModel:
        if not self.resolve_tenant_model_policy:
            self.effective_model = self.model
            return ResolvedTenantModel(
                model=self.model,
                policy=TenantModelPolicy(mode="platform", configured_providers=frozenset(), allowed_models=frozenset()),
            )
        return await resolve_tenant_model(tenant_id, self.model)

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
        budget_reservations: _BudgetReservationBundle | None = None,
        credential_version_reference: str | None = None,
        charge_plan: ProviderChargePlan | None = None,
        provider_outcome_uncertain: bool = False,
        provider_request_id: str | None = None,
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
                budget_reservations=budget_reservations,
                credential_version_reference=credential_version_reference,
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
                error_type=error_type or "ProviderOutcomeUncertain",
                budget_reservations=budget_reservations,
                provider_request_id=provider_request_id,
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
            budget_reservations=budget_reservations,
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
        budget_reservations: _BudgetReservationBundle | None = None,
        credential_version_reference: str | None = None,
        charge_plan: ProviderChargePlan | None = None,
        provider_outcome_uncertain: bool = False,
        provider_request_id: str | None = None,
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
                budget_reservations=budget_reservations,
                credential_version_reference=credential_version_reference,
                charge_plan=charge_plan,
                provider_outcome_uncertain=provider_outcome_uncertain,
                provider_request_id=provider_request_id,
                usage_event_key=usage_event_key,
                provider_dispatch_attempt=provider_dispatch_attempt,
            )
        except LLMUsageAccountingError:
            if (success or provider_outcome_uncertain) and budget_reservations is not None:
                budget_reservations.accounting_failed = True
            raise
        except Exception as exc:  # noqa: BLE001 - preserve the provider error on failed calls
            if success or provider_outcome_uncertain:
                if budget_reservations is not None:
                    budget_reservations.accounting_failed = True
                raise LLMUsageAccountingError("Embedding usage could not be durably recorded") from exc
            logger.warning(
                f"Failed embedding attempt could not be recorded (non-fatal): {exc}",
                event="embedding.usage_recording_failed",
                data={"model": resolved_model, "tenant": tenant_id},
            )

    @staticmethod
    def _default_dimension(model: str) -> int:
        """Return the known embedding dimension for a model, or a safe default.

        Prefer LiteLLM's model metadata when available to avoid stale hardcoded
        mappings as providers add new embedding model variants.
        """
        metadata_models = [model]
        if model.startswith(("bedrock/", "bedrock/converse/")):
            with contextlib.suppress(BedrockBillingDimensionError):
                metadata_models.append(bedrock_pricing_model_id(model))
        candidates = dict.fromkeys(
            candidate for metadata_model in metadata_models for candidate in model_cost_candidates(metadata_model)
        )
        for candidate in candidates:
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

    @staticmethod
    def _supports_dimensions(model: str) -> bool:
        normalized = model.lower()
        return "text-embedding-3" in normalized or "cohere.embed-v4" in normalized or "cohere/embed-v4" in normalized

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
            # Consume one shared RPM slot for the logical request and obtain
            # its first batch lease. Additional batches reserve budget only,
            # so every provider call has an independently durable release
            # owner without multiplying the logical request's RPM charge.
            first_budget_reservations = await check_and_reserve_tenant_capacity(tenant_id)
            batches = [documents[i : i + batch_size] for i in range(0, len(documents), batch_size)]

            if len(batches) == 1:
                return await self._embed_batch(
                    batches[0],
                    tenant_id=tenant_id,
                    resolved_model=resolved_model,
                    budget_reservations=first_budget_reservations,
                )

            # One RPM admission covers the logical request, while each provider
            # batch owns an independent budget lease and durable release intent.
            batch_results = await semaphore_gather(
                *[
                    self._embed_batch(
                        batch,
                        tenant_id=tenant_id,
                        resolved_model=resolved_model,
                        budget_reservations=first_budget_reservations if index == 0 else None,
                    )
                    for index, batch in enumerate(batches)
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
        budget_reservations: _BudgetReservationBundle | None,
    ) -> list[list[float]]:
        """Embed a single batch of documents.

        The caller resolves the model and consumes the logical request's RPM
        slot once. This method acquires a budget-only lease when it is not the
        first batch, then gives that lease to the batch's durable usage intent.
        """

        require_provider_execution_accounting(enabled=True, tenant_id=tenant_id)
        kwargs = self._document_embedding_kwargs(resolved_model.model, documents)
        self._apply_request_timeout(kwargs)

        if budget_reservations is None:
            budget_reservations = await reserve_tenant_budget_capacity(tenant_id)

        request_start = time.perf_counter()
        provider_started = False
        provider_request_id = attach_provider_request_correlation(kwargs, resolved_model.model)
        usage_event_key = f"llm_usage_{uuid.uuid4().hex}"
        provider_dispatch_attempt: ProviderDispatchAttempt | None = None
        charge_plan: ProviderChargePlan | None = None
        try:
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
                budget_reservations=budget_reservations,
                operation="embedding",
                provider_request_id=provider_request_id,
                charge_plan=charge_plan,
                request_params=kwargs,
                requested_model_name=self.model,
                resolved_model_name=resolved_model.model,
            )
            provider_started = True
            response = await aembedding_with_exact_provider_receipt(
                single_attempt=self.request_timeout_seconds is not None, **kwargs
            )
        except (asyncio.CancelledError, Exception) as exc:
            provider_outcome_uncertain = provider_started and not provider_rejection_proves_no_spend(type(exc).__name__)
            accounting = self._safe_record_embedding_usage(
                tenant_id=tenant_id,
                resolved_model=resolved_model.model,
                requested_model=self.model,
                response=None,
                input_count=len(documents),
                input_type=kwargs.get("input_type"),
                duration_ms=int((time.perf_counter() - request_start) * 1000),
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
        else:
            await await_cancellation_safe(
                self._safe_record_embedding_usage(
                    tenant_id=tenant_id,
                    resolved_model=resolved_model.model,
                    requested_model=self.model,
                    response=response,
                    input_count=len(documents),
                    input_type=kwargs.get("input_type"),
                    duration_ms=int((time.perf_counter() - request_start) * 1000),
                    success=True,
                    budget_reservations=budget_reservations,
                    credential_version_reference=credentials.credential_version_id,
                    charge_plan=charge_plan,
                    provider_request_id=provider_request_id,
                    usage_event_key=usage_event_key,
                    provider_dispatch_attempt=provider_dispatch_attempt,
                )
            )
            return [item["embedding"] for item in response.data]
        finally:
            await _release_budget_reservation_bundle(
                budget_reservations,
                model=resolved_model.model,
                operation="embedding",
                raise_on_exhaustion=False,
            )

    def _embedding_kwargs(self, resolved_model: str, inputs: list[str]) -> dict[str, Any]:
        kwargs: dict[str, Any] = {
            "model": resolved_model,
            "input": inputs,
            "encoding_format": self.encoding_format,
        }

        if self.dimensions and self._supports_dimensions(resolved_model):
            kwargs["dimensions"] = self.dimensions

        return kwargs

    def _document_embedding_kwargs(self, resolved_model: str, inputs: list[str]) -> dict[str, Any]:
        kwargs = self._embedding_kwargs(resolved_model, inputs)

        if self._check_input_type_support(resolved_model):
            if "cohere" in resolved_model.lower():
                kwargs["input_type"] = "search_document"
            elif "voyage" in resolved_model.lower():
                kwargs["input_type"] = "document"

        return kwargs

    def _query_embedding_kwargs(self, resolved_model: str, inputs: list[str]) -> dict[str, Any]:
        from framework.knowledge.search_config import get_performance_constant

        kwargs = self._embedding_kwargs(resolved_model, inputs)
        kwargs["max_retries"] = int(get_performance_constant("query_embedding_max_retries", 2))

        if self._check_input_type_support(resolved_model):
            if "cohere" in resolved_model.lower():
                kwargs["input_type"] = "search_query"
            elif "voyage" in resolved_model.lower():
                kwargs["input_type"] = "query"
        self._apply_request_timeout(kwargs)
        return kwargs

    def _apply_request_timeout(self, kwargs: dict[str, Any]) -> None:
        if self.request_timeout_seconds is not None:
            kwargs["timeout"] = self.request_timeout_seconds

    async def _embed_query_resolved(
        self,
        query: str,
        *,
        tenant_id: str | None,
        resolved_model: "ResolvedTenantModel",
        emit_cache_metric: bool = True,
        reserve_budget: bool = True,
        on_provider_dispatch: Callable[[], None] | None = None,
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

        require_provider_execution_accounting(enabled=True, tenant_id=tenant_id)
        if reserve_budget:
            budget_reservations = await check_and_reserve_tenant_capacity(tenant_id)
        else:
            budget_reservations = _BudgetReservationBundle()

        kwargs = self._query_embedding_kwargs(resolved_model.model, [query])

        request_start = time.perf_counter()
        provider_started = False
        provider_request_id = attach_provider_request_correlation(kwargs, resolved_model.model)
        usage_event_key = f"llm_usage_{uuid.uuid4().hex}"
        provider_dispatch_attempt: ProviderDispatchAttempt | None = None
        charge_plan: ProviderChargePlan | None = None
        try:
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
                budget_reservations=budget_reservations,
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
            provider_outcome_uncertain = provider_started and not provider_rejection_proves_no_spend(type(exc).__name__)
            accounting = self._safe_record_embedding_usage(
                tenant_id=tenant_id,
                resolved_model=resolved_model.model,
                requested_model=self.model,
                response=None,
                input_count=1,
                input_type=kwargs.get("input_type"),
                duration_ms=int((time.perf_counter() - request_start) * 1000),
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
        else:
            await await_cancellation_safe(
                self._safe_record_embedding_usage(
                    tenant_id=tenant_id,
                    resolved_model=resolved_model.model,
                    requested_model=self.model,
                    response=response,
                    input_count=1,
                    input_type=kwargs.get("input_type"),
                    duration_ms=int((time.perf_counter() - request_start) * 1000),
                    success=True,
                    budget_reservations=budget_reservations,
                    credential_version_reference=credentials.credential_version_id,
                    charge_plan=charge_plan,
                    provider_request_id=provider_request_id,
                    usage_event_key=usage_event_key,
                    provider_dispatch_attempt=provider_dispatch_attempt,
                )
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
            # Resolve first so the cache key reflects the actual model the
            # request will hit (BYO policy can rewrite `self.model` to a
            # different effective model). Cache hits skip the rest of the
            # request — including budget reservation, since no provider
            # spend will occur.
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
        resolved_model = await self._resolve_model(tenant_id)
        self.effective_model = resolved_model.model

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

            budget_reservations = await check_and_reserve_tenant_capacity(tenant_id)
            try:
                kwargs = self._query_embedding_kwargs(resolved_model.model, miss_queries)

                require_provider_execution_accounting(enabled=True, tenant_id=tenant_id)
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

                request_start = time.perf_counter()
                provider_started = False
                provider_request_id = attach_provider_request_correlation(kwargs, resolved_model.model)
                usage_event_key = f"llm_usage_{uuid.uuid4().hex}"
                provider_dispatch_attempt: ProviderDispatchAttempt | None = None
                try:
                    provider_dispatch_attempt = await arm_provider_dispatch_accounting(
                        tenant_id=tenant_id,
                        model=resolved_model.model,
                        usage_event_key=usage_event_key,
                        budget_reservations=budget_reservations,
                        operation="embedding",
                        provider_request_id=provider_request_id,
                        charge_plan=charge_plan,
                        request_params=kwargs,
                        requested_model_name=self.model,
                        resolved_model_name=resolved_model.model,
                    )
                    provider_started = True
                    response = await aembedding_with_exact_provider_receipt(
                        single_attempt=self.request_timeout_seconds is not None, **kwargs
                    )
                except (asyncio.CancelledError, Exception) as exc:
                    provider_outcome_uncertain = provider_started and not provider_rejection_proves_no_spend(
                        type(exc).__name__
                    )
                    accounting = self._safe_record_embedding_usage(
                        tenant_id=tenant_id,
                        resolved_model=resolved_model.model,
                        requested_model=self.model,
                        response=None,
                        input_count=len(miss_queries),
                        input_type=kwargs.get("input_type"),
                        duration_ms=int((time.perf_counter() - request_start) * 1000),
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
                    self._safe_record_embedding_usage(
                        tenant_id=tenant_id,
                        resolved_model=resolved_model.model,
                        requested_model=self.model,
                        response=response,
                        input_count=len(miss_queries),
                        input_type=kwargs.get("input_type"),
                        duration_ms=int((time.perf_counter() - request_start) * 1000),
                        success=True,
                        budget_reservations=budget_reservations,
                        credential_version_reference=credentials.credential_version_id,
                        charge_plan=charge_plan,
                        provider_request_id=provider_request_id,
                        usage_event_key=usage_event_key,
                        provider_dispatch_attempt=provider_dispatch_attempt,
                    )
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
                if isinstance(result, BaseException):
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
