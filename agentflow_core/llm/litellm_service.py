# pyright: reportArgumentType=false, reportOptionalMemberAccess=false
"""
Model dispatch, streaming, rate limits and usage accounting for AgentFlow.

Public-contract exceptions
--------------------------
Downstream callers may catch these typed exceptions to distinguish specific
failure modes from generic upstream errors. Do not rename or relocate them
without a migration — other modules (and customer extensions) catch by type.

- :class:`framework.cancellation.OperationCancelled` — the request was
  cancelled mid-flight (client disconnect, admin cancel). Callers should
  treat this as a benign termination, not a failure.
- :class:`BudgetLimitReached` — an applicable workspace budget refused the
  call before dispatch. A FastAPI exception handler in ``app/asgi.py`` maps it
  to HTTP 429 with a structured JSON body and a ``Retry-After`` header.
- :class:`UserBudgetLimitReached` — the caller's own monthly cap refused the
  call before dispatch; a :class:`BudgetLimitReached` subclass with its own
  HTTP 429 code.
- :class:`RunBudgetReached` — a run's spend cap refused the call before
  dispatch, mapped to HTTP 429.
- :class:`LLMRateLimitExceeded` — the tenant or user has exceeded a configured
  shared request-per-minute limit, mapped to HTTP 429.
- :class:`LLMProtocolError` — provider response data violated AgentFlow's typed
  LLM channel contract, such as public assistant text carrying tool-call
  protocol or Responses API events arriving with malformed channel payloads.
- :class:`ModelPricingMissingError` — cost tracking is enabled but the selected
  chat model is not priced in the registry; callers must add pricing before
  sending provider traffic.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterable
import contextlib
from dataclasses import dataclass
from threading import Lock
from typing import Any
import warnings

from agentflow_core import request_capture
from agentflow_core.budget.errors import BudgetEnforcementUnavailable
from agentflow_core.budget.provider_dispatch_attempt import ProviderDispatchAttempt
import agentflow_core.config.settings as config
from agentflow_core.config.settings import (
    DEFAULT_LLM_CONCURRENCY_LIMIT,
    LITELLM_TIMEOUT,
)
from agentflow_core.context.usage import get_usage_principal_id
from agentflow_core.database.job_control import root_turn_authority
from agentflow_core.llm import batch_completion
from agentflow_core.llm._prompt_cache import (
    _apply_anthropic_history_cache,
    _apply_anthropic_prompt_cache,
    _apply_anthropic_tool_cache,
    _emit_anthropic_cache_metric,
    _strip_system_cache_breakpoint_offset,
    _supports_anthropic_prompt_cache,
    _validate_anthropic_ordered_system_messages,
    apply_prompt_cache_routing,
    resolve_anthropic_cache_ttls,
)
from agentflow_core.llm.billing import (
    dispatch_admission,
    usage_recording,
)
from agentflow_core.llm.billing.errors import (
    LLMUsageAccountingError,
    ProviderChargeUnknownError,
    StreamTokenCountingError,
)
from agentflow_core.llm.billing.provider_receipts import openrouter_generation_id
from agentflow_core.llm.billing.usage_recording import (
    _decimal_cost,
    _resolve_usage_conversation_id,
    resolve_usage_event_key,
)
from agentflow_core.llm.capacity import ProviderCapacity
from agentflow_core.llm.generation_params import _optional_generation_params
from agentflow_core.llm.http_client import capture_request_timing
from agentflow_core.llm.llm_clock import llm_clock
from agentflow_core.llm.llm_config import validate_top_p_value
from agentflow_core.llm.model_dispatch import (
    _LAST_EXECUTION_COST_USD,
    _OPEN_PROVIDER_STREAM_DIAGNOSTIC,
    _PREPARE_MODEL_STREAM_DIAGNOSTIC,
    DiagnosticPhaseChannel,
    ResponseMetadata,
    _bind_request_credentials,
    _capture_chat_charge_plan,
    _decrement_rate_limit_counter,
    _diagnostic_span,
    _increment_rate_limit_counter,
    _llmobs_setup,
    _prepare_dispatch_messages,
    _provider_attempt_params,
    _rate_limit_key,
    _rate_limit_retry_after_from_redis,
    _reasoning_intent_fields,
    _reasoning_span_tags,
    _record_dispatched_charge_unknown,
    _record_provider_open_timing,
    _record_sampling_param_omission,
    _request_ledger,
    _request_reasoning,
    _resolve_request_model,
    _serialize_tool_call,
    _set_diagnostic_fields,
    _strip_runtime_context_marker,
    _validate_tool_support,
    attach_provider_request_correlation,
    normalize_llm_parameters,
    reasoning_replay_scope,
)
from agentflow_core.llm.model_registry import (
    SAMPLING_PARAMETER_NAMES,
    ResponsesAPIRequiredError,
    get_model_provider,
    get_model_spec,
    map_text_verbosity_for_model,
    model_max_output_tokens,
    supports_top_p,
    validate_model_response_format,
)
from agentflow_core.llm.provider_request_ledger import attempt_usage_event_key
from agentflow_core.llm.provider_stream import (
    StreamIdleTimeout,
    _emit_llm_histograms_async,
    _emit_stream_open_metrics,
    _finish_unstarted_stream,
    _ManagedStream,
    _prime_async_stream,
)
from agentflow_core.llm.providers import selection as chat_adapters
from agentflow_core.llm.providers.chat import (
    ChatRequest,
    InputTokenCounter,
    with_json_object_instruction,
)
from agentflow_core.llm.providers.errors import (
    LLMProtocolError,
    provider_rejection_proves_no_spend,
)
from agentflow_core.llm.providers.reasoning import apply_chat_reasoning_parameters
from agentflow_core.llm.reasoning import ReasoningConfig
from agentflow_core.llm.responses_request import _ResponsesRequest
from agentflow_core.llm.service_tier import service_tier_for_model
from agentflow_core.llm.stream_accounting import StreamAccountingMixin
from agentflow_core.llm.stream_protocol import (
    RedactedProviderDiagnosticError,
    ResponsesPreOutputEOFError,
    _assert_public_text_delta,
    _redacted_provider_exc_info,
    _redacted_provider_span,
    _split_complete_thinking_tags_from_public_text,
    _tool_catalog_diagnostics,
    _tool_names_from_response_tools,
)
from agentflow_core.llm.tenant_resolution import ResolvedTenantModel
from agentflow_core.llm.thinking_history import ThinkingHistory, validate_thinking_history
from agentflow_core.llm.utils import extract_provider
from agentflow_core.model_requests.parameters import dispatched_generation_parameters
from agentflow_core.model_requests.provider_request import NativeRequestSnapshot, provider_reasoning_effort
from agentflow_core.observability import llmobs, tracing
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.observability.llmobs import LLMObsSpanHandle
from agentflow_core.observability.usage_context import get_agent_name
from agentflow_core.provider_catalog.provider_ids import OPENROUTER_PROVIDER_ID
from agentflow_core.utils.service_registry import ServiceRegistry

# LiteLLM's ModelResponse Pydantic model defines choices as Union[Choices, StreamingChoices].
# When serializing non-streaming responses, Pydantic warns that Choices doesn't match
# StreamingChoices. This is a benign upstream type-definition issue in LiteLLM.
warnings.filterwarnings(
    "ignore",
    message=r"Pydantic serializer warnings",
    category=UserWarning,
    module=r"pydantic\.main",
)

logger = get_logger()


__all__ = [
    "DiagnosticPhaseChannel",
    "ResponseMetadata",
    "ResponsesPreOutputEOFError",
    "RedactedProviderDiagnosticError",
    "StreamIdleTimeout",
    "LiteLLMService",
    "get_llm_service",
    "LLMRateLimitExceeded",
    "admit_llm_request",
    "attach_provider_request_correlation",
    "normalize_llm_parameters",
    "reasoning_replay_scope",
    "LLMProtocolError",
    "LLMUsageAccountingError",
    "BudgetEnforcementUnavailable",
    "ProviderChargeUnknownError",
    "StreamTokenCountingError",
]


class LLMRateLimitExceeded(RuntimeError):
    """Raised when a shared tenant/user request-per-minute limit is exhausted."""

    def __init__(
        self,
        *,
        scope: str,
        tenant_id: str,
        user_id: str | None,
        limit: int,
        retry_after_seconds: int,
    ) -> None:
        self.scope = scope
        self.tenant_id = tenant_id
        self.user_id = user_id
        self.limit = limit
        self.retry_after_seconds = retry_after_seconds
        subject = f"user '{user_id}'" if scope == "user" and user_id else f"tenant '{tenant_id}'"
        super().__init__(
            f"LLM rate limit exceeded for {subject}: {limit} requests/minute (retry after {retry_after_seconds}s)"
        )


async def _reserve_rate_limit_counter(
    *,
    key: str,
    scope: str,
    tenant_id: str,
    user_id: str | None,
    limit: int,
) -> str:
    count, retry_after = await _increment_rate_limit_counter(key)
    if count <= limit:
        return key

    retry_after = await _rate_limit_retry_after_from_redis(key, retry_after)
    await _decrement_rate_limit_counter(key)
    raise LLMRateLimitExceeded(
        scope=scope,
        tenant_id=tenant_id,
        user_id=user_id,
        limit=limit,
        retry_after_seconds=retry_after,
    )


async def _check_llm_rate_limit_for_user(tenant_id: str | None, user_id: str | None) -> None:
    if not tenant_id:
        return

    reserved_keys: list[str] = []
    try:
        if user_id and config.LLM_RATE_LIMIT_RPM_PER_USER is not None:
            reserved_keys.append(
                await _reserve_rate_limit_counter(
                    key=_rate_limit_key(scope="user", tenant_id=tenant_id, user_id=user_id),
                    scope="user",
                    tenant_id=tenant_id,
                    user_id=user_id,
                    limit=config.LLM_RATE_LIMIT_RPM_PER_USER,
                )
            )

        if config.LLM_RATE_LIMIT_RPM_PER_TENANT is not None:
            reserved_keys.append(
                await _reserve_rate_limit_counter(
                    key=_rate_limit_key(scope="tenant", tenant_id=tenant_id),
                    scope="tenant",
                    tenant_id=tenant_id,
                    user_id=None,
                    limit=config.LLM_RATE_LIMIT_RPM_PER_TENANT,
                )
            )
    except Exception:
        for key in reversed(reserved_keys):
            try:
                await _decrement_rate_limit_counter(key)
            except Exception as cleanup_exc:  # noqa: BLE001 - preserve the original failure
                logger.error(
                    "Failed to roll back Redis rate-limit reservation",
                    event="llm.rate_limit.rollback_failed",
                    data={"key": key, "error_type": type(cleanup_exc).__name__},
                    exc_info=True,
                )
        raise


async def admit_llm_request(
    tenant_id: str | None,
    *,
    response_metadata: dict[str, Any] | None = None,
) -> None:
    """Admit one logical request against the shared per-minute rate limits.

    Raises :class:`LLMRateLimitExceeded` when the tenant or user limit is
    full. Provider retries of an admitted request do not consume another
    slot. Monetary budget admission happens when the provider dispatch
    attempt is armed.
    """
    if not tenant_id:
        return
    user_id = get_usage_principal_id()
    rate_limit_result: dict[str, Any] = {
        "has_user_id": bool(user_id),
        "tenant_limit_enabled": config.LLM_RATE_LIMIT_RPM_PER_TENANT is not None,
        "user_limit_enabled": config.LLM_RATE_LIMIT_RPM_PER_USER is not None,
    }
    with _diagnostic_span(
        response_metadata,
        _PREPARE_MODEL_STREAM_DIAGNOSTIC,
        "rate_limit_reservation",
        "Rate-limit reservation",
        input_data=rate_limit_result,
    ) as rate_limit_span:
        await _check_llm_rate_limit_for_user(tenant_id, user_id)
        rate_limit_result["reserved"] = True
        if rate_limit_span is not None:
            rate_limit_span["result"] = dict(rate_limit_result)


_service_init_lock = Lock()


def get_llm_service() -> LiteLLMService:
    """Share one outbound transport across hosted startup and standalone agent execution."""
    with _service_init_lock:
        if not ServiceRegistry.has("llm_service"):
            ServiceRegistry.register("llm_service", LiteLLMService(request_timeout=LITELLM_TIMEOUT))
        return ServiceRegistry.get("llm_service", LiteLLMService)


class LiteLLMService(StreamAccountingMixin):
    """Dispatch model requests through native chat adapters, LiteLLM and the Responses API."""

    def __init__(
        self,
        *,
        request_timeout: int = 60,
    ):
        """
        Initialize LiteLLM service.

        Args:
            request_timeout: Request timeout in seconds
        """
        self.request_timeout = request_timeout

        self._provider_capacity = ProviderCapacity(DEFAULT_LLM_CONCURRENCY_LIMIT)
        logger.info(f"LiteLLM concurrency limit: {DEFAULT_LLM_CONCURRENCY_LIMIT} (tune via LLM_CONCURRENCY_LIMIT)")

        logger.info("LiteLLMService initialized")

    async def count_preview_input_tokens(
        self, *, model: str, messages: list[dict], tools: list[dict] | None, tenant_id: str
    ) -> int:
        """Explicit free provider preflight, sharing credentials, RPM and capacity admission.

        No generation, paid-attempt ledger or implicit retry is involved. Ordinary
        history fitting and prompt refresh must keep using the local estimator.
        """
        adapter = chat_adapters.chat_adapter_for_model(model)
        if not isinstance(adapter, InputTokenCounter):
            raise ValueError("The selected model does not support provider token counting")
        prepared, credentials = await _prepare_dispatch_messages(
            messages,
            model=model,
            tenant_id=tenant_id,
            tools=tools,
            response_metadata={},
            responses=False,
            credential_mode="active",
        )
        await admit_llm_request(tenant_id)
        async with self._llm_stream_slot(tenant_id), asyncio.timeout(30):
            return await adapter.count_input_tokens(
                ChatRequest(
                    model,
                    {
                        "model": model,
                        "messages": prepared,
                        "tools": tools,
                        "max_tokens": 1,
                        "timeout": 30,
                        **credentials.params,
                    },
                    client=adapter.request_client(model),
                )
            )

    async def create_chat_completion(
        self,
        messages: list[dict],
        model: str,
        temperature: float | None = None,
        stream: bool = True,
        tools: list[dict] | None = None,
        tool_choice: str | dict[str, Any] | None = "auto",
        response_format: dict[str, Any] | None = None,
        max_tokens: int | None = None,
        top_p: float | None = None,
        frequency_penalty: float | None = None,
        presence_penalty: float | None = None,
        verbosity: str | None = None,
        stop: list[str] | None = None,
        seed: int | None = None,
        context: Any | None = None,
        history_windowed: bool = False,
        reasoning: ReasoningConfig | None = None,
        include_reasoning: bool | None = None,
        tenant_id: str | None = None,
        service_tier: str | None = None,
        allow_model_policy_fallback: bool = True,
        require_vision_model: bool = False,
        request_timeout: int | float | None = None,
        usage_event_key: str | None = None,
        _resolved_model: ResolvedTenantModel | None = None,
        response_metadata: ResponseMetadata | None = None,
        _on_provider_dispatch: Callable[[], None] | None = None,
        show_reasoning: bool | None = None,
        _retry_stream_open: bool = True,
        thinking_history: ThinkingHistory | None = None,
    ) -> Any:
        """
        Create chat completions using LiteLLM with tenant-aware API key injection.

        Features:
        - Multi-tenant API key management
        - Token counting and cost tracking
        - Performance monitoring with overhead tracking

        Args:
            tenant_id: Optional tenant identifier for API key lookup
        """
        return await _ChatCompletion(
            service=self,
            messages=messages,
            model=model,
            temperature=temperature,
            stream=stream,
            tools=tools,
            tool_choice=tool_choice,
            response_format=response_format,
            max_tokens=max_tokens,
            top_p=top_p,
            frequency_penalty=frequency_penalty,
            presence_penalty=presence_penalty,
            verbosity=verbosity,
            stop=stop,
            seed=seed,
            context=context,
            history_windowed=history_windowed,
            reasoning=reasoning,
            include_reasoning=include_reasoning,
            tenant_id=tenant_id,
            service_tier=service_tier,
            allow_model_policy_fallback=allow_model_policy_fallback,
            require_vision_model=require_vision_model,
            request_timeout=request_timeout,
            usage_event_key=usage_event_key,
            _resolved_model=_resolved_model,
            response_metadata=response_metadata,
            _on_provider_dispatch=_on_provider_dispatch,
            show_reasoning=show_reasoning,
            _retry_stream_open=_retry_stream_open,
            thinking_history=thinking_history,
        ).execute()

    async def create_response(
        self,
        messages: list[dict],
        model: str,
        temperature: float | None = None,
        stream: bool = True,
        tools: list[dict] | None = None,
        tool_choice: str | dict[str, Any] | None = "auto",
        response_format: dict[str, Any] | None = None,
        max_tokens: int | None = None,
        top_p: float | None = None,
        frequency_penalty: float | None = None,
        presence_penalty: float | None = None,
        verbosity: str | None = None,
        stop: list[str] | None = None,
        seed: int | None = None,
        context: Any | None = None,
        history_windowed: bool = False,
        reasoning: ReasoningConfig | None = None,
        include_reasoning: bool | None = None,
        reasoning_summary: str | None = None,
        tenant_id: str | None = None,
        response_metadata: ResponseMetadata | None = None,
        service_tier: str | None = None,
        usage_event_key: str | None = None,
        allow_model_policy_fallback: bool = True,
        require_vision_model: bool = False,
        request_timeout: int | float | None = None,
        _resolved_model: ResolvedTenantModel | None = None,
        show_reasoning: bool | None = None,
        compact: bool = False,
        _retry_stream_open: bool = True,
        thinking_history: ThinkingHistory | None = None,
    ) -> Any:
        """
        Create a response via litellm.aresponses() for Responses-transport models.

        ``compact=True`` sends the same assembled input to the provider's
        ``/responses/compact`` endpoint instead (non-stream only) and returns its
        output items verbatim in ``response_metadata["compaction_output"]``; it is
        admitted, priced and recorded like any other provider request.

        Models whose catalog transport is not Responses dispatch through
        create_chat_completion so their native chat-completion adapters stay in
        control. OpenRouter is intentionally chat-only in v1.

        Every request carries the full message history, with each turn's
        encrypted reasoning items, and is never stored by the provider.

        The caller passes a mutable *response_metadata* dict.
        - Output keys: response_id, reasoning_summary, reasoning_items

        Reasoning is omitted unless the caller supplies an explicit canonical
        reasoning intent. The same model capability resolver is applied before
        either the native Responses or chat-completions transport is selected.
        """

        return await _ResponsesRequest(
            admit=admit_llm_request,
            service=self,
            messages=messages,
            model=model,
            temperature=temperature,
            stream=stream,
            tools=tools,
            tool_choice=tool_choice,
            response_format=response_format,
            max_tokens=max_tokens,
            top_p=top_p,
            frequency_penalty=frequency_penalty,
            presence_penalty=presence_penalty,
            verbosity=verbosity,
            stop=stop,
            seed=seed,
            context=context,
            history_windowed=history_windowed,
            reasoning=reasoning,
            include_reasoning=include_reasoning,
            reasoning_summary=reasoning_summary,
            tenant_id=tenant_id,
            initial_metadata=response_metadata,
            service_tier=service_tier,
            initial_usage_event_key=usage_event_key,
            allow_model_policy_fallback=allow_model_policy_fallback,
            require_vision_model=require_vision_model,
            request_timeout=request_timeout,
            _resolved_model=_resolved_model,
            show_reasoning=show_reasoning,
            compact=compact,
            _retry_stream_open=_retry_stream_open,
            thinking_history=thinking_history,
        ).execute()

    create_batch_completion = batch_completion.create_batch_completion


@dataclass(eq=False, repr=False)
class _ChatCompletion:
    """Prepare and dispatch one Chat Completions request, including all provider attempts."""

    service: LiteLLMService
    messages: list[dict]
    model: str
    temperature: float | None
    stream: bool
    tools: list[dict] | None
    tool_choice: str | dict[str, Any] | None
    response_format: dict[str, Any] | None
    max_tokens: int | None
    top_p: float | None
    frequency_penalty: float | None
    presence_penalty: float | None
    verbosity: str | None
    stop: list[str] | None
    seed: int | None
    context: Any | None
    history_windowed: bool
    reasoning: ReasoningConfig | None
    include_reasoning: bool | None
    tenant_id: str | None
    service_tier: str | None
    allow_model_policy_fallback: bool
    require_vision_model: bool
    request_timeout: int | float | None
    usage_event_key: str | None
    _resolved_model: ResolvedTenantModel | None
    response_metadata: ResponseMetadata | None
    _on_provider_dispatch: Callable[[], None] | None
    show_reasoning: bool | None
    _retry_stream_open: bool
    thinking_history: ThinkingHistory | None

    async def execute(self) -> Any:
        await self._resolve_model()

        self._build_parameters()

        await self._apply_provider_policy()
        self._prepare_ledger()

        self._prepare_observation()

        self._cc_llmobs_span_handle: LLMObsSpanHandle | None = None

        if self.stream:
            return await self._stream()
        else:
            return await self._complete()

    async def _open_chat_stream(self) -> Any:
        self.provider_attempt_number += 1
        provider_event_key = attempt_usage_event_key(self.usage_event_key, self.provider_attempt_number)
        provider_started = False
        provider_dispatch_attempt: ProviderDispatchAttempt | None = None
        # One open attempt. The slot lives entirely inside this
        # ``async with``: on success the returned stream owns
        # it; on a transient failure ``_llm_stream_slot``'s
        # ``finally`` releases it *before* the retry layer
        # sleeps, so no slot is pinned across backoff.
        # ``num_retries=0`` makes litellm's internal retry a
        # no-op — this is the single retry owner for the
        # interactive path (no stacking, jittered backoff).
        async with self.service._llm_stream_slot(self.tenant_id, response_metadata=self.response_metadata) as _slot:
            with (
                capture_request_timing() as wire_timing,
                _diagnostic_span(
                    self.response_metadata,
                    _OPEN_PROVIDER_STREAM_DIAGNOSTIC,
                    "open_provider_stream",
                    "Open provider stream",
                    input_data={"operation": "chat_completion", "model": self.target_model},
                ) as open_span,
            ):
                try:
                    chat_request, provider_dispatch_attempt = await self.prepare_chat_attempt(provider_event_key)
                    root_turn_authority.check_current_root_turn()
                    provider_started = True
                    if self._on_provider_dispatch is not None:
                        self._on_provider_dispatch()
                    result = await self.chat_adapter.open_stream(chat_request)
                    result = await _prime_async_stream(
                        result,
                        provider_accepted=self.chat_adapter.native_wire,
                    )
                    _record_provider_open_timing(open_span, wire_timing)
                except (asyncio.CancelledError, Exception) as exc:
                    self.provider_failure_recorded = True
                    await self.ledger.record_attempt_failure(
                        usage_event_key=provider_event_key,
                        error_type=type(exc).__name__,
                        stream=True,
                        reasoning_effort=self.sent_reasoning_effort,
                        provider_started=provider_started,
                        no_spend_proven=provider_rejection_proves_no_spend(exc),
                        provider_dispatch_attempt=provider_dispatch_attempt,
                    )
                    raise

            self.request_duration = llm_clock().perf_counter() - self.request_start
            _emit_stream_open_metrics(self._llm_span, model=self.target_model, duration=self.request_duration)
            slot_stream = _slot.attach(result)
            metrics_stream = self.service._wrap_stream_with_metrics(
                slot_stream,
                self.messages,
                self.target_model,
                self.context,
                self.stream,
                self.request_start,
                reasoning_fields=self.reasoning_fields,
                response_metadata=self.response_metadata,
                span=self._llm_span,
                span_cm=self._llm_span_cm,
                llmobs_span=self._cc_llmobs_span_handle,
                llmobs_input_data=self._cc_llmobs_input_data,
                llmobs_model_provider=self._cc_model_provider,
                llmobs_operation="chat_completion",
                tenant_id=self.tenant_id,
                service_tier=self.effective_service_tier,
                expected_tool_names=self.expected_tool_names,
                provider_accepted=result.provider_accepted,
                usage_event_key=provider_event_key,
                provider_dispatch_attempt=provider_dispatch_attempt,
                charge_plan=self.provider_charge_plan,
                requested_model=self.model,
                stream_cleanup=slot_stream,
            )

            async def _cleanup_unstarted_chat_stream() -> None:
                self.provider_failure_recorded = True
                await _finish_unstarted_stream(
                    metrics_stream=metrics_stream,
                    slot_stream=slot_stream,
                    span_cm=self._llm_span_cm,
                    llmobs_span_handle=self._cc_llmobs_span_handle,
                    provider_dispatch_attempt=provider_dispatch_attempt,
                    record_unconsumed=lambda: self.ledger.record_unconsumed_stream(
                        usage_event_key=provider_event_key,
                        reasoning_effort=self.sent_reasoning_effort,
                        provider_dispatch_attempt=provider_dispatch_attempt,
                    ),
                )

            return _ManagedStream(
                metrics_stream,
                slot_stream,
                on_unstarted_close=_cleanup_unstarted_chat_stream,
            )

    async def _resolve_model(self) -> None:
        self.target_model = self.model
        self.effective_request_timeout, self.tenant_id, self.response_metadata = self.service._begin_provider_request(
            self.target_model,
            tenant_id=self.tenant_id,
            response_metadata=self.response_metadata,
            request_timeout=self.request_timeout,
        )

        # Resolve the usage-event idempotency key once, here, so the usage event
        # and the request snapshot share it (and join) across the stream,
        # non-stream, and error paths below.
        self.usage_event_key = resolve_usage_event_key(self.usage_event_key)

        # Resolve + price BEFORE reserving capacity. If the BYO policy remaps
        # to an unpriced model (or `resolve_tenant_model` raises), we'd
        # otherwise increment the shared RPM counter and never decrement it.
        # A pre-resolved model skips only the policy lookup. Pricing remains a
        # cheap local guard at this LLM boundary unless the immediate caller
        # already checked this same resolved model before delegating.
        resolved_model = await _resolve_request_model(
            requested_model=self.target_model,
            tenant_id=self.tenant_id,
            resolved_model=self._resolved_model,
            tools=self.tools,
            response_format=self.response_format,
            allow_model_policy_fallback=self.allow_model_policy_fallback,
            require_vision_model=self.require_vision_model,
            response_metadata=self.response_metadata,
        )
        self.target_model = resolved_model.model
        if self.top_p is not None and supports_top_p(self.target_model):
            validate_top_p_value(self.target_model, self.top_p, field_name="request")
        self.target_spec = get_model_spec(self.target_model)
        if self.target_spec is not None and self.target_spec.requires_responses_api:
            raise ResponsesAPIRequiredError(self.target_model)
        _validate_tool_support(self.target_model, self.tools)
        self.tool_catalog_diagnostics = _tool_catalog_diagnostics(self.tools)
        if self.thinking_history is not None:
            validate_thinking_history(self.thinking_history, self.target_model)
        self.reasoning_config, self.reasoning_decision = _request_reasoning(
            self.target_model, self.target_spec, self.reasoning, self.include_reasoning
        )
        self.effective_service_tier = service_tier_for_model(self.service_tier, self.target_model)
        _set_diagnostic_fields(
            self.response_metadata,
            _PREPARE_MODEL_STREAM_DIAGNOSTIC,
            operation="chat_completion",
            requested_model=self.model,
            effective_model=self.target_model,
            model_provider=get_model_provider(self.target_model),
            service_tier=self.effective_service_tier,
            stream=self.stream,
            reasoning_mode=self.reasoning_config.mode,
            reasoning_decision=self.reasoning_decision.reason,
        )

        self.chat_adapter = chat_adapters.chat_adapter_for_model(self.target_model)

        working_messages = (
            with_json_object_instruction(self.messages)
            if self.response_format and self.response_format.get("type") == "json_object"
            else self.messages
        )

        self.normalized_messages, self.credential_params = await _prepare_dispatch_messages(
            working_messages,
            model=self.target_model,
            tenant_id=self.tenant_id,
            tools=self.tools,
            response_metadata=self.response_metadata,
            responses=False,
            credential_mode=resolved_model.policy.mode if self.tenant_id else "active",
        )

    def _build_parameters(self) -> None:
        # Anthropic prompt caching: split the system message at the agent-static
        # boundary and tag the agent-static prefix with an ephemeral
        # cache_control marker so multi-turn conversations pay ~10% cached-token
        # cost on turn 2+ and the prefix caches across users, then (opt-in) place
        # up to two sliding history breakpoints in one pass — the prior-turn
        # breakpoint caches the conversation up to turn N-1, and an intermediate
        # anchor keeps it inside Anthropic's 20-block cache lookback window on
        # tool-heavy turns. Both helpers are no-ops for non-Anthropic providers.
        # The strip passes then drop internal cache/runtime sidecars so no
        # provider ever receives them.
        _validate_anthropic_ordered_system_messages(self.normalized_messages, self.target_model)
        # One TTL resolution per dispatch, before any marker is built. Env and
        # catalog state can both move under a request, and a TTL that changed
        # between two parts would put a marker on the wire that settlement never
        # priced. The resolved pair travels to the charge plan below.
        cache_ttls = resolve_anthropic_cache_ttls(self.target_model)
        cache_tagged_messages = _apply_anthropic_prompt_cache(
            self.normalized_messages, self.target_model, ttls=cache_ttls
        )
        cache_tagged_messages = _apply_anthropic_history_cache(
            cache_tagged_messages, self.target_model, ttls=cache_ttls
        )
        cache_tagged_messages = _strip_system_cache_breakpoint_offset(cache_tagged_messages)
        cache_tagged_messages = _strip_runtime_context_marker(cache_tagged_messages)

        self.litellm_params = {
            "model": self.target_model,
            "messages": cache_tagged_messages,
            "temperature": self.temperature,
            "stream": self.stream,
            "timeout": self.effective_request_timeout,
        }
        if self.thinking_history is not None:
            self.litellm_params["thinking_history"] = self.thinking_history
        if self.stream:
            self.litellm_params["stream_options"] = {"include_usage": True}

        # Add optional parameters. Tool definitions get Anthropic cache_control
        # stamped on the last entry so the tools array is cached as a single
        # stable prefix; no-op for non-Anthropic providers and for empty
        # lists. The helper never mutates the shared Tool._tool_definition
        # references.
        if self.tools:
            self.litellm_params["tools"] = _apply_anthropic_tool_cache(self.tools, self.target_model, ttls=cache_ttls)
            self.litellm_params["tool_choice"] = "auto" if self.tool_choice is None else self.tool_choice

        if self.response_format:
            validate_model_response_format(self.target_model, self.response_format)
            self.litellm_params["response_format"] = self.response_format

        mapped_verbosity = map_text_verbosity_for_model(self.verbosity, self.target_model)
        if mapped_verbosity is not None:
            self.litellm_params["verbosity"] = mapped_verbosity

        if self.max_tokens is None:
            self.max_tokens = model_max_output_tokens(self.target_model)
        self.litellm_params.update(
            _optional_generation_params(
                max_tokens=self.max_tokens,
                top_p=self.top_p,
                frequency_penalty=self.frequency_penalty,
                presence_penalty=self.presence_penalty,
                stop=self.stop,
                seed=self.seed,
            )
        )

        if self.effective_service_tier is not None:
            self.litellm_params["service_tier"] = self.effective_service_tier

        self.prompt_cache_key = apply_prompt_cache_routing(
            self.litellm_params,
            model=self.target_model,
            tenant_id=self.tenant_id,
            agent_name=get_agent_name(),
            conversation_id=_resolve_usage_conversation_id(self.context),
        )

        # Normalize parameters based on model-specific requirements
        self.litellm_params = normalize_llm_parameters(self.target_model, **self.litellm_params)

    async def _apply_provider_policy(self) -> None:
        # The provider catalog is advisory and may be incomplete. The
        # code-owned per-parameter capability set is authoritative; omit every
        # supplied sampling field that is not explicitly supported before
        # LiteLLM can forward it verbatim.
        self.omitted_sampling_params: list[str] = []
        sampling_omission_reasons: list[str] = []

        def _omit_sampling_params(reason: str, parameter_names: Iterable[str] = SAMPLING_PARAMETER_NAMES) -> None:
            newly_omitted = False
            for param_name in parameter_names:
                if param_name not in self.litellm_params:
                    continue
                if self.litellm_params.pop(param_name) is not None:
                    newly_omitted = True
                    if param_name not in self.omitted_sampling_params:
                        self.omitted_sampling_params.append(param_name)
                    if reason == "model_capability":
                        _record_sampling_param_omission(
                            model_name=self.target_model,
                            param_name=param_name,
                            response_metadata=self.response_metadata,
                        )
            if newly_omitted and reason not in sampling_omission_reasons:
                sampling_omission_reasons.append(reason)

        supported_sampling_params = (
            self.target_spec.supported_sampling_params if self.target_spec is not None else frozenset()
        )
        unsupported_sampling_params = tuple(
            param_name for param_name in SAMPLING_PARAMETER_NAMES if param_name not in supported_sampling_params
        )
        if unsupported_sampling_params:
            _omit_sampling_params("model_capability", unsupported_sampling_params)

        if (
            (self.reasoning_decision.effective_effort is not None or self.reasoning_config.mode == "budget")
            and self.target_spec is not None
            and self.target_spec.thinking_mechanism is not None
        ):
            _omit_sampling_params("anthropic_thinking_disallows_sampling_params")

        apply_chat_reasoning_parameters(
            self.litellm_params,
            model=self.target_model,
            spec=self.target_spec,
            decision=self.reasoning_decision,
            include_reasoning=self.include_reasoning,
            show_reasoning=self.show_reasoning,
        )
        self.sampling_params_omission_reason = (
            ",".join(sampling_omission_reasons) if sampling_omission_reasons else None
        )

        _bind_request_credentials(self.credential_params, self.litellm_params, self.response_metadata)
        if (
            self.response_format is not None
            and extract_provider(self.target_model, default=None) == OPENROUTER_PROVIDER_ID
        ):
            # OpenRouter otherwise permits routing to endpoints that ignore response_format.
            extra_body = dict(self.litellm_params.get("extra_body", {}))
            provider_preferences = dict(extra_body.get("provider", {}))
            provider_preferences["require_parameters"] = True
            self.litellm_params["extra_body"] = {**extra_body, "provider": provider_preferences}
        if self.prompt_cache_key is not None and extract_provider(self.target_model, default=None) == "xai":
            extra_headers = dict(self.litellm_params.get("extra_headers") or {})
            extra_headers["x-grok-conv-id"] = self.prompt_cache_key
            self.litellm_params["extra_headers"] = extra_headers
        self.provider_charge_plan = await _capture_chat_charge_plan(
            model=self.target_model,
            credentials=self.credential_params,
            tenant_id=self.tenant_id,
            params=self.litellm_params,
            input_field="messages",
            service_tier=self.effective_service_tier,
        )

    def _prepare_ledger(self) -> None:
        self.retained_parameters = dispatched_generation_parameters(
            self.litellm_params,
            model=self.target_model,
            max_tokens=self.litellm_params.get("max_completion_tokens", self.litellm_params.get("max_tokens")),
            response_format=self.litellm_params.get("response_format"),
        )

        self.operation_type = "stream" if self.stream else "completion"
        self.request_start = llm_clock().perf_counter()

        self.sent_reasoning_effort = provider_reasoning_effort(self.litellm_params)
        native_thinking = self.litellm_params.get("thinking") or {}
        if native_thinking.get("type") == "disabled":
            self.sent_reasoning_effort = "none"
        elif native_thinking.get("type") == "adaptive":
            self.sent_reasoning_effort = self.litellm_params.get("output_config", {}).get("effort")
        elif native_thinking.get("type") == "enabled" and self.reasoning_config.mode != "budget":
            self.sent_reasoning_effort = self.reasoning_decision.effective_effort
        self.sent_reasoning = self.litellm_params.get("reasoning")
        self.reasoning_fields = _reasoning_intent_fields(self.reasoning_config, self.sent_reasoning_effort)
        self.ledger = _request_ledger(
            tenant_id=self.tenant_id,
            context=self.context,
            model=self.target_model,
            requested_model=self.model,
            operation="chat_completion",
            service_tier=self.effective_service_tier,
            charge_plan=self.provider_charge_plan,
            metadata=self.reasoning_fields,
            request_start=self.request_start,
        )
        self.sent_thinking_mechanism = (
            self.target_spec.thinking_mechanism
            if self.sent_reasoning_effort and self.sent_reasoning_effort != "none" and self.target_spec is not None
            else None
        )
        self.omitted_sampling_params_csv = ",".join(self.omitted_sampling_params)
        reasoning_info = (
            f", reasoning={self.sent_reasoning}"
            if isinstance(self.sent_reasoning, dict)
            else f", reasoning_effort={self.sent_reasoning_effort}"
            if self.sent_reasoning_effort
            else ""
        )
        thinking_info = f", thinking_mechanism={self.sent_thinking_mechanism}" if self.sent_thinking_mechanism else ""
        sampling_info = (
            f", omitted_sampling_params={self.omitted_sampling_params_csv}"
            f", sampling_omission_reason={self.sampling_params_omission_reason}"
            if self.omitted_sampling_params and self.sampling_params_omission_reason is not None
            else ""
        )
        tools_info = (
            f", tools={len(self.litellm_params.get('tools', []))}" if self.litellm_params.get("tools") else ", tools=0"
        )
        tool_choice_info = f", tool_choice={self.litellm_params.get('tool_choice', 'none')}"
        self.expected_tool_names = _tool_names_from_response_tools(self.tools)
        logger.info(
            f"Starting {self.operation_type} request to model '{self.target_model}' at {self.request_start:.3f}s "
            f"with temperature {self.litellm_params.get('temperature', 'default')}"
            f"{reasoning_info}{thinking_info}{sampling_info}{tools_info}{tool_choice_info}, "
            f"timeout={self.effective_request_timeout:g}s",
            event="llm.request.started",
            data={
                "model": self.target_model,
                "provider": get_model_provider(self.target_model),
                "operation": self.operation_type,
                "transport": type(self.chat_adapter).__name__,
                "tool_choice": self.litellm_params.get("tool_choice"),
                **self.tool_catalog_diagnostics,
            },
        )

    def _prepare_observation(self) -> None:
        self._llm_span_tags = {
            "llm.model": self.target_model,
            "llm.stream": str(self.stream),
            "llm.operation": self.operation_type,
        }
        self._llm_span_tags.update(_reasoning_span_tags(self.reasoning_fields))
        if self.sent_thinking_mechanism is not None:
            self._llm_span_tags["llm.thinking_mechanism"] = self.sent_thinking_mechanism
        if self.omitted_sampling_params and self.sampling_params_omission_reason is not None:
            self._llm_span_tags["llm.omitted_sampling_params"] = self.omitted_sampling_params_csv
            self._llm_span_tags["llm.sampling_omission_reason"] = self.sampling_params_omission_reason

        self._cc_model_provider, self._cc_llmobs_prompt, self._cc_llmobs_input_data, self._cc_llmobs_tags = (
            _llmobs_setup(
                target_model=self.target_model,
                normalized_messages=self.normalized_messages,
                stream=self.stream,
                tool_choice=self.tool_choice if self.tools else None,
                tools=self.tools,
                reasoning_effort=self.sent_reasoning_effort,
                reasoning_summary=None,
                tag_operation="chat_completion",
                prompt_operation="create_chat_completion",
            )
        )
        _set_diagnostic_fields(
            self.response_metadata,
            _PREPARE_MODEL_STREAM_DIAGNOSTIC,
            effective_model=self.target_model,
            service_tier=self.effective_service_tier,
            prompt_cache_key=self.prompt_cache_key,
            reasoning_mode=self.reasoning_config.mode,
            reasoning_decision=self.reasoning_decision.reason,
            reasoning_effort=self.sent_reasoning_effort,
            reasoning=self.sent_reasoning,
            tool_count=len(self.litellm_params.get("tools", []) or []),
        )
        self._cc_llmobs_metadata = {
            "model_name": self.target_model,
            "model_provider": self._cc_model_provider,
            "stream": self.stream,
            "operation": "chat_completion",
            **self.reasoning_fields,
        }
        self._cc_llmobs_tags.update(_reasoning_span_tags(self.reasoning_fields))
        if self.sent_thinking_mechanism is not None:
            self._cc_llmobs_tags["llm.thinking_mechanism"] = self.sent_thinking_mechanism
            self._cc_llmobs_metadata["thinking_mechanism"] = self.sent_thinking_mechanism
        if self.omitted_sampling_params and self.sampling_params_omission_reason is not None:
            self._cc_llmobs_tags["llm.omitted_sampling_params"] = self.omitted_sampling_params_csv
            self._cc_llmobs_tags["llm.sampling_omission_reason"] = self.sampling_params_omission_reason
            self._cc_llmobs_metadata["omitted_sampling_params"] = self.omitted_sampling_params
            self._cc_llmobs_metadata["sampling_omission_reason"] = self.sampling_params_omission_reason

    async def _stream(self):
        self.provider_attempt_number = 0
        self.provider_failure_recorded = False
        # For streaming: manually manage the span so it stays open until
        # the stream is fully consumed in _wrap_stream_with_metrics.
        self._llm_span_cm = tracing.start_span("llm.completion", resource=self.target_model, tags=self._llm_span_tags)
        self._llm_span = self._llm_span_cm.__enter__()
        try:
            await admit_llm_request(
                self.tenant_id,
                response_metadata=self.response_metadata,
            )
            with llmobs.annotation_context(prompt=self._cc_llmobs_prompt):
                self._cc_llmobs_span_handle = self.start_request_observation()

                return await self.service._open_stream_with_retry(
                    self._open_chat_stream,
                    response_metadata=self.response_metadata,
                    retry=self._retry_stream_open,
                )
        except LLMUsageAccountingError as e:
            redacted_exc_info = _redacted_provider_exc_info(e)
            if self._cc_llmobs_span_handle is not None:
                llmobs.finish_llm_span(self._cc_llmobs_span_handle, exc_info=redacted_exc_info)
            raise
        except (asyncio.CancelledError, Exception) as e:
            redacted_exc_info = _redacted_provider_exc_info(e)
            with contextlib.suppress(Exception):
                self._llm_span_cm.__exit__(*redacted_exc_info)
            if self._cc_llmobs_span_handle is not None:
                llmobs.finish_llm_span(self._cc_llmobs_span_handle, exc_info=redacted_exc_info)
            if not self.provider_failure_recorded:
                await usage_recording.record_llm_usage_event(
                    tenant_id=self.tenant_id,
                    context=self.context,
                    model=self.target_model,
                    input_tokens=0,
                    output_tokens=0,
                    cached_tokens=0,
                    cache_write_tokens=0,
                    usage_event_key=self.usage_event_key,
                    duration_ms=int((llm_clock().perf_counter() - self.request_start) * 1000),
                    success=False,
                    error_type=type(e).__name__,
                    metadata={
                        "operation": "chat_completion",
                        "stream": True,
                        "reasoning_effort": provider_reasoning_effort(self.litellm_params),
                    },
                )
            e.add_note(f"LiteLLM {self.operation_type} failed with model '{self.target_model}'")
            raise

    def _report_completion(self) -> None:
        if self._cc_llmobs_span_handle is not None:
            try:
                llmobs.annotate_llmobs_span(
                    span=self._cc_llmobs_span_handle.span,
                    output_data=llmobs.build_output_data(
                        content=self.message.content,
                        reasoning_summary=self.message.reasoning_content,
                        tool_calls=[_serialize_tool_call(call) for call in self.message.tool_calls]
                        if self.message.tool_calls
                        else None,
                    ),
                    metrics=llmobs.build_metrics(
                        input_tokens=self.input_tokens,
                        output_tokens=self.output_tokens,
                        reasoning_tokens=self.reasoning_tokens,
                        total_cost=self.cost if self.cost else None,
                        input_cost=self.input_cost_val,
                        output_cost=self.output_cost_val,
                    ),
                    tags={
                        **self._cc_llmobs_tags,
                        "llm.operation": "chat_completion",
                    },
                )
            finally:
                llmobs.finish_llm_span(self._cc_llmobs_span_handle)
                self._cc_llmobs_span_handle = None

        # Emit DD metrics for non-streaming completion
        self._llm_span.set_tag("llm.completion_seconds", self.request_duration)
        nonstream_histograms: dict[str, float] = {
            "llm.completion_seconds": self.request_duration,
            # Prompt cache counters: emit unconditionally so
            # dashboards see zero-hit calls as cache misses.
            "llm.cache_read_tokens": self.cache_read_tokens,
            "llm.cache_creation_tokens": self.cache_creation_tokens,
        }
        self._llm_span.set_tag("llm.input_tokens", self.input_tokens)
        self._llm_span.set_tag("llm.output_tokens", self.output_tokens)
        self._llm_span.set_tag("llm.reasoning_tokens", self.reasoning_tokens)
        self._llm_span.set_tag("llm.total_cost", self.cost)
        nonstream_histograms["llm.input_tokens"] = self.input_tokens
        nonstream_histograms["llm.output_tokens"] = self.output_tokens
        nonstream_histograms["llm.cost"] = float(self.cost)
        if self.input_tokens > 0:
            nonstream_histograms["llm.cache_hit_ratio"] = self.cache_read_tokens / self.input_tokens
        _emit_llm_histograms_async(
            model=self.target_model,
            histograms=nonstream_histograms,
            counters={"llm.calls": 1},
        )

        # Anthropic prompt-cache hit/miss classification for W2.7.
        # Counterpart of the streaming emission in
        # ``_wrap_stream_with_metrics``. Gated on the same
        # ``_supports_anthropic_prompt_cache`` predicate so non-Anthropic
        # providers don't register as misses.
        if _supports_anthropic_prompt_cache(self.target_model):
            _emit_anthropic_cache_metric(self.target_model, self.cache_read_tokens, self.cache_creation_tokens)

    async def _complete(self):
        with _redacted_provider_span(
            "llm.completion", resource=self.target_model, tags=self._llm_span_tags
        ) as self._llm_span:
            usage_committed = False
            provider_started = False
            provider_dispatch_attempt: ProviderDispatchAttempt | None = None
            result: Any | None = None
            try:
                await admit_llm_request(
                    self.tenant_id,
                    response_metadata=self.response_metadata,
                )
                with llmobs.annotation_context(prompt=self._cc_llmobs_prompt):
                    self._cc_llmobs_span_handle = self.start_request_observation()
                    async with self.service._provider_capacity.slot(self.tenant_id):
                        chat_request, provider_dispatch_attempt = await self.prepare_chat_attempt(self.usage_event_key)
                        root_turn_authority.check_current_root_turn()
                        provider_started = True
                        if self._on_provider_dispatch is not None:
                            self._on_provider_dispatch()
                        result = await self.chat_adapter.complete(chat_request)

                generation_id = openrouter_generation_id(result)
                if provider_dispatch_attempt is not None and generation_id is not None:
                    provider_dispatch_attempt.observe_provider_generation(generation_id)

                self.message = result.choices[0].message if result.choices else None
                if self.message is None:
                    raise LLMProtocolError("Chat provider returned a completion without an assistant message")
                if self.message.content:
                    split = _split_complete_thinking_tags_from_public_text(
                        self.message.content, model=self.target_model
                    )
                    if split.public_text != self.message.content:
                        logger.info(
                            "Split Bedrock thinking tags out of non-stream public assistant text",
                            event="llm.bedrock.thinking_tags_split",
                            data={"model": self.target_model, "operation": "chat_completion"},
                        )
                        self.message.content = split.public_text.lstrip()
                    if split.reasoning_text:
                        self.message.reasoning_content = (self.message.reasoning_content or "") + split.reasoning_text
                    if self.message.content:
                        _assert_public_text_delta(
                            self.message.content,
                            enabled_tool_names=self.expected_tool_names,
                            model=self.target_model,
                            operation="chat_completion",
                            event=result,
                        )

                request_end = llm_clock().perf_counter()
                self.request_duration = request_end - self.request_start

                usage_committed = True
                usage = await self.ledger.settle_receipt(
                    result,
                    duration_ms=int(self.request_duration * 1000),
                    usage_event_key=self.usage_event_key,
                    provider_dispatch_attempt=provider_dispatch_attempt,
                )
                self.input_tokens, self.output_tokens = usage.input_tokens, usage.output_tokens
                self.cache_read_tokens, self.cache_creation_tokens = (
                    usage.cache_read_tokens,
                    usage.cache_creation_tokens,
                )
                self.reasoning_tokens = usage.reasoning_tokens
                self.input_cost_val = usage.input_cost
                self.output_cost_val = usage.output_cost
                self.cost = usage.total_cost
                _LAST_EXECUTION_COST_USD.set(_decimal_cost(self.cost))

                self.service._record_nonstream_context_metrics(
                    self.context,
                    model=self.target_model,
                    requested_model=self.model,
                    usage=usage,
                    cost=self.cost,
                    total_cost_usd=_decimal_cost(self.cost),
                    reasoning_effort=provider_reasoning_effort(self.litellm_params),
                    label="non-stream",
                )

                # Annotate and close the LLMObs span unconditionally — this must
                # run regardless of whether ``context`` is present to avoid leaking
                # an open Datadog span when callers pass context=None.
                self._report_completion()

                return result

            except LLMUsageAccountingError as e:
                await _record_dispatched_charge_unknown(provider_dispatch_attempt, e)
                redacted_exc_info = _redacted_provider_exc_info(e)
                if self._cc_llmobs_span_handle is not None:
                    llmobs.finish_llm_span(self._cc_llmobs_span_handle, exc_info=redacted_exc_info)
                raise
            except (asyncio.CancelledError, Exception) as e:
                redacted_exc_info = _redacted_provider_exc_info(e)
                if self._cc_llmobs_span_handle is not None:
                    llmobs.finish_llm_span(self._cc_llmobs_span_handle, exc_info=redacted_exc_info)
                await self.ledger.record_failed_request(
                    e,
                    result=result,
                    usage_committed=usage_committed,
                    provider_started=provider_started,
                    usage_event_key=self.usage_event_key,
                    provider_dispatch_attempt=provider_dispatch_attempt,
                    reasoning_effort=provider_reasoning_effort(self.litellm_params),
                )
                e.add_note(f"LiteLLM {self.operation_type} failed with model '{self.target_model}'")
                raise

    async def capture_chat_snapshot(self, event_key: str, request: dict[str, Any], representation: str) -> None:
        # Native adapters observe the encoded attempt at the shared HTTP boundary; legacy captures its kwargs.
        with _diagnostic_span(
            self.response_metadata,
            _PREPARE_MODEL_STREAM_DIAGNOSTIC,
            "record_llm_request_snapshot",
            "Record LLM request snapshot",
        ):
            await request_capture.record_llm_request_snapshot(
                tenant_id=self.tenant_id,
                context=self.context,
                usage_event_key=event_key,
                messages=self.messages,
                tools=self.tools,
                params={
                    **self.retained_parameters,
                    "stream": self.stream,
                    "reasoning_effort": self.sent_reasoning_effort,
                    "reasoning": self.sent_reasoning,
                    "tool_choice": self.litellm_params.get("tool_choice"),
                    "service_tier": self.effective_service_tier,
                    "history_windowed": self.history_windowed,
                    "provider_request_representation": representation,
                    "provider_transport": type(self.chat_adapter).__name__,
                },
                provider_request=request,
            )

    async def prepare_chat_attempt(self, event_key: str) -> tuple[ChatRequest, ProviderDispatchAttempt]:
        parameters = _provider_attempt_params(self.litellm_params)
        request_id = attach_provider_request_correlation(parameters, self.target_model)
        if not self.chat_adapter.native_wire:
            await self.capture_chat_snapshot(event_key, parameters, "litellm_parameters")
        # A capacity or credential wait, or a preceding retry, may outlive the current HTTP pool.
        client = self.chat_adapter.request_client(self.target_model)

        async def capture_native_request(request: NativeRequestSnapshot) -> None:
            await self.capture_chat_snapshot(
                event_key,
                {"method": request.method, "url": request.url, "body": request.body},
                "native_http_json_request",
            )
            root_turn_authority.check_current_root_turn()  # Capture can await long enough to lose the lease.

        request = ChatRequest(
            model=self.target_model,
            parameters=parameters,
            client=client,
            before_send=capture_native_request if self.chat_adapter.native_wire else None,
        )
        attempt = await dispatch_admission.arm_provider_dispatch_accounting(
            context=self.context,
            tenant_id=self.tenant_id,
            model=self.target_model,
            usage_event_key=event_key,
            operation="chat_completion",
            provider_request_id=request_id,
            charge_plan=self.provider_charge_plan,
            request_params=parameters,
            requested_model_name=self.model,
            resolved_model_name=self.target_model,
        )
        return request, attempt

    def start_request_observation(self) -> LLMObsSpanHandle:
        return llmobs.start_llm_span(
            name="llm",
            ml_app=llmobs.resolve_ml_app(use_service_fallback=False),
            model_name=self.target_model,
            model_provider=self._cc_model_provider,
            input_data=self._cc_llmobs_input_data,
            metadata=self._cc_llmobs_metadata,
            tags=self._cc_llmobs_tags,
        )
