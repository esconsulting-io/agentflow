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
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable, Iterator, Mapping
import contextlib
import contextvars
import copy
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import hashlib
import inspect
import itertools
import json
import math
import random
import re
from threading import Lock
import time
from types import MappingProxyType, SimpleNamespace
from typing import Any, Literal, TypedDict
import uuid
import warnings

from config.settings import (
    AGENTFLOW_BUDGET_REDIS_MAX_CONNECTIONS,
    AGENTFLOW_BUDGET_REDIS_POOL_WAIT_MS,
    AGENTFLOW_BUDGET_REDIS_SOCKET_TIMEOUT_MS,
    DEFAULT_LLM_CONCURRENCY_LIMIT,
    LITELLM_TIMEOUT,
    LLM_RATE_LIMIT_RPM_PER_TENANT,
    LLM_RATE_LIMIT_RPM_PER_USER,
    LLM_STREAM_FIRST_CHUNK_TIMEOUT,
    LLM_STREAM_IDLE_TIMEOUT,
    LLM_STREAM_RETRY_BACKOFF_FACTOR,
    LLM_STREAM_RETRY_BASE_DELAY,
    LLM_STREAM_RETRY_MAX_ATTEMPTS,
    LLM_STREAM_RETRY_MAX_DELAY,
    LLM_STREAM_RETRY_MAX_TOTAL,
    LLM_STREAM_TERMINAL_RECEIPT_TIMEOUT,
    REDIS_URL,
)
from framework.billing import usage_recording
from framework.billing.bedrock_billing_dimensions import (
    BedrockBillingDimensionError,
    bedrock_billing_dimensions,
)
from framework.billing.dispatch_admission import arm_provider_dispatch_accounting
from framework.billing.errors import (
    LLMUsageAccountingError,
    ModelPricingMissingError as ModelPricingMissingError,
    ProviderBillableUsageMissingError as ProviderBillableUsageMissingError,
    ProviderChargeUnknownError,
    ProviderCostReceiptMissingError as ProviderCostReceiptMissingError,
    StreamTokenCountingError,
)
from framework.billing.execution_charges import (
    ExecutionCharge,
)
from framework.billing.pricing import (
    get_pricing_version,
)
from framework.billing.provider_charge_plan import ProviderChargePlan, capture_provider_charge_plan
from framework.billing.provider_dispatch_attempt import (
    ProviderDispatchAttempt,
    record_provider_dispatch_unknown,
)
from framework.billing.provider_receipts import (
    ProviderCostReceipt,
    credential_reference,
    openrouter_generation_id,
    openrouter_request_id,
    provider_for_model,
)
from framework.billing.provider_usage_pricing import (
    charge_rate_card_id,
    priced_execution_breakdown,
    provider_cost_receipt_or_none,
    read_provider_service_tier,
    response_model_name,
    response_service_tier,
    sum_costs,
)
from framework.billing.provider_usage_recording import (
    provider_usage_metadata,
    record_raw_chat_completion_usage,
    redacted_provider_usage,
    response_identity_metadata,
)
from framework.billing.usage_recording import (
    CostAmount,
    _decimal_cost,
    _resolve_usage_conversation_id,
    record_provider_attempt_failure,
    require_provider_execution_accounting,
    resolve_usage_event_key,
)

# Public exceptions raised by LiteLLMService are also importable from its module.
from framework.budget.errors import (
    BudgetEnforcementUnavailable,
    BudgetLimitReached as BudgetLimitReached,
    RunBudgetReached as RunBudgetReached,
    UserBudgetLimitReached as UserBudgetLimitReached,
)
from framework.cancellation import OperationCancelled, await_with_cancellation
from framework.context.tool_context import (
    get_agent_name,
    get_auth_principal,
    get_tenant_id,
)
from framework.database.connection import require_matching_tenant_identity
from framework.llm._prompt_cache import (
    _apply_anthropic_history_cache,
    _apply_anthropic_prompt_cache,
    _apply_anthropic_tool_cache,
    _emit_anthropic_cache_metric,
    _strip_system_cache_breakpoint_offset,
    _supports_anthropic_prompt_cache,
    _validate_anthropic_ordered_system_messages,
    apply_prompt_cache_routing,
    emitted_cache_write_ttl,
    resolve_anthropic_cache_ttls,
)
from framework.llm.capacity import ProviderCapacity, bulk_provider_work
from framework.llm.http_client import capture_request_timing
from framework.llm.llm_config import validate_top_p_value
from framework.llm.message_content import prepare_message_content
from framework.llm.message_metadata import MESSAGE_PROVENANCE_KEYS, NATIVE_COMPACTION_KEY, REASONING_PROVENANCE_KEY
from framework.llm.model_registry import (
    SAMPLING_PARAMETER_NAMES,
    ModelSpec,
    ResponsesAPIRequiredError,
    get_canonical_model_id,
    get_model_context_window,
    get_model_provider,
    get_model_spec,
    map_text_verbosity_for_model,
    model_max_output_tokens,
    supports_top_p,
    temperature_range_error,
    validate_model_response_format,
)
from framework.llm.provider_ids import BEDROCK_PROVIDER_ID, OPENROUTER_PROVIDER_ID
from framework.llm.provider_request import NativeRequestSnapshot, provider_request_snapshot
from framework.llm.providers.chat import (
    JSON_OBJECT_INSTRUCTION,
    ChatRequest,
    InputTokenCounter,
    chat_adapter_for_model,
    with_json_object_instruction,
)
from framework.llm.providers.errors import (
    LLMProtocolError,
    ProviderAcceptedStreamError,
    ProviderTransportError,
    interactive_retryable_errors,
    provider_rejection_proves_no_spend,
    sdk_transient_errors,
)
from framework.llm.providers.gemini import (
    decode_gemini_history_ids,
    tool_calls_without_thought_signatures,
)
from framework.llm.providers.reasoning import apply_chat_reasoning_parameters
from framework.llm.providers.responses import (
    ResponsesFunctionItem,
    messages_to_responses_input,
    responses_tool_choice,
    tools_to_responses_format,
)
from framework.llm.reasoning import (
    ReasoningConfig,
    ReasoningDecision,
    ReasoningNotSupportedError,
    ReasoningReplayScope,
    native_compaction_replays_to,
    reasoning_artifacts_replay_to,
    reasoning_provenance,
    reasoning_tools_digest,
    resolve_reasoning,
)
from framework.llm.response_formats import to_responses_text_format
from framework.llm.retry_manager import log_provider_retry_exhausted, provider_retry_after_seconds
from framework.llm.service_tier import service_tier_for_model
from framework.llm.thinking_history import ThinkingHistory, validate_thinking_history
from framework.llm.usage_helpers import (
    TokenUsage,
    count_local_tokens,
    extract_cache_tokens,
    extract_reasoning_tokens,
    usage_field,
    usage_int,
)
from framework.llm.utils import extract_provider
from framework.logging.enhanced_logger import get_logger
from framework.models.child_notice import render_child_notice_message
from framework.models.enums import (
    ACTIVE_TURN_RUNTIME_CONTEXT_KEY,
    CACHED_TOOL_RESULT_KEY,
    INJECTED_CONTINUATION_KEY,
    PENDING_ARTIFACT_CORRECTION_KEY,
    USER_TURN_STARTED_AT_KEY,
    MessageRole,
)
from framework.observability.llmobs import (
    LLMObsSpanHandle,
    annotate_llmobs_span,
    annotation_context,
    build_input_data,
    build_metrics,
    build_output_data,
    build_prompt_metadata,
    finish_llm_span,
    llmobs_active,
    resolve_ml_app,
    start_llm_span,
)
from framework.observability.tracing import start_span
from framework.observability.usage_context import (
    get_usage_principal_id,
    llm_metrics_context,
)
from framework.security.redaction import redact_text
from framework.services.conversation_root_turn_service import check_current_root_turn
from framework.services.llm_parameter_receipts import dispatched_generation_parameters
from framework.services.llm_request_snapshot_service import record_llm_request_snapshot
from framework.services.service_registry import ServiceRegistry
from framework.services.tenant_llm_service import (
    ResolvedLiteLLMCredentials,
    ResolvedTenantModel,
    resolve_tenant_litellm_credentials,
    resolve_tenant_model,
)
from framework.utils.async_tasks import await_cancellation_safe, fire_and_forget
from framework.utils.rate_limit import increment_window_counter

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


_RESPONSES_OUTPUT_TEXT_DELTA = "response.output_text.delta"
_RESPONSES_REASONING_DELTA_TYPES = {
    "response.reasoning_summary_text.delta",
    "response.reasoning.delta",
    "response.reasoning_text.delta",
}
_RESPONSES_REFUSAL_DELTA = "response.refusal.delta"
_RESPONSES_FUNCTION_CALL_ARGUMENTS_DELTA = "response.function_call_arguments.delta"
_RESPONSES_OUTPUT_ITEM_ADDED = "response.output_item.added"
_RESPONSES_FUNCTION_CALL_ARGUMENTS_DONE = "response.function_call_arguments.done"
_RESPONSES_COMPLETED = "response.completed"
_RESPONSES_IGNORED_EVENT_TYPES = {
    "response.created",
    "response.in_progress",
    "response.output_item.done",
    "response.content_part.added",
    "response.content_part.done",
    "response.output_text.done",
    "response.refusal.done",
    "response.reasoning_text.done",
    "response.reasoning_summary_text.done",
    "response.reasoning_summary_part.done",
}
_RESPONSES_FAILURE_EVENT_TYPES = {
    "response.failed",
    "error",
}
_RESPONSES_INCOMPLETE = "response.incomplete"
_RESPONSES_TEXT_ITEM_TYPE = "message"
_RESPONSES_FUNCTION_ITEM_TYPE = "function_call"
_PUBLIC_TEXT_PROTOCOL_LOOKBEHIND_CHARS = 256
_TOOL_CALL_PROTOCOL_MARKERS = (
    "analysis to=",
    "assistant to=",
    "commentary to=",
    "final to=",
    "to=",
)
_TOOL_CALL_PROTOCOL_TARGET_RE = re.compile(
    r"(?:^|[^A-Za-z0-9_])(?:(?P<channel>analysis|assistant|commentary|final)\s+)?to=(?P<target>[A-Za-z_][A-Za-z0-9_.-]{0,127})",
    re.IGNORECASE,
)
# Some observed corrupted frames lost their channel but retained a tool
# recipient followed by provider markup and a JSON argument object.
_BARE_TOOL_ARGUMENTS = re.compile(r'[ \t]+(?:[^{}\r\n]{0,64}(?:json|code:|\?)[ \t]*)?\{[ \t]*(?:"|\})', re.IGNORECASE)
_TOOL_CALL_TARGET_EXTRA_CHARS = frozenset({".", "-"})


def _optional_generation_params(
    *,
    max_tokens: int | None,
    top_p: float | None,
    frequency_penalty: float | None,
    presence_penalty: float | None,
    stop: str | list[str] | None,
    seed: int | None,
    max_tokens_key: str = "max_tokens",
) -> dict[str, Any]:
    params = {
        max_tokens_key: max_tokens,
        "top_p": top_p,
        "frequency_penalty": frequency_penalty,
        "presence_penalty": presence_penalty,
        "stop": stop,
        "seed": seed,
    }
    return {key: value for key, value in params.items() if value is not None}


def _llmobs_setup(
    *,
    target_model: str,
    normalized_messages: list[dict[str, Any]],
    stream: bool,
    tool_choice: str | dict[str, Any] | None,
    tools: list[dict[str, Any]] | None,
    reasoning_effort: str | None,
    reasoning_summary: str | None,
    tag_operation: str,
    prompt_operation: str = "create_response",
) -> tuple[str | None, dict[str, Any], list[dict[str, Any]], dict[str, str]]:
    model_provider = get_model_provider(target_model)
    tags = {
        "llm.model": target_model,
        "llm.stream": str(stream),
        "llm.operation": tag_operation,
    }
    if not _llmobs_payloads_enabled():
        return model_provider, {}, [], tags
    prompt = build_prompt_metadata(
        messages=normalized_messages,
        model=target_model,
        stream=stream,
        tool_choice=tool_choice,
        tool_count=len(tools or []),
        reasoning_effort=reasoning_effort,
        reasoning_summary=reasoning_summary,
        operation=prompt_operation,
    )
    input_data = build_input_data(normalized_messages)
    return model_provider, prompt, input_data, tags


class ResponseMetadata(TypedDict, total=False):
    """Per-turn metadata exchanged between Agent and the LiteLLM Responses API.

    Input keys are populated by the caller before ``create_response``; output
    keys are written as the stream is consumed.

    - ``response_id`` (output): provider-assigned id of the completed response.
    - ``service_tier`` (output): provider-reported or effective service tier used
      for pricing attribution.
    - ``reasoning_summary`` (output): provider reasoning summary text, if any.
    - ``reasoning_items`` (output): encrypted reasoning payload captured from
      ``response.completed`` output items when the request asked for
      ``include=["reasoning.encrypted_content"]``, or from a model that returns
      it unasked (xAI ``grok-4.7``). Shape:
      ``{"items": [{"id", "encrypted_content", "summary", "next_call_id"}],
      "reasoning_tokens": <billed reasoning tokens of the response>}``. The
      agent stores it as the turn's reasoning artifact so every later
      full-history request replays the items next to their function_call
      items (see ``_messages_to_responses_input``).
    - ``compaction_output`` (output, ``compact=True`` only): the
      ``/responses/compact`` output items verbatim and the output tokens it billed.
    - ``_reasoning_provenance`` (output): the model, provider account and
      tool-set digest the response's reasoning artifacts are bound to.
    - ``reasoning_blocks_replay_suppressed`` (output): count of messages whose
      signed reasoning blocks were withheld because their provenance did not
      name this exact target model.
    - ``_usage`` (output): provider-reported token usage forwarded from
      ``response.completed``; underscore-prefixed so it is treated as an
      internal channel between ``create_response`` and the streaming-metrics
      wrapper (``_wrap_stream_with_metrics``) rather than a public field.
    - ``_provider_generation_id`` (output): OpenRouter generation identifier
      retained for provider diagnostics.
    - ``_responses_terminal`` (output): Responses terminal event shape summary
      used for trace diagnostics when the provider completes without public
      text or tool calls.
    - ``_trace_diagnostics`` (output): internal latency breakdown consumed by
      the agent trace phase emitter. Contains only timings and non-secret
      request shape fields.
    - ``_trace_diagnostic_channel`` (input): internal live-transition channel
      used by persisted trace streams while the provider stream is opening.
    """

    response_id: str
    service_tier: str
    reasoning_summary: str
    reasoning_items: dict[str, Any]
    compaction_output: dict[str, Any]
    _reasoning_provenance: dict[str, str | None]
    reasoning_blocks_replay_suppressed: int
    _usage: dict[str, int]
    _provider_cost_receipt: ProviderCostReceipt
    _provider_generation_id: str
    _provider_request_id: str
    _provider_response_metadata: dict[str, str]
    _provider_credential_reference: str
    _provider_credential_version_id: str
    _responses_terminal: dict[str, Any]
    _trace_diagnostics: dict[str, Any]
    _trace_diagnostic_channel: DiagnosticPhaseChannel


_TRACE_DIAGNOSTICS_KEY = "_trace_diagnostics"
_TRACE_DIAGNOSTIC_CHANNEL_KEY = "_trace_diagnostic_channel"
_PREPARE_MODEL_STREAM_DIAGNOSTIC = "prepare_model_stream"
_OPEN_PROVIDER_STREAM_DIAGNOSTIC = "open_provider_stream"
_STREAM_MODEL_RESPONSE_DIAGNOSTIC = "stream_model_response"


async def _resolve_request_model(
    *,
    requested_model: str,
    tenant_id: str | None,
    resolved_model: ResolvedTenantModel | None,
    tools: list[dict[str, Any]] | None,
    response_format: dict[str, Any] | None,
    allow_model_policy_fallback: bool,
    require_vision_model: bool,
    response_metadata: dict[str, Any],
) -> ResolvedTenantModel:
    """Resolve one request's policy before either transport reserves provider capacity."""
    if resolved_model is not None:
        return resolved_model
    require_json_object = bool(response_format and response_format.get("type") == "json_object")
    require_json_schema = bool(response_format and response_format.get("type") == "json_schema")
    with _diagnostic_span(
        response_metadata,
        _PREPARE_MODEL_STREAM_DIAGNOSTIC,
        "model_policy",
        "Model policy",
        input_data={
            "requested_model": requested_model,
            "policy_remap_allowed": allow_model_policy_fallback,
            "require_vision": require_vision_model,
            "require_json_object": require_json_object,
            "require_json_schema": require_json_schema,
        },
    ) as model_policy_span:
        resolved_model = await resolve_tenant_model(
            tenant_id,
            requested_model,
            principal=get_auth_principal(),
            allow_fallback=allow_model_policy_fallback,
            require_vision=require_vision_model,
            require_tools=bool(tools),
            require_json_object=require_json_object,
            require_json_schema=require_json_schema,
        )
        if model_policy_span is not None:
            model_policy_span["result"] = {
                "requested_model": requested_model,
                "effective_model": resolved_model.model,
                "model_remapped": resolved_model.model != requested_model,
            }
    if resolved_model.model != requested_model:
        response_metadata["model_fallback"] = {
            "requested_model": requested_model,
            "effective_model": resolved_model.model,
            "fallback_reason": "model_unavailable",
        }
    return resolved_model


def _request_reasoning(
    model: str, spec: ModelSpec | None, intent: ReasoningConfig | None, include_reasoning: bool | None
) -> tuple[ReasoningConfig, ReasoningDecision]:
    config = intent or ReasoningConfig()
    decision = resolve_reasoning(config, spec)
    if include_reasoning is not None and (spec is None or spec.provider != OPENROUTER_PROVIDER_ID):
        raise ReasoningNotSupportedError(
            f"reasoning output visibility is an OpenRouter control; model '{model}' does not support it"
        )
    return config, decision


def _reasoning_intent_fields(reasoning: ReasoningConfig, sent_effort: str | None) -> dict[str, Any]:
    """The reasoning one dispatch sent: the intent's mode, the wire effort, and any token budget.

    ``reasoning_mode`` separates an explicit effort (``effort``) from a model
    default (``enabled``) and an opt-out (``disabled`` / ``omitted``), which the
    wire effort alone cannot. Usage events, APM spans and LLMObs carry the same
    fields so one query answers "did this agent reason, and how much".
    """
    return {
        "reasoning_mode": reasoning.mode,
        "reasoning_effort": sent_effort,
        "reasoning_budget_tokens": reasoning.reasoning_budget_tokens,
    }


_OMITTED_REASONING_FIELDS: Mapping[str, Any] = MappingProxyType(_reasoning_intent_fields(ReasoningConfig(), None))


def _reasoning_span_tags(reasoning_fields: Mapping[str, Any]) -> dict[str, str]:
    return {f"llm.{key}": str(value) for key, value in reasoning_fields.items() if value is not None}


def _sent_reasoning_effort(params: Mapping[str, Any]) -> str | None:
    """The effort actually carried by a provider request.

    Direct Chat Completions providers carry it as top-level ``reasoning_effort``;
    Responses and OpenRouter carry it inside the ``reasoning`` object, so reading
    only the top-level field reports ``None`` for every such request that did reason.
    """
    effort = params.get("reasoning_effort")
    if effort is None and isinstance(params.get("reasoning"), Mapping):
        effort = params["reasoning"].get("effort")
    return effort if isinstance(effort, str) else None


class DiagnosticPhaseChannel:
    """Live hand-off of open-window diagnostic phases from the LLM client to the agent.

    ``create_response`` opens the provider stream inside a single ``await`` in the
    agent's event generator, so every diagnostic span it records
    (``http_client_setup``, rate-limit/credential reservations, ``open_provider_stream``,
    …) would otherwise reach the stream only *after* that await returns — the whole
    provider-connect window streams zero bytes. When the agent runs the open as a task
    it registers a channel here; the span helpers enqueue each phase's ``start`` and
    ``finish`` as they happen and the agent drains them into trace-phase events within
    their own await window.

    Only registered for debug streams (``persist_trace_phases``); the
    default path never creates a channel and the span helpers pay no cost.
    """

    def __init__(self) -> None:
        self._queue: asyncio.Queue[tuple[str, dict[str, Any]]] = asyncio.Queue()

    def publish_start(self, span: dict[str, Any]) -> None:
        self._queue.put_nowait(("start", span))

    def publish_finish(self, span: dict[str, Any]) -> None:
        self._queue.put_nowait(("finish", span))

    async def next_transition(self) -> tuple[str, dict[str, Any]]:
        return await self._queue.get()

    def drain_pending(self) -> list[tuple[str, dict[str, Any]]]:
        pending: list[tuple[str, dict[str, Any]]] = []
        while True:
            try:
                pending.append(self._queue.get_nowait())
            except asyncio.QueueEmpty:
                break
        return pending


def _diagnostic_channel_for_section(
    response_metadata: dict[str, Any] | None, section: str
) -> DiagnosticPhaseChannel | None:
    if section != _OPEN_PROVIDER_STREAM_DIAGNOSTIC or response_metadata is None:
        return None
    channel = response_metadata.get(_TRACE_DIAGNOSTIC_CHANNEL_KEY)
    return channel if isinstance(channel, DiagnosticPhaseChannel) else None


def _diagnostics_section(response_metadata: dict[str, Any] | None, section: str) -> dict[str, Any] | None:
    if response_metadata is None:
        return None
    diagnostics = response_metadata.setdefault(_TRACE_DIAGNOSTICS_KEY, {})
    if not isinstance(diagnostics, dict):
        diagnostics = {}
        response_metadata[_TRACE_DIAGNOSTICS_KEY] = diagnostics
    section_payload = diagnostics.setdefault(section, {"fields": {}, "spans": []})
    if not isinstance(section_payload, dict):
        section_payload = {"fields": {}, "spans": []}
        diagnostics[section] = section_payload
    section_payload.setdefault("fields", {})
    section_payload.setdefault("spans", [])
    return section_payload


def _set_diagnostic_fields(response_metadata: dict[str, Any] | None, section: str, **fields: Any) -> None:
    section_payload = _diagnostics_section(response_metadata, section)
    if section_payload is None:
        return
    existing = section_payload.get("fields")
    if not isinstance(existing, dict):
        existing = {}
        section_payload["fields"] = existing
    for key, value in fields.items():
        if value is not None:
            existing[key] = value


# Diagnostic spans nest — ``credential_capacity_reservation`` wraps
# ``credential_lookup`` — but they are appended to one flat list, so without
# this every span reported as a sibling of its own parent. A reader then sums a parent and its child and
# doubles the cost: credential work reads as 807ms + 797ms of parallel effort
# when it is 807ms total.
#
# Same shape as ``_OPEN_PHASE_CALL_IDS`` in ``framework/agents/trace_phases.py``
# and a ContextVar for the same reason: concurrent LLM calls in one process must
# not see each other's open spans. Kept local rather than shared because
# ``framework.llm`` importing ``framework.agents`` would invert the layering.
_OPEN_DIAGNOSTIC_SPAN_IDS: contextvars.ContextVar[tuple[int, ...]] = contextvars.ContextVar(
    "agentflow_open_diagnostic_span_ids", default=()
)
_LAST_EXECUTION_COST_USD: contextvars.ContextVar[Decimal | None] = contextvars.ContextVar(
    "agentflow_last_execution_cost_usd",
    default=None,
)
_diagnostic_span_ids = itertools.count(1)
_PARENT_SPAN_UNSET = object()


