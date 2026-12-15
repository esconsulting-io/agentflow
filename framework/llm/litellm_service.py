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
from threading import Lock
from typing import Any
import warnings

import config.settings as config
from config.settings import (
    DEFAULT_LLM_CONCURRENCY_LIMIT,
    LITELLM_TIMEOUT,
)
from framework import request_capture
from framework.budget.errors import BudgetEnforcementUnavailable
from framework.budget.provider_dispatch_attempt import ProviderDispatchAttempt
from framework.context.usage import get_usage_principal_id
from framework.database.job_control import root_turn_authority
from framework.llm import batch_completion
from framework.llm._prompt_cache import (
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
from framework.llm.billing import (
    dispatch_admission,
    usage_recording,
)
from framework.llm.billing.errors import (
    LLMUsageAccountingError,
    ProviderChargeUnknownError,
    StreamTokenCountingError,
)
from framework.llm.billing.provider_receipts import openrouter_generation_id
from framework.llm.billing.usage_recording import (
    _decimal_cost,
    _resolve_usage_conversation_id,
    resolve_usage_event_key,
)
from framework.llm.capacity import ProviderCapacity
from framework.llm.generation_params import _optional_generation_params
from framework.llm.http_client import capture_request_timing
from framework.llm.llm_clock import llm_clock
from framework.llm.llm_config import validate_top_p_value
from framework.llm.model_dispatch import (
    _LAST_EXECUTION_COST_USD,
    _OPEN_PROVIDER_STREAM_DIAGNOSTIC,
    _PREPARE_MODEL_STREAM_DIAGNOSTIC,
    DiagnosticPhaseChannel,
    ResponseMetadata,
    _bind_request_credentials,
    _capture_chat_charge_plan,
    _decrement_rate_limit_counter,
    _diagnostic_span,
    _dispatch_temperature,
    _finish_diagnostic_span,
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
    _start_diagnostic_span,
    _strip_runtime_context_marker,
    _validate_tool_support,
    attach_provider_request_correlation,
    normalize_llm_parameters,
    reasoning_replay_scope,
)
from framework.llm.model_registry import (
    SAMPLING_PARAMETER_NAMES,
    ResponsesAPIRequiredError,
    get_model_provider,
    get_model_spec,
    map_text_verbosity_for_model,
    model_max_output_tokens,
    supports_top_p,
    validate_model_response_format,
)
from framework.llm.provider_request_ledger import attempt_usage_event_key
from framework.llm.provider_stream import (
    StreamIdleTimeout,
    _emit_llm_histograms_async,
    _emit_stream_open_metrics,
    _finish_unstarted_stream,
    _ManagedStream,
    _prime_async_stream,
    _ResponsesEventHeartbeat,
)
from framework.llm.providers import litellm_transport, selection as chat_adapters
from framework.llm.providers.chat import (
    JSON_OBJECT_INSTRUCTION,
    ChatRequest,
    InputTokenCounter,
    with_json_object_instruction,
)
from framework.llm.providers.errors import (
    LLMProtocolError,
    provider_rejection_proves_no_spend,
)
from framework.llm.providers.litellm_transport import send_response
from framework.llm.providers.reasoning import apply_chat_reasoning_parameters
from framework.llm.providers.responses import (
    messages_to_responses_input,
    responses_tool_choice,
    tools_to_responses_format,
)
from framework.llm.reasoning import ReasoningConfig
from framework.llm.service_tier import service_tier_for_model
from framework.llm.stream_accounting import StreamAccountingMixin
from framework.llm.stream_protocol import (
    RedactedProviderDiagnosticError,
    ResponsesPreOutputEOFError,
    _assert_public_text_delta,
    _assert_responses_nonstream_output_contract,
    _compaction_output,
    _redacted_provider_exc_info,
    _redacted_provider_span,
    _split_complete_thinking_tags_from_public_text,
    _tool_catalog_diagnostics,
    _tool_names_from_response_tools,
)
from framework.llm.tenant_resolution import ResolvedTenantModel
from framework.llm.thinking_history import ThinkingHistory, validate_thinking_history
from framework.llm.usage_helpers import usage_field
from framework.llm.utils import extract_provider
from framework.model_requests.parameters import dispatched_generation_parameters
from framework.model_requests.provider_request import NativeRequestSnapshot, provider_reasoning_effort
from framework.model_requests.response_formats import to_responses_text_format
from framework.observability import llmobs, tracing
from framework.observability.enhanced_logger import get_logger
from framework.observability.llmobs import LLMObsSpanHandle
from framework.observability.usage_context import get_agent_name
from framework.provider_catalog.provider_ids import OPENROUTER_PROVIDER_ID
from framework.utils.service_registry import ServiceRegistry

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
        target_model = model
        effective_request_timeout, tenant_id, response_metadata = self._begin_provider_request(
            target_model, tenant_id=tenant_id, response_metadata=response_metadata, request_timeout=request_timeout
        )

        # Resolve the usage-event idempotency key once, here, so the usage event
        # and the request snapshot share it (and join) across the stream,
        # non-stream, and error paths below.
        usage_event_key = resolve_usage_event_key(usage_event_key)

        # Resolve + price BEFORE reserving capacity. If the BYO policy remaps
        # to an unpriced model (or `resolve_tenant_model` raises), we'd
        # otherwise increment the shared RPM counter and never decrement it.
        # A pre-resolved model skips only the policy lookup. Pricing remains a
        # cheap local guard at this LLM boundary unless the immediate caller
        # already checked this same resolved model before delegating.
        resolved_model = await _resolve_request_model(
            requested_model=target_model,
            tenant_id=tenant_id,
            resolved_model=_resolved_model,
            tools=tools,
            response_format=response_format,
            allow_model_policy_fallback=allow_model_policy_fallback,
            require_vision_model=require_vision_model,
            response_metadata=response_metadata,
        )
        target_model = resolved_model.model
        if top_p is not None and supports_top_p(target_model):
            validate_top_p_value(target_model, top_p, field_name="request")
        target_spec = get_model_spec(target_model)
        if target_spec is not None and target_spec.requires_responses_api:
            raise ResponsesAPIRequiredError(target_model)
        _validate_tool_support(target_model, tools)
        tool_catalog_diagnostics = _tool_catalog_diagnostics(tools)
        if thinking_history is not None:
            validate_thinking_history(thinking_history, target_model)
        reasoning_config, reasoning_decision = _request_reasoning(
            target_model, target_spec, reasoning, include_reasoning
        )
        effective_service_tier = service_tier_for_model(service_tier, target_model)
        _set_diagnostic_fields(
            response_metadata,
            _PREPARE_MODEL_STREAM_DIAGNOSTIC,
            operation="chat_completion",
            requested_model=model,
            effective_model=target_model,
            model_provider=get_model_provider(target_model),
            service_tier=effective_service_tier,
            stream=stream,
            reasoning_mode=reasoning_config.mode,
            reasoning_decision=reasoning_decision.reason,
        )

        chat_adapter = chat_adapters.chat_adapter_for_model(target_model)

        working_messages = (
            with_json_object_instruction(messages)
            if response_format and response_format.get("type") == "json_object"
            else messages
        )

        normalized_messages, credential_params = await _prepare_dispatch_messages(
            working_messages,
            model=target_model,
            tenant_id=tenant_id,
            tools=tools,
            response_metadata=response_metadata,
            responses=False,
            credential_mode=resolved_model.policy.mode if tenant_id else "active",
        )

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
        _validate_anthropic_ordered_system_messages(normalized_messages, target_model)
        # One TTL resolution per dispatch, before any marker is built. Env and
        # catalog state can both move under a request, and a TTL that changed
        # between two parts would put a marker on the wire that settlement never
        # priced. The resolved pair travels to the charge plan below.
        cache_ttls = resolve_anthropic_cache_ttls(target_model)
        cache_tagged_messages = _apply_anthropic_prompt_cache(normalized_messages, target_model, ttls=cache_ttls)
        cache_tagged_messages = _apply_anthropic_history_cache(cache_tagged_messages, target_model, ttls=cache_ttls)
        cache_tagged_messages = _strip_system_cache_breakpoint_offset(cache_tagged_messages)
        cache_tagged_messages = _strip_runtime_context_marker(cache_tagged_messages)

        litellm_params = {
            "model": target_model,
            "messages": cache_tagged_messages,
            "temperature": temperature,
            "stream": stream,
            "timeout": effective_request_timeout,
        }
        if thinking_history is not None:
            litellm_params["thinking_history"] = thinking_history
        if stream:
            litellm_params["stream_options"] = {"include_usage": True}

        # Add optional parameters. Tool definitions get Anthropic cache_control
        # stamped on the last entry so the tools array is cached as a single
        # stable prefix; no-op for non-Anthropic providers and for empty
        # lists. The helper never mutates the shared Tool._tool_definition
        # references.
        if tools:
            litellm_params["tools"] = _apply_anthropic_tool_cache(tools, target_model, ttls=cache_ttls)
            litellm_params["tool_choice"] = "auto" if tool_choice is None else tool_choice

        if response_format:
            validate_model_response_format(target_model, response_format)
            litellm_params["response_format"] = response_format

        mapped_verbosity = map_text_verbosity_for_model(verbosity, target_model)
        if mapped_verbosity is not None:
            litellm_params["verbosity"] = mapped_verbosity

        if max_tokens is None:
            max_tokens = model_max_output_tokens(target_model)
        litellm_params.update(
            _optional_generation_params(
                max_tokens=max_tokens,
                top_p=top_p,
                frequency_penalty=frequency_penalty,
                presence_penalty=presence_penalty,
                stop=stop,
                seed=seed,
            )
        )

        if effective_service_tier is not None:
            litellm_params["service_tier"] = effective_service_tier

        prompt_cache_key = apply_prompt_cache_routing(
            litellm_params,
            model=target_model,
            tenant_id=tenant_id,
            agent_name=get_agent_name(),
            conversation_id=_resolve_usage_conversation_id(context),
        )

        # Normalize parameters based on model-specific requirements
        litellm_params = normalize_llm_parameters(target_model, **litellm_params)

        # The provider catalog is advisory and may be incomplete. The
        # code-owned per-parameter capability set is authoritative; omit every
        # supplied sampling field that is not explicitly supported before
        # LiteLLM can forward it verbatim.
        omitted_sampling_params: list[str] = []
        sampling_omission_reasons: list[str] = []

        def _omit_sampling_params(reason: str, parameter_names: Iterable[str] = SAMPLING_PARAMETER_NAMES) -> None:
            newly_omitted = False
            for param_name in parameter_names:
                if param_name not in litellm_params:
                    continue
                if litellm_params.pop(param_name) is not None:
                    newly_omitted = True
                    if param_name not in omitted_sampling_params:
                        omitted_sampling_params.append(param_name)
                    if reason == "model_capability":
                        _record_sampling_param_omission(
                            model_name=target_model,
                            param_name=param_name,
                            response_metadata=response_metadata,
                        )
            if newly_omitted and reason not in sampling_omission_reasons:
                sampling_omission_reasons.append(reason)

        supported_sampling_params = target_spec.supported_sampling_params if target_spec is not None else frozenset()
        unsupported_sampling_params = tuple(
            param_name for param_name in SAMPLING_PARAMETER_NAMES if param_name not in supported_sampling_params
        )
        if unsupported_sampling_params:
            _omit_sampling_params("model_capability", unsupported_sampling_params)

        if (
            (reasoning_decision.effective_effort is not None or reasoning_config.mode == "budget")
            and target_spec is not None
            and target_spec.thinking_mechanism is not None
        ):
            _omit_sampling_params("anthropic_thinking_disallows_sampling_params")

        apply_chat_reasoning_parameters(
            litellm_params,
            model=target_model,
            spec=target_spec,
            decision=reasoning_decision,
            include_reasoning=include_reasoning,
            show_reasoning=show_reasoning,
        )
        sampling_params_omission_reason = ",".join(sampling_omission_reasons) if sampling_omission_reasons else None

        _bind_request_credentials(credential_params, litellm_params, response_metadata)
        if response_format is not None and extract_provider(target_model, default=None) == OPENROUTER_PROVIDER_ID:
            # OpenRouter otherwise permits routing to endpoints that ignore response_format.
            extra_body = dict(litellm_params.get("extra_body", {}))
            provider_preferences = dict(extra_body.get("provider", {}))
            provider_preferences["require_parameters"] = True
            litellm_params["extra_body"] = {**extra_body, "provider": provider_preferences}
        if prompt_cache_key is not None and extract_provider(target_model, default=None) == "xai":
            extra_headers = dict(litellm_params.get("extra_headers") or {})
            extra_headers["x-grok-conv-id"] = prompt_cache_key
            litellm_params["extra_headers"] = extra_headers
        provider_charge_plan = await _capture_chat_charge_plan(
            model=target_model,
            credentials=credential_params,
            tenant_id=tenant_id,
            params=litellm_params,
            input_field="messages",
            service_tier=effective_service_tier,
        )
        retained_parameters = dispatched_generation_parameters(
            litellm_params,
            model=target_model,
            max_tokens=litellm_params.get("max_completion_tokens", litellm_params.get("max_tokens")),
            response_format=litellm_params.get("response_format"),
        )

        operation_type = "stream" if stream else "completion"
        request_start = llm_clock().perf_counter()

        sent_reasoning_effort = provider_reasoning_effort(litellm_params)
        native_thinking = litellm_params.get("thinking") or {}
        if native_thinking.get("type") == "disabled":
            sent_reasoning_effort = "none"
        elif native_thinking.get("type") == "adaptive":
            sent_reasoning_effort = litellm_params.get("output_config", {}).get("effort")
        elif native_thinking.get("type") == "enabled" and reasoning_config.mode != "budget":
            sent_reasoning_effort = reasoning_decision.effective_effort
        sent_reasoning = litellm_params.get("reasoning")
        reasoning_fields = _reasoning_intent_fields(reasoning_config, sent_reasoning_effort)
        ledger = _request_ledger(
            tenant_id=tenant_id,
            context=context,
            model=target_model,
            requested_model=model,
            operation="chat_completion",
            service_tier=effective_service_tier,
            charge_plan=provider_charge_plan,
            metadata=reasoning_fields,
            request_start=request_start,
        )
        sent_thinking_mechanism = (
            target_spec.thinking_mechanism
            if sent_reasoning_effort and sent_reasoning_effort != "none" and target_spec is not None
            else None
        )
        omitted_sampling_params_csv = ",".join(omitted_sampling_params)
        reasoning_info = (
            f", reasoning={sent_reasoning}"
            if isinstance(sent_reasoning, dict)
            else f", reasoning_effort={sent_reasoning_effort}"
            if sent_reasoning_effort
            else ""
        )
        thinking_info = f", thinking_mechanism={sent_thinking_mechanism}" if sent_thinking_mechanism else ""
        sampling_info = (
            f", omitted_sampling_params={omitted_sampling_params_csv}"
            f", sampling_omission_reason={sampling_params_omission_reason}"
            if omitted_sampling_params and sampling_params_omission_reason is not None
            else ""
        )
        tools_info = f", tools={len(litellm_params.get('tools', []))}" if litellm_params.get("tools") else ", tools=0"
        tool_choice_info = f", tool_choice={litellm_params.get('tool_choice', 'none')}"
        expected_tool_names = _tool_names_from_response_tools(tools)
        logger.info(
            f"Starting {operation_type} request to model '{target_model}' at {request_start:.3f}s "
            f"with temperature {litellm_params.get('temperature', 'default')}"
            f"{reasoning_info}{thinking_info}{sampling_info}{tools_info}{tool_choice_info}, "
            f"timeout={effective_request_timeout:g}s",
            event="llm.request.started",
            data={
                "model": target_model,
                "provider": get_model_provider(target_model),
                "operation": operation_type,
                "transport": type(chat_adapter).__name__,
                "tool_choice": litellm_params.get("tool_choice"),
                **tool_catalog_diagnostics,
            },
        )

        async def capture_chat_snapshot(event_key: str, request: dict[str, Any], representation: str) -> None:
            # Native adapters observe the encoded attempt at the shared HTTP boundary; legacy captures its kwargs.
            with _diagnostic_span(
                response_metadata,
                _PREPARE_MODEL_STREAM_DIAGNOSTIC,
                "record_llm_request_snapshot",
                "Record LLM request snapshot",
            ):
                await request_capture.record_llm_request_snapshot(
                    tenant_id=tenant_id,
                    context=context,
                    usage_event_key=event_key,
                    messages=messages,
                    tools=tools,
                    params={
                        **retained_parameters,
                        "stream": stream,
                        "reasoning_effort": sent_reasoning_effort,
                        "reasoning": sent_reasoning,
                        "tool_choice": litellm_params.get("tool_choice"),
                        "service_tier": effective_service_tier,
                        "history_windowed": history_windowed,
                        "provider_request_representation": representation,
                        "provider_transport": type(chat_adapter).__name__,
                    },
                    provider_request=request,
                )

        async def prepare_chat_attempt(event_key: str) -> tuple[ChatRequest, ProviderDispatchAttempt]:
            parameters = _provider_attempt_params(litellm_params)
            request_id = attach_provider_request_correlation(parameters, target_model)
            if not chat_adapter.native_wire:
                await capture_chat_snapshot(event_key, parameters, "litellm_parameters")
            # A capacity or credential wait, or a preceding retry, may outlive the current HTTP pool.
            client = chat_adapter.request_client(target_model)

            async def capture_native_request(request: NativeRequestSnapshot) -> None:
                await capture_chat_snapshot(
                    event_key,
                    {"method": request.method, "url": request.url, "body": request.body},
                    "native_http_json_request",
                )
                root_turn_authority.check_current_root_turn()  # Capture can await long enough to lose the lease.

            request = ChatRequest(
                model=target_model,
                parameters=parameters,
                client=client,
                before_send=capture_native_request if chat_adapter.native_wire else None,
            )
            attempt = await dispatch_admission.arm_provider_dispatch_accounting(
                context=context,
                tenant_id=tenant_id,
                model=target_model,
                usage_event_key=event_key,
                operation="chat_completion",
                provider_request_id=request_id,
                charge_plan=provider_charge_plan,
                request_params=parameters,
                requested_model_name=model,
                resolved_model_name=target_model,
            )
            return request, attempt

        _llm_span_tags = {
            "llm.model": target_model,
            "llm.stream": str(stream),
            "llm.operation": operation_type,
        }
        _llm_span_tags.update(_reasoning_span_tags(reasoning_fields))
        if sent_thinking_mechanism is not None:
            _llm_span_tags["llm.thinking_mechanism"] = sent_thinking_mechanism
        if omitted_sampling_params and sampling_params_omission_reason is not None:
            _llm_span_tags["llm.omitted_sampling_params"] = omitted_sampling_params_csv
            _llm_span_tags["llm.sampling_omission_reason"] = sampling_params_omission_reason

        _cc_model_provider, _cc_llmobs_prompt, _cc_llmobs_input_data, _cc_llmobs_tags = _llmobs_setup(
            target_model=target_model,
            normalized_messages=normalized_messages,
            stream=stream,
            tool_choice=tool_choice if tools else None,
            tools=tools,
            reasoning_effort=sent_reasoning_effort,
            reasoning_summary=None,
            tag_operation="chat_completion",
            prompt_operation="create_chat_completion",
        )
        _set_diagnostic_fields(
            response_metadata,
            _PREPARE_MODEL_STREAM_DIAGNOSTIC,
            effective_model=target_model,
            service_tier=effective_service_tier,
            prompt_cache_key=prompt_cache_key,
            reasoning_mode=reasoning_config.mode,
            reasoning_decision=reasoning_decision.reason,
            reasoning_effort=sent_reasoning_effort,
            reasoning=sent_reasoning,
            tool_count=len(litellm_params.get("tools", []) or []),
        )
        _cc_llmobs_metadata = {
            "model_name": target_model,
            "model_provider": _cc_model_provider,
            "stream": stream,
            "operation": "chat_completion",
            **reasoning_fields,
        }
        _cc_llmobs_tags.update(_reasoning_span_tags(reasoning_fields))
        if sent_thinking_mechanism is not None:
            _cc_llmobs_tags["llm.thinking_mechanism"] = sent_thinking_mechanism
            _cc_llmobs_metadata["thinking_mechanism"] = sent_thinking_mechanism
        if omitted_sampling_params and sampling_params_omission_reason is not None:
            _cc_llmobs_tags["llm.omitted_sampling_params"] = omitted_sampling_params_csv
            _cc_llmobs_tags["llm.sampling_omission_reason"] = sampling_params_omission_reason
            _cc_llmobs_metadata["omitted_sampling_params"] = omitted_sampling_params
            _cc_llmobs_metadata["sampling_omission_reason"] = sampling_params_omission_reason

        def start_request_observation() -> LLMObsSpanHandle:
            return llmobs.start_llm_span(
                name="llm",
                ml_app=llmobs.resolve_ml_app(use_service_fallback=False),
                model_name=target_model,
                model_provider=_cc_model_provider,
                input_data=_cc_llmobs_input_data,
                metadata=_cc_llmobs_metadata,
                tags=_cc_llmobs_tags,
            )

        _cc_llmobs_span_handle: LLMObsSpanHandle | None = None

        if stream:
            provider_attempt_number = 0
            provider_failure_recorded = False
            # For streaming: manually manage the span so it stays open until
            # the stream is fully consumed in _wrap_stream_with_metrics.
            _llm_span_cm = tracing.start_span("llm.completion", resource=target_model, tags=_llm_span_tags)
            _llm_span = _llm_span_cm.__enter__()
            try:
                await admit_llm_request(
                    tenant_id,
                    response_metadata=response_metadata,
                )
                with llmobs.annotation_context(prompt=_cc_llmobs_prompt):
                    _cc_llmobs_span_handle = start_request_observation()

                    async def _open_chat_stream() -> Any:
                        nonlocal provider_attempt_number, provider_failure_recorded
                        provider_attempt_number += 1
                        provider_event_key = attempt_usage_event_key(usage_event_key, provider_attempt_number)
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
                        async with self._llm_stream_slot(tenant_id, response_metadata=response_metadata) as _slot:
                            with (
                                capture_request_timing() as wire_timing,
                                _diagnostic_span(
                                    response_metadata,
                                    _OPEN_PROVIDER_STREAM_DIAGNOSTIC,
                                    "open_provider_stream",
                                    "Open provider stream",
                                    input_data={"operation": "chat_completion", "model": target_model},
                                ) as open_span,
                            ):
                                try:
                                    chat_request, provider_dispatch_attempt = await prepare_chat_attempt(
                                        provider_event_key
                                    )
                                    root_turn_authority.check_current_root_turn()
                                    provider_started = True
                                    if _on_provider_dispatch is not None:
                                        _on_provider_dispatch()
                                    result = await chat_adapter.open_stream(chat_request)
                                    result = await _prime_async_stream(
                                        result,
                                        provider_accepted=chat_adapter.native_wire,
                                    )
                                    _record_provider_open_timing(open_span, wire_timing)
                                except (asyncio.CancelledError, Exception) as exc:
                                    provider_failure_recorded = True
                                    await ledger.record_attempt_failure(
                                        usage_event_key=provider_event_key,
                                        error_type=type(exc).__name__,
                                        stream=True,
                                        reasoning_effort=sent_reasoning_effort,
                                        provider_started=provider_started,
                                        no_spend_proven=provider_rejection_proves_no_spend(exc),
                                        provider_dispatch_attempt=provider_dispatch_attempt,
                                    )
                                    raise

                            request_duration = llm_clock().perf_counter() - request_start
                            _emit_stream_open_metrics(_llm_span, model=target_model, duration=request_duration)
                            slot_stream = _slot.attach(result)
                            metrics_stream = self._wrap_stream_with_metrics(
                                slot_stream,
                                messages,
                                target_model,
                                context,
                                stream,
                                request_start,
                                reasoning_fields=reasoning_fields,
                                response_metadata=response_metadata,
                                span=_llm_span,
                                span_cm=_llm_span_cm,
                                llmobs_span=_cc_llmobs_span_handle,
                                llmobs_input_data=_cc_llmobs_input_data,
                                llmobs_model_provider=_cc_model_provider,
                                llmobs_operation="chat_completion",
                                tenant_id=tenant_id,
                                service_tier=effective_service_tier,
                                expected_tool_names=expected_tool_names,
                                provider_accepted=result.provider_accepted,
                                usage_event_key=provider_event_key,
                                provider_dispatch_attempt=provider_dispatch_attempt,
                                charge_plan=provider_charge_plan,
                                requested_model=model,
                                stream_cleanup=slot_stream,
                            )

                            async def _cleanup_unstarted_chat_stream() -> None:
                                nonlocal provider_failure_recorded
                                provider_failure_recorded = True
                                await _finish_unstarted_stream(
                                    metrics_stream=metrics_stream,
                                    slot_stream=slot_stream,
                                    span_cm=_llm_span_cm,
                                    llmobs_span_handle=_cc_llmobs_span_handle,
                                    provider_dispatch_attempt=provider_dispatch_attempt,
                                    record_unconsumed=lambda: ledger.record_unconsumed_stream(
                                        usage_event_key=provider_event_key,
                                        reasoning_effort=sent_reasoning_effort,
                                        provider_dispatch_attempt=provider_dispatch_attempt,
                                    ),
                                )

                            return _ManagedStream(
                                metrics_stream,
                                slot_stream,
                                on_unstarted_close=_cleanup_unstarted_chat_stream,
                            )

                    return await self._open_stream_with_retry(
                        _open_chat_stream,
                        response_metadata=response_metadata,
                        retry=_retry_stream_open,
                    )
            except LLMUsageAccountingError as e:
                redacted_exc_info = _redacted_provider_exc_info(e)
                if _cc_llmobs_span_handle is not None:
                    llmobs.finish_llm_span(_cc_llmobs_span_handle, exc_info=redacted_exc_info)
                raise
            except (asyncio.CancelledError, Exception) as e:
                redacted_exc_info = _redacted_provider_exc_info(e)
                with contextlib.suppress(Exception):
                    _llm_span_cm.__exit__(*redacted_exc_info)
                if _cc_llmobs_span_handle is not None:
                    llmobs.finish_llm_span(_cc_llmobs_span_handle, exc_info=redacted_exc_info)
                if not provider_failure_recorded:
                    await usage_recording.record_llm_usage_event(
                        tenant_id=tenant_id,
                        context=context,
                        model=target_model,
                        input_tokens=0,
                        output_tokens=0,
                        cached_tokens=0,
                        cache_write_tokens=0,
                        usage_event_key=usage_event_key,
                        duration_ms=int((llm_clock().perf_counter() - request_start) * 1000),
                        success=False,
                        error_type=type(e).__name__,
                        metadata={
                            "operation": "chat_completion",
                            "stream": True,
                            "reasoning_effort": provider_reasoning_effort(litellm_params),
                        },
                    )
                e.add_note(f"LiteLLM {operation_type} failed with model '{target_model}'")
                raise
        else:
            with _redacted_provider_span("llm.completion", resource=target_model, tags=_llm_span_tags) as _llm_span:
                usage_committed = False
                provider_started = False
                provider_dispatch_attempt: ProviderDispatchAttempt | None = None
                result: Any | None = None
                try:
                    await admit_llm_request(
                        tenant_id,
                        response_metadata=response_metadata,
                    )
                    with llmobs.annotation_context(prompt=_cc_llmobs_prompt):
                        _cc_llmobs_span_handle = start_request_observation()
                        async with self._provider_capacity.slot(tenant_id):
                            chat_request, provider_dispatch_attempt = await prepare_chat_attempt(usage_event_key)
                            root_turn_authority.check_current_root_turn()
                            provider_started = True
                            if _on_provider_dispatch is not None:
                                _on_provider_dispatch()
                            result = await chat_adapter.complete(chat_request)

                    generation_id = openrouter_generation_id(result)
                    if provider_dispatch_attempt is not None and generation_id is not None:
                        provider_dispatch_attempt.observe_provider_generation(generation_id)

                    message = result.choices[0].message if result.choices else None
                    if message is None:
                        raise LLMProtocolError("Chat provider returned a completion without an assistant message")
                    if message.content:
                        split = _split_complete_thinking_tags_from_public_text(message.content, model=target_model)
                        if split.public_text != message.content:
                            logger.info(
                                "Split Bedrock thinking tags out of non-stream public assistant text",
                                event="llm.bedrock.thinking_tags_split",
                                data={"model": target_model, "operation": "chat_completion"},
                            )
                            message.content = split.public_text.lstrip()
                        if split.reasoning_text:
                            message.reasoning_content = (message.reasoning_content or "") + split.reasoning_text
                        if message.content:
                            _assert_public_text_delta(
                                message.content,
                                enabled_tool_names=expected_tool_names,
                                model=target_model,
                                operation="chat_completion",
                                event=result,
                            )

                    request_end = llm_clock().perf_counter()
                    request_duration = request_end - request_start

                    usage_committed = True
                    usage = await ledger.settle_receipt(
                        result,
                        duration_ms=int(request_duration * 1000),
                        usage_event_key=usage_event_key,
                        provider_dispatch_attempt=provider_dispatch_attempt,
                    )
                    input_tokens, output_tokens = usage.input_tokens, usage.output_tokens
                    cache_read_tokens, cache_creation_tokens = usage.cache_read_tokens, usage.cache_creation_tokens
                    reasoning_tokens = usage.reasoning_tokens
                    input_cost_val = usage.input_cost
                    output_cost_val = usage.output_cost
                    cost = usage.total_cost
                    _LAST_EXECUTION_COST_USD.set(_decimal_cost(cost))

                    self._record_nonstream_context_metrics(
                        context,
                        model=target_model,
                        requested_model=model,
                        usage=usage,
                        cost=cost,
                        total_cost_usd=_decimal_cost(cost),
                        reasoning_effort=provider_reasoning_effort(litellm_params),
                        label="non-stream",
                    )

                    # Annotate and close the LLMObs span unconditionally — this must
                    # run regardless of whether ``context`` is present to avoid leaking
                    # an open Datadog span when callers pass context=None.
                    if _cc_llmobs_span_handle is not None:
                        try:
                            llmobs.annotate_llmobs_span(
                                span=_cc_llmobs_span_handle.span,
                                output_data=llmobs.build_output_data(
                                    content=message.content,
                                    reasoning_summary=message.reasoning_content,
                                    tool_calls=[_serialize_tool_call(call) for call in message.tool_calls]
                                    if message.tool_calls
                                    else None,
                                ),
                                metrics=llmobs.build_metrics(
                                    input_tokens=input_tokens,
                                    output_tokens=output_tokens,
                                    reasoning_tokens=reasoning_tokens,
                                    total_cost=cost if cost else None,
                                    input_cost=input_cost_val,
                                    output_cost=output_cost_val,
                                ),
                                tags={
                                    **_cc_llmobs_tags,
                                    "llm.operation": "chat_completion",
                                },
                            )
                        finally:
                            llmobs.finish_llm_span(_cc_llmobs_span_handle)
                            _cc_llmobs_span_handle = None

                    # Emit DD metrics for non-streaming completion
                    _llm_span.set_tag("llm.completion_seconds", request_duration)
                    nonstream_histograms: dict[str, float] = {
                        "llm.completion_seconds": request_duration,
                        # Prompt cache counters: emit unconditionally so
                        # dashboards see zero-hit calls as cache misses.
                        "llm.cache_read_tokens": cache_read_tokens,
                        "llm.cache_creation_tokens": cache_creation_tokens,
                    }
                    _llm_span.set_tag("llm.input_tokens", input_tokens)
                    _llm_span.set_tag("llm.output_tokens", output_tokens)
                    _llm_span.set_tag("llm.reasoning_tokens", reasoning_tokens)
                    _llm_span.set_tag("llm.total_cost", cost)
                    nonstream_histograms["llm.input_tokens"] = input_tokens
                    nonstream_histograms["llm.output_tokens"] = output_tokens
                    nonstream_histograms["llm.cost"] = float(cost)
                    if input_tokens > 0:
                        nonstream_histograms["llm.cache_hit_ratio"] = cache_read_tokens / input_tokens
                    _emit_llm_histograms_async(
                        model=target_model,
                        histograms=nonstream_histograms,
                        counters={"llm.calls": 1},
                    )

                    # Anthropic prompt-cache hit/miss classification for W2.7.
                    # Counterpart of the streaming emission in
                    # ``_wrap_stream_with_metrics``. Gated on the same
                    # ``_supports_anthropic_prompt_cache`` predicate so non-Anthropic
                    # providers don't register as misses.
                    if _supports_anthropic_prompt_cache(target_model):
                        _emit_anthropic_cache_metric(target_model, cache_read_tokens, cache_creation_tokens)

                    return result

                except LLMUsageAccountingError as e:
                    await _record_dispatched_charge_unknown(provider_dispatch_attempt, e)
                    redacted_exc_info = _redacted_provider_exc_info(e)
                    if _cc_llmobs_span_handle is not None:
                        llmobs.finish_llm_span(_cc_llmobs_span_handle, exc_info=redacted_exc_info)
                    raise
                except (asyncio.CancelledError, Exception) as e:
                    redacted_exc_info = _redacted_provider_exc_info(e)
                    if _cc_llmobs_span_handle is not None:
                        llmobs.finish_llm_span(_cc_llmobs_span_handle, exc_info=redacted_exc_info)
                    await ledger.record_failed_request(
                        e,
                        result=result,
                        usage_committed=usage_committed,
                        provider_started=provider_started,
                        usage_event_key=usage_event_key,
                        provider_dispatch_attempt=provider_dispatch_attempt,
                        reasoning_effort=provider_reasoning_effort(litellm_params),
                    )
                    e.add_note(f"LiteLLM {operation_type} failed with model '{target_model}'")
                    raise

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

        target_model = model
        effective_request_timeout, tenant_id, response_metadata = self._begin_provider_request(
            target_model, tenant_id=tenant_id, response_metadata=response_metadata, request_timeout=request_timeout
        )

        request_setup_span = _start_diagnostic_span(
            response_metadata,
            _PREPARE_MODEL_STREAM_DIAGNOSTIC,
            "provider_request_setup",
            "Prepare provider request",
            input_data={"requested_model": target_model, "stream": stream},
        )
        try:
            requested_model = target_model
            resolved_model = await _resolve_request_model(
                requested_model=target_model,
                tenant_id=tenant_id,
                resolved_model=_resolved_model,
                tools=tools,
                response_format=response_format,
                allow_model_policy_fallback=allow_model_policy_fallback,
                require_vision_model=require_vision_model,
                response_metadata=response_metadata,
            )

            target_model = resolved_model.model
            if thinking_history is not None:
                validate_thinking_history(thinking_history, target_model)
            target_spec = get_model_spec(target_model)
            use_chat_completions = not self._uses_responses_transport(target_model)
            if compact and (stream or target_spec is None or target_spec.native_compaction == "none"):
                raise ValueError(f"Model '{target_model}' has no non-stream native compaction")
            if compact and max_tokens is not None:
                raise ValueError("compact=True takes no max_tokens; the model's published maximum output bounds it")
            if not use_chat_completions:
                if top_p is not None and supports_top_p(target_model):
                    validate_top_p_value(target_model, top_p, field_name="request")
                reasoning_config, reasoning_decision = _request_reasoning(
                    target_model, get_model_spec(target_model), reasoning, include_reasoning
                )
                effective_service_tier = service_tier_for_model(service_tier, target_model)
                _set_diagnostic_fields(
                    response_metadata,
                    _PREPARE_MODEL_STREAM_DIAGNOSTIC,
                    operation="responses_compact" if compact else "responses_api",
                    requested_model=requested_model,
                    effective_model=target_model,
                    model_provider=get_model_provider(target_model),
                    service_tier=effective_service_tier,
                    stream=stream,
                    reasoning_mode=reasoning_config.mode,
                    reasoning_decision=reasoning_decision.reason,
                )
                _validate_tool_support(target_model, tools)
                tool_catalog_diagnostics = _tool_catalog_diagnostics(tools)
        except BaseException as exc:
            _finish_diagnostic_span(request_setup_span, success=False, error=exc)
            raise
        _finish_diagnostic_span(
            request_setup_span,
            result={"effective_model": target_model, "chat_completions": use_chat_completions},
        )

        # Non-Responses-API providers (Anthropic/Gemini/DeepSeek/Bedrock/OpenRouter)
        # use chat completions: LiteLLM's Responses→chat bridge drops
        # provider-native reasoning payloads on input — Anthropic
        # thinking_blocks lose their signatures, silently downgrading
        # extended thinking after turn 1. Dispatch before tenant/budget
        # governance so create_chat_completion's own gate runs once. Forward
        # response_metadata because it also carries shared trace diagnostics.
        if use_chat_completions:
            return await self.create_chat_completion(
                messages=messages,
                model=requested_model,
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
                thinking_history=thinking_history,
                show_reasoning=show_reasoning,
                tenant_id=tenant_id,
                service_tier=service_tier,
                usage_event_key=usage_event_key,
                allow_model_policy_fallback=False,
                require_vision_model=False,
                request_timeout=effective_request_timeout,
                _resolved_model=resolved_model,
                response_metadata=response_metadata,
                _retry_stream_open=_retry_stream_open,
            )

        target_spec = get_model_spec(target_model)

        # Native Responses API path only (other providers returned above via
        # create_chat_completion, which owns its own key). Resolve the usage-event
        # idempotency key once here so the usage event and the request snapshot
        # share it across the stream / non-stream / error paths below.
        usage_event_key = resolve_usage_event_key(usage_event_key)

        normalized_messages, credential_params = await _prepare_dispatch_messages(
            messages,
            model=target_model,
            tenant_id=tenant_id,
            tools=tools,
            response_metadata=response_metadata,
            responses=True,
            credential_mode=resolved_model.policy.mode if tenant_id else "active",
        )

        with _diagnostic_span(
            response_metadata,
            _PREPARE_MODEL_STREAM_DIAGNOSTIC,
            "input_tool_conversion",
            "Input/tool conversion",
            input_data={"message_count": len(messages), "tool_count": len(tools or [])},
        ) as conversion_span:
            api_input = messages_to_responses_input(normalized_messages, model=target_model)

            # Strip internal cache/runtime sidecars so no provider receives internal keys.
            api_input = _strip_system_cache_breakpoint_offset(api_input)
            api_input = _strip_runtime_context_marker(api_input)

            params: dict[str, Any] = {
                "model": target_model,
                "input": api_input,
                "stream": stream,
                "timeout": effective_request_timeout,
            }
            if temperature is not None:
                temperature = _dispatch_temperature(target_model, temperature)

            spec = get_model_spec(target_model)
            supported_sampling_params = spec.supported_sampling_params if spec is not None else frozenset()
            has_variable_temperature = spec is None or spec.min_temperature != spec.max_temperature
            if temperature is not None and has_variable_temperature and "temperature" in supported_sampling_params:
                params["temperature"] = temperature

            effective_sampling_params = {
                param_name: value
                for param_name, value in {
                    "top_p": top_p,
                    "frequency_penalty": frequency_penalty,
                    "presence_penalty": presence_penalty,
                }.items()
                if value is not None and param_name in supported_sampling_params
            }
            for param_name, value in {
                "temperature": temperature,
                "top_p": top_p,
                "frequency_penalty": frequency_penalty,
                "presence_penalty": presence_penalty,
            }.items():
                if value is not None and param_name not in supported_sampling_params:
                    _record_sampling_param_omission(
                        model_name=target_model,
                        param_name=param_name,
                        response_metadata=response_metadata,
                    )

            if tools:
                params["tools"] = tools_to_responses_format(tools)
                if tool_choice is not None:
                    params["tool_choice"] = responses_tool_choice(tool_choice)

            if max_tokens is None:
                max_tokens = model_max_output_tokens(target_model)
            params.update(
                _optional_generation_params(
                    max_tokens=max_tokens,
                    top_p=effective_sampling_params.get("top_p"),
                    frequency_penalty=effective_sampling_params.get("frequency_penalty"),
                    presence_penalty=effective_sampling_params.get("presence_penalty"),
                    stop=stop,
                    seed=seed,
                    max_tokens_key="max_output_tokens",
                )
            )

            text_params: dict[str, Any] = {}
            if response_format is not None:
                validate_model_response_format(target_model, response_format)
                text_params["format"] = to_responses_text_format(response_format)
                if response_format["type"] == "json_object":
                    # OpenAI checks the input messages, including on chained requests.
                    params["input"] = [
                        {"role": "developer", "content": JSON_OBJECT_INSTRUCTION},
                        *api_input,
                    ]
            mapped_verbosity = map_text_verbosity_for_model(verbosity, target_model)
            if mapped_verbosity is not None:
                text_params["verbosity"] = mapped_verbosity
            if text_params:
                params["text"] = text_params

            if effective_service_tier is not None:
                params["service_tier"] = effective_service_tier

            # Requests are self-contained; the provider never keeps a response.
            params["store"] = False

            prompt_cache_key = apply_prompt_cache_routing(
                params,
                model=target_model,
                tenant_id=tenant_id,
                agent_name=get_agent_name(),
                conversation_id=_resolve_usage_conversation_id(context),
            )

            if reasoning_decision.dispatch_effort is not None:
                effective_summary = "auto" if reasoning_summary is None else reasoning_summary
                if effective_summary not in {"auto", "concise", "detailed"}:
                    raise ValueError("reasoning_summary must be auto, concise, or detailed")
                effective_effort = reasoning_decision.dispatch_effort
                reasoning_params = {"effort": effective_effort}
                if target_spec.reasoning_display == "summary":
                    reasoning_params["summary"] = effective_summary
                params["reasoning"] = reasoning_params
            # A reasoning model returns its reasoning as encrypted items the
            # agent stores and replays verbatim on later full-history requests
            # (``_messages_to_responses_input``). No reasoning is requested from
            # a model that does not reason or whose reasoning is turned off.
            if target_spec.reasoning_artifact == "encrypted_item" and provider_reasoning_effort(params) != "none":
                params["include"] = ["reasoning.encrypted_content"]
            if conversion_span is not None:
                conversion_span["result"] = {
                    "message_count": len(normalized_messages),
                    "input_item_count": len(api_input) if isinstance(api_input, list) else 1,
                    "tool_count": len(params.get("tools", []) or []),
                    "has_response_format": response_format is not None,
                    "reasoning_mode": reasoning_config.mode,
                    "reasoning_decision": reasoning_decision.reason,
                    "reasoning_effort": provider_reasoning_effort(params),
                }

        if compact:
            params = {key: params[key] for key in ("model", "input", "tools", "timeout") if key in params}
        _bind_request_credentials(credential_params, params, response_metadata)
        if prompt_cache_key is not None and extract_provider(target_model, default=None) == "xai":
            params["prompt_cache_key"] = prompt_cache_key
        provider_charge_plan = await _capture_chat_charge_plan(
            model=target_model,
            credentials=credential_params,
            tenant_id=tenant_id,
            params=params,
            input_field="input",
            service_tier=effective_service_tier,
            native_compaction=compact,
        )
        # The snapshot blobs store the *pre-transformation* arrays this function
        # was handed; the wire payload below is what actually went to the
        # provider, after the Responses-API input and tool
        # transformations. They are different bytes, so this is the only
        # record of the real request -- keep it whole; the snapshot removes
        # its credential fields.
        retained_parameters = dispatched_generation_parameters(
            params,
            model=target_model,
            max_tokens=params.get("max_output_tokens"),
            response_format=response_format,
        )

        params["drop_params"] = False

        request_start = llm_clock().perf_counter()
        reasoning_param = params.get("reasoning")
        sent_reasoning_effort = provider_reasoning_effort(params)
        reasoning_fields = _reasoning_intent_fields(reasoning_config, sent_reasoning_effort)
        ledger = _request_ledger(
            tenant_id=tenant_id,
            context=context,
            model=target_model,
            requested_model=model,
            operation="responses_compact" if compact else "responses_api",
            service_tier=effective_service_tier,
            charge_plan=provider_charge_plan,
            metadata=reasoning_fields,
            request_start=request_start,
        )

        _set_diagnostic_fields(
            response_metadata,
            _PREPARE_MODEL_STREAM_DIAGNOSTIC,
            reasoning_mode=reasoning_config.mode,
            reasoning_decision=reasoning_decision.reason,
            reasoning_effort=sent_reasoning_effort,
            max_output_tokens=max_tokens,
        )
        llmobs_model_provider, llmobs_prompt, llmobs_input_data, llmobs_tags = _llmobs_setup(
            target_model=target_model,
            normalized_messages=normalized_messages,
            stream=stream,
            tool_choice=tool_choice,
            tools=tools,
            reasoning_effort=sent_reasoning_effort,
            reasoning_summary=reasoning_summary,
            tag_operation="responses_compact" if compact else "responses_api",
        )
        llmobs_tags.update(_reasoning_span_tags(reasoning_fields))
        _set_diagnostic_fields(
            response_metadata,
            _PREPARE_MODEL_STREAM_DIAGNOSTIC,
            effective_model=target_model,
            service_tier=effective_service_tier,
            prompt_cache_key=prompt_cache_key,
            reasoning_mode=reasoning_config.mode,
            reasoning_decision=reasoning_decision.reason,
            reasoning_effort=sent_reasoning_effort,
            reasoning=reasoning_param,
            tool_count=len(params.get("tools", []) or []),
        )

        async def prepare_response_attempt(event_key: str) -> tuple[dict[str, Any], ProviderDispatchAttempt]:
            request_params = dict(params)
            request_id = attach_provider_request_correlation(request_params, target_model)
            # Capture the provider request before provider output can advance the
            # conversation. The snapshot is durable for root and delegated calls.
            with _diagnostic_span(
                response_metadata,
                _PREPARE_MODEL_STREAM_DIAGNOSTIC,
                "record_llm_request_snapshot",
                "Record LLM request snapshot",
            ):
                await request_capture.record_llm_request_snapshot(
                    tenant_id=tenant_id,
                    context=context,
                    usage_event_key=event_key,
                    messages=messages,
                    tools=tools,
                    params={
                        "api": "responses",
                        **retained_parameters,
                        "stream": stream,
                        "reasoning": reasoning_param,
                        "reasoning_effort": sent_reasoning_effort,
                        "tool_choice": params.get("tool_choice"),
                        "service_tier": effective_service_tier,
                        "response_format": response_format,
                        "history_windowed": history_windowed,
                    },
                    provider_request=request_params,
                )

            attempt = await dispatch_admission.arm_provider_dispatch_accounting(
                context=context,
                tenant_id=tenant_id,
                model=target_model,
                usage_event_key=event_key,
                operation="responses_compact" if compact else "responses_api",
                provider_request_id=request_id,
                charge_plan=provider_charge_plan,
                # Charge the full history, while keeping admission-only fields off the provider wire.
                request_params={
                    **request_params,
                    "messages": normalized_messages,
                    "tools": tools or [],
                    **({"max_output_tokens": max_tokens} if compact else {}),
                },
                requested_model_name=model,
                resolved_model_name=target_model,
            )
            return request_params, attempt

        def start_request_observation() -> LLMObsSpanHandle:
            return llmobs.start_llm_span(
                name="llm",
                ml_app=llmobs.resolve_ml_app(use_service_fallback=False),
                model_name=target_model,
                model_provider=llmobs_model_provider,
                input_data=llmobs_input_data,
                metadata={
                    "model_name": target_model,
                    "model_provider": llmobs_model_provider,
                    "stream": stream,
                    "operation": "responses_api",
                },
                tags=llmobs_tags,
            )

        llmobs_span_handle: LLMObsSpanHandle | None = None
        _resp_span_cm = None
        logger.info(
            f"Starting responses-api request to '{target_model}' (reasoning={reasoning_param})",
            event="llm.request.started",
            data={
                "model": target_model,
                "provider": get_model_provider(target_model),
                "operation": "responses_api",
                "tool_choice": params.get("tool_choice"),
                **tool_catalog_diagnostics,
            },
        )

        if not stream:
            with _redacted_provider_span("llm.response", resource=target_model, tags=llmobs_tags) as _resp_span:
                usage_committed = False
                provider_started = False
                provider_dispatch_attempt: ProviderDispatchAttempt | None = None
                result: Any | None = None
                try:
                    await admit_llm_request(
                        tenant_id,
                        response_metadata=response_metadata,
                    )
                    with llmobs.annotation_context(prompt=llmobs_prompt):
                        llmobs_span_handle = start_request_observation()
                        async with self._provider_capacity.slot(tenant_id):
                            responses_http_client = litellm_transport.shared_request_client(
                                path="responses_api",
                            )
                            request_params, provider_dispatch_attempt = await prepare_response_attempt(usage_event_key)
                            root_turn_authority.check_current_root_turn()
                            provider_started = True
                            result = await send_response(
                                request_params, client=responses_http_client, **({"compact": True} if compact else {})
                            )

                    request_duration = llm_clock().perf_counter() - request_start
                    if compact:
                        response_metadata["compaction_output"] = _compaction_output(result)
                    else:
                        expected_tool_names = _tool_names_from_response_tools(params.get("tools"))
                        _assert_responses_nonstream_output_contract(
                            result,
                            enabled_tool_names=expected_tool_names,
                            model=target_model,
                        )
                    response_id = usage_field(result, "id")
                    if response_id:
                        response_metadata["response_id"] = response_id
                    self._extract_reasoning_from_output(usage_field(result, "output") or [], response_metadata)

                    usage_committed = True
                    usage = await ledger.settle_receipt(
                        result,
                        duration_ms=int(request_duration * 1000),
                        usage_event_key=usage_event_key,
                        provider_dispatch_attempt=provider_dispatch_attempt,
                    )
                    input_tokens, output_tokens = usage.input_tokens, usage.output_tokens
                    cache_read_tokens, cache_creation_tokens = usage.cache_read_tokens, usage.cache_creation_tokens
                    reasoning_tokens = usage.reasoning_tokens
                    input_cost = usage.input_cost
                    output_cost = usage.output_cost
                    total_cost = usage.total_cost
                    if usage.actual_service_tier is not None:
                        response_metadata["service_tier"] = usage.actual_service_tier

                    self._record_nonstream_context_metrics(
                        context,
                        model=target_model,
                        requested_model=model,
                        usage=usage,
                        cost=total_cost or 0.0,
                        total_cost_usd=_decimal_cost(total_cost or 0),
                        reasoning_effort=sent_reasoning_effort,
                        label="non-stream-responses",
                    )

                    _resp_span.set_tag("llm.completion_seconds", request_duration)
                    _resp_span.set_tag("llm.input_tokens", input_tokens)
                    _resp_span.set_tag("llm.output_tokens", output_tokens)
                    _resp_span.set_tag("llm.reasoning_tokens", reasoning_tokens)
                    if total_cost is not None:
                        _resp_span.set_tag("llm.cost", total_cost)

                    histograms: dict[str, float] = {
                        "llm.completion_seconds": request_duration,
                        "llm.input_tokens": input_tokens,
                        "llm.output_tokens": output_tokens,
                        "llm.cache_read_tokens": cache_read_tokens,
                        "llm.cache_creation_tokens": cache_creation_tokens,
                    }
                    if total_cost is not None:
                        histograms["llm.cost"] = float(total_cost)
                    if input_tokens > 0:
                        histograms["llm.cache_hit_ratio"] = cache_read_tokens / input_tokens
                    _emit_llm_histograms_async(model=target_model, histograms=histograms, counters={"llm.calls": 1})
                    if _supports_anthropic_prompt_cache(target_model):
                        _emit_anthropic_cache_metric(target_model, cache_read_tokens, cache_creation_tokens)

                    if llmobs_span_handle is not None:
                        try:
                            llmobs.annotate_llmobs_span(
                                span=llmobs_span_handle.span,
                                input_data=llmobs_input_data,
                                output_data=llmobs.build_output_data(
                                    content=None,
                                    reasoning_summary=reasoning_summary or response_metadata.get("reasoning_summary"),
                                    tool_calls=None,
                                ),
                                metadata={
                                    "model_name": target_model,
                                    "model_provider": llmobs_model_provider,
                                    "operation": "responses_api",
                                    **reasoning_fields,
                                },
                                metrics=llmobs.build_metrics(
                                    input_tokens=input_tokens,
                                    output_tokens=output_tokens,
                                    reasoning_tokens=reasoning_tokens,
                                    total_cost=total_cost,
                                    input_cost=input_cost,
                                    output_cost=output_cost,
                                ),
                                tags=llmobs_tags,
                            )
                        finally:
                            llmobs.finish_llm_span(llmobs_span_handle)
                            llmobs_span_handle = None

                    return result
                except LLMUsageAccountingError as e:
                    await _record_dispatched_charge_unknown(provider_dispatch_attempt, e)
                    redacted_exc_info = _redacted_provider_exc_info(e)
                    if llmobs_span_handle is not None:
                        llmobs.finish_llm_span(llmobs_span_handle, exc_info=redacted_exc_info)
                    raise
                except (asyncio.CancelledError, Exception) as e:
                    redacted_exc_info = _redacted_provider_exc_info(e)
                    if llmobs_span_handle is not None:
                        llmobs.finish_llm_span(llmobs_span_handle, exc_info=redacted_exc_info)
                    await ledger.record_failed_request(
                        e,
                        result=result,
                        usage_committed=usage_committed,
                        provider_started=provider_started,
                        usage_event_key=usage_event_key,
                        provider_dispatch_attempt=provider_dispatch_attempt,
                        reasoning_effort=sent_reasoning_effort,
                    )
                    e.add_note(f"Responses API non-stream request failed for '{target_model}'")
                    raise

        provider_attempt_number = 0
        provider_failure_recorded = False
        provider_dispatch_attempt_for_failure: ProviderDispatchAttempt | None = None
        try:
            await admit_llm_request(
                tenant_id,
                response_metadata=response_metadata,
            )
            _resp_span_cm = tracing.start_span(
                "llm.response",
                resource=target_model,
                tags=llmobs_tags,
            )
            _resp_span = _resp_span_cm.__enter__()
            with llmobs.annotation_context(prompt=llmobs_prompt):
                llmobs_span_handle = start_request_observation()

                async def _open_responses_stream() -> Any:
                    nonlocal provider_attempt_number, provider_failure_recorded
                    nonlocal provider_dispatch_attempt_for_failure
                    provider_attempt_number += 1
                    provider_event_key = attempt_usage_event_key(usage_event_key, provider_attempt_number)
                    provider_started = False
                    provider_dispatch_attempt: ProviderDispatchAttempt | None = None
                    # One open attempt; slot scoped to this ``async with``.
                    # ``num_retries=0`` disables litellm's internal retry so
                    # this is the single retry owner (jittered, no stacking);
                    # on a transient open failure the slot is released by
                    # ``_llm_stream_slot``'s ``finally`` *before* the retry
                    # layer's backoff.
                    async with self._llm_stream_slot(tenant_id, response_metadata=response_metadata) as _slot:
                        with (
                            capture_request_timing() as wire_timing,
                            _diagnostic_span(
                                response_metadata,
                                _OPEN_PROVIDER_STREAM_DIAGNOSTIC,
                                "open_provider_stream",
                                "Open provider stream",
                                input_data={"operation": "responses_api", "model": target_model},
                            ) as open_span,
                        ):
                            responses_http_client = litellm_transport.shared_request_client(
                                path="responses_api",
                            )
                            try:
                                request_params, provider_dispatch_attempt = await prepare_response_attempt(
                                    provider_event_key
                                )
                                provider_dispatch_attempt_for_failure = provider_dispatch_attempt
                                root_turn_authority.check_current_root_turn()
                                provider_started = True
                                raw_stream = await send_response(request_params, client=responses_http_client)
                                raw_stream = await _prime_async_stream(raw_stream)
                                _record_provider_open_timing(open_span, wire_timing)
                            except (asyncio.CancelledError, Exception) as exc:
                                provider_failure_recorded = True
                                await ledger.record_attempt_failure(
                                    usage_event_key=provider_event_key,
                                    error_type=type(exc).__name__,
                                    stream=True,
                                    reasoning_effort=sent_reasoning_effort,
                                    provider_started=provider_started,
                                    no_spend_proven=provider_rejection_proves_no_spend(exc),
                                    provider_dispatch_attempt=provider_dispatch_attempt,
                                )
                                raise

                        request_duration = llm_clock().perf_counter() - request_start
                        logger.info(
                            f"Responses API stream opened for '{target_model}' in {request_duration:.3f}s",
                        )

                        _emit_stream_open_metrics(_resp_span, model=target_model, duration=request_duration)

                        slot_stream = _slot.attach(raw_stream)
                        expected_tool_names = _tool_names_from_response_tools(params.get("tools"))
                        responses_event_heartbeat = _ResponsesEventHeartbeat()
                        request_tools = request_params.get("tools")
                        function_tools_only = request_tools is None or (
                            isinstance(request_tools, list)
                            and all(isinstance(tool, dict) and tool.get("type") == "function" for tool in request_tools)
                        )
                        adapted = self._adapt_responses_stream(
                            slot_stream,
                            response_metadata,
                            expected_tool_names=expected_tool_names,
                            model=target_model,
                            responses_event_heartbeat=responses_event_heartbeat,
                            allow_pre_output_eof_retry=function_tools_only,
                        )
                        metrics_stream = self._wrap_stream_with_metrics(
                            adapted,
                            messages,
                            target_model,
                            context,
                            stream,
                            request_start,
                            reasoning_fields=reasoning_fields,
                            response_metadata=response_metadata,
                            span=_resp_span,
                            span_cm=_resp_span_cm,
                            llmobs_span=llmobs_span_handle,
                            llmobs_input_data=llmobs_input_data,
                            llmobs_model_provider=llmobs_model_provider,
                            llmobs_reasoning_summary=reasoning_summary or response_metadata.get("reasoning_summary"),
                            tenant_id=tenant_id,
                            service_tier=effective_service_tier,
                            responses_event_heartbeat=responses_event_heartbeat,
                            provider_accepted=raw_stream.provider_accepted,
                            usage_event_key=provider_event_key,
                            provider_dispatch_attempt=provider_dispatch_attempt,
                            charge_plan=provider_charge_plan,
                            requested_model=model,
                            stream_cleanup=slot_stream,
                        )

                        async def _cleanup_unstarted_responses_stream() -> None:
                            nonlocal provider_failure_recorded
                            provider_failure_recorded = True
                            await _finish_unstarted_stream(
                                metrics_stream=metrics_stream,
                                slot_stream=slot_stream,
                                span_cm=_resp_span_cm,
                                llmobs_span_handle=llmobs_span_handle,
                                provider_dispatch_attempt=provider_dispatch_attempt,
                                record_unconsumed=lambda: ledger.record_unconsumed_stream(
                                    usage_event_key=provider_event_key,
                                    reasoning_effort=sent_reasoning_effort,
                                    provider_dispatch_attempt=provider_dispatch_attempt,
                                ),
                            )

                        return _ManagedStream(
                            metrics_stream,
                            slot_stream,
                            on_unstarted_close=_cleanup_unstarted_responses_stream,
                        )

                return await self._open_stream_with_retry(
                    _open_responses_stream,
                    response_metadata=response_metadata,
                    retry=_retry_stream_open,
                )
        except LLMUsageAccountingError as e:
            redacted_exc_info = _redacted_provider_exc_info(e)
            if llmobs_span_handle is not None:
                llmobs.finish_llm_span(llmobs_span_handle, exc_info=redacted_exc_info)
            raise
        except (asyncio.CancelledError, Exception) as e:
            redacted_exc_info = _redacted_provider_exc_info(e)
            if _resp_span_cm is not None:
                with contextlib.suppress(Exception):
                    _resp_span_cm.__exit__(*redacted_exc_info)
            if llmobs_span_handle is not None:
                llmobs.finish_llm_span(llmobs_span_handle, exc_info=redacted_exc_info)
            if not provider_failure_recorded:
                provider_failure_recorded = True
                await ledger.record_attempt_failure(
                    usage_event_key=usage_event_key,
                    error_type=type(e).__name__,
                    stream=True,
                    reasoning_effort=sent_reasoning_effort,
                    provider_started=provider_dispatch_attempt_for_failure is not None,
                    no_spend_proven=provider_rejection_proves_no_spend(e),
                    provider_dispatch_attempt=provider_dispatch_attempt_for_failure,
                )
            e.add_note(f"Responses API request failed for '{target_model}'")
            raise

    create_batch_completion = batch_completion.create_batch_completion