def _start_diagnostic_span(
    response_metadata: dict[str, Any] | None,
    section: str,
    name: str,
    label: str,
    *,
    input_data: dict[str, Any] | None = None,
    started_at: datetime | None = None,
    started_perf: float | None = None,
    parent_span_id: int | None | object = _PARENT_SPAN_UNSET,
) -> dict[str, Any] | None:
    """Open a diagnostic span, defaulting to "starting now".

    ``started_at`` / ``started_perf`` backdate it to a moment already past. Some
    boundaries are only recognisable in hindsight — a chunk is not known to be
    the *last* one until the stream ends — so the span for the work after it can
    only be opened once that is known.
    """
    section_payload = _diagnostics_section(response_metadata, section)
    if section_payload is None:
        return None
    open_span_ids = _OPEN_DIAGNOSTIC_SPAN_IDS.get()
    span_id = next(_diagnostic_span_ids)
    _OPEN_DIAGNOSTIC_SPAN_IDS.set((*open_span_ids, span_id))
    span = {
        "name": name,
        "label": label,
        "started_at": (started_at or datetime.now(timezone.utc)).isoformat(),
        "input": dict(input_data or {}),
        # Persisted, unlike the ``_``-prefixed keys, because the consumer that
        # turns spans into phases needs them to rebuild the tree.
        "span_id": span_id,
        "parent_span_id": (
            (open_span_ids[-1] if open_span_ids else None) if parent_span_id is _PARENT_SPAN_UNSET else parent_span_id
        ),
        "_started_perf": time.perf_counter() if started_perf is None else started_perf,
        "_section_payload": section_payload,
    }
    channel = _diagnostic_channel_for_section(response_metadata, section)
    if channel is not None:
        span["_channel"] = channel
        channel.publish_start(span)
    return span


def _finish_diagnostic_span(
    span: dict[str, Any] | None,
    *,
    success: bool = True,
    error: BaseException | None = None,
    result: dict[str, Any] | None = None,
) -> None:
    if span is None:
        return
    completed_at = datetime.now(timezone.utc)
    # Removed by identity rather than popped: several spans are started and
    # finished by hand (``open_provider_stream``, ``first_chunk_wait``,
    # ``usage_cost_accounting``) and do not close in the order they opened, so
    # a stack pop would detach the wrong span.
    span_id = span.get("span_id")
    if span_id is not None:
        _OPEN_DIAGNOSTIC_SPAN_IDS.set(
            tuple(open_id for open_id in _OPEN_DIAGNOSTIC_SPAN_IDS.get() if open_id != span_id)
        )
    started_perf = span.pop("_started_perf", None)
    section_payload = span.pop("_section_payload", None)
    channel = span.pop("_channel", None)
    duration_seconds = time.perf_counter() - started_perf if isinstance(started_perf, float) else 0.0
    span["completed_at"] = completed_at.isoformat()
    span["duration_ms"] = int(max(0.0, duration_seconds) * 1000)
    span["success"] = success
    if error is not None:
        span["error_type"] = type(error).__name__
        span["error_message"] = redact_text(str(error))
    if result is not None:
        span["result"] = result
    elif "result" not in span:
        span["result"] = {}
    if isinstance(section_payload, dict):
        spans = section_payload.get("spans")
        if not isinstance(spans, list):
            spans = []
            section_payload["spans"] = spans
        spans.append(span)
    if isinstance(channel, DiagnosticPhaseChannel):
        # The queue delivers the transition live, while the completed span is
        # still retained as the canonical diagnostics record for retries,
        # duration boundaries, and terminal metadata.
        channel.publish_finish(span)


@contextlib.contextmanager
def _diagnostic_span(
    response_metadata: dict[str, Any] | None,
    section: str,
    name: str,
    label: str,
    *,
    input_data: dict[str, Any] | None = None,
    result: dict[str, Any] | None = None,
) -> Iterator[dict[str, Any] | None]:
    span = _start_diagnostic_span(response_metadata, section, name, label, input_data=input_data)
    if span is None:
        yield None
        return
    try:
        yield span
    except BaseException as exc:
        _finish_diagnostic_span(span, success=False, error=exc)
        raise
    else:
        _finish_diagnostic_span(span, result=dict(result) if result is not None else None)


def _record_provider_open_timing(span: dict[str, Any] | None, timing: Mapping[str, object]) -> None:
    """Attach request-hook and response-header timings of a provider open to *span*.

    The request hook runs before connection-pool acquisition and connect;
    response headers prove a response, not that the first body byte arrived.
    ``pre_dispatch_ms`` measures local work before that hook;
    ``provider_ttfb_ms`` includes pool/connect, network and provider work;
    ``post_headers_ms`` measures local handling before the stream opens.

    A hook that never fired leaves its key absent rather than zero, so a missing
    split reads as "not measured" instead of "took no time".
    """
    if span is None:
        return
    started_perf = span.get("_started_perf")
    if not isinstance(started_perf, float):
        return
    opened_at = time.perf_counter()
    result: dict[str, Any] = dict(span.get("result") or {})
    result["total_ms"] = round((opened_at - started_perf) * 1000.0, 1)
    for name in ("first_http_status", "first_provider_request_id", "first_content_type"):
        if name in timing:
            result[name] = timing[name]
    dispatched_at = timing.get("dispatched_at")
    if isinstance(dispatched_at, float):
        result["pre_dispatch_ms"] = round((dispatched_at - started_perf) * 1000.0, 1)
        headers_at = timing.get("headers_at")
        if isinstance(headers_at, float):
            result["provider_ttfb_ms"] = round((headers_at - dispatched_at) * 1000.0, 1)
            result["post_headers_ms"] = round((opened_at - headers_at) * 1000.0, 1)
    span["result"] = result


def _chunk_has_model_payload(chunk: Any) -> bool:
    """Return whether a provider chunk carries model output, not metadata."""
    choices = getattr(chunk, "choices", None)
    if not choices:
        return False
    for choice in choices:
        delta = getattr(choice, "delta", None) or getattr(choice, "message", None)
        if delta is not None and any(
            getattr(delta, field, None) for field in ("content", "reasoning_content", "tool_calls", "thinking_blocks")
        ):
            return True
    return False


def _chunk_has_visible_content(chunk: Any) -> bool:
    """Return whether a provider chunk carries visible answer text."""
    choices = getattr(chunk, "choices", None)
    if not choices:
        return False
    return any(
        getattr(getattr(choice, "delta", None) or getattr(choice, "message", None), "content", None)
        for choice in choices
    )


class ResponsesPreOutputEOFError(LLMProtocolError):
    """Missing terminal from a function-only request with no exposed response chunks."""

    def __init__(self, message: str, *, model: str | None = None, provider_accepted: bool = False):
        super().__init__(message, model=model)
        self.provider_accepted = provider_accepted


def _redact_provider_diagnostic(error: BaseException | str) -> str:
    return redact_text(str(error))


def _event_type_value(event: Any) -> str:
    raw_type = getattr(event, "type", "")
    return str(getattr(raw_type, "value", raw_type))


def _object_to_mapping(value: Any) -> dict[str, Any]:
    if isinstance(value, dict):
        return dict(value)
    if hasattr(value, "model_dump"):
        dumped = value.model_dump()
        return dict(dumped) if isinstance(dumped, dict) else {}
    if hasattr(value, "__dict__"):
        return dict(value.__dict__)
    return {}


def _responses_provider_failure_fields(event: Any) -> tuple[str | None, str | None]:
    error = _object_to_mapping(getattr(event, "error", None))
    if not error:
        response = _object_to_mapping(getattr(event, "response", None))
        error = _object_to_mapping(response.get("error"))
    error_type = error.get("type")
    error_code = error.get("code")
    return (
        error_type if isinstance(error_type, str) else None,
        error_code if isinstance(error_code, str) else None,
    )


def _event_diagnostic(event: Any, *, max_chars: int = 800) -> str:
    payload = _object_to_mapping(event)
    if not payload:
        payload = {"repr": repr(event)}
    text = repr(payload)
    if len(text) > max_chars:
        text = f"{text[:max_chars]}..."
    return redact_text(text)


def _responses_output_index(event: Any) -> int:
    if not hasattr(event, "output_index"):
        raise LLMProtocolError(f"Responses stream event {_event_type_value(event)!r} is missing required output_index")
    raw_index = event.output_index
    if isinstance(raw_index, int) and not isinstance(raw_index, bool):
        return raw_index
    raise LLMProtocolError(
        f"Responses stream event {_event_type_value(event)!r} has invalid output_index: {raw_index!r}"
    )


def _responses_string_attr(event: Any, attr: str, description: str) -> str:
    value = getattr(event, attr, None)
    if isinstance(value, str):
        return value
    raise LLMProtocolError(
        f"Responses stream {description} must be a string (event_type={_event_type_value(event)!r}, "
        f"event={_event_diagnostic(event)})"
    )


def _responses_item_dict(event: Any) -> dict[str, Any] | None:
    item = getattr(event, "item", None)
    if item is None:
        return None
    item_dict = _object_to_mapping(item)
    return item_dict or None


def _tool_names_from_response_tools(tools: list[dict[str, Any]] | None) -> set[str]:
    names: set[str] = set()
    for tool in tools or []:
        if not isinstance(tool, dict):
            continue
        name = tool.get("name")
        if isinstance(name, str) and name:
            names.add(name)
            continue
        function = tool.get("function")
        if isinstance(function, dict):
            function_name = function.get("name")
            if isinstance(function_name, str) and function_name:
                names.add(function_name)
    return names


def _tool_catalog_diagnostics(tools: list[dict[str, Any]] | None) -> dict[str, Any]:
    """Return safe identity metrics for the effective tool catalog."""
    tool_names = sorted(_tool_names_from_response_tools(tools))
    diagnostics: dict[str, Any] = {
        "tool_count": len(tools or []),
        "tool_names": tool_names,
        "tool_schema_bytes": None,
        "tool_schema_sha256": None,
    }
    if not tools:
        return diagnostics
    encoded = json.dumps(tools, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    diagnostics["tool_schema_bytes"] = len(encoded)
    diagnostics["tool_schema_sha256"] = hashlib.sha256(encoded).hexdigest()
    return diagnostics


def _extract_tool_call_protocol_target(text: str, enabled_tool_names: set[str]) -> str | None:
    """Return leaked tool protocol target in public text, if it violates the provider channel contract."""
    if not text or "to=" not in text.lower() or not enabled_tool_names:
        return None

    known_tool_names = {name.lower() for name in enabled_tool_names}
    for match in _TOOL_CALL_PROTOCOL_TARGET_RE.finditer(text):
        target = match["target"]
        if match["channel"] is None and (
            match.group(0).startswith(("?", "&", "-")) or not _BARE_TOOL_ARGUMENTS.match(text, match.end())
        ):
            continue
        if target.lower() in known_tool_names:
            return target

    return None


def _is_tool_call_target_start_char(char: str) -> bool:
    return char == "_" or "A" <= char <= "Z" or "a" <= char <= "z"


def _is_tool_call_target_char(char: str) -> bool:
    return _is_tool_call_target_start_char(char) or "0" <= char <= "9" or char in _TOOL_CALL_TARGET_EXTRA_CHARS


def _has_tool_call_protocol_boundary(text: str, marker_start: int) -> bool:
    if marker_start <= 0:
        return True
    previous = text[marker_start - 1]
    return not (_is_tool_call_target_start_char(previous) or "0" <= previous <= "9")


def _target_after_marker_could_match_tool(text: str, target_start: int, lower_tool_names: tuple[str, ...]) -> bool:
    if target_start >= len(text):
        return True
    if not _is_tool_call_target_start_char(text[target_start]):
        return False

    target_end = target_start + 1
    while target_end < len(text) and _is_tool_call_target_char(text[target_end]):
        target_end += 1
    target_prefix = text[target_start:target_end].lower()
    if target_end == len(text):
        return any(tool_name.startswith(target_prefix) for tool_name in lower_tool_names)
    return target_prefix in lower_tool_names


def _public_text_protocol_hold_start(text: str, enabled_tool_names: set[str]) -> int | None:
    tail_start = max(0, len(text) - _PUBLIC_TEXT_PROTOCOL_LOOKBEHIND_CHARS)
    tail = text[tail_start:].lower()
    lower_tool_names = tuple(name.lower() for name in enabled_tool_names)
    hold_starts: list[int] = []

    for marker in _TOOL_CALL_PROTOCOL_MARKERS:
        marker_index = tail.rfind(marker)
        if marker_index >= 0:
            marker_start = tail_start + marker_index
            if _has_tool_call_protocol_boundary(text, marker_start) and _target_after_marker_could_match_tool(
                text,
                marker_start + len(marker),
                lower_tool_names,
            ):
                hold_starts.append(marker_start)

        max_prefix_length = min(len(marker) - 1, len(tail))
        for prefix_length in range(max_prefix_length, 0, -1):
            marker_start = len(text) - prefix_length
            if tail.endswith(marker[:prefix_length]) and _has_tool_call_protocol_boundary(text, marker_start):
                hold_starts.append(marker_start)
                break

    if not hold_starts:
        return None
    return max(min(hold_starts), tail_start)


_INTERNAL_EMPTY_MESSAGE_PREFIX = "[System: Empty message content sanitised"


def _assert_public_text_delta(
    text: str,
    *,
    enabled_tool_names: set[str],
    model: str,
    operation: str,
    event: Any | None = None,
) -> None:
    if _INTERNAL_EMPTY_MESSAGE_PREFIX in text:
        raise LLMProtocolError(
            "LLM provider returned an internal empty-message placeholder as public assistant text; "
            f"model={model!r}, operation={operation!r}"
        )
    leaked_target = _extract_tool_call_protocol_target(text, enabled_tool_names)
    if not leaked_target:
        return

    diagnostic = _event_diagnostic(event) if event is not None else redact_text(repr(text[:800]))
    logger.error(
        "LLM response exposed tool-call protocol text on the public assistant text channel",
        event="llm.protocol.public_text_tool_call_leak",
        data={
            "model": model,
            "operation": operation,
            "target": leaked_target,
            "event_type": _event_type_value(event) if event is not None else None,
            "event": diagnostic,
        },
    )
    raise LLMProtocolError(
        "LLM provider returned tool-call protocol text as public assistant text; "
        f"model={model!r}, operation={operation!r}, target={leaked_target!r}"
    )


class _PublicTextProtocolGate:
    """Reject internal provider protocol before releasing streamed public text."""

    def __init__(self, *, enabled_tool_names: set[str], model: str, operation: str) -> None:
        self._enabled_tool_names = enabled_tool_names
        self._model = model
        self._operation = operation
        self._pending = ""
        self._last_visible_char = ""

    def push(self, text: str, *, event: Any | None = None) -> str:
        candidate = f"{self._pending}{text}"
        # A chunk boundary does not turn a URL parameter or CLI flag into a
        # standalone protocol recipient. Keep one visible character for context.
        inspected = self._last_visible_char + candidate
        _assert_public_text_delta(
            inspected,
            enabled_tool_names=self._enabled_tool_names,
            model=self._model,
            operation=self._operation,
            event=event,
        )
        hold_start = (
            _public_text_protocol_hold_start(inspected, self._enabled_tool_names) if self._enabled_tool_names else None
        )
        if hold_start is not None:
            hold_start = max(0, hold_start - len(self._last_visible_char))
        partial_length = _partial_marker_suffix_length(candidate, _INTERNAL_EMPTY_MESSAGE_PREFIX)
        if partial_length:
            marker_start = len(candidate) - partial_length
            hold_start = marker_start if hold_start is None else min(hold_start, marker_start)
        split = len(candidate) if hold_start is None else hold_start
        released, self._pending = candidate[:split], candidate[split:]
        if released:
            self._last_visible_char = released[-1]
        return released

    @property
    def has_pending(self) -> bool:
        return bool(self._pending)

    def flush(self) -> str:
        released = self._pending
        self._pending = ""
        if released.startswith("[System: Empty"):
            raise LLMProtocolError(
                "LLM provider ended with an incomplete internal empty-message placeholder; "
                f"model={self._model!r}, operation={self._operation!r}"
            )
        return released


def _partial_marker_suffix_length(text: str, tag: str) -> int:
    max_suffix_length = min(len(tag) - 1, len(text))
    for suffix_length in range(max_suffix_length, 0, -1):
        if text.endswith(tag[:suffix_length]):
            return suffix_length
    return 0


@dataclass(frozen=True)
class _ThinkingTagSplit:
    public_text: str
    reasoning_text: str


@dataclass(frozen=True)
class _StreamAccountingResult:
    input_tokens: int
    output_tokens: int
    reasoning_tokens: int
    total_cost: Decimal | None
    input_cost: Decimal | None
    output_cost: Decimal | None


def provider_credential_reference(params: Mapping[str, Any]) -> str | None:
    api_key = params.get("api_key")
    if not isinstance(api_key, str) or not api_key:
        return None
    return credential_reference(api_key)


class _ThinkingTagSplitter:
    """Split Bedrock/Nova literal thinking tags out of the public text stream."""

    _OPEN_TAG = "<thinking>"
    _CLOSE_TAG = "</thinking>"

    def __init__(self, *, enabled: bool) -> None:
        self._enabled = enabled
        self._inside_thinking = False
        self._pending = ""

    @property
    def inside_thinking(self) -> bool:
        return self._inside_thinking

    def push(self, text: str) -> _ThinkingTagSplit:
        if not self._enabled:
            return _ThinkingTagSplit(public_text=text, reasoning_text="")

        candidate = f"{self._pending}{text}"
        self._pending = ""
        public_parts: list[str] = []
        reasoning_parts: list[str] = []
        cursor = 0

        while cursor < len(candidate):
            if self._inside_thinking:
                close_index = candidate.find(self._CLOSE_TAG, cursor)
                if close_index < 0:
                    keep = _partial_marker_suffix_length(candidate[cursor:], self._CLOSE_TAG)
                    emit_end = len(candidate) - keep
                    if emit_end > cursor:
                        reasoning_parts.append(candidate[cursor:emit_end])
                    self._pending = candidate[emit_end:]
                    break
                reasoning_parts.append(candidate[cursor:close_index])
                cursor = close_index + len(self._CLOSE_TAG)
                self._inside_thinking = False
                continue

            open_index = candidate.find(self._OPEN_TAG, cursor)
            if open_index < 0:
                keep = _partial_marker_suffix_length(candidate[cursor:], self._OPEN_TAG)
                emit_end = len(candidate) - keep
                if emit_end > cursor:
                    public_parts.append(candidate[cursor:emit_end])
                self._pending = candidate[emit_end:]
                break
            public_parts.append(candidate[cursor:open_index])
            cursor = open_index + len(self._OPEN_TAG)
            self._inside_thinking = True

        return _ThinkingTagSplit(public_text="".join(public_parts), reasoning_text="".join(reasoning_parts))

    def flush(self) -> _ThinkingTagSplit:
        if not self._enabled or not self._pending:
            self._pending = ""
            return _ThinkingTagSplit(public_text="", reasoning_text="")
        pending = self._pending
        self._pending = ""
        if self._inside_thinking:
            self._inside_thinking = False
            return _ThinkingTagSplit(public_text="", reasoning_text=pending)
        return _ThinkingTagSplit(public_text=pending, reasoning_text="")


def _should_split_thinking_tags_from_public_text(model: str) -> bool:
    # Bedrock models with native thinking (a ``thinking_mechanism``) emit
    # reasoning as dedicated reasoning blocks, so literal <thinking> tags in
    # their public text are genuine answer content — never split those. Models
    # without a thinking mechanism instead narrate reasoning inline as literal
    # <thinking> tags; litellm's Converse non-stream transformation already
    # extracts a *leading closed* tag into reasoning_content, so this splitter
    # is the backstop for streaming and for mid-text/unclosed tags. Unknown
    # (BYO) Bedrock models have no spec and may lack thinking, so they split
    # too — leaking reasoning to users is worse than the false positive of a
    # quoted literal tag, and llm.bedrock.thinking_tags_split marks every
    # rerouted response.
    if get_model_provider(model, default=None) != BEDROCK_PROVIDER_ID:
        return False
    spec = get_model_spec(model)
    return spec is None or spec.thinking_mechanism is None


def _split_complete_thinking_tags_from_public_text(text: str, *, model: str) -> _ThinkingTagSplit:
    splitter = _ThinkingTagSplitter(enabled=_should_split_thinking_tags_from_public_text(model))
    current = splitter.push(text)
    if splitter.inside_thinking:
        # Matches streaming: an unterminated <thinking> span is routed to
        # reasoning, so the same provider output renders identically whether
        # or not it was streamed.
        logger.warning(
            "Bedrock thinking tag never closed; unterminated remainder routed to reasoning",
            event="llm.bedrock.thinking_tag_unclosed",
            data={"model": model},
        )
    trailing = splitter.flush()
    return _ThinkingTagSplit(
        public_text=f"{current.public_text}{trailing.public_text}",
        reasoning_text=f"{current.reasoning_text}{trailing.reasoning_text}",
    )


def _compaction_output(response: Any) -> dict[str, Any]:
    """A ``/responses/compact`` result: its output items verbatim, and the output tokens it billed."""
    output = usage_field(response, "output")
    if not isinstance(output, list) or not output:
        raise LLMProtocolError("Responses compaction returned no output items")
    # The fields the provider sent, unchanged: replay must send these exact bytes back.
    items = [
        item.model_dump(mode="json", exclude_unset=True) if hasattr(item, "model_dump") else dict(item)
        for item in output
    ]
    if not any(item.get("type") == "compaction" for item in items):
        raise LLMProtocolError("Responses compaction returned no compaction item")
    usage = usage_field(response, "usage")
    if not usage:
        raise LLMProtocolError("Responses compaction returned no usage")
    return {"items": items, "output_tokens": usage_int(usage, "output_tokens", "completion_tokens")}


def _assert_responses_nonstream_output_contract(
    response: Any,
    *,
    enabled_tool_names: set[str],
    model: str,
) -> None:
    response_dict = _object_to_mapping(response)
    has_output_text = "output_text" in response_dict or hasattr(response, "output_text")
    output_text = (
        response_dict.get("output_text") if "output_text" in response_dict else getattr(response, "output_text", None)
    )
    if has_output_text and output_text is not None and not isinstance(output_text, str):
        raise LLMProtocolError(f"Responses non-stream output_text must be a string (got {type(output_text).__name__})")
    if isinstance(output_text, str) and output_text:
        _assert_public_text_delta(
            output_text,
            enabled_tool_names=enabled_tool_names,
            model=model,
            operation="responses_api",
            event=response,
        )

    output_items = response_dict.get("output") if "output" in response_dict else getattr(response, "output", None)
    if output_items is None:
        return
    if not isinstance(output_items, list):
        raise LLMProtocolError(
            f"Responses non-stream response output must be a list (got {type(output_items).__name__})"
        )

    for output_item in output_items:
        output_item_dict = _object_to_mapping(output_item)
        if not output_item_dict:
            raise LLMProtocolError("Responses non-stream output item must be an object")
        item_type = output_item_dict.get("type") or getattr(output_item, "type", None)
        if not isinstance(item_type, str) or not item_type:
            raise LLMProtocolError("Responses non-stream output item must carry string type")
        if item_type != _RESPONSES_TEXT_ITEM_TYPE:
            continue
        content_items = (
            output_item_dict.get("content") if "content" in output_item_dict else getattr(output_item, "content", None)
        )
        if not isinstance(content_items, list):
            raise LLMProtocolError("Responses non-stream message output content must be a list")
        for content_item in content_items:
            content_item_dict = _object_to_mapping(content_item)
            if not content_item_dict:
                raise LLMProtocolError("Responses non-stream message content item must be an object")
            content_type = content_item_dict.get("type") or getattr(content_item, "type", None)
            if not isinstance(content_type, str) or not content_type:
                raise LLMProtocolError("Responses non-stream message content item must carry string type")
            if content_type != "output_text":
                continue
            text = content_item_dict.get("text") if "text" in content_item_dict else getattr(content_item, "text", None)
            if not isinstance(text, str):
                raise LLMProtocolError("Responses non-stream output_text content item must carry string text")
            _assert_public_text_delta(
                text,
                enabled_tool_names=enabled_tool_names,
                model=model,
                operation="responses_api",
                event=response,
            )


class RedactedProviderDiagnosticError(Exception):
    """Redacted provider exception wrapper for observability sinks."""


def _redacted_provider_exc_info(error: BaseException) -> tuple[type[BaseException], BaseException, Any]:
    redacted = _redact_provider_diagnostic(error)
    return (
        RedactedProviderDiagnosticError,
        RedactedProviderDiagnosticError(f"{type(error).__name__}: {redacted}"),
        error.__traceback__,
    )


@contextlib.contextmanager
def _redacted_provider_span(*args: Any, **kwargs: Any) -> Iterator[Any]:
    span_cm = start_span(*args, **kwargs)
    span = span_cm.__enter__()
    try:
        yield span
    except Exception as error:
        with contextlib.suppress(Exception):
            span_cm.__exit__(*_redacted_provider_exc_info(error))
        raise
    else:
        with contextlib.suppress(Exception):
            span_cm.__exit__(None, None, None)


async def _close_async_resource(resource: Any) -> None:
    """Close a provider stream resource; cancellation waits for the close, then propagates."""
    close = getattr(resource, "aclose", None) or getattr(resource, "close", None)
    if not callable(close):
        return

    async def finish_close() -> None:
        try:
            maybe_awaitable = close()
            if inspect.isawaitable(maybe_awaitable):
                await maybe_awaitable
        except Exception as exc:  # noqa: BLE001 — closing a finished stream must not mask the caller's outcome
            logger.warning(
                f"Closing LLM stream resource failed: {exc}",
                event="llm.stream.close_failed",
                data={"resource_type": type(resource).__name__, "error_type": type(exc).__name__},
            )

    await await_cancellation_safe(finish_close())


async def _read_provider_stream_chunk(iterator: Any, *, provider_accepted: bool) -> Any:
    try:
        return await iterator.__anext__()
    except (ProviderTransportError, *sdk_transient_errors()) as exc:
        if provider_accepted and not isinstance(exc, ProviderAcceptedStreamError):
            raise ProviderAcceptedStreamError("Provider stream failed after accepting the generation") from exc
        raise


class _PrefetchedAsyncStream:
    """Replay one prefetched chunk before continuing the provider iterator."""

    def __init__(
        self, iterator: Any, first_chunk: Any = None, *, exhausted: bool = False, provider_accepted: bool = False
    ) -> None:
        self._iterator = iterator
        self._first_chunk = first_chunk
        self._has_first_chunk = not exhausted
        self._closed = False
        self._provider_accepted = provider_accepted

    def __aiter__(self):
        return self

    @property
    def provider_accepted(self) -> bool:
        return self._provider_accepted

    async def __anext__(self):
        if self._has_first_chunk:
            self._has_first_chunk = False
            return self._first_chunk
        return await _read_provider_stream_chunk(self._iterator, provider_accepted=self._provider_accepted)

    async def aclose(self) -> None:
        if self._closed:
            return
        self._closed = True
        await _close_async_resource(self._iterator)


async def _prime_async_stream(stream: Any, *, provider_accepted: bool = False) -> _PrefetchedAsyncStream:
    """Open a lazy provider wrapper before handing it to retry/metrics code.

    Several LiteLLM adapters return a lazy stream object from
    ``acompletion``; the HTTP request is not issued until the first
    ``__anext__``. Prefetching one chunk keeps provider-open timing inside its
    capture context and makes transient open failures retryable at the same
    boundary as eager adapters.

    Native chat has accepted HTTP before priming. A lazy SDK establishes
    acceptance on its first raw event. Retain that distinction through later
    reads so a pre-public-output failure cannot silently resend a generation.
    """
    iterator = stream.__aiter__()
    try:
        first_chunk = await _read_provider_stream_chunk(iterator, provider_accepted=provider_accepted)
    except StopAsyncIteration:
        return _PrefetchedAsyncStream(iterator, exhausted=True, provider_accepted=provider_accepted)
    except BaseException:
        await _close_async_resource(iterator)
        raise
    return _PrefetchedAsyncStream(iterator, first_chunk, provider_accepted=True)


class _LLMSlotStream:
    """Async iterator that releases the LLM slot even if closed before iteration."""

    def __init__(self, stream: Any, release_slot: Callable[[], None]) -> None:
        self._stream = stream
        self._release_slot = release_slot
        self._iterator: Any | None = None
        self._released = False

    def __aiter__(self):
        # The wrapped provider iterator is lazy so closing an unconsumed
        # stream can still release the slot without touching provider state;
        # ``aclose`` is idempotent through ``_released`` for that pre-iteration
        # case and for normal stream completion/error paths.
        if self._iterator is None:
            self._iterator = self._stream.__aiter__()
        return self

    async def __anext__(self):
        if self._iterator is None:
            self._iterator = self._stream.__aiter__()
        try:
            return await self._iterator.__anext__()
        except StopAsyncIteration:
            await self.aclose()
            raise
        except BaseException:
            await self.aclose()
            raise

    async def aclose(self) -> None:
        if self._released:
            return
        self._released = True
        try:
            await _close_async_resource(self._stream)
        finally:
            self._release_slot()


class _ManagedStream:
    """Close an unstarted stream; after iteration, its metrics finalizer owns cleanup.

    An unstarted-close callback, when supplied, owns provider cleanup too. This
    lets receipt collection outlive cancellation of the user-facing iterator.
    """

    def __init__(
        self,
        stream: Any,
        cleanup: Any,
        on_unstarted_close: Callable[[], Awaitable[None] | None] | None = None,
    ) -> None:
        self._stream = stream
        self._cleanup = cleanup
        self._on_unstarted_close = on_unstarted_close
        self._iterator: Any | None = None
        self._closed = False
        self._started = False

    def __aiter__(self):
        if self._iterator is None:
            self._iterator = self._stream.__aiter__()
        return self

    async def __anext__(self):
        if self._iterator is None:
            self._iterator = self._stream.__aiter__()
        self._started = True
        try:
            return await self._iterator.__anext__()
        except StopAsyncIteration:
            await self.aclose()
            raise
        except BaseException:
            await self.aclose()
            raise

    async def aclose(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            if not self._started and self._on_unstarted_close is not None:
                try:
                    maybe_awaitable = self._on_unstarted_close()
                    if inspect.isawaitable(maybe_awaitable):
                        await maybe_awaitable
                except OperationCancelled:
                    # The metrics iterator transfers provider accounting to its
                    # finalizer before propagating cooperative cancellation.
                    pass
                except Exception as exc:  # noqa: BLE001 - cleanup must continue.
                    logger.error(
                        f"Failed to run unstarted LLM stream cleanup callback: {exc}",
                        exc_info=True,
                        event="llm.stream_unstarted_close.failed",
                    )
        finally:
            try:
                await _close_async_resource(self._stream)
            finally:
                if not self._started and self._on_unstarted_close is None:
                    await _close_async_resource(self._cleanup)


class _StreamSlotHandle:
    """Transfer all acquired permits to the returned provider iterator."""

    def __init__(self, permits: contextlib.ExitStack) -> None:
        self._permits = permits
        self.slot_stream: _LLMSlotStream | None = None

    def attach(self, stream: Any) -> _LLMSlotStream:
        self.slot_stream = _LLMSlotStream(stream, self._permits.pop_all().close)
        return self.slot_stream


def _join_completion_text(
    collected_content: list[str],
    collected_reasoning: list[str],
    tool_call_slots: dict[int | str, dict[str, Any]],
) -> str:
    """Reassemble the full completion text a stream produced for token counting.

    The model's output is the visible answer, its reasoning, and any tool-call
    names + arguments — all three carry output tokens the provider would have
    billed, so the fallback must count every part, not just visible content.
    """
    parts: list[str] = [*collected_content, *collected_reasoning]
    for slot in tool_call_slots.values():
        name = slot.get("function", {}).get("name")
        if name:
            parts.append(name)
        parts.extend(slot.get("_argument_parts", ()))
    return "".join(parts)


def _count_stream_fallback_tokens(*, model: str, messages: list[dict], output_text: str) -> tuple[int, int]:
    """Count input (prompt) and output (completion) tokens for a stream that
    reported no provider usage object. Runs off the event loop via
    ``asyncio.to_thread`` because tiktoken encoding is synchronous and slow.
    """
    input_tokens = count_local_tokens(model=model, messages=messages)
    output_tokens = count_local_tokens(model=model, text=output_text) if output_text else 0
    return input_tokens, output_tokens


def _emit_llm_histograms_async(
    *,
    model: str,
    histograms: dict[str, float],
    counters: dict[str, int] | None = None,
) -> None:
    """Defer DogStatsD emission off the LLM hot path (8-9 metrics per
    request × ~20-100μs each adds up to ~1ms gating the caller). Both
    the metric send and the scheduling itself are guarded — scheduling
    can raise RuntimeError from a sync finally block outside a running
    loop, and span cleanup must always proceed.
    """
    tags = [f"model:{model}"]

    async def _emit() -> None:
        try:
            from framework.observability.metrics import MetricsClient as _MC

            client = _MC.get()
            for name, value in histograms.items():
                client.histogram(name, value, tags=tags)
            if counters:
                for name, value in counters.items():
                    client.increment(name, value, tags=tags)
        except Exception as exc:  # noqa: BLE001 — metrics failure must not bubble
            logger.warning(
                f"LLM metrics emission failed for model {model}: {exc}",
                event="llm.metrics.emit_failed",
                data={"model": model, "error_type": type(exc).__name__},
            )

    coro = _emit()
    try:
        fire_and_forget(coro, description="llm metrics emission")
    except Exception:  # noqa: BLE001 — scheduling failure must not bubble
        coro.close()  # avoid "coroutine never awaited" RuntimeWarning


# --- Per-tenant budget enforcement ---
# Actual spend is read from durable usage state (llm_usage_events plus pending
# record_llm_usage outbox rows). This Redis client holds only the per-minute
# rate-limit counters; it is never a spend ledger.

_budget_redis: Any = None
_budget_redis_checked = False

_RATE_LIMIT_WINDOW_SECONDS = 60


def _provider_request_rate_dimensions(
    *,
    model: str,
    params: Mapping[str, Any],
    service_tier: str | None,
) -> dict[str, str]:
    """Capture provider price selectors before any network dispatch."""
    # An omitted provider tier means ordinary synchronous/default pricing.  It
    # must still be explicit at the rate-card boundary: providers such as
    # Anthropic publish both default and batch rows, so leaving the dimension
    # absent makes an otherwise valid card look ambiguous and blocks dispatch
    # even though catalog eligibility resolved the same card as priceable.
    normalized_tier = (service_tier or "default").lower()
    dimensions = {
        "service_tier": ("default" if normalized_tier in {"auto", "default", "standard"} else normalized_tier)
    }
    reasoning_effort = _sent_reasoning_effort(params)
    if isinstance(reasoning_effort, str) and reasoning_effort:
        dimensions["reasoning_effort"] = reasoning_effort
    if get_model_provider(model, default=None) != BEDROCK_PROVIDER_ID:
        return dimensions
    source_region = params.get("aws_region_name")
    try:
        bedrock_dimensions = bedrock_billing_dimensions(
            model=model,
            source_region=source_region if isinstance(source_region, str) else "",
        )
    except BedrockBillingDimensionError as exc:
        raise LLMUsageAccountingError(str(exc)) from exc
    dimensions.update(bedrock_dimensions.as_request_dimensions())
    return dimensions


async def _capture_chat_charge_plan(
    *,
    model: str,
    credentials: Any,
    tenant_id: str | None,
    params: Mapping[str, Any],
    input_field: Literal["messages", "input"],
    service_tier: str | None,
    native_compaction: bool = False,
) -> ProviderChargePlan:
    """Price the selected wire request before either chat transport dispatches it."""
    return await capture_provider_charge_plan(
        model=model,
        operation="chat_completion",
        credentials=credentials,
        tenant_id=tenant_id,
        effective_at=datetime.now(timezone.utc),
        request_dimensions=_provider_request_rate_dimensions(model=model, params=params, service_tier=service_tier),
        requested_cache_write_ttl=emitted_cache_write_ttl(params[input_field], params.get("tools")),
        native_compaction=native_compaction,
    )


def _get_budget_redis() -> Any:
    global _budget_redis, _budget_redis_checked
    if _budget_redis_checked:
        return _budget_redis
    _budget_redis_checked = True
    if not REDIS_URL:
        return None
    try:
        from framework.budget.escrow import create_budget_redis_client

        _budget_redis = create_budget_redis_client(
            REDIS_URL,
            max_connections=AGENTFLOW_BUDGET_REDIS_MAX_CONNECTIONS,
            pool_wait_seconds=AGENTFLOW_BUDGET_REDIS_POOL_WAIT_MS / 1000,
            socket_timeout_seconds=AGENTFLOW_BUDGET_REDIS_SOCKET_TIMEOUT_MS / 1000,
        )
        logger.info(f"Budget enforcement: Redis-backed ({REDIS_URL.split('@')[-1]})")
    except Exception as e:  # noqa: BLE001 - callers decide whether Redis is required
        logger.warning(f"LLM shared counter Redis unavailable ({e})")
    return _budget_redis


async def close_llm_counter_redis() -> None:
    """Close the Redis client used for budget and rate-limit counters."""
    global _budget_redis, _budget_redis_checked
    redis_client = _budget_redis
    _budget_redis = None
    _budget_redis_checked = False
    if redis_client is not None:
        from framework.utils.redis_pool import close_redis_client

        await close_redis_client(redis_client)


def _llmobs_payloads_enabled() -> bool:
    return llmobs_active() or getattr(annotation_context, "__module__", "") != "framework.observability.llmobs"


def _require_budget_redis() -> Any:
    redis_client = _get_budget_redis()
    if redis_client is None:
        raise BudgetEnforcementUnavailable(
            "Budget enforcement requires Redis but no budget Redis client is available (REDIS_URL is "
            "unset or the client could not be created); LLM and embedding requests are refused "
            "fail-closed. Configure REDIS_URL to restore service."
        )
    return redis_client


async def _record_dispatched_charge_unknown(
    attempt: ProviderDispatchAttempt | None,
    error: BaseException,
) -> None:
    """Make a dispatched call's uncertain charge durable now; its hold stays in place."""
    if attempt is None or not isinstance(error, ProviderChargeUnknownError):
        return
    try:
        await await_cancellation_safe(record_provider_dispatch_unknown(attempt, reason=type(error).__name__))
    except Exception as record_error:  # noqa: BLE001 - the accounting failure itself must still surface.
        # Recovery parks a still-dispatchable attempt as unknown after its window.
        logger.error(
            "Could not record the unknown provider charge",
            event="llm.cost_computation.unknown_charge_record_failed",
            data={"model": error.model_name, "error_type": type(record_error).__name__},
        )


def _rate_limit_key(*, scope: str, tenant_id: str, user_id: str | None = None, now: float | None = None) -> str:
    # `now is None` (not `now or ...`) so deterministic test callers passing
    # `now=0.0` or another window-aligned float get pinned to that window
    # instead of silently falling back to wall clock.
    current_time = time.time() if now is None else now
    window = int(current_time // _RATE_LIMIT_WINDOW_SECONDS)
    user_segment = f":{user_id}" if user_id else ""
    return f"rate_limit:llm:{scope}:{tenant_id}{user_segment}:{window}"


# Provider HTTP statuses that reject a request before any generation runs:
# invalid request, auth, OpenRouter's insufficient credits, permission/moderation,
# unknown model, request too large, validation, and rate limiting. 408 and 5xx
# can follow billed work, so they never prove zero spend.


def _provider_attempt_params(litellm_params: dict[str, Any]) -> dict[str, Any]:
    """One provider attempt's kwargs, with a private copy of the tool definitions.

    LiteLLM's Gemini adapter rewrites tool parameter schemas in place (it turns
    ``type: [X, "null"]`` into ``anyOf: [{type: X, nullable: true}]`` and drops
    ``additionalProperties``). The tool definitions are the shared, cached
    ``Tool`` schemas, so without a copy one Gemini call corrupts every later
    request in the process, including OpenAI's.
    """
    attempt_params = dict(litellm_params)
    if attempt_params.get("tools"):
        attempt_params["tools"] = copy.deepcopy(attempt_params["tools"])
    return attempt_params


def attach_provider_request_correlation(kwargs: dict[str, Any], model: str) -> str | None:
    """Attach a provider-documented request correlation value when available."""
    provider = provider_for_model(model)
    if provider not in {"openai", OPENROUTER_PROVIDER_ID}:
        return None
    request_id = f"agentflow-{uuid.uuid4().hex}"
    if provider == OPENROUTER_PROVIDER_ID:
        kwargs["user"] = request_id
        return request_id
    headers = dict(kwargs.get("extra_headers") or {})
    headers["X-Client-Request-Id"] = request_id
    kwargs["extra_headers"] = headers
    return request_id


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


class StreamIdleTimeout(TimeoutError):
    """Raised when a streaming LLM response times out waiting for a chunk.

    The ``asyncio.wait_for`` around ``create_response`` only bounds stream
    *opening*; this fires when the provider opened the stream but then went
    silent. The pre-first-chunk wait is bounded by the larger
    ``LLM_STREAM_FIRST_CHUNK_TIMEOUT`` (server-side reasoning is legitimately
    silent); every gap after the first chunk is bounded by the tighter
    ``LLM_STREAM_IDLE_TIMEOUT``. On the Responses path both budgets bound the
    gap between *raw Responses events* (see ``_ResponsesEventHeartbeat``), so this
    only fires when the provider connection itself has gone quiet — never
    because the stream adapter was consuming events without yielding.
    Subclasses ``TimeoutError`` so existing timeout handling treats it as
    one, while the distinct type lets callers tell a provider stall apart
    from an open timeout.
    """

    def __init__(self, model_name: str, timeout_seconds: float, stage: str, *, provider_accepted: bool = False) -> None:
        self.provider_accepted = provider_accepted
        self.model_name = model_name
        self.timeout_seconds = timeout_seconds
        self.stage = stage
        if stage == "first_chunk":
            message = f"Streaming response for model {model_name!r} timed out waiting for first chunk"
        else:
            message = f"Streaming response for model {model_name!r} stalled between chunks"
        super().__init__(f"{message}: no chunk for {timeout_seconds:g}s")


class _ResponsesEventHeartbeat:
    """Raw Responses-event heartbeat for streams whose adapter can stay silent.

    ``_adapt_responses_stream`` consumes raw Responses events without yielding
    an adapted chunk during reasoning episodes without summary text and while waiting
    for a late function-call identity. Measuring idleness against *adapted* chunks would declare
    those healthy streams stalled, so the adapter marks this heartbeat on every
    raw event it consumes and ``_await_stream_chunk`` bounds idleness against
    the Responses-event heartbeat instead.
    """

    __slots__ = ("event_count", "last_event_at", "last_event_type")

    def __init__(self) -> None:
        self.last_event_at = time.perf_counter()
        self.last_event_type: str | None = None
        self.event_count = 0

    def mark_event_seen(self, event_type: str | None) -> None:
        self.last_event_at = time.perf_counter()
        self.last_event_type = event_type
        self.event_count += 1

    def seconds_since_last_event(self) -> float:
        return time.perf_counter() - self.last_event_at


async def _await_stream_chunk(
    stream_iter: AsyncIterator[Any],
    *,
    model: str,
    timeout: float,  # noqa: ASYNC109  # ASYNC-1: per-chunk idle budget re-armed by the Responses heartbeat
    stage: str,
    responses_event_heartbeat: _ResponsesEventHeartbeat | None,
    provider_accepted: bool = False,
) -> Any:
    """Await the next stream chunk, bounding idleness by Responses events.

    Without ``responses_event_heartbeat`` (chat-completions path, where litellm chunks ARE
    the raw stream events) this is ``asyncio.wait_for`` with a typed
    timeout: no chunk for ``timeout`` seconds raises ``StreamIdleTimeout``.

    With ``responses_event_heartbeat`` (Responses path) the budget bounds the gap
    since the last raw Responses event. When the wait outlives ``timeout`` while
    raw Responses events are still arriving, the stream is alive and the adapter is just
    legitimately silent — the wait continues and a one-shot rescue metric
    records that the adapted-chunk bound alone would have killed a healthy
    stream. Only when raw Responses events themselves stop for ``timeout`` seconds is
    the stream declared stalled.

    Raises ``StopAsyncIteration`` when the stream is exhausted, mirroring
    ``stream_iter.__anext__()``.
    """
    next_chunk = asyncio.ensure_future(stream_iter.__anext__())
    wait_started = time.perf_counter()
    events_at_wait_start = responses_event_heartbeat.event_count if responses_event_heartbeat is not None else 0
    rescue_emitted = False
    try:
        while True:
            remaining = timeout
            if responses_event_heartbeat is not None:
                remaining = timeout - responses_event_heartbeat.seconds_since_last_event()
            done, _pending = await asyncio.wait({next_chunk}, timeout=max(remaining, 0.0))
            if done:
                return next_chunk.result()
            if responses_event_heartbeat is None or responses_event_heartbeat.seconds_since_last_event() >= timeout:
                _emit_llm_histograms_async(
                    model=model,
                    histograms={},
                    counters={"llm.stream.idle_timeout": 1},
                )
                raise StreamIdleTimeout(
                    model,
                    timeout,
                    stage,
                    provider_accepted=provider_accepted
                    or (responses_event_heartbeat is not None and responses_event_heartbeat.event_count > 0),
                )
            adapter_silent_for = time.perf_counter() - wait_started
            if not rescue_emitted and adapter_silent_for >= timeout:
                rescue_emitted = True
                _emit_llm_histograms_async(
                    model=model,
                    histograms={"llm.stream.adapter_silent_seconds": adapter_silent_for},
                    counters={"llm.stream.adapter_silent_rescue": 1},
                )
                logger.warning(
                    f"Stream for model '{model}' produced no adapted chunk for "
                    f"{adapter_silent_for:.1f}s (budget {timeout:g}s, stage {stage}) but raw Responses "
                    f"events are still arriving "
                    f"({responses_event_heartbeat.event_count - events_at_wait_start} raw events this gap, "
                    f"last type {responses_event_heartbeat.last_event_type!r} "
                    f"{responses_event_heartbeat.seconds_since_last_event():.1f}s ago); continuing to wait",
                    event="llm.stream.adapter_silent_rescue",
                )
    finally:
        if not next_chunk.done():
            next_chunk.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await next_chunk


def _stream_chunk_has_terminal_provider_evidence(chunk: Any, usage: Any) -> bool:
    choices = usage_field(chunk, "choices")
    if isinstance(choices, list) and any(usage_field(choice, "finish_reason") is not None for choice in choices):
        return True
    return usage is not None and (not isinstance(choices, list) or not choices)


async def _increment_rate_limit_counter(key: str) -> tuple[int, int]:
    current_time = time.time()
    retry_after = max(1, _RATE_LIMIT_WINDOW_SECONDS - int(current_time % _RATE_LIMIT_WINDOW_SECONDS))
    r = _require_budget_redis()
    try:
        count = await increment_window_counter(r, key, ttl_seconds=_RATE_LIMIT_WINDOW_SECONDS + 5)
        return count, retry_after
    except Exception as exc:  # noqa: BLE001 - rate limits require shared Redis when enabled
        raise RuntimeError("Redis rate-limit counter failed") from exc


async def _rate_limit_retry_after_from_redis(key: str, fallback: int) -> int:
    r = _require_budget_redis()
    try:
        ttl = int(await r.ttl(key))
    except Exception as e:  # noqa: BLE001 - retry-after refinement must not break rollback
        logger.warning(f"Redis LLM rate-limit ttl lookup failed for over-limit key: {e}")
        return fallback
    if ttl > 0:
        return max(1, ttl)
    return fallback


async def _decrement_rate_limit_counter(key: str) -> None:
    r = _require_budget_redis()
    try:
        count = int(await r.decr(key))
        if count <= 0:
            await r.delete(key)
    except Exception as exc:  # noqa: BLE001 - do not hide a shared-counter failure
        raise RuntimeError("Redis rate-limit rollback failed") from exc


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
        if user_id and LLM_RATE_LIMIT_RPM_PER_USER > 0:
            reserved_keys.append(
                await _reserve_rate_limit_counter(
                    key=_rate_limit_key(scope="user", tenant_id=tenant_id, user_id=user_id),
                    scope="user",
                    tenant_id=tenant_id,
                    user_id=user_id,
                    limit=LLM_RATE_LIMIT_RPM_PER_USER,
                )
            )

        if LLM_RATE_LIMIT_RPM_PER_TENANT > 0:
            reserved_keys.append(
                await _reserve_rate_limit_counter(
                    key=_rate_limit_key(scope="tenant", tenant_id=tenant_id),
                    scope="tenant",
                    tenant_id=tenant_id,
                    user_id=None,
                    limit=LLM_RATE_LIMIT_RPM_PER_TENANT,
                )
            )
    except Exception:
        for key in reversed(reserved_keys):
            try:
                await _decrement_rate_limit_counter(key)
            except Exception as cleanup_exc:  # noqa: BLE001 - preserve the original failure
                logger.error(
                    f"Failed to roll back Redis rate-limit reservation for key={key}: {cleanup_exc}",
                    event="llm.rate_limit.rollback_failed",
                    data={"key": key},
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
        "tenant_limit_enabled": LLM_RATE_LIMIT_RPM_PER_TENANT > 0,
        "user_limit_enabled": LLM_RATE_LIMIT_RPM_PER_USER > 0,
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


async def _resolve_dispatch_credentials(
    tenant_id: str | None,
    *,
    target_model: str,
    credential_mode: Literal["active", "platform", "byo"],
    response_metadata: dict[str, Any] | None = None,
) -> ResolvedLiteLLMCredentials:
    if tenant_id:
        require_matching_tenant_identity(tenant_id)
    with _diagnostic_span(
        response_metadata,
        _PREPARE_MODEL_STREAM_DIAGNOSTIC,
        "credential_lookup",
        "Credential lookup",
        input_data={"tenant_scoped": bool(tenant_id), "model": target_model},
    ) as credential_span:
        credentials = await resolve_tenant_litellm_credentials(tenant_id, target_model, credential_mode=credential_mode)
        if credential_span is not None:
            credential_span["result"] = {"credential_param_count": len(credentials.params)}
        return credentials


def _bind_request_credentials(
    credentials: ResolvedLiteLLMCredentials, params: dict[str, Any], response_metadata: dict[str, Any]
) -> None:
    """Dispatch with the same frozen credentials that fenced this request's reasoning."""
    params.update(credentials.params)
    if credentials.credential_version_id is not None:
        response_metadata["_provider_credential_version_id"] = credentials.credential_version_id


def normalize_llm_parameters(model_name: str, **params: Any) -> dict[str, Any]:
    """Leave an incompatible saved temperature unset so the provider chooses its default."""
    temperature = params.get("temperature")
    if temperature is None or _dispatch_temperature(model_name, temperature) is None:
        params.pop("temperature", None)
    return params


def _dispatch_temperature(model_name: str, temperature: float) -> float | None:
    if temperature_range_error(model_name, temperature) is None:
        return temperature
    logger.warning(
        "Omitted temperature outside the resolved model's allowed range",
        event="llm.temperature_dropped",
        data={"model": model_name, "configured_temperature": temperature, "dispatched_temperature": None},
    )
    from framework.observability.metrics import safe_increment

    safe_increment("llm.temperature_dropped", tags=[f"provider:{_provider_tag_for_model(model_name)}"])
    return None


def _resolve_request_timeout(default_timeout: int | float, request_timeout: int | float | None) -> float:
    timeout = default_timeout if request_timeout is None else request_timeout
    if isinstance(timeout, bool):
        raise ValueError("request_timeout must be a positive finite number of seconds")
    try:
        resolved = float(timeout)
    except (TypeError, ValueError) as exc:
        raise ValueError("request_timeout must be a positive finite number of seconds") from exc
    if not math.isfinite(resolved) or resolved <= 0:
        raise ValueError("request_timeout must be a positive finite number of seconds")
    return resolved


_JSON_OBJECT_INSTRUCTION = "Return exactly one JSON object."


def _validate_tool_support(model_name: str, tools: list[dict[str, Any]] | None) -> None:
    if not tools:
        return
    spec = get_model_spec(model_name)
    if spec is None or not spec.supports_tools:
        raise ValueError(f"Model '{model_name}' does not support tool calling")


def _provider_tag_for_model(model_name: str) -> str:
    provider = get_model_provider(model_name, default=None) or extract_provider(model_name, default=None)
    return provider or "unknown"


_LOGGED_UNSUPPORTED_PARAMS: set[tuple[str, str, str]] = set()

_REASONING_REPLAY_SUPPRESSED_METRIC = "reasoning_blocks_replay_suppressed"


def _record_sampling_param_omission(
    *,
    model_name: str,
    param_name: str,
    response_metadata: dict[str, Any] | None,
) -> None:
    """Record a supplied sampling parameter that was safely omitted at dispatch."""
    provider = _provider_tag_for_model(model_name)
    key = (provider, param_name, "model_capability")
    if key not in _LOGGED_UNSUPPORTED_PARAMS:
        _LOGGED_UNSUPPORTED_PARAMS.add(key)
        logger.warning(
            f"Sampling parameter '{param_name}' is not supported by the AgentFlow capability contract for "
            f"model '{model_name}'; omitting it before provider dispatch.",
            event="llm.param_dropped",
            data={"model": model_name, "provider": provider, "param": param_name, "reason": "model_capability"},
        )
    from framework.observability.metrics import safe_increment

    safe_increment("llm.param_dropped", tags=[f"param:{param_name}", f"provider:{provider}"])
    _set_diagnostic_fields(
        response_metadata,
        _PREPARE_MODEL_STREAM_DIAGNOSTIC,
        **{
            f"omitted_{param_name}": True,
            f"{param_name}_omission_reason": "model_capability",
        },
    )


def _strip_internal_message_keys(
    message: dict[str, Any],
    *,
    keep_runtime_context_marker: bool = False,
    keep_reasoning_content: bool = False,
) -> None:
    """Remove AgentFlow-only message sidecars before provider dispatch."""
    # Direct service calls share the same provenance boundary as Agent calls.
    for key in MESSAGE_PROVENANCE_KEYS:
        message.pop(key, None)
    # Internal hydration-retention marker on parent-agent continuation
    # injections; never a provider field.
    message.pop(INJECTED_CONTINUATION_KEY, None)
    message.pop(PENDING_ARTIFACT_CORRECTION_KEY, None)
    message.pop(CACHED_TOOL_RESULT_KEY, None)
    rendered = render_child_notice_message(message)
    if rendered is not message:
        message.clear()
        message.update(rendered)
    # Internal user-turn timestamp marker used only while rendering live user
    # messages byte-identically to replay.
    message.pop(USER_TURN_STARTED_AT_KEY, None)
    # Human-readable reasoning text is transcript/UI state, not a portable
    # provider replay payload. Provider-owned signed/encrypted representations
    # are handled separately and fenced to their exact replay contract.
    if not keep_reasoning_content:
        message.pop("reasoning_content", None)
    # Persisted Anthropic reasoning provenance is an AgentFlow replay fence,
    # never a provider field. The thinking blocks gate consumes it first.
    message.pop(REASONING_PROVENANCE_KEY, None)
    # Internal marker for the request-scoped runtime-context message. Prompt-cache
    # placement needs to see it so the message is not mistaken for stable
    # history, but provider dispatch must never receive it.
    if not keep_runtime_context_marker:
        message.pop(ACTIVE_TURN_RUNTIME_CONTEXT_KEY, None)


def _message_carries_provider_payload(message: dict[str, Any]) -> bool:
    """Whether a prepared message sends anything; an assistant message needs content, calls or reasoning."""
    return message.get("role") != "assistant" or any(
        message.get(key) for key in ("content", "tool_calls", "thinking_blocks", "reasoning_items", "reasoning_content")
    )


async def reasoning_replay_scope(
    model: str, *, tools: list[dict[str, Any]] | None, tenant_id: str | None = None
) -> ReasoningReplayScope:
    """The scope a request to ``model`` with ``tools`` dispatches under: the account its credentials bill."""
    credentials = await _resolve_dispatch_credentials(
        tenant_id if tenant_id is not None else get_tenant_id(), target_model=model, credential_mode="active"
    )
    return ReasoningReplayScope(
        model=model,
        provider_account=getattr(credentials, "billing_scope_id", None),
        tools_digest=reasoning_tools_digest(tools),
    )


def _message_thought_signatures(message: dict[str, Any]) -> bool:
    return any(
        isinstance(call, dict)
        and isinstance(call.get("provider_specific_fields"), dict)
        and "thought_signature" in call["provider_specific_fields"]
        for call in message.get("tool_calls") or []
    )


def _fence_reasoning_artifacts(
    message: dict[str, Any],
    *,
    target_model: str,
    provider_account: str | None,
    tools_digest: str | None,
    response_metadata: dict[str, Any],
) -> bool:
    """Drop the reasoning artifacts ``target_model`` must not receive; return whether plaintext reasoning replays.

    The artifact a target receives is the one its catalog ``reasoning_artifact`` names; every other
    representation is removed. Rebuilt history replays every stored artifact, across user turns.
    """
    if NATIVE_COMPACTION_KEY in message and not native_compaction_replays_to(
        message, target_model=target_model, provider_account=provider_account
    ):
        # The summary message's text carries the code-collected handoff sections instead.
        message.pop(NATIVE_COMPACTION_KEY)
    carries_artifact = bool(message.get("thinking_blocks") or message.get("reasoning_items")) or (
        _message_thought_signatures(message)
    )
    spec = get_model_spec(target_model)
    kind = spec.reasoning_artifact if spec is not None else "none"
    replays = reasoning_artifacts_replay_to(
        message, target_model=target_model, provider_account=provider_account, tools_digest=tools_digest
    )
    suppressed = False
    if not (replays and kind == "signed_block") and message.get("thinking_blocks"):
        message.pop("thinking_blocks", None)
        suppressed = True
    if not (replays and kind == "encrypted_item") and message.get("reasoning_items"):
        message.pop("reasoning_items", None)
        suppressed = True
    if not (replays and kind == "thought_signature") and _message_thought_signatures(message):
        message["tool_calls"] = tool_calls_without_thought_signatures(message["tool_calls"])
        suppressed = True
    if carries_artifact and suppressed:
        prior_count = response_metadata.get(_REASONING_REPLAY_SUPPRESSED_METRIC, 0)
        if not isinstance(prior_count, int):
            prior_count = 0
        response_metadata[_REASONING_REPLAY_SUPPRESSED_METRIC] = prior_count + 1
        if prior_count == 0:
            logger.warning(
                "Suppressed reasoning artifacts produced by another model or provider account",
                event="llm.reasoning_blocks_replay_suppressed",
                data={"count": 1, "target_model": target_model},
            )
    return (
        replays
        and kind == "plaintext"
        and message.get("role") == MessageRole.ASSISTANT
        and bool(message.get("tool_calls"))
        and isinstance(message.get("reasoning_content"), str)
    )


def _assert_pending_tool_history_carries_tools(messages: list[dict], tools: list[dict] | None, model: str) -> None:
    """Reject pending tool-call traffic without tool definitions."""
    if tools:
        return
    for msg in reversed(messages):
        role = msg.get("role")
        if role == "assistant" and not msg.get("tool_calls") and msg.get("content") not in (None, "", []):
            return
        if role == "tool" or (role == "assistant" and msg.get("tool_calls")):
            raise ValueError(
                f"LLM request for model {model!r} replays pending tool-call history but carries no tools; "
                'keep the tool definitions attached and pass tool_choice="none" to forbid further calls'
            )


async def _prepare_dispatch_messages(
    messages: list[dict],
    *,
    model: str,
    tenant_id: str | None,
    tools: list[dict[str, Any]] | None,
    response_metadata: dict[str, Any],
    responses: bool,
    credential_mode: Literal["active", "platform", "byo"],
) -> tuple[list[dict[str, Any]], ResolvedLiteLLMCredentials]:
    """Validate once, then fence all replay state to the credentials selected for this dispatch."""
    allowed_roles = (
        ("system", "developer", "user", "assistant", "tool")
        if responses
        else ("system", "developer", "user", "assistant", "tool", "function")
    )
    prepared = []
    for index, message in enumerate(messages):
        if not isinstance(message, dict):
            raise ValueError(f"Message {index} must be a dictionary")
        role = message.get("role")
        if not role:
            raise ValueError(f"Message {index} missing required 'role' field")
        if isinstance(role, MessageRole):
            role = role.value
        if type(role) is not str or role not in allowed_roles:
            raise ValueError(f"Message {index} role must be one of {', '.join(allowed_roles)}")
        item = {**message, "role": role}
        if role not in {"user", "function"}:
            item.pop("name", None)
        prepare_message_content(item)
        prepared.append(item)
    if not any(_message_carries_provider_payload(item) for item in prepared):
        raise ValueError("LLM request contains no messages with a provider payload")
    _assert_pending_tool_history_carries_tools(prepared, tools, model)
    decode_gemini_history_ids(prepared, target_model=model)
    with _diagnostic_span(
        response_metadata,
        _PREPARE_MODEL_STREAM_DIAGNOSTIC,
        "credential_capacity_reservation",
        "Credential/capacity reservation",
    ) as span:
        credentials = await _resolve_dispatch_credentials(
            tenant_id, target_model=model, credential_mode=credential_mode, response_metadata=response_metadata
        )
        if span is not None:
            span["result"] = {"credential_param_count": len(credentials.params)}
    account = credentials.billing_scope_id
    provenance = reasoning_provenance(model=model, provider_account=account, tools=tools)
    response_metadata["_reasoning_provenance"] = provenance
    normalized = []
    for item in prepared:
        replay_plaintext = _fence_reasoning_artifacts(
            item,
            target_model=model,
            provider_account=account,
            tools_digest=provenance["tools_digest"],
            response_metadata=response_metadata,
        )
        _strip_internal_message_keys(
            item, keep_runtime_context_marker=True, keep_reasoning_content=replay_plaintext and not responses
        )
        if not responses:
            item.pop("reasoning_items", None)
            item.pop(NATIVE_COMPACTION_KEY, None)
        if _message_carries_provider_payload(item):
            normalized.append(item)
    if not normalized:
        raise ValueError("LLM request contains no messages with a provider payload")
    return normalized, credentials


def _strip_runtime_context_marker(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Remove the runtime-context sidecar from provider payloads."""
    updated_messages: list[dict[str, Any]] | None = None
    for index, message in enumerate(messages):
        if not isinstance(message, dict) or ACTIVE_TURN_RUNTIME_CONTEXT_KEY not in message:
            continue
        if updated_messages is None:
            updated_messages = list(messages)
        updated = dict(message)
        updated.pop(ACTIVE_TURN_RUNTIME_CONTEXT_KEY, None)
        updated_messages[index] = updated
    return messages if updated_messages is None else updated_messages


def _serialize_tool_call(tool_call: Any) -> dict[str, Any]:
    """Convert a tool_call object to a serializable dict."""
    if isinstance(tool_call, dict):
        tool_dict = dict(tool_call)
    elif hasattr(tool_call, "model_dump"):
        tool_dict = dict(tool_call.model_dump())
    elif hasattr(tool_call, "__dict__"):
        tool_dict = dict(tool_call.__dict__)
    else:
        tool_dict = {}

    function = tool_dict.get("function")
    if not isinstance(function, dict) and hasattr(function, "__dict__"):
        function = dict(function.__dict__)
    function = function if isinstance(function, dict) else {}

    return {
        "id": tool_dict.get("id"),
        "type": tool_dict.get("type", "function"),
        "function": {
            "name": function.get("name"),
            "arguments": function.get("arguments", ""),
        },
    }


_service_init_lock = Lock()


def get_llm_service() -> LiteLLMService:
    """Share one outbound transport across hosted startup and standalone agent execution."""
    with _service_init_lock:
        if not ServiceRegistry.has("llm_service"):
            ServiceRegistry.register("llm_service", LiteLLMService(request_timeout=LITELLM_TIMEOUT))
        return ServiceRegistry.get("llm_service", LiteLLMService)


class LiteLLMService:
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
        adapter = chat_adapter_for_model(model)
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

    @contextlib.asynccontextmanager
    async def _llm_stream_slot(
        self,
        tenant_id: str | None,
        *,
        response_metadata: dict[str, Any] | None = None,
    ) -> AsyncIterator[_StreamSlotHandle]:
        """Time admission and transfer its permits to the provider stream until it closes."""
        async with contextlib.AsyncExitStack() as admission:
            with _diagnostic_span(
                response_metadata, _PREPARE_MODEL_STREAM_DIAGNOSTIC, "llm_semaphore_wait", "LLM semaphore wait"
            ):
                permits = await admission.enter_async_context(self._provider_capacity.slot(tenant_id))
            handle = _StreamSlotHandle(permits)
            try:
                yield handle
            except BaseException:
                if handle.slot_stream is not None:
                    await handle.slot_stream.aclose()
                raise

    async def _open_stream_with_retry(
        self,
        open_fn: Callable[[], Awaitable[Any]],
        *,
        response_metadata: dict[str, Any] | None = None,
        retry: bool = True,
    ) -> Any:
        """Open a provider stream, retrying idempotent transient open failures.

        This is the only retry owner for interactive model calls: litellm's own
        retries are disabled (``num_retries=0``) and the agent turn loop does not
        reopen a failed stream. ``open_fn`` performs exactly one open attempt:
        it acquires a slot via ``_llm_stream_slot``, opens the provider stream,
        wraps it, and returns the managed stream. Only the open is retried, never
        a partially consumed stream.

        - A failed attempt has already released its slot when its exception
          leaves ``open_fn``, so the slot is never held across a backoff sleep.
        - The wait before the next attempt is the provider's ``Retry-After``
          when it sent one, otherwise a jittered exponential backoff drawn
          uniformly between ``LLM_STREAM_RETRY_BASE_DELAY`` and
          ``base x LLM_STREAM_RETRY_BACKOFF_FACTOR ** (attempt + 1)``, capped at
          ``LLM_STREAM_RETRY_MAX_DELAY``.
        - Retrying stops after ``LLM_STREAM_RETRY_MAX_ATTEMPTS`` opens, or as
          soon as the next wait would end past ``LLM_STREAM_RETRY_MAX_TOTAL``
          seconds from the first open. A rate limit whose ``Retry-After`` cannot
          fit in that budget therefore fails on its first attempt.
        - The final transient failure is logged once at WARN without the
          provider's message text, then re-raised with its typed identity.
          Non-transient errors (context window, auth, budget) propagate
          immediately without retry.
        """
        attempts = 0
        jitter_ceiling = min(LLM_STREAM_RETRY_MAX_DELAY, LLM_STREAM_RETRY_BASE_DELAY * LLM_STREAM_RETRY_BACKOFF_FACTOR)
        backoff_seconds = 0.0
        started = time.perf_counter()
        try:
            if not retry:
                attempts = 1
                return await open_fn()
            while True:
                attempts += 1
                try:
                    return await open_fn()
                except interactive_retryable_errors() as exc:
                    retry_after_seconds = provider_retry_after_seconds(exc)
                    jitter_ceiling = min(LLM_STREAM_RETRY_MAX_DELAY, jitter_ceiling * LLM_STREAM_RETRY_BACKOFF_FACTOR)
                    wait_seconds = (
                        retry_after_seconds
                        if retry_after_seconds is not None
                        else random.uniform(  # noqa: S311 — backoff jitter, not security
                            LLM_STREAM_RETRY_BASE_DELAY,
                            jitter_ceiling,
                        )
                    )
                    elapsed_seconds = time.perf_counter() - started
                    attempts_exhausted = attempts >= LLM_STREAM_RETRY_MAX_ATTEMPTS
                    if not attempts_exhausted and elapsed_seconds + wait_seconds < LLM_STREAM_RETRY_MAX_TOTAL:
                        await asyncio.sleep(wait_seconds)
                        backoff_seconds += wait_seconds
                        elapsed_seconds = time.perf_counter() - started
                        if elapsed_seconds < LLM_STREAM_RETRY_MAX_TOTAL:
                            continue
                    log_provider_retry_exhausted(
                        exc,
                        owner="service",
                        attempts=attempts,
                        elapsed_seconds=elapsed_seconds,
                        stop_reason="max_attempts" if attempts_exhausted else "retry_budget",
                    )
                    raise
        finally:
            _set_diagnostic_fields(
                response_metadata,
                _PREPARE_MODEL_STREAM_DIAGNOSTIC,
                retry_attempt_count=attempts,
                retry_backoff_ms=int(backoff_seconds * 1000),
            )

    async def _extract_stream_usage_tokens(
        self,
        *,
        response_metadata: dict[str, Any],
        last_chunk_usage: Any,
        messages: list[dict],
        collected_content: list[str],
        collected_reasoning: list[str],
        tool_call_slots: dict[int | str, dict[str, Any]],
        model: str,
        completed: bool,
        tenant_id: str | None,
    ) -> TokenUsage:
        provider_usage = response_metadata.get("_usage")
        if provider_usage:
            return TokenUsage(
                input_tokens=provider_usage["input_tokens"],
                output_tokens=provider_usage["output_tokens"],
                cache_read_tokens=provider_usage["cache_read_tokens"],
                cache_creation_tokens=provider_usage["cache_creation_tokens"],
                cache_write_5m_tokens=provider_usage.get("cache_write_5m_tokens", 0),
                cache_write_1h_tokens=provider_usage.get("cache_write_1h_tokens", 0),
                cache_write_ttl_breakdown_present=provider_usage.get("cache_write_ttl_breakdown_present", False),
                reasoning_tokens=provider_usage["reasoning_tokens"],
                provider_reported=True,
            )
        if last_chunk_usage:
            return TokenUsage.from_provider(last_chunk_usage)
        if not messages:
            return TokenUsage(0, 0, 0, 0, 0, 0, False, 0, False)

        output_text = _join_completion_text(collected_content, collected_reasoning, tool_call_slots)
        try:
            input_tokens, output_tokens = await asyncio.to_thread(
                _count_stream_fallback_tokens,
                model=model,
                messages=messages,
                output_text=output_text,
            )
        except (ConnectionError, TimeoutError, ValueError, RuntimeError) as e:
            logger.error(
                "Fallback token counting failed on streaming turn",
                event="llm.stream.fallback_token_counting_failed",
                data={"model": model, "tenant_id": tenant_id, "error": str(e)},
            )
            if completed:
                raise StreamTokenCountingError(model) from e
            return TokenUsage(0, 0, 0, 0, 0, 0, False, 0, False)
        return TokenUsage(input_tokens, output_tokens, 0, 0, 0, 0, False, 0, False)

    async def _record_stream_usage_accounting(
        self,
        *,
        response_metadata: dict[str, Any],
        last_chunk_usage: Any,
        messages: list[dict],
        collected_content: list[str],
        collected_reasoning: list[str],
        tool_call_slots: dict[int | str, dict[str, Any]],
        model: str,
        observed_model: str,
        context: Any,
        reasoning_fields: Mapping[str, Any],
        requested_service_tier: str | None,
        provider_reported_service_tier: str | None,
        llmobs_operation: str,
        tenant_id: str | None,
        completed: bool,
        stream_error_type: str | None,
        stream_start: float,
        first_token_time: float | None,
        usage_event_key: str | None = None,
        provider_dispatch_attempt: ProviderDispatchAttempt | None = None,
        charge_plan: ProviderChargePlan | None = None,
        requested_model: str | None = None,
        parent_span_id: int | None = None,
        provider_charge_final: bool = False,
    ) -> _StreamAccountingResult:
        usage_cost_span = _start_diagnostic_span(
            response_metadata,
            _STREAM_MODEL_RESPONSE_DIAGNOSTIC,
            "usage_cost_accounting",
            "Usage/cost accounting",
            input_data={"model": model, "operation": llmobs_operation},
            parent_span_id=parent_span_id,
        )
        input_cost: CostAmount | None = None
        output_cost: CostAmount | None = None
        usage_input_cost: CostAmount = 0.0
        cached_cost: CostAmount = 0.0
        cache_write_cost: CostAmount = 0.0
        total_cost: CostAmount | None = None
        pricing_version = get_pricing_version()
        pricing_basis: dict[str, Any] = {}
        execution_charge: ExecutionCharge | None = None
        try:
            tokens = await self._extract_stream_usage_tokens(
                response_metadata=response_metadata,
                last_chunk_usage=last_chunk_usage,
                messages=messages,
                collected_content=collected_content,
                collected_reasoning=collected_reasoning,
                tool_call_slots=tool_call_slots,
                model=model,
                completed=completed,
                tenant_id=tenant_id,
            )
            total_tokens = tokens.input_tokens + tokens.output_tokens
            metadata_usage = response_metadata.get("_usage")
            provider_usage = (
                metadata_usage.get("provider_usage")
                if isinstance(metadata_usage, dict) and metadata_usage.get("provider_usage") is not None
                else last_chunk_usage
            )
            billable_final = completed or provider_charge_final
            accounting_model = observed_model
            if model and billable_final:
                captured_receipt = response_metadata.get("_provider_cost_receipt")
                breakdown, accounting_model, _ = priced_execution_breakdown(
                    requested_model=model,
                    charge_plan=charge_plan,
                    tenant_id=tenant_id,
                    operation=llmobs_operation,
                    result={"model": observed_model, "service_tier": provider_reported_service_tier},
                    usage=provider_usage,
                    tokens=tokens,
                    requested_service_tier=requested_service_tier,
                    receipt=captured_receipt if isinstance(captured_receipt, ProviderCostReceipt) else None,
                )
                input_cost = sum_costs(
                    breakdown["input_cost_usd"],
                    breakdown["cached_cost_usd"],
                    breakdown["cache_write_cost_usd"],
                )
                usage_input_cost = breakdown["input_cost_usd"]
                output_cost = breakdown["output_cost_usd"]
                cached_cost = breakdown["cached_cost_usd"]
                cache_write_cost = breakdown["cache_write_cost_usd"]
                total_cost = breakdown["total_cost_usd"]
                pricing_version = breakdown["pricing_version"]
                pricing_basis = breakdown["pricing_basis"]
                execution_charge = breakdown["execution_charge"]
            # Spend is settled by evidence, not by how the stream ended: a
            # ceiling on a broken stream owns its hold exactly like an exact
            # charge on a clean one.
            charge_recorded = execution_charge is not None

            if provider_dispatch_attempt is not None and not charge_recorded and not billable_final:
                # Dispatched, then ended before any charge evidence arrived (a
                # stall, a provider error mid-stream): money may have moved. The
                # exposure stays durable as ``unknown`` with its hold. A usage row
                # here would carry no charge and no terminal outcome, which the
                # ledger rejects on every outbox retry.
                await record_provider_dispatch_unknown(
                    provider_dispatch_attempt,
                    reason="stream_ended_without_charge_evidence",
                    incomplete_usage={
                        "input_tokens": tokens.input_tokens,
                        "output_tokens": tokens.output_tokens,
                        "cached_tokens": tokens.cache_read_tokens,
                        "cache_write_tokens": tokens.cache_creation_tokens,
                        "reasoning_tokens": tokens.reasoning_tokens,
                        "source": "provider" if tokens.provider_reported else "local_estimate",
                    },
                )
            else:
                await usage_recording.record_llm_usage_event(
                    tenant_id=tenant_id,
                    context=context,
                    model=accounting_model,
                    input_tokens=int(tokens.input_tokens or 0),
                    output_tokens=int(tokens.output_tokens or 0),
                    cached_tokens=int(tokens.cache_read_tokens or 0),
                    cache_write_tokens=int(tokens.cache_creation_tokens or 0),
                    reasoning_tokens=int(tokens.reasoning_tokens or 0),
                    input_cost_usd=usage_input_cost,
                    output_cost_usd=output_cost or 0.0,
                    cached_cost_usd=cached_cost,
                    cache_write_cost_usd=cache_write_cost,
                    total_cost_usd=total_cost or 0.0,
                    pricing_version=pricing_version,
                    pricing_basis=pricing_basis,
                    usage_event_key=usage_event_key,
                    duration_ms=int((time.perf_counter() - stream_start) * 1000),
                    success=billable_final,
                    error_type=stream_error_type,
                    metadata={
                        "operation": llmobs_operation,
                        "stream": True,
                        **reasoning_fields,
                        **provider_usage_metadata(provider_usage),
                        **response_metadata["_provider_response_metadata"],
                    },
                    provider_dispatch_attempt=provider_dispatch_attempt if charge_recorded else None,
                    execution_charge=execution_charge,
                    installation_id=(
                        charge_plan.installation_id if charge_recorded and charge_plan is not None else None
                    ),
                    billing_scope_id=charge_plan.billing_scope_id
                    if charge_recorded and charge_plan is not None
                    else None,
                    credential_version_id=(
                        charge_plan.credential_version_id if charge_recorded and charge_plan is not None else None
                    ),
                    rate_card_id=charge_rate_card_id(execution_charge, charge_plan),
                    billing_provider=charge_plan.provider if charge_plan is not None else None,
                    requested_model_name=requested_model or model,
                    resolved_model_name=model,
                    served_model_name=accounting_model,
                )

            metrics_context = llm_metrics_context(context)
            if completed and metrics_context is not None:
                self._record_context_metrics(
                    metrics_context,
                    model=model,
                    requested_model=requested_model or model,
                    resolved_model=model,
                    served_model=accounting_model,
                    input_tokens=tokens.input_tokens,
                    output_tokens=tokens.output_tokens,
                    total_tokens=total_tokens,
                    cost=total_cost or 0.0,
                    reasoning_effort=reasoning_fields["reasoning_effort"],
                    label="streaming",
                    cache_read_tokens=tokens.cache_read_tokens,
                    cache_creation_tokens=tokens.cache_creation_tokens,
                    input_cost_usd=_decimal_cost(usage_input_cost),
                    output_cost_usd=_decimal_cost(output_cost or 0),
                    cached_cost_usd=_decimal_cost(cached_cost),
                    cache_write_cost_usd=_decimal_cost(cache_write_cost),
                    total_cost_usd=_decimal_cost(total_cost or 0),
                    pricing_basis=pricing_basis,
                )

            stream_histograms: dict[str, float] = {
                "llm.input_tokens": tokens.input_tokens,
                "llm.output_tokens": tokens.output_tokens,
                "llm.cache_read_tokens": tokens.cache_read_tokens,
                "llm.cache_creation_tokens": tokens.cache_creation_tokens,
            }
            if total_cost is not None:
                stream_histograms["llm.cost"] = float(total_cost)
            if first_token_time is not None:
                stream_histograms["llm.ttft_seconds"] = first_token_time - stream_start
            if tokens.input_tokens > 0:
                stream_histograms["llm.cache_hit_ratio"] = tokens.cache_read_tokens / tokens.input_tokens
            stream_counters = (
                {"llm.cost_accounting.estimated_ceiling": 1}
                if execution_charge is not None and execution_charge.source == "estimated_ceiling"
                else None
            )
            _emit_llm_histograms_async(model=model, histograms=stream_histograms, counters=stream_counters)

            if _supports_anthropic_prompt_cache(model):
                _emit_anthropic_cache_metric(model, tokens.cache_read_tokens, tokens.cache_creation_tokens)
        except BaseException as accounting_exc:
            await _record_dispatched_charge_unknown(provider_dispatch_attempt, accounting_exc)
            _finish_diagnostic_span(usage_cost_span, success=False, error=accounting_exc)
            raise

        _finish_diagnostic_span(
            usage_cost_span,
            result={
                "input_tokens": int(tokens.input_tokens or 0),
                "output_tokens": int(tokens.output_tokens or 0),
                "cache_read_tokens": int(tokens.cache_read_tokens or 0),
                "cache_creation_tokens": int(tokens.cache_creation_tokens or 0),
                "cache_hit_ratio": (
                    round(tokens.cache_read_tokens / tokens.input_tokens, 6) if tokens.input_tokens > 0 else 0.0
                ),
                "reasoning_tokens": int(tokens.reasoning_tokens or 0),
                "charge_source": execution_charge.source if execution_charge is not None else None,
            },
        )
        return _StreamAccountingResult(
            input_tokens=tokens.input_tokens,
            output_tokens=tokens.output_tokens,
            reasoning_tokens=tokens.reasoning_tokens,
            total_cost=total_cost,
            input_cost=input_cost,
            output_cost=output_cost,
        )

    def _finalize_stream_llmobs(
        self,
        *,
        response_metadata: dict[str, Any],
        completed: bool,
        llmobs_span: LLMObsSpanHandle | None,
        llmobs_input_data: list[dict[str, Any]] | None,
        llmobs_model_provider: str | None,
        llmobs_operation: str,
        llmobs_reasoning_summary: str | None,
        collected_content: list[str],
        collected_reasoning: list[str],
        tool_call_slots: dict[int | str, dict[str, Any]],
        model: str,
        stream: bool,
        first_token_time: float | None,
        stream_start: float,
        accounting: _StreamAccountingResult,
        reasoning_fields: Mapping[str, Any],
    ) -> None:
        if llmobs_span is None:
            return

        try:
            if completed:
                output_text = "".join(collected_content) if collected_content else None
                reasoning_text = (
                    llmobs_reasoning_summary
                    or response_metadata.get("reasoning_summary")
                    or "".join(collected_reasoning)
                    or None
                )
                for slot in tool_call_slots.values():
                    slot["function"]["arguments"] = "".join(slot.pop("_argument_parts", []))
                collected_tool_calls = [_serialize_tool_call(tc) for tc in tool_call_slots.values()]
                annotate_llmobs_span(
                    span=llmobs_span.span,
                    input_data=llmobs_input_data,
                    output_data=build_output_data(
                        content=output_text,
                        reasoning_summary=reasoning_text,
                        tool_calls=collected_tool_calls or None,
                    ),
                    metadata={
                        "model_name": model,
                        "model_provider": llmobs_model_provider,
                        "operation": llmobs_operation,
                        **reasoning_fields,
                    },
                    metrics=build_metrics(
                        input_tokens=accounting.input_tokens,
                        output_tokens=accounting.output_tokens,
                        reasoning_tokens=int(accounting.reasoning_tokens or 0),
                        total_cost=accounting.total_cost,
                        input_cost=accounting.input_cost,
                        output_cost=accounting.output_cost,
                        time_to_first_token=(first_token_time - stream_start if first_token_time is not None else None),
                    ),
                    tags={
                        "llm.model": model,
                        "llm.stream": str(stream),
                        "llm.operation": llmobs_operation,
                        **_reasoning_span_tags(reasoning_fields),
                    },
                )
        finally:
            finish_llm_span(llmobs_span)

    def _finalize_stream_observability(
        self,
        *,
        response_metadata: dict[str, Any],
        completed: bool,
        llmobs_span: LLMObsSpanHandle | None,
        llmobs_input_data: list[dict[str, Any]] | None,
        llmobs_model_provider: str | None,
        llmobs_operation: str,
        llmobs_reasoning_summary: str | None,
        collected_content: list[str],
        collected_reasoning: list[str],
        tool_call_slots: dict[int | str, dict[str, Any]],
        model: str,
        stream: bool,
        first_token_time: float | None,
        stream_start: float,
        accounting: _StreamAccountingResult,
        reasoning_fields: Mapping[str, Any],
        provider_chunk_count: int,
        emitted_chunk_count: int,
        adapter_processing_seconds: float,
        stream_consumption_start: float,
    ) -> None:
        try:
            self._finalize_stream_llmobs(
                response_metadata=response_metadata,
                completed=completed,
                llmobs_span=llmobs_span,
                llmobs_input_data=llmobs_input_data,
                llmobs_model_provider=llmobs_model_provider,
                llmobs_operation=llmobs_operation,
                llmobs_reasoning_summary=llmobs_reasoning_summary,
                collected_content=collected_content,
                collected_reasoning=collected_reasoning,
                tool_call_slots=tool_call_slots,
                model=model,
                stream=stream,
                first_token_time=first_token_time,
                stream_start=stream_start,
                accounting=accounting,
                reasoning_fields=reasoning_fields,
            )
            _set_diagnostic_fields(
                response_metadata,
                _STREAM_MODEL_RESPONSE_DIAGNOSTIC,
                provider_chunk_count=provider_chunk_count,
                emitted_chunk_count=emitted_chunk_count,
                output_chunk_count=emitted_chunk_count,
                input_tokens=int(accounting.input_tokens or 0),
                output_tokens=int(accounting.output_tokens or 0),
                reasoning_tokens=int(accounting.reasoning_tokens or 0),
                total_tokens=int((accounting.input_tokens or 0) + (accounting.output_tokens or 0)),
                total_cost=float(accounting.total_cost or 0.0),
                adapter_processing_ms=int(adapter_processing_seconds * 1000),
                stream_consumption_ms=int(max(0.0, time.perf_counter() - stream_consumption_start) * 1000),
            )
        except Exception as observability_error:  # noqa: BLE001 — telemetry must not mask a completed stream
            logger.warning(
                "Streaming observability finalization failed",
                event="llm.stream.observability_finalization_failed",
                data={
                    "model": model,
                    "operation": llmobs_operation,
                    "error": _redact_provider_diagnostic(observability_error),
                },
            )

    async def _wrap_stream_with_metrics(  # pyright: ignore[reportGeneralTypeIssues]
        self,
        stream_generator,
        messages,
        model,
        context,
        stream: bool,
        request_start=None,
        reasoning_fields: Mapping[str, Any] = _OMITTED_REASONING_FIELDS,
        response_metadata: dict | None = None,
        span: Any | None = None,
        span_cm: Any | None = None,
        llmobs_span: LLMObsSpanHandle | None = None,
        llmobs_input_data: list[dict[str, Any]] | None = None,
        llmobs_model_provider: str | None = None,
        llmobs_reasoning_summary: str | None = None,
        llmobs_operation: str = "responses_api",
        tenant_id: str | None = None,
        service_tier: str | None = None,
        expected_tool_names: set[str] | None = None,
        responses_event_heartbeat: _ResponsesEventHeartbeat | None = None,
        provider_accepted: bool = False,
        usage_event_key: str | None = None,
        provider_dispatch_attempt: ProviderDispatchAttempt | None = None,
        charge_plan: ProviderChargePlan | None = None,
        requested_model: str | None = None,
        stream_cleanup: _LLMSlotStream | None = None,
    ):
        """Wrap streaming response to calculate metrics after completion.

        Token counts come from the provider's response.completed usage data
        (surfaced via response_metadata["_usage"]) rather than manual counting.
        This avoids blocking the first token on expensive token_counter calls.
        """
        if response_metadata is None:
            response_metadata = {}
        provider_response_metadata = response_metadata.setdefault("_provider_response_metadata", {})
        first_token_time = None
        stream_start = request_start or time.perf_counter()
        stream_iteration_start = time.perf_counter()
        last_chunk_usage = None
        last_visible_content_perf: float | None = None
        last_visible_content_at: datetime | None = None
        last_provider_chunk_perf: float | None = None
        collected_content: list[str] = []
        collected_reasoning: list[str] = []
        # Raw tool-call deltas accumulated by stream index (or id when the
        # provider omits index). Serialised once at stream end (see finally)
        # — never per delta: a large tool argument streamed over hundreds of
        # deltas would otherwise re-run the full model_dump/dict-copy on
        # every token (O(n²) on the hot path).
        tool_call_slots: dict[int | str, dict[str, Any]] = {}
        completed = False
        stream_error_type: str | None = None
        observed_model = model
        provider_reported_service_tier = None
        provider_charge_final = False
        enabled_tool_names = expected_tool_names or set()
        public_text_gate = _PublicTextProtocolGate(
            enabled_tool_names=enabled_tool_names,
            model=model,
            operation=llmobs_operation,
        )
        thinking_tag_splitter = _ThinkingTagSplitter(
            enabled=_should_split_thinking_tags_from_public_text(model),
        )
        strip_next_public_text_after_thinking = False
        last_stream_chunk_for_protocol_gate = None
        logged_thinking_tag_split = False
        provider_chunk_count = 0
        emitted_chunk_count = 0
        adapter_processing_seconds = 0.0
        stream_exception: BaseException | None = None
        # Opened before ``first_chunk_wait`` because it *contains* it: this span
        # runs until the stream is drained and closed, while the first-chunk
        # wait ends on the first chunk. Open order is what decides parentage, so
        # opening them the other way round reports the whole stream as a child
        # of the wait for its first chunk — backwards, and it makes the wait
        # look like it covers work that happened long after it ended.
        provider_stream_span = _start_diagnostic_span(
            response_metadata,
            _STREAM_MODEL_RESPONSE_DIAGNOSTIC,
            "provider_stream_duration",
            "Provider stream duration",
            input_data={"model": model, "operation": llmobs_operation},
        )
        first_chunk_wait_span = _start_diagnostic_span(
            response_metadata,
            _STREAM_MODEL_RESPONSE_DIAGNOSTIC,
            "first_chunk_wait",
            "First chunk wait",
            input_data={"model": model, "operation": llmobs_operation},
        )
        stream_processing_span: dict[str, Any] | None = None
        _set_diagnostic_fields(
            response_metadata,
            _STREAM_MODEL_RESPONSE_DIAGNOSTIC,
            operation=llmobs_operation,
            effective_model=model,
            service_tier=service_tier,
            reasoning_effort=reasoning_fields["reasoning_effort"],
            stream=True,
        )

        def _record_adapter_processing(started_at: float) -> None:
            nonlocal adapter_processing_seconds
            adapter_processing_seconds += max(0.0, time.perf_counter() - started_at)

        def _capture_billing_evidence(chunk: Any) -> None:
            nonlocal last_chunk_usage, observed_model
            nonlocal provider_reported_service_tier, provider_charge_final
            provider_response_metadata.update(response_identity_metadata(chunk))
            usage = usage_field(chunk, "usage")
            if usage:
                last_chunk_usage = usage
            receipt = provider_cost_receipt_or_none(
                requested_model_name=model,
                result=chunk,
                usage=usage,
            )
            if receipt is not None:
                response_metadata["_provider_cost_receipt"] = receipt
                if _stream_chunk_has_terminal_provider_evidence(chunk, usage):
                    provider_charge_final = True
            generation_id = openrouter_generation_id(chunk)
            if generation_id is not None:
                response_metadata["_provider_generation_id"] = generation_id
                if provider_dispatch_attempt is not None:
                    provider_dispatch_attempt.observe_provider_generation(generation_id)
            request_id = openrouter_request_id(chunk)
            if request_id is not None:
                response_metadata["_provider_request_id"] = request_id
            observed_chunk_model = usage_field(chunk, "model")
            if isinstance(observed_chunk_model, str) and observed_chunk_model:
                observed_model = observed_chunk_model
            observed_chunk_service_tier = read_provider_service_tier(chunk)
            if observed_chunk_service_tier is not None:
                provider_reported_service_tier = observed_chunk_service_tier

        # ``asyncio.wait_for`` around ``create_response`` only bounds stream
        # *opening*. Once the provider starts streaming, a wedged connection
        # that never sends another chunk would hang the turn for the full
        # ``DEFAULT_LLM_TIMEOUT`` budget (or forever, for paths without one)
        # while pinning a global LLM slot. ``_await_stream_chunk`` bounds the
        # idle gap so a stalled stream fails fast with ``StreamIdleTimeout``,
        # which unwinds through the ``finally`` below and closes the slot
        # stream. On the Responses path ``responses_event_heartbeat`` makes that
        # bound measure raw Responses events, not adapted chunks — the adapter can
        # legitimately consume events for minutes without yielding (tool-call
        # argument accumulation, reasoning without summary text), and a
        # healthy stream must not be killed for that.
        #
        # The first chunk gets a separate, larger budget: the pre-first-chunk
        # gap is the provider doing server-side work that emits nothing
        # (o-series high reasoning, large Anthropic thinking, long tool
        # preambles). Holding it to the tight inter-chunk bound would abort
        # legitimate long reasoning, so only chunks *after* the first are
        # held to ``LLM_STREAM_IDLE_TIMEOUT``.
        stream_iter = stream_generator.__aiter__()
        stream_exhausted = False
        seen_first_chunk = False
        preserve_terminal_billing = provider_dispatch_attempt is not None
        pending_read: asyncio.Task[Any] | None = None
        cancellation_token = getattr(context, "cancellation_token", None)

        async def finalize_stream() -> None:
            nonlocal pending_read, stream_exhausted, provider_chunk_count, last_provider_chunk_perf
            nonlocal provider_charge_final, stream_processing_span, stream_exception, stream_error_type
            cleanup_cancellation: asyncio.CancelledError | None = None
            # Normal exhaustion already consumed all available evidence and
            # may have closed the slot-owned provider. Drain only early exits;
            # reading an exhausted LiteLLM wrapper again can read a closed body.
            if preserve_terminal_billing and not provider_charge_final and not stream_exhausted:

                async def _drain_terminal_billing() -> None:
                    nonlocal pending_read, provider_chunk_count, last_provider_chunk_perf, provider_charge_final
                    while not provider_charge_final:
                        try:
                            if pending_read is not None:
                                try:
                                    chunk = await pending_read
                                finally:
                                    pending_read = None
                            else:
                                chunk = await _await_stream_chunk(
                                    stream_iter,
                                    model=model,
                                    timeout=LLM_STREAM_IDLE_TIMEOUT,
                                    stage="terminal_receipt",
                                    responses_event_heartbeat=responses_event_heartbeat,
                                    provider_accepted=provider_accepted,
                                )
                        except StopAsyncIteration:
                            # The provider ended the stream: whatever evidence
                            # it sent is its terminal evidence, exactly as on
                            # normal exhaustion (``completed``).
                            provider_charge_final = True
                            break
                        provider_chunk_count += 1
                        last_provider_chunk_perf = time.perf_counter()
                        _capture_billing_evidence(chunk)

                try:
                    async with asyncio.timeout(LLM_STREAM_TERMINAL_RECEIPT_TIMEOUT):
                        await _drain_terminal_billing()
                except TimeoutError:
                    stream_error_type = stream_error_type or "TerminalReceiptDrainTimeout"
                    response_metadata["_terminal_receipt_drain_timed_out"] = True
                    logger.warning(
                        f"Terminal receipt deadline reached for model '{model}'; preserving unresolved charge evidence",
                        event="llm.stream.terminal_billing_drain_timeout",
                        data={"model": model, "timeout_seconds": LLM_STREAM_TERMINAL_RECEIPT_TIMEOUT},
                    )
                except asyncio.CancelledError:
                    # Shutdown may stop receipt collection. Close the provider
                    # and record unresolved evidence so durable recovery retains
                    # ownership of the charge instead of dropping accounting.
                    logger.warning(
                        f"Terminal billing drain interrupted for model '{model}'; recording available evidence",
                        event="llm.stream.terminal_billing_drain_interrupted",
                    )
                except Exception as drain_error:  # noqa: BLE001 - accounting owns the rest of this finally.
                    # A stalled or broken terminal drain is exactly when the
                    # provider is most likely to have been paid already.
                    # Aborting the finally here would skip closing the
                    # iterator AND skip accounting entirely, so the turn would
                    # end with the money spent and nothing recorded.
                    logger.error(
                        f"Terminal billing drain failed for model '{model}'; "
                        f"accounting continues with the evidence collected so far: "
                        f"{_redact_provider_diagnostic(drain_error)}",
                        event="llm.stream.terminal_billing_drain_failed",
                        data={
                            "model": model,
                            "operation": llmobs_operation,
                            "error_type": type(drain_error).__name__,
                            "provider_chunk_count": provider_chunk_count,
                        },
                    )
            # Closing either provider owner must not skip the other owner or
            # the usage write. Propagate cancellation after accounting teardown.
            for resource in (stream_iter, stream_cleanup):
                if resource is None:
                    continue
                try:
                    await _close_async_resource(resource)
                except asyncio.CancelledError as exc:
                    cleanup_cancellation = cleanup_cancellation or exc
                    stream_exception = stream_exception or exc
            if (
                not provider_charge_final
                and isinstance(response_metadata.get("_provider_cost_receipt"), ProviderCostReceipt)
                and response_metadata.get("_responses_terminal") is not None
            ):
                # Responses adapters keep the provider's terminal receipt on
                # the metadata side channel while yielding normalized chunks.
                # A consumer can close immediately after that final chunk, or
                # protocol validation can fail after the provider completed;
                # either way the provider's terminal receipt remains billable.
                provider_charge_final = True
            if first_chunk_wait_span is not None:
                _finish_diagnostic_span(
                    first_chunk_wait_span,
                    success=stream_exception is None,
                    error=stream_exception,
                    result={"chunk_received": False, "provider_chunk_count": provider_chunk_count},
                )
            if stream_processing_span is None:
                stream_processing_span = _start_diagnostic_span(
                    response_metadata,
                    _STREAM_MODEL_RESPONSE_DIAGNOSTIC,
                    "stream_processing",
                    "Process provider stream",
                    input_data={"model": model, "operation": llmobs_operation},
                    parent_span_id=None,
                )
            # Both recorded while ``provider_stream_span`` is still open so they
            # land as its children, and both are backdated: neither boundary is
            # recognisable until the stream ends.
            #
            # The split matters because the two halves have different owners. A
            # real trace showed a model finish its visible answer in 127ms and
            # the stream stay open 7.1s longer. That was not us being slow — the
            # adapter was accumulating function-call argument deltas, which
            # yield no adapted chunk (see _ResponsesEventHeartbeat), so the model
            # was still working. Charging it to a drain would have blamed our
            # teardown for the provider's generation.
            if last_visible_content_at is not None:
                # Last raw provider activity, which on the Responses path keeps
                # ticking through argument accumulation and summary-less
                # reasoning; on the chat path adapted chunks are provider chunks,
                # so the last chunk is the last activity.
                if responses_event_heartbeat is not None:
                    last_activity_perf = responses_event_heartbeat.last_event_at
                else:
                    last_activity_perf = last_provider_chunk_perf or last_visible_content_perf
                last_activity_perf = max(last_activity_perf or 0.0, last_visible_content_perf or 0.0)
                last_activity_at = datetime.now(timezone.utc) - timedelta(
                    seconds=max(0.0, time.perf_counter() - last_activity_perf)
                )

                # The model still producing after the visible answer: tool-call
                # arguments, reasoning that carries no summary text.
                _finish_diagnostic_span(
                    _start_diagnostic_span(
                        response_metadata,
                        _STREAM_MODEL_RESPONSE_DIAGNOSTIC,
                        "post_answer_generation",
                        "Post-answer generation",
                        input_data={"model": model, "operation": llmobs_operation},
                        started_at=last_visible_content_at,
                        started_perf=last_visible_content_perf,
                        parent_span_id=provider_stream_span.get("span_id") if provider_stream_span else None,
                    ),
                    success=completed,
                    error=None if completed else stream_exception,
                    result={"provider_chunk_count": provider_chunk_count},
                )
                # Everything after the provider went quiet: its final chunk, the
                # post-loop flushes, and closing the iterator. This one is ours,
                # and it should be near zero.
                _finish_diagnostic_span(
                    _start_diagnostic_span(
                        response_metadata,
                        _STREAM_MODEL_RESPONSE_DIAGNOSTIC,
                        "stream_drain",
                        "Stream drain",
                        input_data={"model": model, "operation": llmobs_operation},
                        started_at=last_activity_at,
                        started_perf=last_activity_perf,
                        parent_span_id=provider_stream_span.get("span_id") if provider_stream_span else None,
                    ),
                    success=completed,
                    error=None if completed else stream_exception,
                    result={"provider_chunk_count": provider_chunk_count},
                )
            _finish_diagnostic_span(
                provider_stream_span,
                success=completed and cleanup_cancellation is None,
                error=stream_exception,
                result={
                    "provider_chunk_count": provider_chunk_count,
                    "emitted_chunk_count": emitted_chunk_count,
                },
            )

            try:
                accounting = await await_cancellation_safe(
                    self._record_stream_usage_accounting(
                        response_metadata=response_metadata,
                        last_chunk_usage=last_chunk_usage,
                        messages=messages,
                        collected_content=collected_content,
                        collected_reasoning=collected_reasoning,
                        tool_call_slots=tool_call_slots,
                        model=model,
                        observed_model=observed_model,
                        requested_model=requested_model,
                        context=context,
                        reasoning_fields=reasoning_fields,
                        requested_service_tier=service_tier,
                        provider_reported_service_tier=provider_reported_service_tier,
                        llmobs_operation=llmobs_operation,
                        tenant_id=tenant_id,
                        completed=completed,
                        provider_charge_final=provider_charge_final,
                        stream_error_type=stream_error_type,
                        stream_start=stream_start,
                        first_token_time=first_token_time,
                        usage_event_key=usage_event_key,
                        provider_dispatch_attempt=provider_dispatch_attempt,
                        charge_plan=charge_plan,
                        parent_span_id=stream_processing_span.get("span_id") if stream_processing_span else None,
                    )
                )
            except (Exception, asyncio.CancelledError) as accounting_error:
                _finish_diagnostic_span(
                    stream_processing_span,
                    success=False,
                    error=stream_exception or accounting_error,
                    result={"provider_chunk_count": provider_chunk_count},
                )
                stream_processing_span = None
                if isinstance(accounting_error, asyncio.CancelledError):
                    raise accounting_error
                if stream_exception is not None:
                    raise stream_exception from accounting_error
                raise

            observability_error: BaseException | None = None
            try:
                try:
                    if span is not None:
                        span.set_tag("llm.input_tokens", accounting.input_tokens)
                        span.set_tag("llm.output_tokens", accounting.output_tokens)
                        span.set_tag("llm.reasoning_tokens", int(accounting.reasoning_tokens or 0))
                        if accounting.total_cost is not None:
                            span.set_tag("llm.cost", accounting.total_cost)
                        if first_token_time is not None:
                            span.set_tag("llm.ttft_seconds", first_token_time - stream_start)
                    if span_cm is not None:
                        span_cm.__exit__(None, None, None)
                except (ConnectionError, TimeoutError, ValueError, RuntimeError):
                    pass

                self._finalize_stream_observability(
                    response_metadata=response_metadata,
                    completed=completed,
                    llmobs_span=llmobs_span,
                    llmobs_input_data=llmobs_input_data,
                    llmobs_model_provider=llmobs_model_provider,
                    llmobs_operation=llmobs_operation,
                    llmobs_reasoning_summary=llmobs_reasoning_summary,
                    collected_content=collected_content,
                    collected_reasoning=collected_reasoning,
                    tool_call_slots=tool_call_slots,
                    model=model,
                    stream=stream,
                    first_token_time=first_token_time,
                    stream_start=stream_start,
                    accounting=accounting,
                    reasoning_fields=reasoning_fields,
                    provider_chunk_count=provider_chunk_count,
                    emitted_chunk_count=emitted_chunk_count,
                    adapter_processing_seconds=adapter_processing_seconds,
                    stream_consumption_start=stream_iteration_start,
                )
            except asyncio.CancelledError as error:
                observability_error = error
                if stream_exception is not None:
                    raise stream_exception from error
                raise
            finally:
                _finish_diagnostic_span(
                    stream_processing_span,
                    success=completed and observability_error is None and cleanup_cancellation is None,
                    error=stream_exception or observability_error,
                    result={"provider_chunk_count": provider_chunk_count},
                )
            # An existing stream failure still owns its typed terminal outcome.
            if cleanup_cancellation is not None and stream_exception is cleanup_cancellation:
                raise cleanup_cancellation

        try:
            while True:
                chunk_timeout = LLM_STREAM_IDLE_TIMEOUT if seen_first_chunk else LLM_STREAM_FIRST_CHUNK_TIMEOUT
                try:
                    read = _await_stream_chunk(
                        stream_iter,
                        model=model,
                        timeout=chunk_timeout,
                        stage="inter_chunk" if seen_first_chunk else "first_chunk",
                        responses_event_heartbeat=responses_event_heartbeat,
                        provider_accepted=provider_accepted,
                    )
                    if preserve_terminal_billing:
                        # The accounting finalizer takes ownership of this read on
                        # cancellation; cancelling the shield must not close HTTP.
                        pending_read = asyncio.create_task(read)
                        read = asyncio.shield(pending_read)
                    chunk = await await_with_cancellation(
                        read,
                        cancellation_token=cancellation_token,
                        call_id=getattr(context, "call_id", "unknown"),
                    )
                    pending_read = None
                except StopAsyncIteration:
                    stream_exhausted = True
                    break
                provider_chunk_count += 1
                provider_chunk_started_at = datetime.now(timezone.utc)
                last_provider_chunk_perf = time.perf_counter()
                adapter_processing_started = time.perf_counter()
                if not seen_first_chunk:
                    _finish_diagnostic_span(
                        first_chunk_wait_span,
                        result={"chunk_received": True, "provider_chunk_count": provider_chunk_count},
                    )
                    first_chunk_wait_span = None
                    stream_processing_span = _start_diagnostic_span(
                        response_metadata,
                        _STREAM_MODEL_RESPONSE_DIAGNOSTIC,
                        "stream_processing",
                        "Process provider stream",
                        input_data={"model": model, "operation": llmobs_operation},
                        # This span continues through usage accounting and
                        # observability teardown after the provider envelope
                        # closes, so it is a sibling of that envelope.
                        parent_span_id=None,
                        started_at=provider_chunk_started_at,
                        started_perf=last_provider_chunk_perf,
                    )
                seen_first_chunk = True
                last_stream_chunk_for_protocol_gate = chunk

                _capture_billing_evidence(chunk)

                # Check cancellation on each chunk for responsive cancellation
                if (
                    context is not None
                    and hasattr(context, "cancellation_token")
                    and context.cancellation_token
                    and context.cancellation_token.is_set()
                ):
                    raise OperationCancelled(getattr(context, "call_id", "unknown"))

                if _chunk_has_model_payload(chunk) and first_token_time is None:
                    first_token_time = time.perf_counter()
                    ttft = first_token_time - stream_start
                    logger.info(f"TTFT for model '{model}': {ttft:.3f}s")
                if _chunk_has_visible_content(chunk):
                    last_visible_content_perf = time.perf_counter()
                    last_visible_content_at = datetime.now(timezone.utc)

                usage = usage_field(chunk, "usage")

                suppress_withheld_content_chunk = False
                if chunk and hasattr(chunk, "choices") and chunk.choices:
                    choice = chunk.choices[0]
                    delta = getattr(choice, "delta", None)
                    tool_calls = None
                    if delta is not None:
                        content = getattr(delta, "content", None)
                        reasoning = getattr(delta, "reasoning_content", None)
                        tool_calls = getattr(delta, "tool_calls", None)
                        if isinstance(content, str) and content:
                            original_content = content
                            split_content = thinking_tag_splitter.push(content)
                            content = split_content.public_text
                            split_changed_public_text = content != original_content
                            if split_changed_public_text:
                                delta.content = content or None
                            if split_changed_public_text and not logged_thinking_tag_split:
                                logger.info(
                                    "Split Bedrock thinking tags out of streaming public assistant text",
                                    event="llm.bedrock.thinking_tags_split",
                                    data={"model": model, "operation": llmobs_operation},
                                )
                                logged_thinking_tag_split = True
                            if split_content.reasoning_text:
                                reasoning = (
                                    f"{reasoning}{split_content.reasoning_text}"
                                    if isinstance(reasoning, str)
                                    else split_content.reasoning_text
                                )
                                delta.reasoning_content = reasoning
                            if split_changed_public_text and not collected_content:
                                strip_next_public_text_after_thinking = True
                            if content and strip_next_public_text_after_thinking and not collected_content:
                                content = content.lstrip()
                                if content:
                                    strip_next_public_text_after_thinking = False
                            if content:
                                released_content = public_text_gate.push(content, event=chunk)
                                if released_content != content:
                                    delta.content = released_content or None
                                    suppress_withheld_content_chunk = not released_content
                                else:
                                    delta.content = content
                            else:
                                # The whole chunk was consumed (reasoning span,
                                # buffered partial tag, or stripped separator) —
                                # nothing public to emit. The reasoning/tool_calls
                                # checks below clear the flag when the delta still
                                # carries those fields.
                                delta.content = None
                                released_content = ""
                                suppress_withheld_content_chunk = True
                            if released_content:
                                collected_content.append(released_content)
                        if isinstance(reasoning, str) and reasoning:
                            suppress_withheld_content_chunk = False
                            collected_reasoning.append(reasoning)
                        if isinstance(tool_calls, list) and tool_calls:
                            suppress_withheld_content_chunk = False
                            for tc_delta in tool_calls:
                                # Key by index first: chat-completion argument
                                # continuations omit the id but keep a stable
                                # index, so interleaved multi-tool streams must
                                # not append fragments to the wrong call.
                                tc_index = getattr(tc_delta, "index", None)
                                tc_id = getattr(tc_delta, "id", None)
                                if tc_index is not None:
                                    key = tc_index
                                elif tc_id:
                                    key = tc_id
                                elif len(tool_call_slots) == 1:
                                    # Some providers omit both id and index on continuation deltas.
                                    # With exactly one open call, attach the fragment there.
                                    key = next(iter(tool_call_slots))
                                else:
                                    continue
                                slot = tool_call_slots.get(key)
                                if slot is None:
                                    slot = {
                                        "id": tc_id or "",
                                        "type": "function",
                                        "function": {"name": "", "arguments": ""},
                                        "_argument_parts": [],
                                    }
                                    tool_call_slots[key] = slot
                                elif tc_id:
                                    slot["id"] = tc_id
                                tc_fn = getattr(tc_delta, "function", None)
                                if tc_fn is not None:
                                    fn_name = getattr(tc_fn, "name", None)
                                    if fn_name:
                                        # The name arrives whole; some bridges resend it on
                                        # every delta, so assign (don't accumulate) to avoid
                                        # ``search_web`` -> ``search_websearch_web``. Arguments
                                        # below legitimately stream as fragments.
                                        slot["function"]["name"] = fn_name
                                    fn_args = getattr(tc_fn, "arguments", None)
                                    if fn_args:
                                        slot["_argument_parts"].append(fn_args)

                    if public_text_gate.has_pending and (
                        getattr(choice, "finish_reason", None) is not None
                        or (isinstance(tool_calls, list) and tool_calls)
                    ):
                        flushed_content = public_text_gate.flush()
                        if flushed_content:
                            existing_content = getattr(delta, "content", None) if delta is not None else None
                            if delta is not None:
                                delta.content = f"{existing_content or ''}{flushed_content}"
                            else:
                                chunk.choices[0].delta = SimpleNamespace(
                                    content=flushed_content,
                                    tool_calls=None,
                                    reasoning_content=None,
                                )
                            collected_content.append(flushed_content)
                            suppress_withheld_content_chunk = False

                if (
                    public_text_gate.has_pending
                    and usage
                    and not (chunk and hasattr(chunk, "choices") and chunk.choices)
                ):
                    flushed_content = public_text_gate.flush()
                    if flushed_content:
                        collected_content.append(flushed_content)
                        _record_adapter_processing(adapter_processing_started)
                        emitted_chunk_count += 1
                        yield self._make_stream_chunk(content=flushed_content)
                        adapter_processing_started = time.perf_counter()

                if suppress_withheld_content_chunk and not usage:
                    _record_adapter_processing(adapter_processing_started)
                    continue

                _record_adapter_processing(adapter_processing_started)
                emitted_chunk_count += 1
                yield chunk

            flushed_content = public_text_gate.flush()
            if flushed_content:
                collected_content.append(flushed_content)
                emitted_chunk_count += 1
                yield self._make_stream_chunk(content=flushed_content)

            if thinking_tag_splitter.inside_thinking:
                # Everything after the unmatched <thinking> already streamed out
                # as reasoning deltas, so the visible answer ends where the tag
                # opened — surface that instead of failing silently.
                logger.warning(
                    "Bedrock thinking tag never closed before stream end; remainder streamed as reasoning",
                    event="llm.bedrock.thinking_tag_unclosed",
                    data={"model": model, "operation": llmobs_operation},
                )
            trailing_split = thinking_tag_splitter.flush()
            if trailing_split.public_text:
                released_content = public_text_gate.push(
                    trailing_split.public_text,
                    event=last_stream_chunk_for_protocol_gate,
                )
                flushed_content = f"{released_content}{public_text_gate.flush()}"
                if flushed_content:
                    collected_content.append(flushed_content)
                    emitted_chunk_count += 1
                    yield self._make_stream_chunk(content=flushed_content)
            if trailing_split.reasoning_text:
                collected_reasoning.append(trailing_split.reasoning_text)
                emitted_chunk_count += 1
                yield self._make_stream_chunk(reasoning_content=trailing_split.reasoning_text)

            completed = True
        except (OperationCancelled, asyncio.CancelledError) as exc:
            stream_error_type = type(exc).__name__
            stream_exception = exc
            raise
        except StreamIdleTimeout as exc:
            # Preserve the typed timeout (don't mask it as a generic
            # RuntimeError) so callers can tell a provider stall apart from
            # other stream failures. Cleanup still runs in ``finally``.
            stream_error_type = type(exc).__name__
            stream_exception = exc
            logger.error(f"Streaming stalled for model '{model}': {_redact_provider_diagnostic(exc)}")
            raise
        except Exception as stream_error:
            stream_error_type = type(stream_error).__name__
            stream_exception = stream_error
            logger.error(f"Streaming failed for model '{model}': {_redact_provider_diagnostic(stream_error)}")
            raise
        finally:
            if preserve_terminal_billing:
                # Only provider receipts, accounting and observability continue.
                # No chunks can reach the agent after this ownership transfer.
                finalization = fire_and_forget(finalize_stream(), description=f"LLM billing: {model}")
                cancelled = isinstance(stream_exception, (OperationCancelled, asyncio.CancelledError)) or (
                    cancellation_token is not None and cancellation_token.is_set()
                )
                if cancelled and completed and stream_exception is None:
                    raise OperationCancelled(getattr(context, "call_id", "unknown"))
                if not cancelled:
                    # Stop can also arrive after provider exhaustion, while final
                    # usage is being recorded. Keep that write off the Stop path.
                    await await_with_cancellation(
                        asyncio.shield(finalization),
                        cancellation_token=cancellation_token,
                        call_id=getattr(context, "call_id", "unknown"),
                    )
            else:
                await finalize_stream()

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
        effective_request_timeout = _resolve_request_timeout(self.request_timeout, request_timeout)

        if not target_model:
            raise ValueError("Model must be specified")

        if tenant_id is None:
            tenant_id = get_tenant_id()
        require_provider_execution_accounting(enabled=True, tenant_id=tenant_id)
        if response_metadata is None:
            response_metadata = {}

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

        chat_adapter = chat_adapter_for_model(target_model)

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
        request_start = time.perf_counter()

        sent_reasoning_effort = _sent_reasoning_effort(litellm_params)
        native_thinking = litellm_params.get("thinking") or {}
        if native_thinking.get("type") == "disabled":
            sent_reasoning_effort = "none"
        elif native_thinking.get("type") == "adaptive":
            sent_reasoning_effort = litellm_params.get("output_config", {}).get("effort")
        elif native_thinking.get("type") == "enabled" and reasoning_config.mode != "budget":
            sent_reasoning_effort = reasoning_decision.effective_effort
        sent_reasoning = litellm_params.get("reasoning")
        reasoning_fields = _reasoning_intent_fields(reasoning_config, sent_reasoning_effort)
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
            snapshot_provider_request = await asyncio.to_thread(provider_request_snapshot, request)
            with _diagnostic_span(
                response_metadata,
                _PREPARE_MODEL_STREAM_DIAGNOSTIC,
                "record_llm_request_snapshot",
                "Record LLM request snapshot",
            ):
                await record_llm_request_snapshot(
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
                        "provider_request": snapshot_provider_request,
                        "provider_request_representation": representation,
                        "provider_transport": type(chat_adapter).__name__,
                    },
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
                check_current_root_turn()  # Capture may await persistence long enough to lose the writer lease.

            request = ChatRequest(
                model=target_model,
                parameters=parameters,
                client=client,
                before_send=capture_native_request if chat_adapter.native_wire else None,
            )
            attempt = await arm_provider_dispatch_accounting(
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
            return start_llm_span(
                name="llm",
                ml_app=resolve_ml_app(use_service_fallback=False),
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
            _llm_span_cm = start_span("llm.completion", resource=target_model, tags=_llm_span_tags)
            _llm_span = _llm_span_cm.__enter__()
            try:
                await admit_llm_request(
                    tenant_id,
                    response_metadata=response_metadata,
                )
                with annotation_context(prompt=_cc_llmobs_prompt):
                    _cc_llmobs_span_handle = start_request_observation()

                    async def _open_chat_stream() -> Any:
                        nonlocal provider_attempt_number, provider_failure_recorded
                        provider_attempt_number += 1
                        provider_event_key = (
                            usage_event_key
                            if provider_attempt_number == 1
                            else f"{usage_event_key}:retry:{provider_attempt_number}"
                        )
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
                                    check_current_root_turn()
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
                                    await await_cancellation_safe(
                                        record_provider_attempt_failure(
                                            tenant_id=tenant_id,
                                            context=context,
                                            model=target_model,
                                            usage_event_key=provider_event_key,
                                            duration_ms=int((time.perf_counter() - request_start) * 1000),
                                            error_type=type(exc).__name__,
                                            operation="chat_completion",
                                            stream=True,
                                            reasoning_effort=sent_reasoning_effort,
                                            provider_started=provider_started,
                                            no_spend_proven=provider_rejection_proves_no_spend(exc),
                                            provider_dispatch_attempt=provider_dispatch_attempt,
                                        )
                                    )
                                    raise

                            request_duration = time.perf_counter() - request_start
                            # This is provider stream-open latency, not TTFT; keep it out of llm.ttft_seconds.
                            _llm_span.set_tag("llm.stream_open_seconds", request_duration)
                            _emit_llm_histograms_async(
                                model=target_model,
                                histograms={"llm.stream_open_seconds": request_duration},
                                counters={"llm.calls": 1},
                            )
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
                                try:
                                    provider_failure_recorded = True
                                    if provider_dispatch_attempt is not None:
                                        async for _chunk in metrics_stream:
                                            pass
                                        return
                                    await await_cancellation_safe(
                                        record_provider_attempt_failure(
                                            tenant_id=tenant_id,
                                            context=context,
                                            model=target_model,
                                            usage_event_key=provider_event_key,
                                            duration_ms=int((time.perf_counter() - request_start) * 1000),
                                            error_type="StreamNotConsumed",
                                            operation="chat_completion",
                                            stream=True,
                                            reasoning_effort=sent_reasoning_effort,
                                            provider_started=True,
                                            no_spend_proven=False,
                                            provider_dispatch_attempt=provider_dispatch_attempt,
                                        )
                                    )
                                finally:
                                    if provider_dispatch_attempt is None:
                                        await _close_async_resource(slot_stream)
                                    with contextlib.suppress(Exception):
                                        _llm_span_cm.__exit__(None, None, None)
                                    if _cc_llmobs_span_handle is not None:
                                        finish_llm_span(_cc_llmobs_span_handle)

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
                    finish_llm_span(_cc_llmobs_span_handle, exc_info=redacted_exc_info)
                raise
            except (asyncio.CancelledError, Exception) as e:
                redacted_exc_info = _redacted_provider_exc_info(e)
                with contextlib.suppress(Exception):
                    _llm_span_cm.__exit__(*redacted_exc_info)
                if _cc_llmobs_span_handle is not None:
                    finish_llm_span(_cc_llmobs_span_handle, exc_info=redacted_exc_info)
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
                        duration_ms=int((time.perf_counter() - request_start) * 1000),
                        success=False,
                        error_type=type(e).__name__,
                        metadata={
                            "operation": "chat_completion",
                            "stream": True,
                            "reasoning_effort": _sent_reasoning_effort(litellm_params),
                        },
                    )
                logger.error(
                    f"LiteLLM {operation_type} failed with model '{target_model}': {_redact_provider_diagnostic(e)}"
                )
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
                    with annotation_context(prompt=_cc_llmobs_prompt):
                        _cc_llmobs_span_handle = start_request_observation()
                        async with self._provider_capacity.slot(tenant_id):
                            chat_request, provider_dispatch_attempt = await prepare_chat_attempt(usage_event_key)
                            check_current_root_turn()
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

                    request_end = time.perf_counter()
                    request_duration = request_end - request_start

                    usage_committed = True
                    tokens, breakdown, cost_model, _ = await await_cancellation_safe(
                        record_raw_chat_completion_usage(
                            tenant_id=tenant_id,
                            context=context,
                            model=target_model,
                            response=result,
                            duration_ms=int(request_duration * 1000),
                            usage_event_key=usage_event_key,
                            provider_dispatch_attempt=provider_dispatch_attempt,
                            charge_plan=provider_charge_plan,
                            operation="chat_completion",
                            requested_model_name=model,
                            resolved_model_name=target_model,
                            requested_service_tier=effective_service_tier,
                            metadata=reasoning_fields,
                        )
                    )
                    input_tokens, output_tokens = tokens.input_tokens, tokens.output_tokens
                    cache_read_tokens, cache_creation_tokens = tokens.cache_read_tokens, tokens.cache_creation_tokens
                    reasoning_tokens = tokens.reasoning_tokens
                    total_tokens = input_tokens + output_tokens
                    input_cost_val = sum_costs(
                        breakdown["input_cost_usd"], breakdown["cached_cost_usd"], breakdown["cache_write_cost_usd"]
                    )
                    usage_input_cost = breakdown["input_cost_usd"]
                    output_cost_val = breakdown["output_cost_usd"]
                    cached_cost = breakdown["cached_cost_usd"]
                    cache_write_cost = breakdown["cache_write_cost_usd"]
                    cost = breakdown["total_cost_usd"]
                    pricing_basis = breakdown["pricing_basis"]
                    _LAST_EXECUTION_COST_USD.set(_decimal_cost(cost))

                    metrics_context = llm_metrics_context(context)
                    if metrics_context is not None:
                        self._record_context_metrics(
                            metrics_context,
                            model=target_model,
                            requested_model=model,
                            resolved_model=target_model,
                            served_model=cost_model,
                            input_tokens=input_tokens,
                            output_tokens=output_tokens,
                            total_tokens=total_tokens,
                            cost=cost,
                            reasoning_effort=_sent_reasoning_effort(litellm_params),
                            label="non-stream",
                            cache_read_tokens=cache_read_tokens,
                            cache_creation_tokens=cache_creation_tokens,
                            input_cost_usd=_decimal_cost(usage_input_cost),
                            output_cost_usd=_decimal_cost(output_cost_val or 0),
                            cached_cost_usd=_decimal_cost(cached_cost),
                            cache_write_cost_usd=_decimal_cost(cache_write_cost),
                            total_cost_usd=_decimal_cost(cost),
                            pricing_basis=pricing_basis,
                        )

                    # Annotate and close the LLMObs span unconditionally — this must
                    # run regardless of whether ``context`` is present to avoid leaking
                    # an open Datadog span when callers pass context=None.
                    if _cc_llmobs_span_handle is not None:
                        try:
                            annotate_llmobs_span(
                                span=_cc_llmobs_span_handle.span,
                                output_data=build_output_data(
                                    content=message.content,
                                    reasoning_summary=message.reasoning_content,
                                    tool_calls=[_serialize_tool_call(call) for call in message.tool_calls]
                                    if message.tool_calls
                                    else None,
                                ),
                                metrics=build_metrics(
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
                            finish_llm_span(_cc_llmobs_span_handle)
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
                        finish_llm_span(_cc_llmobs_span_handle, exc_info=redacted_exc_info)
                    raise
                except (asyncio.CancelledError, Exception) as e:
                    redacted_exc_info = _redacted_provider_exc_info(e)
                    if _cc_llmobs_span_handle is not None:
                        finish_llm_span(_cc_llmobs_span_handle, exc_info=redacted_exc_info)
                    if not usage_committed and result is not None and provider_charge_plan is not None:
                        await await_cancellation_safe(
                            record_raw_chat_completion_usage(
                                tenant_id=tenant_id,
                                context=context,
                                model=target_model,
                                response=result,
                                duration_ms=int((time.perf_counter() - request_start) * 1000),
                                usage_event_key=usage_event_key,
                                provider_dispatch_attempt=provider_dispatch_attempt,
                                charge_plan=provider_charge_plan,
                                success=False,
                                error_type=type(e).__name__,
                                original_error=e,
                                metadata=reasoning_fields,
                                requested_model_name=model,
                                resolved_model_name=target_model,
                                requested_service_tier=effective_service_tier,
                            )
                        )
                        usage_committed = True
                    if not usage_committed:
                        await await_cancellation_safe(
                            record_provider_attempt_failure(
                                tenant_id=tenant_id,
                                context=context,
                                model=target_model,
                                usage_event_key=usage_event_key,
                                duration_ms=int((time.perf_counter() - request_start) * 1000),
                                error_type=type(e).__name__,
                                operation="chat_completion",
                                stream=False,
                                reasoning_effort=_sent_reasoning_effort(litellm_params),
                                provider_started=provider_started,
                                no_spend_proven=provider_rejection_proves_no_spend(e),
                                provider_dispatch_attempt=provider_dispatch_attempt,
                            )
                        )
                    logger.error(
                        f"LiteLLM {operation_type} failed with model '{target_model}': {_redact_provider_diagnostic(e)}"
                    )
                    raise

    def _record_context_metrics(
        self,
        context: Any,
        *,
        model: str,
        requested_model: str | None = None,
        resolved_model: str | None = None,
        served_model: str | None = None,
        input_tokens: int,
        output_tokens: int,
        total_tokens: int,
        cost: CostAmount,
        reasoning_effort: str | None,
        label: str,
        cache_read_tokens: int,
        cache_creation_tokens: int,
        input_cost_usd: CostAmount = Decimal(0),
        output_cost_usd: CostAmount = Decimal(0),
        cached_cost_usd: CostAmount = Decimal(0),
        cache_write_cost_usd: CostAmount = Decimal(0),
        total_cost_usd: CostAmount | None = None,
        pricing_basis: Mapping[str, Any] | None = None,
    ) -> None:
        context_window = get_model_context_window(model)
        context_usage_pct = (total_tokens / context_window * 100.0) if context_window and total_tokens else None
        exact_cost = _decimal_cost(cost)
        context.add_llm_metrics(input_tokens, output_tokens, exact_cost, model, context_window, context_usage_pct)
        self._record_primary_metrics(
            context,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            total_tokens=total_tokens,
            model=model,
            requested_model=requested_model,
            resolved_model=resolved_model,
            served_model=served_model,
            context_window_size=context_window,
            context_usage_percentage=context_usage_pct,
            reasoning_effort=reasoning_effort,
            label=label,
            cache_read_tokens=cache_read_tokens,
            cache_creation_tokens=cache_creation_tokens,
            input_cost_usd=_decimal_cost(input_cost_usd),
            output_cost_usd=_decimal_cost(output_cost_usd),
            cached_cost_usd=_decimal_cost(cached_cost_usd),
            cache_write_cost_usd=_decimal_cost(cache_write_cost_usd),
            total_cost_usd=_decimal_cost(total_cost_usd) if total_cost_usd is not None else exact_cost,
            pricing_basis=pricing_basis,
        )

    def _record_primary_metrics(
        self,
        context: Any,
        *,
        input_tokens: int,
        output_tokens: int,
        total_tokens: int,
        model: str,
        requested_model: str | None = None,
        resolved_model: str | None = None,
        served_model: str | None = None,
        context_window_size: int | None,
        context_usage_percentage: float | None,
        reasoning_effort: str | None,
        label: str,
        cache_read_tokens: int = 0,
        cache_creation_tokens: int = 0,
        input_cost_usd: Decimal = Decimal(0),
        output_cost_usd: Decimal = Decimal(0),
        cached_cost_usd: Decimal = Decimal(0),
        cache_write_cost_usd: Decimal = Decimal(0),
        total_cost_usd: Decimal = Decimal(0),
        pricing_basis: Mapping[str, Any] | None = None,
    ) -> None:
        """Record primary token/context metrics on *context* for frontend and persistence.

        ``cache_read_tokens`` / ``cache_creation_tokens`` are the provider-
        reported prompt cache counters (Anthropic: flat ``cache_read_input_tokens``
        / ``cache_creation_input_tokens``; OpenAI: nested ``cached_tokens``).
        Zero-valued calls still emit — a call that reads 0 cached tokens is
        a cache miss and worth graphing. Default to 0 so callers that do not
        know their provider's usage shape can skip passing them.
        """
        if context_window_size is None or context_usage_percentage is None:
            logger.warning(
                f"Missing context window info for model {model!r} in {label} completion - metrics will be partial"
            )
        context.add_custom_metric("primary_input_tokens", input_tokens)
        context.add_custom_metric("primary_output_tokens", output_tokens)
        context.add_custom_metric("primary_total_tokens", total_tokens)
        effective_served_model = served_model or model
        context.add_custom_metric("primary_model", effective_served_model)
        context.add_custom_metric("primary_requested_model", requested_model or model)
        context.add_custom_metric("primary_resolved_model", resolved_model or model)
        context.add_custom_metric("primary_served_model", effective_served_model)
        provider = get_model_provider(
            get_canonical_model_id(effective_served_model) or effective_served_model,
            default=None,
        )
        if provider:
            context.add_custom_metric("primary_provider", provider)
        context.add_custom_metric("primary_context_window_size", context_window_size or 0)
        context.add_custom_metric("primary_context_usage_percentage", context_usage_percentage or 0.0)
        context.add_custom_metric("primary_cache_read_tokens", cache_read_tokens)
        context.add_custom_metric("primary_cache_creation_tokens", cache_creation_tokens)
        context.add_custom_metric("primary_input_cost_usd", format(input_cost_usd, "f"))
        context.add_custom_metric("primary_output_cost_usd", format(output_cost_usd, "f"))
        context.add_custom_metric("primary_cached_cost_usd", format(cached_cost_usd, "f"))
        context.add_custom_metric("primary_cache_write_cost_usd", format(cache_write_cost_usd, "f"))
        context.add_custom_metric("primary_total_cost_usd", format(total_cost_usd, "f"))
        if pricing_basis:
            context.add_custom_metric("primary_pricing_basis", dict(pricing_basis))
        if reasoning_effort is not None:
            context.add_custom_metric("primary_reasoning_effort", reasoning_effort)

    # ========================================================================
    # RESPONSES API
    # ========================================================================

    @staticmethod
    def _uses_responses_transport(model: str) -> bool:
        """Whether the catalog routes ``model``'s agent turns through the Responses API.

        A model the catalog does not describe (a tenant's own BYO route) uses
        Chat Completions, the transport every LiteLLM provider adapter serves.
        """
        spec = get_model_spec(model)
        return spec is not None and spec.transport == "responses"

    @staticmethod
    def _make_stream_chunk(
        content=None,
        tool_calls=None,
        reasoning_content=None,
        finish_reason=None,
        **extra_delta_fields,
    ):
        """Build a chat-completion-compatible streaming chunk."""
        delta = SimpleNamespace(
            content=content,
            tool_calls=tool_calls,
            reasoning_content=reasoning_content,
            **extra_delta_fields,
        )
        return SimpleNamespace(choices=[SimpleNamespace(delta=delta, finish_reason=finish_reason)])

    @staticmethod
    def _encrypted_reasoning_items(output_items: list) -> list[dict[str, Any]]:
        """Extract replayable encrypted reasoning items from response output.

        Only present when the request included ``reasoning.encrypted_content``
        or the model returns it unasked (xAI ``grok-4.7``). Each entry records ``next_call_id`` — the ``call_id`` of the
        first function_call item following the reasoning item in the output —
        so the replay path can restore the original adjacency. The Responses
        API rejects a replayed reasoning item that is not immediately followed
        by its original next item ("provided without its required following
        item"); ``next_call_id=None`` means the next item was the assistant
        message.
        """
        captured: list[dict[str, Any]] = []
        for index, item in enumerate(output_items):
            if getattr(item, "type", "") != "reasoning":
                continue
            item_id = getattr(item, "id", None)
            encrypted_content = getattr(item, "encrypted_content", None)
            if not isinstance(item_id, str) or not item_id or not isinstance(encrypted_content, str):
                continue
            next_call_id: str | None = None
            for following in output_items[index + 1 :]:
                following_type = getattr(following, "type", "")
                if following_type == "reasoning":
                    continue
                if following_type == _RESPONSES_FUNCTION_ITEM_TYPE:
                    raw_call_id = getattr(following, "call_id", None)
                    next_call_id = raw_call_id if isinstance(raw_call_id, str) and raw_call_id else None
                break
            summary: list[dict[str, Any]] = []
            for summary_part in getattr(item, "summary", None) or []:
                text = getattr(summary_part, "text", None)
                if isinstance(summary_part, dict):
                    text = summary_part.get("text")
                if isinstance(text, str):
                    summary.append({"type": "summary_text", "text": text})
            captured.append(
                {
                    "id": item_id,
                    "encrypted_content": encrypted_content,
                    "summary": summary,
                    "next_call_id": next_call_id,
                }
            )
        return captured

    def _capture_responses_terminal_metadata(
        self,
        response: Any,
        response_metadata: ResponseMetadata,
        *,
        model: str,
    ) -> None:
        response_metadata["response_id"] = usage_field(response, "id")
        response_metadata.setdefault("_provider_response_metadata", {}).update(response_identity_metadata(response))
        generation_id = openrouter_generation_id(response)
        if generation_id is not None:
            response_metadata["_provider_generation_id"] = generation_id
        request_id = openrouter_request_id(response)
        if request_id is not None:
            response_metadata["_provider_request_id"] = request_id
        service_tier = response_service_tier(response, None)
        if service_tier is not None:
            response_metadata["service_tier"] = service_tier
        raw_output = usage_field(response, "output")
        output = [] if raw_output is None else raw_output
        if not isinstance(output, list):
            raise LLMProtocolError("Responses API output must be a list")
        output_types = [usage_field(item, "type") for item in output]
        response_metadata["_responses_terminal"] = {
            "output_item_count": len(output_types),
            "message_item_count": sum(1 for item_type in output_types if item_type == _RESPONSES_TEXT_ITEM_TYPE),
            "function_call_item_count": sum(
                1 for item_type in output_types if item_type == _RESPONSES_FUNCTION_ITEM_TYPE
            ),
            "reasoning_item_count": sum(1 for item_type in output_types if item_type == "reasoning"),
        }
        self._extract_reasoning_from_output(output, response_metadata)
        reasoning_items = self._encrypted_reasoning_items(output)
        usage = usage_field(response, "usage")
        if reasoning_items:
            if not usage:
                raise LLMProtocolError("Responses API returned encrypted reasoning without usage")
            # A replayed item is billed at the reasoning tokens that produced
            # it, not at its ciphertext length; the context counter prices it so.
            response_metadata["reasoning_items"] = {
                "items": reasoning_items,
                "reasoning_tokens": extract_reasoning_tokens(usage),
            }
        # Surface provider-reported usage so _wrap_stream_with_metrics can use
        # it instead of manually counting tokens. Cache counters come from the
        # same payload: Anthropic exposes flat cache_{read,creation}_input_tokens
        # fields, and OpenAI nests cached_tokens under a details sub-object. See
        # extract_cache_tokens for the normalised reader.
        usage = usage_field(response, "usage")
        if usage:
            receipt = provider_cost_receipt_or_none(
                requested_model_name=model,
                result=response,
                usage=usage,
            )
            if receipt is not None:
                response_metadata["_provider_cost_receipt"] = receipt
            provider_usage = redacted_provider_usage(usage)
            cache_usage = extract_cache_tokens(usage)
            cache_read = cache_usage.cache_read_tokens
            cache_create = cache_usage.cache_creation_tokens
            input_tokens = usage_int(usage, "input_tokens", "prompt_tokens")
            output_tokens = usage_int(usage, "output_tokens", "completion_tokens")
            response_metadata["_usage"] = {  # type: ignore[misc]
                "input_tokens": input_tokens,
                "output_tokens": output_tokens,
                "cache_read_tokens": cache_read,
                "cache_creation_tokens": cache_create,
                "cache_write_5m_tokens": cache_usage.cache_write_5m_tokens,
                "cache_write_1h_tokens": cache_usage.cache_write_1h_tokens,
                "cache_write_ttl_breakdown_present": cache_usage.ttl_breakdown_present,
                "reasoning_tokens": extract_reasoning_tokens(usage),
                "service_tier": service_tier,
            }
            if provider_usage is not None:
                response_metadata["_usage"]["provider_usage"] = provider_usage  # type: ignore[index]

    async def _adapt_responses_stream(
        self,
        stream,
        response_metadata: ResponseMetadata,
        *,
        expected_tool_names: set[str] | None = None,
        model: str = "unknown",
        responses_event_heartbeat: _ResponsesEventHeartbeat | None = None,
        allow_pre_output_eof_retry: bool = False,
    ):
        """
        Normalize Responses API streaming events to chat-completion-compatible chunks.

        Handles the supported native Responses providers (OpenAI and xAI).
        Other model families route through the chat adapter before this boundary.

        Populates *response_metadata* with response_id and reasoning_summary
        as the stream is consumed. Marks *responses_event_heartbeat* on every raw event —
        including ones that yield no adapted chunk — so the idle-timeout
        logic in ``_await_stream_chunk`` measures Responses-event heartbeat rather
        than adapter output.
        """
        tool_calls_by_index: dict[int, ResponsesFunctionItem] = {}
        output_item_types_by_index: dict[int, str] = {}
        enabled_tool_names = expected_tool_names or set()
        public_text_gate = _PublicTextProtocolGate(
            enabled_tool_names=enabled_tool_names,
            model=model,
            operation="responses_api",
        )
        saw_terminal_event = False
        terminal_event_type: str | None = None
        public_text_chunk_count = 0
        reasoning_chunk_count = 0
        raw_event_count = 0
        last_event_type: str | None = None
        observed_response_id: str | None = None
        observed_response_status: str | None = None
        # Includes downstream backpressure; provider opening has its own span.
        stream_started_at = time.perf_counter()

        def _record_terminal_trace() -> None:
            terminal_shape = response_metadata.get("_responses_terminal") or {}
            terminal_reasoning_items = int(terminal_shape.get("reasoning_item_count") or 0)
            terminal_message_items = int(terminal_shape.get("message_item_count") or 0)
            terminal_function_items = int(terminal_shape.get("function_call_item_count") or 0)
            visible_output_empty = public_text_chunk_count == 0 and not tool_calls_by_index
            reasoning_only_output = visible_output_empty and (
                reasoning_chunk_count > 0
                or bool(response_metadata.get("reasoning_summary"))
                or terminal_reasoning_items > 0
            )
            _set_diagnostic_fields(
                response_metadata,
                _STREAM_MODEL_RESPONSE_DIAGNOSTIC,
                responses_terminal_event=terminal_event_type,
                responses_event_count=raw_event_count,
                responses_last_event_type=redact_text(last_event_type, max_chars=128) if last_event_type else None,
                responses_observed_response_id=observed_response_id,
                responses_observed_status=observed_response_status,
                responses_adapter_elapsed_ms=round((time.perf_counter() - stream_started_at) * 1000, 1),
                responses_visible_output_empty=visible_output_empty,
                responses_reasoning_only_output=reasoning_only_output,
                responses_public_text_chunk_count=public_text_chunk_count,
                responses_reasoning_chunk_count=reasoning_chunk_count,
                responses_tool_call_count=len(tool_calls_by_index),
                responses_terminal_message_item_count=terminal_message_items,
                responses_terminal_function_item_count=terminal_function_items,
                responses_terminal_reasoning_item_count=terminal_reasoning_items,
            )

        from framework.llm.providers.litellm_transport import responses_events

        async for event in responses_events(stream):
            raw_event_count += 1
            et = _event_type_value(event)
            last_event_type = et
            response = usage_field(event, "response")
            if response is not None:
                response_id = usage_field(response, "id")
                if isinstance(response_id, str):
                    observed_response_id = redact_text(response_id, max_chars=512)
                response_status = usage_field(response, "status")
                if isinstance(response_status, str):
                    observed_response_status = redact_text(response_status, max_chars=128)
                response_metadata.setdefault("_provider_response_metadata", {}).update(
                    response_identity_metadata(response)
                )
            if responses_event_heartbeat is not None:
                responses_event_heartbeat.mark_event_seen(et)

            # --- Text deltas ---
            if et == _RESPONSES_OUTPUT_TEXT_DELTA:
                # Emit provider text verbatim. Multiple content parts within
                # one message are contiguous prose — the Responses API does
                # not delimit them, and any fabricated separator here is read
                # downstream as literal model output, corrupting the persisted
                # content buffer and artifact/JSON parsing in Agent.chat().
                idx = _responses_output_index(event)
                output_item_type = output_item_types_by_index.get(idx)
                if output_item_type is not None and output_item_type != _RESPONSES_TEXT_ITEM_TYPE:
                    raise LLMProtocolError(
                        "Responses stream emitted public text delta for non-message output item "
                        f"(event_type={et!r}, output_index={idx}, item_type={output_item_type!r}, "
                        f"event={_event_diagnostic(event)})"
                    )
                delta = _responses_string_attr(event, "delta", "text delta")
                released_delta = public_text_gate.push(delta, event=event)
                if released_delta:
                    public_text_chunk_count += 1
                    yield self._make_stream_chunk(content=released_delta)

            # --- Reasoning summary deltas ---
            elif et in _RESPONSES_REASONING_DELTA_TYPES:
                delta = _responses_string_attr(event, "delta", "reasoning delta")
                reasoning_chunk_count += 1
                yield self._make_stream_chunk(
                    reasoning_content=delta,
                    reasoning_summary_index=getattr(event, "summary_index", None),
                    reasoning_item_id=getattr(event, "item_id", None),
                )

            elif et == _RESPONSES_REFUSAL_DELTA:
                delta = _responses_string_attr(event, "delta", "refusal delta")
                released_delta = public_text_gate.push(delta, event=event)
                if released_delta:
                    public_text_chunk_count += 1
                    yield self._make_stream_chunk(content=released_delta)

            # --- Function-call argument deltas ---
            elif et == _RESPONSES_FUNCTION_CALL_ARGUMENTS_DELTA:
                idx = _responses_output_index(event)
                output_item_type = output_item_types_by_index.get(idx)
                if output_item_type is not None and output_item_type != _RESPONSES_FUNCTION_ITEM_TYPE:
                    raise LLMProtocolError(
                        "Responses stream emitted function-call arguments for non-function output item "
                        f"(event_type={et!r}, output_index={idx}, item_type={output_item_type!r}, "
                        f"event={_event_diagnostic(event)})"
                    )
                delta = _responses_string_attr(event, "delta", "function-call argument delta")
                if idx not in tool_calls_by_index:
                    tool_calls_by_index[idx] = ResponsesFunctionItem(idx)
                tool_calls_by_index[idx].bind_item(usage_field(event, "item_id"))
                if tool_delta := tool_calls_by_index[idx].append(delta):
                    yield self._make_stream_chunk(tool_calls=[tool_delta])

            # --- New output item (capture tool call name + call_id) ---
            elif et == _RESPONSES_OUTPUT_ITEM_ADDED:
                item_dict = _responses_item_dict(event)
                idx = _responses_output_index(event)
                if item_dict is None:
                    raise LLMProtocolError(
                        f"Responses stream output_item.added must carry an object item "
                        f"(event_type={et!r}, output_index={idx}, event={_event_diagnostic(event)})"
                    )
                item_type = item_dict.get("type")
                if not isinstance(item_type, str) or not item_type:
                    raise LLMProtocolError(
                        f"Responses stream output_item.added must carry string item.type "
                        f"(event_type={et!r}, output_index={idx}, event={_event_diagnostic(event)})"
                    )
                output_item_types_by_index[idx] = item_type
                if item_type == _RESPONSES_FUNCTION_ITEM_TYPE:
                    if idx not in tool_calls_by_index:
                        tool_calls_by_index[idx] = ResponsesFunctionItem(idx)
                    call = tool_calls_by_index[idx].start(item_dict)
                    if any(
                        other_index != idx and other.call_id == call.id
                        for other_index, other in tool_calls_by_index.items()
                    ):
                        raise LLMProtocolError("Responses stream reused a function call ID across output indices")
                    yield self._make_stream_chunk(tool_calls=[call])

            # --- Function-call arguments done (confirm final input and identity) ---
            elif et == _RESPONSES_FUNCTION_CALL_ARGUMENTS_DONE:
                idx = _responses_output_index(event)
                output_item_type = output_item_types_by_index.get(idx)
                if output_item_type is not None and output_item_type != _RESPONSES_FUNCTION_ITEM_TYPE:
                    raise LLMProtocolError(
                        "Responses stream finalized function-call arguments for non-function output item "
                        f"(event_type={et!r}, output_index={idx}, item_type={output_item_type!r}, "
                        f"event={_event_diagnostic(event)})"
                    )
                arguments = _responses_string_attr(event, "arguments", "function-call arguments.done")
                if idx not in tool_calls_by_index:
                    tool_calls_by_index[idx] = ResponsesFunctionItem(idx)
                tool_calls_by_index[idx].bind_item(usage_field(event, "item_id"))
                if tool_delta := tool_calls_by_index[idx].finish(arguments, name=usage_field(event, "name")):
                    yield self._make_stream_chunk(tool_calls=[tool_delta])

            # --- Response completed (capture metadata) ---
            elif et == _RESPONSES_COMPLETED:
                saw_terminal_event = True
                terminal_event_type = et
                resp = getattr(event, "response", None)
                if resp:
                    self._capture_responses_terminal_metadata(resp, response_metadata, model=model)
                break
            elif et == _RESPONSES_INCOMPLETE:
                saw_terminal_event = True
                terminal_event_type = et
                resp = getattr(event, "response", None)
                if resp:
                    self._capture_responses_terminal_metadata(resp, response_metadata, model=model)
                flushed_text = public_text_gate.flush()
                if flushed_text:
                    public_text_chunk_count += 1
                    yield self._make_stream_chunk(content=flushed_text)
                _record_terminal_trace()
                if tool_calls_by_index:
                    raise LLMProtocolError("Responses stream ended incomplete with function calls", model=model)
                yield self._make_stream_chunk(finish_reason="length")
                return
            elif et in _RESPONSES_FAILURE_EVENT_TYPES:
                saw_terminal_event = True
                terminal_event_type = et
                resp = getattr(event, "response", None)
                if resp:
                    self._capture_responses_terminal_metadata(resp, response_metadata, model=model)
                _record_terminal_trace()
                provider_error_type, provider_error_code = _responses_provider_failure_fields(event)
                raise LLMProtocolError(
                    f"Responses stream ended with provider failure event (event_type={et!r}, "
                    f"event={_event_diagnostic(event)})",
                    provider_error_type=provider_error_type,
                    provider_error_code=provider_error_code,
                    model=model,
                )
            elif et in _RESPONSES_IGNORED_EVENT_TYPES:
                continue
            elif getattr(event, "delta", None) is not None or getattr(event, "item", None) is not None:
                raise LLMProtocolError(
                    f"Unsupported Responses stream event with output payload (event_type={et!r}, "
                    f"event={_event_diagnostic(event)})"
                )

        if not saw_terminal_event:
            _record_terminal_trace()
            if (
                allow_pre_output_eof_retry
                and public_text_chunk_count == 0
                and reasoning_chunk_count == 0
                and not any(item.call_id for item in tool_calls_by_index.values())
            ):
                raise ResponsesPreOutputEOFError(
                    "Responses stream ended without a terminal event",
                    model=model,
                    provider_accepted=raw_event_count > 0,
                )
            raise LLMProtocolError("Responses stream ended without a terminal event")

        flushed_text = public_text_gate.flush()
        if flushed_text:
            public_text_chunk_count += 1
            yield self._make_stream_chunk(content=flushed_text)

        _record_terminal_trace()

        if tool_calls_by_index:
            if any(item.call_id is None for item in tool_calls_by_index.values()):
                raise LLMProtocolError("Responses stream ended without identifying a function call")
            yield self._make_stream_chunk(finish_reason="tool_calls")

    @staticmethod
    def _extract_reasoning_from_output(
        output_items: list,
        response_metadata: ResponseMetadata,
    ) -> None:
        """Extract reasoning summary from response output items.

        OpenAI/xAI Responses API ships reasoning as ``summary[].text``. The
        LiteLLM bridge can surface the same summary as ``content[].text``.

        Reasoning items may be present with an empty ``summary`` when the
        provider produced hidden reasoning but no public summary text. Treat
        those like the no-reasoning-summary case: leave ``response_metadata``
        unchanged instead of aborting the user-visible stream.
        """

        for output_item in output_items:
            if getattr(output_item, "type", "") != "reasoning":
                continue
            supported_shape_seen = False
            summary_list = getattr(output_item, "summary", None) or []
            content_list = []
            texts: list[str] = []
            for summary in summary_list:
                if hasattr(summary, "text"):
                    supported_shape_seen = True
                    if summary.text:
                        texts.append(summary.text)
            if not texts:
                content_list = getattr(output_item, "content", None) or []
                for content in content_list:
                    if getattr(content, "type", "") == "output_text" and hasattr(content, "text"):
                        supported_shape_seen = True
                        if content.text:
                            texts.append(content.text)
            if not texts:
                if (summary_list or content_list) and not supported_shape_seen:
                    raise ValueError(
                        "Reasoning output item missing supported summary/content text — provider shape regression"
                    )
                continue
            response_metadata["reasoning_summary"] = "\n".join(texts)
            return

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
        from framework.llm.providers.litellm_transport import send_response, shared_request_client

        target_model = model
        effective_request_timeout = _resolve_request_timeout(self.request_timeout, request_timeout)
        if not target_model:
            raise ValueError("Model must be specified")

        if tenant_id is None:
            tenant_id = get_tenant_id()
        require_provider_execution_accounting(enabled=True, tenant_id=tenant_id)

        if response_metadata is None:
            response_metadata = {}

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
            if target_spec.reasoning_artifact == "encrypted_item" and _sent_reasoning_effort(params) != "none":
                params["include"] = ["reasoning.encrypted_content"]
            if conversion_span is not None:
                conversion_span["result"] = {
                    "message_count": len(normalized_messages),
                    "input_item_count": len(api_input) if isinstance(api_input, list) else 1,
                    "tool_count": len(params.get("tools", []) or []),
                    "has_response_format": response_format is not None,
                    "reasoning_mode": reasoning_config.mode,
                    "reasoning_decision": reasoning_decision.reason,
                    "reasoning_effort": _sent_reasoning_effort(params),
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
        # record of the real request -- keep it whole, minus the credential
        # fields ``provider_request_snapshot`` strips.
        retained_parameters = dispatched_generation_parameters(
            params,
            model=target_model,
            max_tokens=params.get("max_output_tokens"),
            response_format=response_format,
        )

        params["drop_params"] = False

        request_start = time.perf_counter()
        reasoning_param = params.get("reasoning")
        sent_reasoning_effort = _sent_reasoning_effort(params)
        reasoning_fields = _reasoning_intent_fields(reasoning_config, sent_reasoning_effort)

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
                await record_llm_request_snapshot(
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
                        "provider_request": await asyncio.to_thread(provider_request_snapshot, request_params),
                    },
                )

            attempt = await arm_provider_dispatch_accounting(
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
            return start_llm_span(
                name="llm",
                ml_app=resolve_ml_app(use_service_fallback=False),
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
                    with annotation_context(prompt=llmobs_prompt):
                        llmobs_span_handle = start_request_observation()
                        async with self._provider_capacity.slot(tenant_id):
                            responses_http_client = shared_request_client(
                                path="responses_api",
                            )
                            request_params, provider_dispatch_attempt = await prepare_response_attempt(usage_event_key)
                            check_current_root_turn()
                            provider_started = True
                            result = await send_response(
                                request_params, client=responses_http_client, **({"compact": True} if compact else {})
                            )

                    request_duration = time.perf_counter() - request_start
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
                    tokens, breakdown, cost_model, actual_service_tier = await await_cancellation_safe(
                        record_raw_chat_completion_usage(
                            tenant_id=tenant_id,
                            context=context,
                            model=target_model,
                            response=result,
                            duration_ms=int(request_duration * 1000),
                            usage_event_key=usage_event_key,
                            provider_dispatch_attempt=provider_dispatch_attempt,
                            charge_plan=provider_charge_plan,
                            operation="responses_compact" if compact else "responses_api",
                            requested_model_name=model,
                            resolved_model_name=target_model,
                            requested_service_tier=effective_service_tier,
                            metadata=reasoning_fields,
                        )
                    )
                    input_tokens, output_tokens = tokens.input_tokens, tokens.output_tokens
                    cache_read_tokens, cache_creation_tokens = tokens.cache_read_tokens, tokens.cache_creation_tokens
                    reasoning_tokens = tokens.reasoning_tokens
                    total_tokens = input_tokens + output_tokens
                    input_cost = sum_costs(
                        breakdown["input_cost_usd"], breakdown["cached_cost_usd"], breakdown["cache_write_cost_usd"]
                    )
                    usage_input_cost = breakdown["input_cost_usd"]
                    output_cost = breakdown["output_cost_usd"]
                    cached_cost = breakdown["cached_cost_usd"]
                    cache_write_cost = breakdown["cache_write_cost_usd"]
                    total_cost = breakdown["total_cost_usd"]
                    pricing_basis = breakdown["pricing_basis"]
                    if actual_service_tier is not None:
                        response_metadata["service_tier"] = actual_service_tier

                    metrics_context = llm_metrics_context(context)
                    if metrics_context is not None:
                        self._record_context_metrics(
                            metrics_context,
                            model=target_model,
                            requested_model=model,
                            resolved_model=target_model,
                            served_model=cost_model,
                            input_tokens=input_tokens,
                            output_tokens=output_tokens,
                            total_tokens=total_tokens,
                            cost=total_cost or 0.0,
                            reasoning_effort=sent_reasoning_effort,
                            label="non-stream-responses",
                            cache_read_tokens=cache_read_tokens,
                            cache_creation_tokens=cache_creation_tokens,
                            input_cost_usd=_decimal_cost(usage_input_cost),
                            output_cost_usd=_decimal_cost(output_cost or 0),
                            cached_cost_usd=_decimal_cost(cached_cost),
                            cache_write_cost_usd=_decimal_cost(cache_write_cost),
                            total_cost_usd=_decimal_cost(total_cost or 0),
                            pricing_basis=pricing_basis,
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
                            annotate_llmobs_span(
                                span=llmobs_span_handle.span,
                                input_data=llmobs_input_data,
                                output_data=build_output_data(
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
                                metrics=build_metrics(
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
                            finish_llm_span(llmobs_span_handle)
                            llmobs_span_handle = None

                    return result
                except LLMUsageAccountingError as e:
                    await _record_dispatched_charge_unknown(provider_dispatch_attempt, e)
                    redacted_exc_info = _redacted_provider_exc_info(e)
                    if llmobs_span_handle is not None:
                        finish_llm_span(llmobs_span_handle, exc_info=redacted_exc_info)
                    raise
                except (asyncio.CancelledError, Exception) as e:
                    redacted_exc_info = _redacted_provider_exc_info(e)
                    if llmobs_span_handle is not None:
                        finish_llm_span(llmobs_span_handle, exc_info=redacted_exc_info)
                    if not usage_committed and result is not None and provider_charge_plan is not None:
                        await await_cancellation_safe(
                            record_raw_chat_completion_usage(
                                tenant_id=tenant_id,
                                context=context,
                                model=target_model,
                                response=result,
                                duration_ms=int((time.perf_counter() - request_start) * 1000),
                                usage_event_key=usage_event_key,
                                provider_dispatch_attempt=provider_dispatch_attempt,
                                charge_plan=provider_charge_plan,
                                success=False,
                                error_type=type(e).__name__,
                                original_error=e,
                                metadata=reasoning_fields,
                                operation="responses_compact" if compact else "responses_api",
                                requested_model_name=model,
                                resolved_model_name=target_model,
                                requested_service_tier=effective_service_tier,
                            )
                        )
                        usage_committed = True
                    if not usage_committed:
                        usage_committed = True
                        await await_cancellation_safe(
                            record_provider_attempt_failure(
                                tenant_id=tenant_id,
                                context=context,
                                model=target_model,
                                usage_event_key=usage_event_key,
                                duration_ms=int((time.perf_counter() - request_start) * 1000),
                                error_type=type(e).__name__,
                                operation="responses_compact" if compact else "responses_api",
                                stream=False,
                                reasoning_effort=sent_reasoning_effort,
                                provider_started=provider_started,
                                no_spend_proven=provider_rejection_proves_no_spend(e),
                                provider_dispatch_attempt=provider_dispatch_attempt,
                            )
                        )
                    redacted_error = _redact_provider_diagnostic(e)
                    logger.error(f"Responses API non-stream request failed for '{target_model}': {redacted_error}")
                    raise

        provider_attempt_number = 0
        provider_failure_recorded = False
        provider_dispatch_attempt_for_failure: ProviderDispatchAttempt | None = None
        try:
            await admit_llm_request(
                tenant_id,
                response_metadata=response_metadata,
            )
            _resp_span_cm = start_span(
                "llm.response",
                resource=target_model,
                tags=llmobs_tags,
            )
            _resp_span = _resp_span_cm.__enter__()
            with annotation_context(prompt=llmobs_prompt):
                llmobs_span_handle = start_request_observation()

                async def _open_responses_stream() -> Any:
                    nonlocal provider_attempt_number, provider_failure_recorded
                    nonlocal provider_dispatch_attempt_for_failure
                    provider_attempt_number += 1
                    provider_event_key = (
                        usage_event_key
                        if provider_attempt_number == 1
                        else f"{usage_event_key}:retry:{provider_attempt_number}"
                    )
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
                            responses_http_client = shared_request_client(
                                path="responses_api",
                            )
                            try:
                                request_params, provider_dispatch_attempt = await prepare_response_attempt(
                                    provider_event_key
                                )
                                provider_dispatch_attempt_for_failure = provider_dispatch_attempt
                                check_current_root_turn()
                                provider_started = True
                                raw_stream = await send_response(request_params, client=responses_http_client)
                                raw_stream = await _prime_async_stream(raw_stream)
                                _record_provider_open_timing(open_span, wire_timing)
                            except (asyncio.CancelledError, Exception) as exc:
                                provider_failure_recorded = True
                                await await_cancellation_safe(
                                    record_provider_attempt_failure(
                                        tenant_id=tenant_id,
                                        context=context,
                                        model=target_model,
                                        usage_event_key=provider_event_key,
                                        duration_ms=int((time.perf_counter() - request_start) * 1000),
                                        error_type=type(exc).__name__,
                                        operation="responses_compact" if compact else "responses_api",
                                        stream=True,
                                        reasoning_effort=sent_reasoning_effort,
                                        provider_started=provider_started,
                                        no_spend_proven=provider_rejection_proves_no_spend(exc),
                                        provider_dispatch_attempt=provider_dispatch_attempt,
                                    )
                                )
                                raise

                        request_duration = time.perf_counter() - request_start
                        logger.info(
                            f"Responses API stream opened for '{target_model}' in {request_duration:.3f}s",
                        )

                        # This is provider stream-open latency, not TTFT; keep it out of llm.ttft_seconds.
                        _resp_span.set_tag("llm.stream_open_seconds", request_duration)
                        _emit_llm_histograms_async(
                            model=target_model,
                            histograms={"llm.stream_open_seconds": request_duration},
                            counters={"llm.calls": 1},
                        )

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
                            try:
                                provider_failure_recorded = True
                                if provider_dispatch_attempt is not None:
                                    async for _chunk in metrics_stream:
                                        pass
                                    return
                                await await_cancellation_safe(
                                    record_provider_attempt_failure(
                                        tenant_id=tenant_id,
                                        context=context,
                                        model=target_model,
                                        usage_event_key=provider_event_key,
                                        duration_ms=int((time.perf_counter() - request_start) * 1000),
                                        error_type="StreamNotConsumed",
                                        operation="responses_compact" if compact else "responses_api",
                                        stream=True,
                                        reasoning_effort=sent_reasoning_effort,
                                        provider_started=True,
                                        no_spend_proven=False,
                                        provider_dispatch_attempt=provider_dispatch_attempt,
                                    )
                                )
                            finally:
                                if provider_dispatch_attempt is None:
                                    await _close_async_resource(slot_stream)
                                with contextlib.suppress(Exception):
                                    _resp_span_cm.__exit__(None, None, None)
                                if llmobs_span_handle is not None:
                                    finish_llm_span(llmobs_span_handle)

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
                finish_llm_span(llmobs_span_handle, exc_info=redacted_exc_info)
            raise
        except (asyncio.CancelledError, Exception) as e:
            redacted_exc_info = _redacted_provider_exc_info(e)
            if _resp_span_cm is not None:
                with contextlib.suppress(Exception):
                    _resp_span_cm.__exit__(*redacted_exc_info)
            if llmobs_span_handle is not None:
                finish_llm_span(llmobs_span_handle, exc_info=redacted_exc_info)
            if not provider_failure_recorded:
                provider_failure_recorded = True
                await await_cancellation_safe(
                    record_provider_attempt_failure(
                        tenant_id=tenant_id,
                        context=context,
                        model=target_model,
                        usage_event_key=usage_event_key,
                        duration_ms=int((time.perf_counter() - request_start) * 1000),
                        error_type=type(e).__name__,
                        operation="responses_compact" if compact else "responses_api",
                        stream=True,
                        reasoning_effort=sent_reasoning_effort,
                        provider_started=provider_dispatch_attempt_for_failure is not None,
                        no_spend_proven=provider_rejection_proves_no_spend(e),
                        provider_dispatch_attempt=provider_dispatch_attempt_for_failure,
                    )
                )
            logger.error(f"Responses API request failed for '{target_model}': {_redact_provider_diagnostic(e)}")
            raise

    async def create_batch_completion(
        self,
        message_sets: list[list[dict]],
        model: str,
        temperature: float | None = None,
        max_concurrent: int = 10,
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
        reasoning: ReasoningConfig | None = None,
        tenant_id: str | None = None,
        cancellation_token: asyncio.Event | None = None,
        usage_event_keys: list[str | None] | None = None,
        context: Any | None = None,
        allow_model_policy_fallback: bool = True,
    ) -> list[dict[str, Any]]:
        """
        Create multiple chat completions in parallel with concurrency control.

        Args:
            message_sets: List of message lists (one per item to process)
            model: Model to use for all completions
            temperature: Temperature for all completions
            max_concurrent: Maximum concurrent LLM calls (default: 10)
            ... (all other params same as create_chat_completion)

        Returns:
            List of dicts
        """
        if not message_sets:
            return []
        if usage_event_keys is not None and len(usage_event_keys) != len(message_sets):
            raise ValueError("usage_event_keys length must match message_sets length")
        if cancellation_token and cancellation_token.is_set():
            raise OperationCancelled("batch")

        if type(max_concurrent) is not int or max_concurrent < 1:
            raise ValueError("max_concurrent must be a positive integer")

        semaphore = asyncio.Semaphore(max_concurrent)

        async def process_single(messages: list[dict], usage_event_key: str | None) -> dict[str, Any]:
            """Process a single completion with error handling"""
            async with semaphore:
                try:
                    if cancellation_token and cancellation_token.is_set():
                        raise OperationCancelled("batch")
                    cost_token = _LAST_EXECUTION_COST_USD.set(None)
                    try:
                        result: Any = await self.create_chat_completion(
                            messages=messages,
                            model=model,
                            temperature=temperature,
                            stream=False,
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
                            reasoning=reasoning,
                            tenant_id=tenant_id,
                            usage_event_key=usage_event_key,
                            context=context,
                            allow_model_policy_fallback=allow_model_policy_fallback,
                        )
                        exact_execution_cost = _LAST_EXECUTION_COST_USD.get()
                    finally:
                        _LAST_EXECUTION_COST_USD.reset(cost_token)

                    if exact_execution_cost is None:
                        raise LLMUsageAccountingError("Successful batch item omitted its exact execution charge")

                    choices = usage_field(result, "choices")
                    message = usage_field(choices[0], "message") if choices else None
                    usage = usage_field(result, "usage")
                    if usage is not None and not isinstance(result, dict):
                        usage = {
                            key: usage_field(usage, key)
                            for key in ("prompt_tokens", "completion_tokens", "total_tokens")
                        }

                    return {
                        "success": True,
                        "content": usage_field(message, "content"),
                        "usage": usage,
                        "cost": exact_execution_cost,
                        "model": response_model_name(result, model),
                        "error": None,
                    }

                except OperationCancelled:
                    return {
                        "success": False,
                        "content": None,
                        "usage": None,
                        "cost": None,
                        "model": model,
                        "error": "Operation cancelled by user request",
                    }
                except (ConnectionError, TimeoutError, ValueError, RuntimeError) as e:
                    redacted_error = _redact_provider_diagnostic(e)
                    logger.error(f"Batch completion item failed: {redacted_error}")
                    return {
                        "success": False,
                        "content": None,
                        "usage": None,
                        "cost": None,
                        "model": model,
                        "error": redacted_error,
                    }

        # Process all items in parallel with concurrency control
        usage_keys = (
            [resolve_usage_event_key(key) for key in usage_event_keys]
            if usage_event_keys is not None
            else [None] * len(message_sets)
        )
        if usage_event_keys is not None and len(set(usage_keys)) != len(usage_keys):
            raise ValueError("Each batch item requires a distinct usage_event_key")
        tasks = [
            process_single(messages, usage_key) for messages, usage_key in zip(message_sets, usage_keys, strict=True)
        ]
        with bulk_provider_work():
            results = await asyncio.gather(*tasks, return_exceptions=True)

        # Convert any unexpected exceptions to error results
        final_results = []
        for result in results:
            if isinstance(result, BaseException):
                # gather(return_exceptions=True) returns cancellation as a value too.
                if not isinstance(result, Exception):
                    raise result
                redacted_error = _redact_provider_diagnostic(result)
                logger.error(f"Unexpected error in batch completion: {redacted_error}")
                final_results.append(
                    {
                        "success": False,
                        "content": None,
                        "usage": None,
                        "cost": None,
                        "model": model,
                        "error": f"Unexpected error: {redacted_error}",
                    }
                )
            else:
                final_results.append(result)
        if cancellation_token and cancellation_token.is_set():
            raise OperationCancelled("batch")

        # Calculate aggregate stats
        total_succeeded = sum(1 for r in final_results if r["success"])
        total_failed = len(final_results) - total_succeeded
        total_cost = sum(r.get("cost", 0) or 0 for r in final_results)

        logger.info(
            f"Batch completion finished: {total_succeeded}/{len(message_sets)} succeeded, "
            f"{total_failed} failed, total_cost=${total_cost:.4f}"
        )

        return final_results
