# pyright: reportArgumentType=false, reportOptionalMemberAccess=false
"""
LiteLLM Service Implementation

Drop-in replacement for OpenAICompletionService that supports 100+ LLM providers.

Public-contract exceptions
--------------------------
Downstream callers may catch these typed exceptions to distinguish specific
failure modes from generic upstream errors. Do not rename or relocate them
without a migration — other modules (and customer extensions) catch by type.

- :class:`InvalidPreviousResponseIdError` — the stored Responses API
  ``previous_response_id`` is no longer valid upstream. Callers should retry
  the request without the continuation pointer rather than surfacing a
  generic provider error.
- :class:`framework.cancellation.OperationCancelled` — the request was
  cancelled mid-flight (client disconnect, admin cancel). Callers should
  treat this as a benign termination, not a failure.
- :class:`TenantBudgetExceeded` — the caller's tenant has exceeded its
  monthly LLM spend cap (per-tenant override or env fallback). A FastAPI
  exception handler in ``app/asgi.py`` maps this to an HTTP 429 with a
  structured JSON body and a ``Retry-After`` header.
- :class:`UserBudgetExceeded` — the authenticated user has exceeded their
  monthly LLM spend cap (per-user override or env fallback), mapped to the
  same HTTP 429 shape.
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
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
import hashlib
import inspect
import itertools
import json
import math
import os
import random
import re
import time
from types import MappingProxyType, SimpleNamespace
from typing import Any, Literal, TypedDict, cast
from urllib.parse import urlparse
import uuid
import warnings
from weakref import WeakKeyDictionary

import httpx
import litellm
from litellm.litellm_core_utils.prompt_templates.factory import THOUGHT_SIGNATURE_SEPARATOR
from litellm.llms.anthropic.chat.transformation import AnthropicConfig

import config.settings as config_settings
from config.settings import (
    AGENTFLOW_BUDGET_REDIS_MAX_CONNECTIONS,
    AGENTFLOW_BUDGET_REDIS_POOL_WAIT_MS,
    AGENTFLOW_BUDGET_REDIS_SOCKET_TIMEOUT_MS,
    DEFAULT_AGENT_MAX_TOKENS,
    DEFAULT_ENABLE_SEMANTIC_CACHE,
    DEFAULT_LLM_ACCOUNTING_DB_CONCURRENCY,
    DEFAULT_LLM_CONCURRENCY_LIMIT,
    HISTORY_COMPACTION_THRESHOLD_PCT,
    LLM_BUDGET_RESERVATION_USD,
    LLM_RATE_LIMIT_RPM_PER_TENANT,
    LLM_RATE_LIMIT_RPM_PER_USER,
    LLM_STREAM_FIRST_CHUNK_TIMEOUT,
    LLM_STREAM_IDLE_TIMEOUT,
    LLM_STREAM_RETRY_BACKOFF_FACTOR,
    LLM_STREAM_RETRY_BASE_DELAY,
    LLM_STREAM_RETRY_MAX_ATTEMPTS,
    LLM_STREAM_RETRY_MAX_DELAY,
    LLM_STREAM_RETRY_MAX_TOTAL,
    REDIS_URL,
    settings,
)
from framework.billing.attempt_funding import AttemptFundingEvidence
from framework.billing.attempt_price_snapshot import AttemptPriceSnapshot, snapshot_provider_rate_card
from framework.billing.bedrock_billing_dimensions import (
    BedrockBillingDimensionError,
    bedrock_billing_dimensions,
    bedrock_pricing_model_id,
)
from framework.billing.budget_reservation_release import BUDGET_RESERVATION_METADATA_KEY
from framework.billing.code_pricing import code_catalog_rate_card
from framework.billing.execution_charges import (
    BillableLineItem,
    ExecutionCharge,
    as_estimated_ceiling,
    canonical_decimal,
    request_ceiling_charge,
)
from framework.billing.extension_model_pricing_authority import (
    ExtensionModelPricingNotEffectiveError,
    ExtensionModelPricingProvenanceMismatchError,
    build_extension_model_spec_rate_card,
    select_extension_model_pricing_authority,
)
from framework.billing.llm_usage_outbox import LlmUsageOutboxPayload
from framework.billing.model_spec_pricing import published_catalog_rate_card
from framework.billing.openrouter_exact_receipt_adapter import install_openrouter_exact_receipt_adapter
from framework.billing.pricing import (
    CacheBucket,
    CostBreakdown,
    apply_provider_reported_total_cost,
    conservative_cache_rate,
    get_pricing_version,
)
from framework.billing.provider_dispatch_attempt import (
    ProviderDispatchAttempt,
    arm_provider_dispatch_attempt,
    prepare_provider_dispatch_finalization_in_session,
    record_provider_dispatch_unknown,
)
from framework.billing.provider_rate_cards import (
    DYNAMIC_PROVIDER_RATE_DIMENSIONS,
    ProviderRateCard,
    ProviderRateCardMissingEntryError,
    ProviderRateCardModelResolutionError,
    ProviderRateCardPricingError,
    canonical_provider_rate_card_model_id,
    price_provider_rate_card,
)
from framework.billing.provider_receipts import (
    InvalidProviderCostReceiptError,
    ProviderCostReceipt,
    credential_reference,
    openrouter_generation_id,
    openrouter_request_id,
    provider_cost_receipt,
    provider_for_model,
    requires_exact_provider_cost_receipt,
)
from framework.budget.attempts import (
    AdmittedBudgetAttempt,
    ProviderAttemptBudgetManager,
)
from framework.budget.context import BudgetContext, get_current_budget_context
from framework.budget.identity import TenantShardIdentity
from framework.budget.run_budget import RunReservationDenied
from framework.cancellation import OperationCancelled, await_with_cancellation
from framework.context.tool_context import (
    get_agent_id,
    get_agent_name,
    get_auth_principal,
    get_conversation_id,
    get_tenant_id,
)
from framework.llm._prompt_cache import (
    _apply_anthropic_history_cache,
    _apply_anthropic_prompt_cache,
    _apply_anthropic_tool_cache,
    _cache_write_quantities_for_pricing,
    _emit_anthropic_cache_metric,
    _openai_prompt_cache_key,
    _openai_prompt_cache_retention,
    _openrouter_prompt_cache_key,
    _strip_system_cache_breakpoint_offset,
    _supports_anthropic_prompt_cache,
    _validate_anthropic_ordered_system_messages,
    _xai_prompt_cache_key,
    emitted_cache_write_ttl,
    resolve_anthropic_cache_ttls,
)
from framework.llm.http_client import (
    capture_request_timing,
    install_shared_http_client,
    install_shared_responses_client,
)
from framework.llm.message_content import prepare_message_content
from framework.llm.model_registry import (
    DEEPSEEK_V4_REASONING_MODELS,
    SAMPLING_PARAMETER_NAMES,
    ReasoningConfig,
    ReasoningNotSupportedError,
    ResponsesAPIRequiredError,
    encode_openrouter_reasoning,
    encode_openrouter_reasoning_visibility,
    get_canonical_model_id,
    get_model_context_window,
    get_model_provider,
    get_model_spec,
    map_text_verbosity_for_model,
    normalize_temperature_for_model,
    resolve_reasoning,
    validate_model_response_format,
)
from framework.llm.provider_ids import OPENROUTER_PROVIDER_ID
from framework.llm.response_formats import to_responses_text_format
from framework.llm.retry_manager import RetryManager
from framework.llm.service_tier import service_tier_for_model
from framework.llm.usage_helpers import (
    embedding_input_pricing,
    usage_details,
    usage_field,
    usage_int,
)
from framework.llm.utils import RESPONSE_CHAINING_PROVIDERS, extract_provider
from framework.logging.enhanced_logger import get_logger
from framework.models.child_notice import render_child_notice_message
from framework.models.core_models import RetryStrategy
from framework.models.enums import (
    ACTIVE_TURN_RUNTIME_CONTEXT_KEY,
    CACHED_TOOL_RESULT_KEY,
    INJECTED_CONTINUATION_KEY,
    SYSTEM_CACHE_BREAKPOINT_OFFSET_KEY,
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
from framework.observability.usage_context import get_usage_principal_id, get_usage_principal_type
from framework.security.redaction import is_sensitive_key, redact_text, redact_value
from framework.services.bedrock_llm import BEDROCK_PROVIDER_ID
from framework.services.llm_request_snapshot_service import record_llm_request_snapshot
from framework.services.outbox_handlers import HANDLER_RECORD_LLM_USAGE
from framework.services.outbox_service import enqueue_outbox, enqueue_outbox_in_session, schedule_outbox_apply
from framework.services.tenant_llm_service import (
    ResolvedTenantModel,
    cached_tenant_litellm_credentials,
    get_tenant_llm_service,
    resolve_tenant_litellm_credentials,
    resolve_tenant_model,
    store_tenant_litellm_credentials,
)
from framework.utils.async_tasks import await_cancellation_safe, fire_and_forget

install_openrouter_exact_receipt_adapter()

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

_ACCOUNTING_DB_SEMAPHORES: WeakKeyDictionary[
    asyncio.AbstractEventLoop,
    dict[str, asyncio.Semaphore],
] = WeakKeyDictionary()


def _accounting_db_semaphore(tenant_id: str) -> asyncio.Semaphore:
    """Return the event-loop-local accounting admission limit for one tenant."""
    loop = asyncio.get_running_loop()
    tenant_semaphores = _ACCOUNTING_DB_SEMAPHORES.setdefault(loop, {})
    semaphore = tenant_semaphores.get(tenant_id)
    if semaphore is None:
        semaphore = asyncio.Semaphore(DEFAULT_LLM_ACCOUNTING_DB_CONCURRENCY)
        tenant_semaphores[tenant_id] = semaphore
    return semaphore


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
    r"(?:^|[^A-Za-z0-9_])(?:(?:analysis|assistant|commentary|final)\s+)?to=([A-Za-z_][A-Za-z0-9_.-]{0,127})",
    re.IGNORECASE,
)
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
    tool_choice: str | None,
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

    - ``previous_response_id`` (input): server-side continuation pointer for
      providers that manage Responses-API state (OpenAI, xAI).
    - ``response_id`` (output): provider-assigned id of the completed response.
    - ``service_tier`` (output): provider-reported or effective service tier used
      for pricing attribution.
    - ``reasoning_summary`` (output): provider reasoning summary text, if any.
    - ``reasoning_items`` (output): encrypted reasoning payload captured from
      ``response.completed`` output items when the request asked for
      ``include=["reasoning.encrypted_content"]`` (OpenAI only). Shape:
      ``{"model": <target_model>, "items": [{"id", "encrypted_content",
      "summary", "next_call_id"}]}``. The agent persists this alongside the
      turn so a later non-chained rebuild can replay reasoning items next to
      their function_call items (see ``_messages_to_responses_input``).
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

    previous_response_id: str
    response_id: str
    service_tier: str
    reasoning_summary: str
    reasoning_items: dict[str, Any]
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
_RESERVATION_CEILING_PRICING_VERSION = "budget-reservation-ceiling"
_RESPONSES_LOW_REASONING_MIN_OUTPUT_TOKENS = 256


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
    (``http_client_setup``, budget/credential reservations, ``open_provider_stream``,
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
# ``credential_lookup``, ``budget_reservation`` wraps ``budget_policy_read`` —
# but they are appended to one flat list, so without this every span reported
# as a sibling of its own parent. A reader then sums a parent and its child and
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


def _record_provider_open_timing(span: dict[str, Any] | None, timing: Mapping[str, float]) -> None:
    """Attach the local-vs-remote split of a provider stream open to *span*.

    ``open_provider_stream`` is one of the largest pre-first-token spans, but on
    its own it cannot say whether the time went to LiteLLM building the request
    or to the provider answering it — which are opposite fixes. The httpx hooks
    in ``framework.llm.http_client`` timestamp the moment the request hits the
    wire and the moment headers come back, splitting the span into:

    - ``pre_dispatch_ms``: LiteLLM param transformation, client resolution, and
      connection acquisition — local work we own.
    - ``provider_ttfb_ms``: network flight plus provider time to first response
      byte — not ours to optimize except by sending less.
    - ``post_headers_ms``: our own handling between headers and the first stream item.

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


class LLMProtocolError(RuntimeError):
    """Raised when provider data violates AgentFlow's LLM response channel contract."""

    def __init__(
        self,
        message: str,
        *,
        provider_error_type: str | None = None,
        provider_error_code: str | None = None,
        model: str | None = None,
    ) -> None:
        super().__init__(message)
        self.provider_error_type = provider_error_type
        self.provider_error_code = provider_error_code
        self.model = model


class ResponsesPreOutputEOFError(LLMProtocolError):
    """Missing terminal from a function-only request with no exposed response chunks."""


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
        target = match.group(1)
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

    def push(self, text: str, *, event: Any | None = None) -> str:
        candidate = f"{self._pending}{text}"
        _assert_public_text_delta(
            candidate,
            enabled_tool_names=self._enabled_tool_names,
            model=self._model,
            operation=self._operation,
            event=event,
        )
        hold_start = (
            _public_text_protocol_hold_start(candidate, self._enabled_tool_names) if self._enabled_tool_names else None
        )
        partial_length = _partial_marker_suffix_length(candidate, _INTERNAL_EMPTY_MESSAGE_PREFIX)
        if partial_length:
            marker_start = len(candidate) - partial_length
            hold_start = marker_start if hold_start is None else min(hold_start, marker_start)
        if hold_start is None:
            self._pending = ""
            return candidate
        if hold_start == 0:
            self._pending = candidate
            return ""
        released = candidate[:hold_start]
        self._pending = candidate[hold_start:]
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


@dataclass(frozen=True, eq=False)
class _CacheTokenUsage:
    cache_read_tokens: int
    cache_creation_tokens: int
    cache_write_5m_tokens: int = 0
    cache_write_1h_tokens: int = 0
    ttl_breakdown_present: bool = False

    def __iter__(self):
        yield self.cache_read_tokens
        yield self.cache_creation_tokens

    def __eq__(self, other: object) -> bool:
        if isinstance(other, _CacheTokenUsage):
            return self.__dict__ == other.__dict__
        if isinstance(other, tuple):
            return (self.cache_read_tokens, self.cache_creation_tokens) == other
        return False


@dataclass(frozen=True)
class _StreamUsageTokens:
    input_tokens: int
    output_tokens: int
    cache_read_tokens: int
    cache_creation_tokens: int
    cache_write_5m_tokens: int
    cache_write_1h_tokens: int
    cache_write_ttl_breakdown_present: bool
    reasoning_tokens: int
    provider_reported: bool = False


@dataclass(frozen=True)
class _StreamAccountingResult:
    input_tokens: int
    output_tokens: int
    reasoning_tokens: int
    total_cost: Decimal | None
    input_cost: Decimal | None
    output_cost: Decimal | None


def _json_safe_provider_usage(value: Any) -> Any | None:
    """Return a JSON-safe copy of a provider usage payload for diagnostics."""
    if value is None:
        return None

    redacted = redact_value(value, max_depth=8, max_items=50, max_string=2000)
    try:
        return json.loads(json.dumps(redacted, default=str))
    except (TypeError, ValueError):
        return None


def _provider_usage_metadata(value: Any) -> dict[str, Any]:
    usage = _json_safe_provider_usage(value)
    return {"provider_usage": usage} if usage is not None else {}


def _provider_response_metadata(response: Any) -> dict[str, str]:
    """Keep observed response identity separate from canonical billing model names."""
    metadata: dict[str, str] = {}
    for response_field in ("model", "id"):
        value = usage_field(response, response_field)
        if isinstance(value, str) and value:
            metadata[f"provider_response_{response_field}"] = value
    return metadata


# Large enough that no real provider request is truncated, while still bounding
# a pathological value. redact_text's cap is a diagnostic-sized default; this
# snapshot is a record, and a truncated record is a lost one.
_PROVIDER_REQUEST_MAX_STRING = 1 << 22


def _scrubbed_provider_request(value: Any) -> Any:
    """Remove credentials from a provider request without bounding the payload.

    Deliberately not :func:`redact_value`: that caps string length, item counts
    and depth, which is right for a diagnostic and wrong here. This snapshot is
    the only record of what actually went to the provider, so an elided tool
    schema or a clipped message is a lost record, not a smaller one.

    Two scrubs, because credentials arrive two ways: as their own keys
    (``api_key``, ``aws_secret_access_key``), which are dropped, and embedded in
    string values such as a URL's ``?api_key=`` query parameter, which
    :func:`redact_text` rewrites in place.
    """
    if isinstance(value, dict):
        return {key: _scrubbed_provider_request(item) for key, item in value.items() if not is_sensitive_key(str(key))}
    if isinstance(value, (list, tuple)):
        return [_scrubbed_provider_request(item) for item in value]
    if isinstance(value, str):
        return redact_text(value, max_chars=_PROVIDER_REQUEST_MAX_STRING)
    return value


def _provider_request_snapshot(params: Mapping[str, Any]) -> dict[str, Any]:
    """Return the whole provider request, minus every credential it carried."""
    sanitized = _scrubbed_provider_request(dict(params))
    return sanitized if isinstance(sanitized, dict) else {}


def _provider_request_digest(params: Mapping[str, Any]) -> str:
    snapshot = _provider_request_snapshot(params)
    encoded = json.dumps(snapshot, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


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
    # Bedrock models with native thinking (thinking_mechanism="budget") emit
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
    close = getattr(resource, "aclose", None) or getattr(resource, "close", None)
    if callable(close):
        with contextlib.suppress(Exception):
            maybe_awaitable = close()
            if inspect.isawaitable(maybe_awaitable):
                await maybe_awaitable


class _PrefetchedAsyncStream:
    """Replay one prefetched chunk before continuing the provider iterator."""

    def __init__(self, iterator: Any, first_chunk: Any = None, *, exhausted: bool = False) -> None:
        self._iterator = iterator
        self._first_chunk = first_chunk
        self._has_first_chunk = not exhausted
        self._closed = False

    def __aiter__(self):
        return self

    async def __anext__(self):
        if self._has_first_chunk:
            self._has_first_chunk = False
            return self._first_chunk
        return await self._iterator.__anext__()

    async def aclose(self) -> None:
        if self._closed:
            return
        self._closed = True
        await _close_async_resource(self._iterator)


async def _prime_async_stream(stream: Any) -> _PrefetchedAsyncStream:
    """Open a lazy provider wrapper before handing it to retry/metrics code.

    Several LiteLLM adapters return a lazy stream object from
    ``acompletion``; the HTTP request is not issued until the first
    ``__anext__``. Prefetching one chunk keeps provider-open timing inside its
    capture context and makes transient open failures retryable at the same
    boundary as eager adapters.
    """
    iterator = stream.__aiter__()
    try:
        first_chunk = await iterator.__anext__()
    except StopAsyncIteration:
        return _PrefetchedAsyncStream(iterator, exhausted=True)
    except BaseException:
        await _close_async_resource(iterator)
        raise
    return _PrefetchedAsyncStream(iterator, first_chunk)


class _LLMSlotStream:
    """Async iterator that releases the LLM slot even if closed before iteration."""

    def __init__(self, stream: Any, semaphore: asyncio.BoundedSemaphore) -> None:
        self._stream = stream
        self._semaphore = semaphore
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
            self._semaphore.release()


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
    """Carries the wrapped slot stream out of ``_llm_stream_slot``.

    The caller assigns ``slot_stream`` once it has wrapped the raw provider
    stream with ``_LLMSlotStream``; from that point slot ownership belongs to
    that stream (released on its ``aclose``). The context manager reads this
    back to decide, on failure, whether to close the wrapped stream or
    release the raw semaphore — exactly one runs.
    """

    __slots__ = ("slot_stream",)

    def __init__(self) -> None:
        self.slot_stream: _LLMSlotStream | None = None


# Idempotent transient provider failures that the single interactive-path
# RetryManager layer retries. Deliberately the *explicit* leaf classes, NOT
# the broad ``litellm.APIError`` base: ``ContextWindowExceededError`` (a
# ``BadRequestError``), ``AuthenticationError`` and other ``BadRequestError``
# subclasses are *also* ``APIError`` subclasses in litellm 1.84.0, and those
# must propagate immediately — retrying them just burns the turn budget.
# Retrying a generation is idempotent for correctness (a re-run completion is
# fine); the only cost is double-billing a retried-but-succeeded call, kept
# small by the low attempt cap. (``litellm.exceptions.Timeout`` is itself a
# subclass of ``APIConnectionError`` here, but both are listed explicitly so
# the policy stays correct if that hierarchy changes upstream.)
LLM_INTERACTIVE_RETRYABLE_EXCEPTIONS: tuple[type[Exception], ...] = (
    litellm.exceptions.RateLimitError,
    litellm.exceptions.Timeout,
    litellm.exceptions.APIConnectionError,
    litellm.exceptions.ServiceUnavailableError,
    litellm.exceptions.InternalServerError,
)


# ============================================================================
# LITELLM SHIM
# ============================================================================
#
# LiteLLM's runtime surface is broader than its type stubs. Use a thin shim so
# type-checkers don't block valid runtime usage.

_litellm_any = cast(Any, litellm)


_SHARED_CHAT_HTTP_HANDLER_PROVIDERS = frozenset({"anthropic", "gemini", "vertex_ai"})


def _install_shared_http_client_for_request(
    *,
    path: Literal["chat_completion", "responses_api"],
    model: str | None = None,
) -> Any | None:
    """Install/heal the shared HTTP client and return the client *this*
    request will actually use, or ``None`` if it will fall back to one of
    LiteLLM's own.

    The two call paths reach the pool differently. OpenAI-compatible chat
    handlers read ``litellm.aclient_session``; generic HTTP-backed chat
    handlers and the Responses API require the ``AsyncHTTPHandler`` passed as
    ``client=``.
    """
    if path == "responses_api":
        request_client = install_shared_responses_client(_litellm_any)
        if request_client is None:
            # ``client=None`` is not "use the default we configured" — the
            # Responses handler falls back to its own per-provider pool,
            # which is the exact condition this whole path exists to fix,
            # so it must not degrade quietly. Warned rather than raised:
            # the only way to get here is LiteLLM moving AsyncHTTPHandler,
            # and failing every request over an internal layout change
            # turns a degradation into an outage.
            logger.warning(
                "Responses API request is running on LiteLLM's own HTTP client — "
                "the shared pool's connection limits, timeouts, HTTP/2 setting and prewarm do not apply",
                event="llm.responses_shared_client_unavailable",
            )
    else:
        install_shared_http_client(_litellm_any)
        provider = extract_provider(model, default="openai") if model is not None else None
        if provider in _SHARED_CHAT_HTTP_HANDLER_PROVIDERS:
            # LiteLLM's generic provider handlers do not consult
            # ``aclient_session``. They accept an AsyncHTTPHandler instead,
            # so pass the adapter bound to the same shared httpx pool.
            request_client = install_shared_responses_client(_litellm_any)
            if request_client is None:
                logger.warning(
                    "Chat completion is running on LiteLLM's own HTTP client for a generic provider",
                    event="llm.chat_shared_client_unavailable",
                    data={"provider": provider},
                )
        else:
            # OpenAI-compatible handlers expect AsyncOpenAI, not an
            # AsyncHTTPHandler. They continue to resolve the shared raw
            # ``aclient_session`` through LiteLLM's OpenAI path.
            request_client = None
    return request_client


def _litellm_token_counter(
    *,
    model: str,
    messages: list[dict] | None = None,
    text: str | None = None,
    tools: list[dict] | None = None,
) -> int:
    fn = getattr(_litellm_any, "token_counter", None)
    if not callable(fn):
        return 0
    if messages is not None:
        return int(cast(Any, fn(model=model, messages=messages, tools=tools)))
    return int(cast(Any, fn(model=model, text=text or "")))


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
    input_tokens = _litellm_token_counter(model=model, messages=messages)
    output_tokens = _litellm_token_counter(model=model, text=output_text) if output_text else 0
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
        except Exception:  # noqa: BLE001 — metrics failure must not bubble
            pass

    coro = _emit()
    try:
        fire_and_forget(coro, description="llm metrics emission")
    except Exception:  # noqa: BLE001 — scheduling failure must not bubble
        coro.close()  # avoid "coroutine never awaited" RuntimeWarning


# --- Per-tenant budget enforcement ---
# Actual spend is read from durable usage state (llm_usage_events plus pending
# record_llm_usage outbox rows). Redis state is reservation-only: it bounds
# concurrent in-flight calls without becoming a second spend ledger.

_budget_redis: Any = None
_budget_redis_checked = False

_BUDGET_KEY_TTL = 32 * 86400  # 32 days — covers any monthly window
_RATE_LIMIT_WINDOW_SECONDS = 60
_RATE_LIMIT_INCREMENT_SCRIPT = """
local count = redis.call("INCR", KEYS[1])
if count == 1 then
  redis.call("EXPIRE", KEYS[1], ARGV[1])
end
return count
"""


@dataclass(frozen=True)
class _BudgetReservation:
    key: str
    amount: Decimal
    reservation_id: str = field(default_factory=lambda: uuid.uuid4().hex)

    @property
    def lease_key(self) -> str:
        return f"{self.key}:lease:{self.reservation_id}"


@dataclass
class _BudgetReservationBundle:
    tenant: _BudgetReservation | None = None
    user: _BudgetReservation | None = None
    accounting_failed: bool = False
    release_delegated: bool = False

    @property
    def has_reservations(self) -> bool:
        return self.tenant is not None or self.user is not None


# The dispatch operation of one native provider batch submission; it is priced
# as ``chat_completion`` and admitted as the sum of its items.
PROVIDER_BATCH_DISPATCH_OPERATION = "provider_batch"


@dataclass(frozen=True, slots=True)
class ProviderChargePlan:
    """Immutable billing identity and optional captured provider rate card."""

    installation_id: str | None
    billing_scope_id: str
    credential_version_id: str
    provider: str
    operation: str
    effective_at: datetime
    request_dimensions: Mapping[str, str]
    rate_card: ProviderRateCard | None = None
    # The single prompt-cache TTL this request's cache_control markers asked
    # for, read from the markers placed at the dispatch boundary. Settlement prices an
    # aggregate cache-write with no provider TTL split at this TTL. ``None``
    # (mixed markers, or a path that emits none) leaves such a charge unknown.
    requested_cache_write_ttl: str | None = None
    pricing_authority: Literal["provider_rate_card", "extension_model_spec"] = "provider_rate_card"
    extension_pricing_digest: str | None = None
    requires_price_snapshot: bool = False

    @property
    def rate_card_id(self) -> str | None:
        return self.rate_card.rate_card_id if self.rate_card is not None else None


def require_provider_execution_accounting(*, enabled: bool, tenant_id: str | None) -> None:
    """Reject paid production dispatches that cannot own durable execution spend."""
    if not enabled:
        raise LLMUsageAccountingError("Provider execution spend accounting cannot be disabled")
    if not isinstance(tenant_id, str) or not tenant_id:
        raise LLMUsageAccountingError("Paid provider execution requires a tenant_id")
    from framework.database.connection import get_current_tenant, validate_tenant_name

    if validate_tenant_name(tenant_id) != tenant_id or get_current_tenant() not in (None, tenant_id):
        raise LLMUsageAccountingError("Provider accounting tenant differs from the active tenant context")


def _preflight_provider_rate_card(
    *,
    rate_card: ProviderRateCard,
    model: str,
    operation: str,
    request_dimensions: Mapping[str, str],
    preserve_exact_bedrock_model: bool = False,
) -> dict[str, str]:
    """Prove every meter that must be exactly priceable is, before dispatch.

    ``input_tokens`` and ``output_tokens`` are mandatory: no other published
    number bounds them, so a card without them cannot price the request at all
    and the request must not go out. The cache meters are deliberately not
    mandatory -- a card carries no entry for an operation the provider publishes
    no rate for, and settlement bounds those tokens at their conservative
    ceiling and flags the charge. Requiring them here would refuse dispatch for
    every model whose provider simply does not sell cache creation.
    """
    priced_model = (
        bedrock_pricing_model_id(model)
        if get_model_provider(model, default=None) == BEDROCK_PROVIDER_ID and not preserve_exact_bedrock_model
        else get_canonical_model_id(model) or model
    )
    operation_entries = rate_card.entries_for_model_operation(priced_model, operation)
    meters = {entry.meter for entry in operation_entries}
    mandatory_meters = {
        "chat_completion": {"input_tokens", "output_tokens"},
        "embedding": {"input_tokens"},
        "tts": {"input_characters"},
        "image_generation": {"input_tokens", "output_tokens", "output_image_tokens"},
    }.get(operation, set())
    if operation == "rerank":
        rerank_meters = meters & {"input_tokens", "search_queries"}
        if not rerank_meters:
            raise ModelPricingMissingError(model)
        mandatory_meters.update(rerank_meters)
    if not mandatory_meters.issubset(meters):
        raise ModelPricingMissingError(model)

    resolved_dimensions = dict(request_dimensions)
    if "service_tier" not in resolved_dimensions and any(
        entry.dimensions.get("service_tier") == "default"
        for entry in operation_entries
        if entry.meter in mandatory_meters
    ):
        resolved_dimensions["service_tier"] = "default"
    try:
        while True:
            additions: dict[str, str] = {}
            for meter in mandatory_meters:
                candidates = tuple(
                    entry
                    for entry in operation_entries
                    if entry.meter == meter
                    and all(
                        key not in resolved_dimensions or resolved_dimensions[key] == value
                        for key, value in entry.dimensions.items()
                    )
                )
                if not candidates:
                    raise ModelPricingMissingError(model)
                if any(
                    all(
                        key in resolved_dimensions or key in DYNAMIC_PROVIDER_RATE_DIMENSIONS
                        for key in entry.dimensions
                    )
                    for entry in candidates
                ):
                    continue
                unresolved_assignments = {
                    tuple(
                        sorted(
                            (key, value)
                            for key, value in entry.dimensions.items()
                            if key not in resolved_dimensions and key not in DYNAMIC_PROVIDER_RATE_DIMENSIONS
                        )
                    )
                    for entry in candidates
                }
                if len(unresolved_assignments) != 1:
                    raise ModelPricingMissingError(model)
                for key, value in next(iter(unresolved_assignments)):
                    if key in additions and additions[key] != value:
                        raise ModelPricingMissingError(model)
                    additions[key] = value
            if not additions:
                break
            resolved_dimensions.update(additions)

        dynamic_values: dict[str, set[str]] = {}
        for entry in operation_entries:
            if entry.meter in mandatory_meters and all(
                key not in resolved_dimensions or resolved_dimensions[key] == value
                for key, value in entry.dimensions.items()
            ):
                for key, value in entry.dimensions.items():
                    if key in DYNAMIC_PROVIDER_RATE_DIMENSIONS and key not in resolved_dimensions:
                        dynamic_values.setdefault(key, set()).add(value)
        dynamic_keys = sorted(dynamic_values)
        dynamic_combinations = itertools.product(*(sorted(dynamic_values[key]) for key in dynamic_keys))
        for combination in dynamic_combinations:
            dimensions = {**resolved_dimensions, **dict(zip(dynamic_keys, combination, strict=True))}
            for meter in mandatory_meters:
                price_provider_rate_card(
                    rate_card=rate_card,
                    model=priced_model,
                    operation=operation,
                    request_dimensions=dimensions,
                    meter_quantities={meter: Decimal(0)},
                )
    except ProviderRateCardPricingError as exc:
        raise ModelPricingMissingError(model) from exc
    return resolved_dimensions


def _code_catalog_rate_card(*, model: str, provider: str, operation: str = "chat_completion") -> ProviderRateCard:
    try:
        return code_catalog_rate_card(model=model, provider=provider, operation=operation)
    except (KeyError, ProviderRateCardPricingError) as exc:
        raise ModelPricingMissingError(model) from exc


async def capture_provider_charge_plan(
    *,
    model: str,
    operation: str,
    credentials: Any,
    effective_at: datetime,
    request_dimensions: Mapping[str, str] | None = None,
    requested_cache_write_ttl: str | None = None,
    tenant_id: str | None = None,
) -> ProviderChargePlan:
    """Capture the immutable rate schedule in effect before provider dispatch."""
    billing_scope_id = getattr(credentials, "billing_scope_id", None)
    credential_version_id = getattr(credentials, "credential_version_id", None)
    if not isinstance(billing_scope_id, str) or not billing_scope_id:
        raise LLMUsageAccountingError("Resolved provider credentials omitted billing_scope_id")
    if not isinstance(credential_version_id, str) or not credential_version_id:
        raise LLMUsageAccountingError("Resolved provider credentials omitted credential_version_id")
    if effective_at.tzinfo is None or effective_at.utcoffset() is None:
        raise ValueError("Provider charge plan effective_at must be timezone-aware")
    provider = get_model_provider(model)
    if not provider:
        raise LLMUsageAccountingError(f"Cannot identify provider billing scope for model {model!r}")
    dimensions = dict(request_dimensions or {})
    if any(type(key) is not str or type(value) is not str or not key or not value for key, value in dimensions.items()):
        raise ValueError("Provider charge plan dimensions must be non-empty strings")

    canonical_model = get_canonical_model_id(model) or model
    try:
        extension_selection = select_extension_model_pricing_authority(
            model_id=canonical_model,
            operation=operation,
            effective_at=effective_at,
        )
    except ExtensionModelPricingNotEffectiveError as exc:
        raise ModelPricingMissingError(model) from exc
    extension_provenance = extension_selection.provenance if extension_selection is not None else None
    extension_owned_bedrock_pricing = extension_selection is not None
    use_extension_pricing = extension_selection is not None and extension_selection.authority == "extension_model_spec"
    rate_card = None
    if extension_owned_bedrock_pricing:
        if not tenant_id:
            raise LLMUsageAccountingError("Extension-owned Bedrock dispatch requires a tenant_id")
        credential_mode = getattr(credentials, "billing_scope_kind", None)
        if credential_mode not in {"platform", "byo"}:
            raise LLMUsageAccountingError("Extension-owned Bedrock dispatch requires an exact credential mode")
        # This control-plane probe proves that the exact inference profile is
        # active and visible to the same credential version that will pay for
        # the request. It is deliberately not described as InvokeModel
        # authorization: AWS evaluates that separate permission only when the
        # runtime request is made.
        try:
            accessible_ids = await get_tenant_llm_service().get_bedrock_accessible_model_ids(
                tenant_id,
                model_ids=[canonical_model],
                credential_mode=credential_mode,
                resolved_credentials=credentials,
            )
        except Exception as exc:
            raise LLMUsageAccountingError(
                f"Exact Bedrock inference-profile discovery could not be verified for {canonical_model!r}"
            ) from exc
        if canonical_model not in accessible_ids:
            raise LLMUsageAccountingError(
                f"Exact Bedrock inference profile is not active or visible for {canonical_model!r}"
            )
    if use_extension_pricing:
        try:
            rate_card = build_extension_model_spec_rate_card(
                model_id=canonical_model,
                operation=operation,
                provenance=extension_provenance,
            )
        except ExtensionModelPricingProvenanceMismatchError as exc:
            raise ModelPricingMissingError(model) from exc
        if rate_card is None:
            raise ModelPricingMissingError(model)
    elif not requires_exact_provider_cost_receipt(model):
        rate_card = _code_catalog_rate_card(model=model, provider=provider, operation=operation)
    if rate_card is not None:
        dimensions = _preflight_provider_rate_card(
            rate_card=rate_card,
            model=model,
            operation=operation,
            request_dimensions=dimensions,
            preserve_exact_bedrock_model=use_extension_pricing,
        )
    if provider == BEDROCK_PROVIDER_ID and operation == "chat_completion":
        if rate_card is None:
            raise ModelPricingMissingError(model)
        dispatch_spec = get_model_spec(model)
        if dispatch_spec is None:
            raise ModelPricingMissingError(model)
        try:
            priced_model = canonical_model if use_extension_pricing else bedrock_pricing_model_id(model)
            standard_dimensions = {**dimensions, "long_context_tier": "standard"}
            required_meters = [
                ("input_tokens", standard_dimensions),
                ("output_tokens", standard_dimensions),
                ("cached_input_tokens", standard_dimensions),
            ]
            required_meters.extend(
                ("cache_write_input_tokens", {**standard_dimensions, "cache_ttl": ttl})
                for ttl in sorted(dispatch_spec.supported_prompt_cache_ttls)
            )
            for meter, meter_dimensions in required_meters:
                price_provider_rate_card(
                    rate_card=rate_card,
                    model=priced_model,
                    operation=operation,
                    request_dimensions=meter_dimensions,
                    meter_quantities={meter: Decimal(1)},
                )
        except (KeyError, BedrockBillingDimensionError, ProviderRateCardPricingError) as exc:
            raise ModelPricingMissingError(model) from exc

    charge_plan = ProviderChargePlan(
        installation_id=None,
        billing_scope_id=billing_scope_id,
        credential_version_id=credential_version_id,
        provider=provider,
        operation=operation,
        effective_at=effective_at,
        request_dimensions=dimensions,
        rate_card=rate_card,
        requested_cache_write_ttl=requested_cache_write_ttl,
        pricing_authority="extension_model_spec" if use_extension_pricing else "provider_rate_card",
        extension_pricing_digest=(extension_provenance.content_digest if use_extension_pricing else None),
        requires_price_snapshot=extension_owned_bedrock_pricing,
    )
    return charge_plan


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


@dataclass(frozen=True, slots=True)
class _ProviderBudgetAttempt:
    manager: ProviderAttemptBudgetManager
    admitted: AdmittedBudgetAttempt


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


async def close_litellm_request_cache() -> None:
    """Disconnect LiteLLM's process-wide request cache and remove its callbacks."""
    cache = getattr(_litellm_any, "cache", None)
    try:
        disconnect = getattr(cache, "disconnect", None)
        if callable(disconnect):
            result = disconnect()
            if inspect.isawaitable(result):
                await result
    finally:
        disable_cache = getattr(_litellm_any, "disable_cache", None)
        if callable(disable_cache):
            disable_cache()


def _llmobs_payloads_enabled() -> bool:
    return llmobs_active() or getattr(annotation_context, "__module__", "") != "framework.observability.llmobs"


def _budget_key(tenant_id: str) -> str:
    month = datetime.now(timezone.utc).strftime("%Y-%m")
    return f"budget_reservation:{tenant_id}:{month}"


def _user_budget_key(tenant_id: str, user_id: str) -> str:
    return f"budget_reservation:user:{tenant_id}:{user_id}:{datetime.now(timezone.utc).strftime('%Y-%m')}"


class BudgetEnforcementUnavailable(RuntimeError):
    """Raised when budget enforcement cannot run because Redis is not configured.

    Enabled budget enforcement is fail-closed: without the shared Redis
    reservation store, enforced LLM and embedding requests cannot dispatch. Inherits from
    :class:`RuntimeError` so call sites that catch ``RuntimeError`` keep
    working. The FastAPI handler in ``app/asgi.py`` maps this to an actionable
    503 instead of a generic 500.
    """


def _require_budget_redis() -> Any:
    redis_client = _get_budget_redis()
    if redis_client is None:
        raise BudgetEnforcementUnavailable(
            "Budget enforcement requires Redis but no budget Redis client is available (REDIS_URL is "
            "unset or the client could not be created); LLM and embedding requests are refused "
            "fail-closed. Configure REDIS_URL to restore service."
        )
    return redis_client


async def get_live_budget_reservation_balances(
    tenant_id: str,
    user_ids: list[str] | None = None,
) -> tuple[Decimal, dict[str, Decimal]]:
    """Return outstanding reservation balances for admin diagnostics.

    These values are enforcement internals only. They are additive to recorded
    spend at request-gating time and must not be shown as customer-facing spend.
    """
    tenant_key = _budget_key(tenant_id)
    requested_user_ids = set(user_ids or [])
    month = datetime.now(timezone.utc).strftime("%Y-%m")
    user_prefix = f"budget_reservation:user:{tenant_id}:"
    r = _require_budget_redis()
    user_keys: dict[str, str] = {}
    if hasattr(r, "scan_iter"):
        # Redis defaults SCAN to about ten keys per round trip. Retain orphan
        # discovery, but avoid thousands of network trips on shared instances.
        async for raw_key in r.scan_iter(match=f"{user_prefix}*:{month}", count=1000):
            key = raw_key.decode() if isinstance(raw_key, bytes) else str(raw_key)
            if not key.startswith(user_prefix) or not key.endswith(f":{month}"):
                continue
            user_id = key[len(user_prefix) : -(len(month) + 1)]
            if user_id and user_id == user_id.strip():
                user_keys[user_id] = key
    for user_id in requested_user_ids:
        user_keys.setdefault(user_id, _user_budget_key(tenant_id, user_id))
    keys = [tenant_key, *user_keys.values()]
    values = []
    for start in range(0, len(keys), 1000):
        batch = keys[start : start + 1000]
        batch_values = await r.mget(batch)
        if len(batch_values) != len(batch):
            raise RuntimeError("Budget reservation Redis response shape is invalid")
        values.extend(batch_values)
    try:
        tenant_value = Decimal(str(values[0] or 0))
        user_values = {user_id: Decimal(str(values[index] or 0)) for index, user_id in enumerate(user_keys, start=1)}
    except (TypeError, ValueError, ArithmeticError) as exc:
        raise RuntimeError("Budget reservation Redis response contains malformed values") from exc
    if (
        not tenant_value.is_finite()
        or tenant_value < 0
        or any(not value.is_finite() or value < 0 for value in user_values.values())
    ):
        raise RuntimeError("Budget reservation Redis response contains non-finite or negative values")
    return tenant_value, user_values


async def _recorded_monthly_usage_spends(tenant_id: str | None, user_id: str | None) -> tuple[Decimal, Decimal]:
    """Return tenant and user month-to-date spend."""
    if not tenant_id:
        return Decimal(0), Decimal(0)

    from framework.database.connection import get_current_tenant, tenant_context

    if get_current_tenant() not in (None, tenant_id):
        raise LLMUsageAccountingError("Usage tenant differs from the active tenant context")
    try:
        async with _accounting_db_semaphore(tenant_id):
            if get_current_tenant() == tenant_id:
                return await _recorded_monthly_usage_spends_in_current_tenant(tenant_id, user_id)
            async with tenant_context(tenant_id):
                return await _recorded_monthly_usage_spends_in_current_tenant(tenant_id, user_id)
    except Exception as exc:
        logger.error(
            f"Recorded LLM spend lookup failed for tenant {tenant_id}; refusing budget enforcement: {exc}",
            event="budget.recorded_spend_lookup_failed",
            data={"tenant": tenant_id, "has_user_id": bool(user_id), "error": str(exc)},
            exc_info=True,
        )
        raise RuntimeError("Recorded LLM spend is unavailable; refusing budget enforcement") from exc


async def _recorded_monthly_usage_spends_in_current_tenant(
    tenant_id: str,
    user_id: str | None,
) -> tuple[Decimal, Decimal]:
    """Read month-to-date spend from the one module that owns the question.

    ``framework.billing.monthly_spend`` is the single owner: the preflight here
    and the admin enforcement diagnostics must never disagree about what a
    tenant has spent, so they share its CTE rather than each carrying a copy of
    the query. It counts every ledger row in the month whatever accounting
    contract wrote it -- filtering on ``accounting_contract_version`` would read
    every pre-cutover row as zero on the deploy that raises the version,
    silently releasing every budget cap until a full month of new rows
    accumulates.
    """
    from framework.billing.monthly_spend import recorded_and_pending_month_spend
    from framework.database.connection import get_database

    now = datetime.now(timezone.utc)
    month_start = datetime(now.year, now.month, 1, tzinfo=timezone.utc)
    db = await get_database()
    async with db.async_session_factory() as session:
        return await recorded_and_pending_month_spend(
            session,
            tenant_name=tenant_id,
            month_start=month_start,
            user_id=user_id,
        )


def _redis_amount_to_decimal(value: object) -> Decimal:
    """Read one Redis-returned budget amount back as an exact Decimal.

    Redis returns the script's numbers as byte strings of their decimal
    rendering, so parsing the text keeps whatever precision Redis actually
    holds instead of routing it through a second float conversion.
    """
    text = value.decode() if isinstance(value, bytes) else str(value)
    return Decimal(text)


async def _reserve_budget_amount(
    key: str,
    *,
    cap: Decimal,
    recorded_spend: Decimal,
    reservation_id: str | None = None,
) -> tuple[bool, Decimal, Decimal]:
    """Atomically reserve one request, retrying ambiguous Redis responses by lease ID.

    One server-side script does the whole read-decide-write, so a concurrent
    reservation cannot interleave and no WATCH retry loop is needed. Redis
    arithmetic is float64, so the reservation counter is float64: it is an
    in-flight admission gate, not the ledger. Authoritative spend is re-read
    from the database on every preflight (see ``recorded_and_pending_month_spend``),
    so rounding here cannot accumulate. Money that gets persisted stays Decimal
    end to end -- the conversion is confined to this Redis boundary.
    """
    reservation_id = reservation_id or uuid.uuid4().hex
    r = _require_budget_redis()
    last_exc: BaseException | None = None
    for attempt in range(1, 4):
        try:
            result = await r.eval(
                """
                    local key = KEYS[1]
                    local recorded = tonumber(ARGV[1])
                    local cap = tonumber(ARGV[2])
                    local desired = tonumber(ARGV[3])
                    local ttl = tonumber(ARGV[4])
                    local lease_key = KEYS[2]
                    local existing = redis.call('GET', lease_key)
                    if existing then
                      if existing == 'released' then
                        return {0, tostring(recorded + tonumber(redis.call('GET', key) or '0')), '0'}
                      end
                      return {1, tostring(recorded + tonumber(redis.call('GET', key) or '0')), existing}
                    end
                    local reservation_current = tonumber(redis.call('GET', key) or '0')
                    local current = recorded + reservation_current
                    if current >= cap then
                      return {0, tostring(current), '0'}
                    end
                    local amount = desired
                    local remaining = cap - current
                    if amount > remaining then amount = remaining end
                    if amount < 0 then amount = 0 end
                    if amount > 0 then
                      redis.call('SET', lease_key, amount, 'EX', ttl)
                      reservation_current = redis.call('INCRBYFLOAT', key, amount)
                      redis.call('EXPIRE', key, ttl)
                      current = recorded + reservation_current
                    end
                    return {1, tostring(current), tostring(amount)}
                    """,
                2,
                key,
                f"{key}:lease:{reservation_id}",
                float(max(recorded_spend, Decimal(0))),
                float(cap),
                LLM_BUDGET_RESERVATION_USD,
                _BUDGET_KEY_TTL,
            )
            admitted = bool(int(result[0]))
            return admitted, _redis_amount_to_decimal(result[1]), _redis_amount_to_decimal(result[2])
        except Exception as exc:  # noqa: BLE001 - retry the same ID after an indeterminate mutation.
            last_exc = exc
            if attempt < 3:
                base_delay = 0.05 * attempt
                await asyncio.sleep(base_delay + random.uniform(0, base_delay))

    logger.error(
        f"Redis budget reservation failed for key={key}; the same lease ID failed after retries: {last_exc}",
        event="budget.reservation.redis_failed",
        data={"budget_key": key, "reservation_id": reservation_id, "error": str(last_exc)},
    )
    raise RuntimeError("Redis budget reservation failed") from last_exc


async def _release_budget_reservation(reservation: _BudgetReservation) -> bool:
    """Release one reservation lease and decrement its counter in a single script.

    Atomic server-side, so a release cannot lose a concurrent reservation the
    way a WATCH/MULTI loop can only retry around.
    """
    r = _require_budget_redis()
    try:
        result = await r.eval(
            """
                local key = KEYS[1]
                local lease_key = KEYS[2]
                local amount = redis.call('GET', lease_key)
                if not amount then
                  return 0
                end
                if amount == 'released' then
                  return 1
                end
                local current = tonumber(redis.call('GET', key) or '0') - tonumber(amount)
                if current <= 0 then
                  redis.call('DEL', key)
                else
                  redis.call('SET', key, current, 'EX', tonumber(ARGV[1]))
                end
                redis.call('SET', lease_key, 'released', 'EX', tonumber(ARGV[1]))
                return 1
                """,
            2,
            reservation.key,
            reservation.lease_key,
            _BUDGET_KEY_TTL,
        )
        return bool(int(result))
    except Exception as exc:  # noqa: BLE001 - do not hide an indeterminate Redis mutation.
        logger.error(
            f"Redis budget lease release failed for key={reservation.key}: {exc}",
            event="budget.adjustment.redis_failed",
            data={
                "budget_key": reservation.key,
                "reservation_id": reservation.reservation_id,
                "error": str(exc),
            },
        )
        raise RuntimeError("Redis budget lease release failed") from exc


async def _adjust_budget_counter_with_retry(
    reservation: _BudgetReservation,
    *,
    model: str | None = None,
    operation: str | None = None,
    attempts: int = 3,
) -> bool:
    last_exc: BaseException | None = None
    for attempt in range(1, attempts + 1):
        try:
            if await _release_budget_reservation(reservation):
                return True
            last_exc = RuntimeError("Budget reservation lease is missing or expired")
        except Exception as exc:  # noqa: BLE001 - bounded cleanup retry preserves provider responses.
            last_exc = exc
        if attempt < attempts:
            base_delay = 0.05 * attempt
            await asyncio.sleep(base_delay + random.uniform(0, base_delay))

    logger.error(
        f"Failed to release LLM budget reservation after {attempts} attempts; "
        f"reservation may remain until TTL: {last_exc}",
        event="llm.budget_reservation_release.retry_exhausted",
        data={
            "budget_key": reservation.key,
            "amount": reservation.amount,
            "model": model,
            "operation": operation,
            "attempts": attempts,
        },
    )
    return False


async def _adjust_budget_counter_with_retry_or_raise(
    reservation: _BudgetReservation,
    *,
    model: str | None = None,
    operation: str | None = None,
    attempts: int = 3,
) -> None:
    """Fail-hard release path for pre-provider rollback and direct caller cleanup."""
    released = await _adjust_budget_counter_with_retry(
        reservation,
        model=model,
        operation=operation,
        attempts=attempts,
    )
    if not released:
        raise RuntimeError("Budget reservation release retry exhausted")


async def _release_budget_reservation_bundle(
    reservations: _BudgetReservationBundle | None,
    *,
    model: str | None = None,
    operation: str | None = None,
    raise_on_exhaustion: bool = True,
) -> bool:
    if reservations is None:
        return False
    if reservations.accounting_failed or reservations.release_delegated:
        # A successful provider call whose usage could not be durably enqueued
        # must keep its lease as the fail-closed backstop. Once usage *is*
        # durably enqueued, its transactional release intent owns the lease;
        # direct cleanup must not race that outbox handler.
        return True
    released = True
    for reservation in (reservations.tenant, reservations.user):
        if reservation is None:
            continue
        if raise_on_exhaustion:
            await _adjust_budget_counter_with_retry_or_raise(reservation, model=model, operation=operation)
            reservation_released = True
        else:
            reservation_released = await _adjust_budget_counter_with_retry(
                reservation,
                model=model,
                operation=operation,
            )
        released = released and reservation_released
    return released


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
            f"Could not record the unknown charge for model {error.model_name!r}: {record_error}",
            event="llm.cost_computation.unknown_charge_record_failed",
            data={"model": error.model_name, "error_type": type(error).__name__},
        )


async def _release_budget_after_accounting_error(
    reservations: _BudgetReservationBundle,
    *,
    error: LLMUsageAccountingError,
    model: str,
    operation: str,
) -> None:
    if isinstance(error, ProviderChargeUnknownError):
        reservations.accounting_failed = True
    if reservations.has_reservations and not reservations.accounting_failed:
        await await_cancellation_safe(
            _release_budget_reservation_bundle(
                reservations,
                model=model,
                operation=operation,
                raise_on_exhaustion=False,
            )
        )


def _rate_limit_key(*, scope: str, tenant_id: str, user_id: str | None = None, now: float | None = None) -> str:
    # `now is None` (not `now or ...`) so deterministic test callers passing
    # `now=0.0` or another window-aligned float get pinned to that window
    # instead of silently falling back to wall clock.
    current_time = time.time() if now is None else now
    window = int(current_time // _RATE_LIMIT_WINDOW_SECONDS)
    user_segment = f":{user_id}" if user_id else ""
    return f"rate_limit:llm:{scope}:{tenant_id}{user_segment}:{window}"


def next_month_reset_utc(now: datetime | None = None) -> datetime:
    """First instant of the next calendar month in UTC — the rollover
    point for ``_budget_key``. Calendar-aligned, not 30-day rolling.
    """
    reference = now or datetime.now(timezone.utc)
    year = reference.year + (1 if reference.month == 12 else 0)
    month = 1 if reference.month == 12 else reference.month + 1
    return datetime(year, month, 1, tzinfo=timezone.utc)


class LLMUsageAccountingError(RuntimeError):
    """Raised when a billable provider call cannot be durably recorded."""


class TenantBudgetExceeded(RuntimeError):
    """Raised by :func:`check_and_reserve_tenant_capacity` when a tenant hits its monthly cap.

    Inherits from :class:`RuntimeError` (not bare :class:`Exception`) so that
    pre-existing call sites that catch ``RuntimeError`` for the over-budget
    case keep working — the budget check raised plain ``RuntimeError`` before
    the typed exception landed, and any catcher that hadn't migrated to the
    new type would silently start propagating uncaught 500s.

    **Public contract.** Callers (and the FastAPI exception handler in
    ``app/asgi.py``) inspect attributes on this class to build the 429
    response. Do not rename fields or swap the exception type without a
    coordinated migration.

    Attributes:
        tenant_id: Tenant whose cap was hit.
        current_spend: Month-to-date spend in USD at check time.
        limit: Effective cap in USD (per-tenant override or env fallback).
        period: Budget window label — always ``"month"`` today.
        period_resets_at: UTC datetime when the window rolls over.
    """

    def __init__(
        self,
        *,
        tenant_id: str,
        current_spend: Decimal,
        limit: Decimal,
        period: str = "month",
        period_resets_at: datetime | None = None,
    ) -> None:
        self.tenant_id = tenant_id
        self.current_spend = current_spend
        self.limit = limit
        self.period = period
        self.period_resets_at = period_resets_at or next_month_reset_utc()
        super().__init__(
            f"Tenant '{tenant_id}' LLM budget exceeded: "
            f"${current_spend:.2f} of ${limit:.2f} "
            f"(resets {self.period_resets_at.isoformat()})"
        )


class UserBudgetExceeded(RuntimeError):
    """Raised when an authenticated user's monthly LLM cap is exhausted."""

    def __init__(
        self,
        *,
        tenant_id: str,
        user_id: str,
        current_spend: Decimal,
        limit: Decimal,
        period: str = "month",
        period_resets_at: datetime | None = None,
    ) -> None:
        self.tenant_id = tenant_id
        self.user_id = user_id
        self.current_spend = current_spend
        self.limit = limit
        self.period = period
        self.period_resets_at = period_resets_at or next_month_reset_utc()
        super().__init__(
            f"User '{user_id}' LLM budget exceeded for tenant '{tenant_id}': "
            f"${current_spend:.2f} of ${limit:.2f} "
            f"(resets {self.period_resets_at.isoformat()})"
        )


class BudgetLimitReached(RuntimeError):
    """An applicable provider-extensible budget counter reached its hard cap."""

    def __init__(self, *, period_resets_at: datetime | None = None) -> None:
        self.period_resets_at = period_resets_at or next_month_reset_utc()
        super().__init__("An applicable monthly LLM budget has been reached")


class RunBudgetReached(RuntimeError):
    """The run's own spend cap denied the call before dispatch; no monthly cap was the reason."""

    def __init__(self) -> None:
        super().__init__(
            "Not enough unreserved budget for this provider call. "
            "The run cap includes settled charges and pending reservations. No provider request was sent."
        )


class UserBudgetLimitReached(BudgetLimitReached):
    """The caller's own monthly cap, not the funder's, refused the request before dispatch."""


# Provider HTTP statuses that reject a request before any generation runs:
# invalid request, auth, OpenRouter's insufficient credits, permission/moderation,
# unknown model, request too large, validation, and rate limiting. 408 and 5xx
# can follow billed work, so they never prove zero spend.
_NO_SPEND_PROVIDER_STATUSES = frozenset({400, 401, 402, 403, 404, 413, 422, 429})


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


def provider_rejection_proves_no_spend(error: BaseException) -> bool:
    """Return whether the provider's response status proves generation never started.

    Only the status of the HTTP response itself counts, which the transport
    raises as ``httpx.HTTPStatusError`` somewhere in the exception chain. An
    error event inside an accepted (200) stream carries the same numeric code
    but arrives after the provider took the request, and LiteLLM re-labels
    classes (an OpenAI 500 surfaces as ``BadRequestError``), so neither the
    exception class nor its ``status_code`` is evidence.
    """
    seen: set[int] = set()
    current: BaseException | None = error
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if isinstance(current, httpx.HTTPStatusError):
            return current.response.status_code in _NO_SPEND_PROVIDER_STATUSES
        current = current.__cause__ or current.__context__
    return False


async def _record_failed_provider_attempt(
    *,
    tenant_id: str | None,
    context: Any | None,
    model: str,
    usage_event_key: str,
    duration_ms: int,
    error_type: str,
    operation: str,
    stream: bool,
    reasoning_effort: str | None,
    provider_started: bool,
    no_spend_proven: bool,
    provider_request_id: str | None,
    budget_reservations: _BudgetReservationBundle | None,
    provider_dispatch_attempt: ProviderDispatchAttempt | None = None,
    billing_provider: str | None = None,
    requested_model_name: str | None = None,
    resolved_model_name: str | None = None,
    served_model_name: str | None = None,
) -> bool:
    if not provider_started and provider_dispatch_attempt is None:
        # Preparation/admission failed before the caller obtained an attempt.
        # There is no provider receipt to persist. Admission owns any prepared
        # attempt's rejection; a synthetic usage row would conflict with it.
        return False
    metadata = {
        "operation": operation,
        "stream": stream,
        "reasoning_effort": reasoning_effort if isinstance(reasoning_effort, str) else None,
    }
    if provider_started and not no_spend_proven:
        # The provider may have completed billable work after the connection
        # failed. Keep the durable dispatch evidence and delegated admission
        # hold until its stale-attempt lifecycle runs; booking a local estimate
        # or erasing the attempt would both misstate exact execution spend.
        if provider_dispatch_attempt is not None:
            await record_provider_dispatch_unknown(provider_dispatch_attempt, reason=error_type)
        del provider_request_id, budget_reservations
        return False
    return await _record_llm_usage_event(
        tenant_id=tenant_id,
        context=context,
        model=model,
        input_tokens=0,
        output_tokens=0,
        cached_tokens=0,
        cache_write_tokens=0,
        usage_event_key=usage_event_key,
        duration_ms=duration_ms,
        success=False,
        error_type=error_type,
        metadata=metadata,
        budget_reservations=budget_reservations,
        provider_dispatch_attempt=provider_dispatch_attempt,
        billing_provider=billing_provider,
        requested_model_name=requested_model_name,
        resolved_model_name=resolved_model_name,
        served_model_name=served_model_name,
    )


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


class ModelPricingMissingError(LLMUsageAccountingError):
    """Raised when cost-tracked chat traffic targets an unpriced model."""

    def __init__(self, model_name: str) -> None:
        self.model_name = model_name
        super().__init__(f"Model {model_name!r} is missing pricing in the AgentFlow model registry")


class ProviderChargeUnknownError(LLMUsageAccountingError):
    """The request was dispatched and may have been charged, but its charge is unknown.

    Unlike :class:`ModelPricingMissingError`, which refuses before dispatch, this
    is raised only after dispatch. The budget hold stays in place as the spend
    backstop and the outcome is uncertain, never "no charge".
    """

    def __init__(self, model_name: str, message: str) -> None:
        self.model_name = model_name
        super().__init__(message)


class ProviderCostReceiptMissingError(ProviderChargeUnknownError):
    """Raised when a provider-authoritative route omits its exact request charge."""

    def __init__(self, model_name: str) -> None:
        super().__init__(
            model_name,
            f"Provider did not return an exact cost receipt for model {model_name!r}; spend was not recorded",
        )


class ProviderBillableUsageMissingError(ProviderChargeUnknownError):
    """Raised when a rate-card provider omits authoritative billable usage."""

    def __init__(self, model_name: str) -> None:
        super().__init__(
            model_name, f"Provider did not return billable usage for model {model_name!r}; spend was not recorded"
        )


class ProviderServiceTierMissingError(LLMUsageAccountingError):
    """Raised when an automatic service tier cannot be identified exactly."""

    def __init__(self, model_name: str) -> None:
        self.model_name = model_name
        super().__init__(f"Provider did not report the actual service tier for model {model_name!r}")


class StreamTokenCountingError(ProviderChargeUnknownError):
    """Raised when the tiktoken fallback fails on a completed streaming turn.

    The provider returned no usage object, so manual token counting is the
    only accounting source. Swallowing the failure would record a real
    completion as ``input_tokens=0, cost=0``, so it is surfaced instead.
    """

    def __init__(self, model_name: str) -> None:
        super().__init__(
            model_name, f"Fallback token counting failed for model {model_name!r} on a completed streaming turn"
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

    def __init__(self, model_name: str, timeout_seconds: float, stage: str) -> None:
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
    an adapted chunk while it accumulates function-call argument deltas
    (flushed only at stream end) and during reasoning episodes that carry no
    summary text. Measuring idleness against *adapted* chunks would declare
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
    timeout: float,
    stage: str,
    responses_event_heartbeat: _ResponsesEventHeartbeat | None,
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
                raise StreamIdleTimeout(model, timeout, stage)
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


async def _scoped_budget_cap(
    tenant_id: str,
    read_cap: Callable[[], Awaitable[float]],
    *,
    scope_label: str,
    event: str,
    log_data: dict[str, Any],
) -> Decimal:
    """Read a monthly cap with the tenant DB scope forced to ``tenant_id``.

    ``tenant_id`` is what the caller resolved from
    :func:`framework.context.tool_context.get_tenant_id` (the
    ``current_tenant_id`` ContextVar), while the DB read goes through
    :func:`framework.database.connection.get_database`, which keys on the
    sibling ``_current_tenant`` ContextVar. Auth middleware sets both together;
    background callers may supply their explicit tenant without request context.
    A conflicting bound tenant is rejected before any database access.
    """
    # Import locally to avoid a module-load cycle: the config services import
    # from framework.database.connection, which (indirectly, via lifespan
    # startup) imports from framework.llm.litellm_service.
    from framework.database.connection import get_current_tenant, tenant_context

    db_tenant = get_current_tenant()
    if db_tenant is not None and db_tenant != tenant_id:
        raise LLMUsageAccountingError("Budget tenant differs from the active tenant context")
    if db_tenant == tenant_id:
        return Decimal(str(await read_cap()))
    logger.warning(
        f"Tenant ContextVar mismatch resolving {scope_label}; "
        f"using explicit tenant DB scope. "
        f"tool_context tenant_id={tenant_id!r}, db connection tenant={db_tenant!r}",
        event=event,
        data={"tool_context_tenant": tenant_id, "db_connection_tenant": db_tenant, **log_data},
    )
    async with tenant_context(tenant_id):
        return Decimal(str(await read_cap()))


async def _tenant_budget_cap(tenant_id: str) -> Decimal:
    """Resolve the per-tenant monthly LLM cap.

    Single source of truth lives in
    :func:`framework.services.tenant_config_service.get_tenant_monthly_cap`
    so admin-dashboard reporting and enforcement can't drift apart.
    Reads go through a short-TTL cache because this runs in the LLM hot path.
    """
    from framework.services.tenant_config_service import get_tenant_monthly_cap

    return await _scoped_budget_cap(
        tenant_id,
        get_tenant_monthly_cap,
        scope_label="budget cap",
        event="budget.cap.context_mismatch",
        log_data={},
    )


async def _user_budget_cap(tenant_id: str, user_id: str) -> Decimal:
    """Resolve the per-user monthly LLM cap; database failures propagate."""
    from framework.services.user_budget_service import get_user_monthly_cap

    return await _scoped_budget_cap(
        tenant_id,
        lambda: get_user_monthly_cap(user_id),
        scope_label="user budget cap",
        event="user_budget.cap.context_mismatch",
        log_data={"user_id": user_id},
    )


async def _rollback_budget_reservation_amount(key: str | None, amount: Decimal, reservation_id: str) -> None:
    if key is not None and amount > 0:
        await _release_budget_reservation(_BudgetReservation(key=key, amount=amount, reservation_id=reservation_id))


async def _release_unconfirmed_budget_lease(key: str | None, reservation_id: str) -> None:
    """Best-effort release of a lease whose reserve attempt failed indeterminately.

    A reserve that exhausted retries may still have committed server-side (the
    mutation applied but every response was lost), leaving the counter
    incremented and the lease active until TTL. Release is idempotent — a
    missing lease is a no-op and a committed one is returned to the counter and
    tombstoned — so releasing here can never over-release. Never raises: the
    caller is already surfacing the reserve failure and the lease TTL remains
    the backstop if this release also fails.
    """
    if key is None:
        return
    try:
        await _release_budget_reservation(_BudgetReservation(key=key, amount=Decimal(0), reservation_id=reservation_id))
    except Exception as e:  # noqa: BLE001 - best-effort rollback; TTL is the backstop
        logger.warning(
            f"Best-effort release of possibly-committed budget lease failed for key={key}; "
            f"lease remains until TTL: {e}",
            event="budget.reservation.unconfirmed_rollback_failed",
            data={"budget_key": key, "reservation_id": reservation_id, "error": str(e)},
        )


async def _reserve_tenant_and_user_budget(
    tenant_id: str,
    user_id: str | None,
    *,
    response_metadata: dict[str, Any] | None = None,
) -> _BudgetReservationBundle:
    tenant_key = _budget_key(tenant_id)
    policy_result: dict[str, Any] = {"has_user_id": bool(user_id)}
    with _diagnostic_span(
        response_metadata,
        _PREPARE_MODEL_STREAM_DIAGNOSTIC,
        "budget_policy_read",
        "Read budget policy and spend",
        input_data=policy_result,
    ) as policy_span:
        tenant_cap_task = asyncio.create_task(_tenant_budget_cap(tenant_id))
        spend_task = asyncio.create_task(_recorded_monthly_usage_spends(tenant_id, user_id))
        user_cap_task = asyncio.create_task(_user_budget_cap(tenant_id, user_id)) if user_id is not None else None

        if user_cap_task is None:
            tenant_cap, spend_result = await asyncio.gather(tenant_cap_task, spend_task)
            tenant_recorded_spend, user_recorded_spend = spend_result
            user_cap: Decimal | None = None
        else:
            (
                tenant_cap_result,
                spend_result,
                user_cap_result,
            ) = await asyncio.gather(
                tenant_cap_task,
                spend_task,
                user_cap_task,
                return_exceptions=True,
            )
            if isinstance(tenant_cap_result, BaseException):
                raise tenant_cap_result
            if isinstance(spend_result, BaseException):
                raise spend_result
            if isinstance(user_cap_result, BaseException):
                raise user_cap_result
            tenant_cap = tenant_cap_result
            tenant_recorded_spend, user_recorded_spend = spend_result
            user_cap = user_cap_result
        policy_result["tenant_cap_configured"] = tenant_cap is not None
        policy_result["user_cap_configured"] = user_cap is not None
        if policy_span is not None:
            policy_span["result"] = dict(policy_result)

    user_key = _user_budget_key(tenant_id, user_id) if user_id is not None and user_cap is not None else None
    counter_result: dict[str, Any] = {
        "tenant_cap_configured": tenant_cap is not None,
        "user_cap_configured": user_cap is not None,
    }
    with _diagnostic_span(
        response_metadata,
        _PREPARE_MODEL_STREAM_DIAGNOSTIC,
        "budget_counter_reservation",
        "Reserve budget counters",
        input_data=counter_result,
    ) as counter_span:
        counter_result["counter_path"] = "individual"
        reservation_id = uuid.uuid4().hex
        tenant_result_task = asyncio.create_task(
            _reserve_budget_amount(
                tenant_key,
                cap=tenant_cap,
                recorded_spend=tenant_recorded_spend,
                reservation_id=reservation_id,
            )
        )
        user_result_task = (
            asyncio.create_task(
                _reserve_budget_amount(
                    user_key,
                    cap=user_cap,
                    recorded_spend=user_recorded_spend,
                    reservation_id=reservation_id,
                )
            )
            if user_key is not None and user_cap is not None
            else None
        )

        if user_result_task is None:
            tenant_result = await tenant_result_task
            user_result: tuple[bool, Decimal, Decimal] | BaseException | None = None
        else:
            tenant_result, user_result = await asyncio.gather(
                tenant_result_task,
                user_result_task,
                return_exceptions=True,
            )

        user_amount = Decimal(0)
        if isinstance(user_result, tuple):
            _user_reserved, _user_current, user_amount = user_result

        if isinstance(tenant_result, BaseException):
            await _rollback_budget_reservation_amount(user_key, user_amount, reservation_id)
            if isinstance(user_result, BaseException):
                await _release_unconfirmed_budget_lease(user_key, reservation_id)
            await _release_unconfirmed_budget_lease(tenant_key, reservation_id)
            raise tenant_result

        tenant_reserved, tenant_current, tenant_amount = tenant_result

        if isinstance(user_result, BaseException):
            await _rollback_budget_reservation_amount(tenant_key, tenant_amount, reservation_id)
            await _release_unconfirmed_budget_lease(user_key, reservation_id)
            raise user_result

        if not tenant_reserved:
            await _rollback_budget_reservation_amount(user_key, user_amount, reservation_id)
            raise TenantBudgetExceeded(
                tenant_id=tenant_id,
                current_spend=tenant_current,
                limit=tenant_cap,
            )

        if user_result is not None:
            if user_key is None or user_id is None or user_cap is None:
                raise RuntimeError("User budget reservation state is inconsistent")
            user_reserved, user_current, user_amount = user_result
            if not user_reserved:
                await _rollback_budget_reservation_amount(tenant_key, tenant_amount, reservation_id)
                raise UserBudgetExceeded(
                    tenant_id=tenant_id,
                    user_id=user_id,
                    current_spend=user_current,
                    limit=user_cap,
                )
            user_reservation = (
                _BudgetReservation(key=user_key, amount=user_amount, reservation_id=reservation_id)
                if user_amount > 0
                else None
            )
        else:
            user_reservation = None

        tenant_reservation = (
            _BudgetReservation(key=tenant_key, amount=tenant_amount, reservation_id=reservation_id)
            if tenant_amount > 0
            else None
        )
        counter_result["reserved"] = True
        if counter_span is not None:
            counter_span["result"] = dict(counter_result)
        return _BudgetReservationBundle(tenant=tenant_reservation, user=user_reservation)


def _response_model_name(result: Any, requested_model: str) -> str:
    """Return the provider-reported model when present, otherwise the requested model."""
    provider_model = usage_field(result, "model")
    if isinstance(provider_model, str) and provider_model:
        return provider_model
    return requested_model


def _rate_card_accounting_model_name(
    model: str,
    *,
    charge_plan: ProviderChargePlan | None,
) -> str:
    """Resolve served-model evidence within the request's captured rate card."""
    if charge_plan is None or charge_plan.rate_card is None:
        return model
    candidate = model
    if charge_plan.rate_card.provider == BEDROCK_PROVIDER_ID:
        # LiteLLM returns AWS-native profile IDs without its routing prefix.
        # Use the captured provider, not registry inference from response text.
        qualified_model = model if "/" in model else f"bedrock/{model}"
        candidate = bedrock_pricing_model_id(qualified_model)
        if charge_plan.pricing_authority == "extension_model_spec":
            candidate = get_canonical_model_id(qualified_model) or qualified_model
    try:
        return canonical_provider_rate_card_model_id(
            rate_card=charge_plan.rate_card,
            model=candidate,
            operation=charge_plan.operation,
        )
    except ProviderRateCardModelResolutionError as exc:
        raise ModelPricingMissingError(model) from exc


def _provider_reported_service_tier(result: Any) -> str | None:
    provider_tier = usage_field(result, "service_tier")
    if not isinstance(provider_tier, str) or not provider_tier:
        provider_tier = usage_field(usage_field(result, "usage"), "service_tier")
    if isinstance(provider_tier, str) and provider_tier:
        return provider_tier
    return None


def _response_service_tier(result: Any, requested_service_tier: str | None) -> str | None:
    """Return the tier to price with: provider-reported tier, then requested tier."""
    provider_tier = _provider_reported_service_tier(result)
    if provider_tier is not None:
        return provider_tier
    return requested_service_tier


def _service_tier_for_exact_accounting(
    *,
    model: str,
    charge_plan: ProviderChargePlan | None,
    requested_service_tier: str | None,
    provider_reported_service_tier: str | None,
) -> str | None:
    if provider_reported_service_tier is not None:
        return provider_reported_service_tier
    if charge_plan is not None and charge_plan.rate_card is not None:
        requested = (requested_service_tier or "default").lower()
        if requested == "auto":
            raise ProviderServiceTierMissingError(model)
    return requested_service_tier


def _require_rate_card_provider_usage(
    *,
    model: str,
    usage: Any,
    charge_plan: ProviderChargePlan | None,
    receipt: ProviderCostReceipt | None,
) -> None:
    if receipt is not None or charge_plan is None or charge_plan.rate_card is None:
        return
    input_count = usage_field(usage, "prompt_tokens")
    if input_count is None:
        input_count = usage_field(usage, "input_tokens")
    output_count = usage_field(usage, "completion_tokens")
    if output_count is None:
        output_count = usage_field(usage, "output_tokens")
    if input_count is None or output_count is None:
        raise ProviderBillableUsageMissingError(model)


def _stream_chunk_has_terminal_provider_evidence(chunk: Any, usage: Any) -> bool:
    choices = usage_field(chunk, "choices")
    if isinstance(choices, list) and any(usage_field(choice, "finish_reason") is not None for choice in choices):
        return True
    return usage is not None and (not isinstance(choices, list) or not choices)


def _pricing_basis_with_service_tier_audit(
    pricing_basis: dict[str, Any],
    *,
    requested_service_tier: str | None,
    actual_service_tier: str | None,
    provider_reported_service_tier: str | None = None,
) -> dict[str, Any]:
    service_tier_source = "provider" if provider_reported_service_tier else "requested"
    return {
        **pricing_basis,
        "requested_service_tier": requested_service_tier or "default",
        "actual_service_tier": actual_service_tier or requested_service_tier or "default",
        "provider_reported_service_tier": provider_reported_service_tier,
        "service_tier_source": service_tier_source,
    }


def _is_openrouter_model(model: str) -> bool:
    return provider_for_model(model) == OPENROUTER_PROVIDER_ID


CostAmount = Decimal | int | float


def _decimal_cost(amount: CostAmount) -> Decimal:
    if isinstance(amount, Decimal):
        return amount
    return Decimal(str(amount))


def _sum_costs(*amounts: CostAmount) -> Decimal:
    """Add cost components without a binary-float round trip."""
    return sum((_decimal_cost(amount) for amount in amounts), Decimal(0))


def _openrouter_generation_id(result: Any | None = None) -> str | None:
    return openrouter_generation_id(result)


def _provider_cost_receipt_or_none(
    *,
    requested_model_name: str,
    result: Any | None = None,
    usage: Any | None = None,
) -> ProviderCostReceipt | None:
    """Return the provider receipt, failing closed when it is malformed."""
    try:
        return provider_cost_receipt(
            requested_model_name=requested_model_name,
            result=result,
            usage=usage,
        )
    except InvalidProviderCostReceiptError as exc:
        logger.error(
            f"Provider returned an invalid exact cost receipt for model '{requested_model_name}'",
            event="llm.cost_computation.provider_receipt_invalid",
            data={"model": requested_model_name},
        )
        raise ProviderCostReceiptMissingError(requested_model_name) from exc


def _provider_cost_receipt_or_default(
    *,
    requested_model_name: str,
    result: Any | None = None,
    usage: Any | None = None,
) -> ProviderCostReceipt | None:
    """Probe for a receipt without failing the turn on a malformed one.

    Callers that only need to know whether the provider priced the request
    use this. Whether a missing or malformed receipt is fatal is decided where
    the charge is actually priced, so it can degrade to a flagged ceiling
    instead of discarding spend the provider has already taken.
    """
    try:
        return _provider_cost_receipt_or_none(
            requested_model_name=requested_model_name,
            result=result,
            usage=usage,
        )
    except ProviderCostReceiptMissingError:
        return None


def _annotate_openrouter_pricing_basis(
    pricing_basis: dict[str, Any],
    *,
    requested_model_name: str,
    observed_model_name: str,
    result: Any | None = None,
    usage: Any | None = None,
    receipt: ProviderCostReceipt | None = None,
) -> dict[str, Any]:
    if not _is_openrouter_model(requested_model_name):
        return pricing_basis
    annotated = dict(pricing_basis)
    annotated["router_provider"] = OPENROUTER_PROVIDER_ID
    annotated["requested_model_name"] = requested_model_name
    if observed_model_name and observed_model_name != requested_model_name:
        annotated["observed_provider_model_name"] = observed_model_name
    provider_cost = receipt or provider_cost_receipt(
        requested_model_name=requested_model_name, result=result, usage=usage
    )
    if provider_cost is not None:
        annotated["openrouter_reported_cost_usd"] = str(provider_cost.total_cost_usd)
        annotated["provider_reported_cost"] = True
        annotated["provider_reported_cost_source"] = provider_cost.source
    generation_id = _openrouter_generation_id(result=result)
    if generation_id is not None:
        annotated["openrouter_generation_id"] = generation_id
    return annotated


def _captured_rate_card_dimensions(
    *,
    charge_plan: ProviderChargePlan,
    model: str,
    service_tier: str | None,
    billable_input_tokens: int,
    cache_write_tokens: int,
    cache_write_ttl: str | None,
) -> dict[str, str]:
    """Derive final dimensions only from request facts and the captured card."""
    rate_card = charge_plan.rate_card
    if rate_card is None:
        return dict(charge_plan.request_dimensions)
    normalized_service_tier = (service_tier or "default").lower()
    if normalized_service_tier in {"default", "auto", "standard"}:
        normalized_service_tier = "default"
    dimensions = {
        **charge_plan.request_dimensions,
        "service_tier": normalized_service_tier,
    }
    long_context_thresholds: list[tuple[int, str]] = []
    has_standard_tier = False
    cache_ttl_required = False
    for entry in rate_card.entries_for_model_operation(model, charge_plan.operation):
        tier = entry.dimensions.get("long_context_tier")
        if tier == "standard":
            has_standard_tier = True
        elif tier is not None and (match := re.fullmatch(r"above_(\d+)_tokens", tier)):
            long_context_thresholds.append((int(match.group(1)), tier))
        if entry.meter == "cache_write_input_tokens" and "cache_ttl" in entry.dimensions:
            cache_ttl_required = True
    eligible_tiers = [item for item in long_context_thresholds if billable_input_tokens > item[0]]
    if eligible_tiers:
        dimensions["long_context_tier"] = max(eligible_tiers)[1]
    elif has_standard_tier:
        dimensions["long_context_tier"] = "standard"
    if cache_write_tokens > 0 and cache_ttl_required:
        if cache_write_ttl is None:
            raise LLMUsageAccountingError("Cache-write pricing requires an exact cache_ttl dimension")
        dimensions["cache_ttl"] = cache_write_ttl
    return dimensions


def _card_input_rate(
    *,
    rate_card: ProviderRateCard,
    model: str,
    operation: str,
    request_dimensions: Mapping[str, str],
) -> BillableLineItem:
    """Read the captured card's published input rate (price and unit size) for these dimensions."""
    probe = price_provider_rate_card(
        rate_card=rate_card,
        model=model,
        operation=operation,
        request_dimensions=request_dimensions,
        meter_quantities={"input_tokens": Decimal(1)},
    )
    return probe.lines[0]


def _ceiling_cache_charge(
    *,
    rate_card: ProviderRateCard,
    model: str,
    operation: str,
    request_dimensions: Mapping[str, str],
    input_dimensions: Mapping[str, str],
    bucket: CacheBucket,
    meter: str,
    quantity: int,
) -> ExecutionCharge:
    """Bound a cache bucket the captured card does not publish, as a flagged ceiling.

    A rate card asserts exact prices, so it carries no entry for an operation the
    provider publishes no rate for. The bucket is bounded at its conservative
    ceiling over the card's own input rate and marked ``estimated_ceiling``; such
    a charge is never settled as spend (the attempt stays ``unknown`` with its
    hold retained).
    """
    input_line = _card_input_rate(
        rate_card=rate_card,
        model=model,
        operation=operation,
        request_dimensions=input_dimensions,
    )
    input_rate = input_line.unit_price
    unit_price = conservative_cache_rate(bucket, input_rate=input_rate)
    unit_size = input_line.unit_size
    amount = Decimal(quantity) * unit_price / unit_size
    logger.warning(
        f"Captured rate card {rate_card.rate_card_id!r} publishes no {meter} rate for {model!r}; "
        f"billing {quantity} tokens at the conservative ceiling instead of failing after the spend",
        event="billing.cache_rate_estimated",
        data={
            "model": model,
            "bucket": bucket,
            "tokens": quantity,
            "rate_card_id": rate_card.rate_card_id,
            "substitute_rate_per_1k": canonical_decimal(unit_price),
            "input_rate_per_1k": canonical_decimal(input_rate),
        },
    )
    return ExecutionCharge(
        source="estimated_ceiling",
        source_reference=rate_card.rate_card_id,
        currency=rate_card.currency,
        lines=(
            BillableLineItem(
                meter=meter,
                quantity=Decimal(quantity),
                unit="token",
                unit_size=unit_size,
                unit_price=unit_price,
                amount=amount,
                dimensions=dict(request_dimensions),
            ),
        ),
        total=amount,
    )


def _cost_breakdown_for_exact_model(
    *,
    model_name: str,
    requested_model_name: str,
    input_tokens: int,
    output_tokens: int,
    cached_tokens: int,
    cache_write_tokens: int,
    service_tier: str | None,
    cache_write_5m_tokens: int = 0,
    cache_write_1h_tokens: int = 0,
    cache_write_ttl_breakdown_present: bool = False,
    result: Any | None = None,
    usage: Any | None = None,
    receipt: ProviderCostReceipt | None = None,
    charge_plan: ProviderChargePlan | None = None,
) -> tuple[CostBreakdown | None, bool]:
    """Compute exact spend for the provider-reported billable model.

    Unknown served variants fail closed. Charging the requested model would
    invent a price-equivalence contract the provider did not supply.
    """
    try:
        provider_reported_cost = receipt or provider_cost_receipt(
            requested_model_name=requested_model_name, result=result, usage=usage
        )
    except InvalidProviderCostReceiptError as exc:
        raise ProviderCostReceiptMissingError(requested_model_name) from exc
    provider = provider_for_model(requested_model_name) or "provider"
    if requires_exact_provider_cost_receipt(requested_model_name):
        if provider_reported_cost is None:
            logger.error(
                f"{provider} omitted the exact cost receipt for requested model '{requested_model_name}'",
                event="llm.cost_computation.provider_receipt_missing",
                data={"model": requested_model_name, "observed_model": model_name},
            )
            raise ProviderCostReceiptMissingError(requested_model_name)
        pricing_version = f"provider-receipt:{provider_reported_cost.source}"
        breakdown: CostBreakdown = {
            "input_cost_usd": Decimal(0),
            "output_cost_usd": Decimal(0),
            "cached_cost_usd": Decimal(0),
            "cache_write_cost_usd": Decimal(0),
            "total_cost_usd": Decimal(0),
            "pricing_version": pricing_version,
            "pricing_basis": {
                "model_name": requested_model_name,
                "provider": provider,
                "service_tier": service_tier or "default",
                "pricing_version": pricing_version,
                "pricing_source": "provider_receipt",
                "cost_source": "provider_reported_total",
            },
            "execution_charge": ExecutionCharge(
                source="provider_receipt",
                source_reference=provider_reported_cost.reference or provider_reported_cost.source,
                lines=(
                    BillableLineItem(
                        meter="provider_request_total",
                        quantity=Decimal(1),
                        unit="request",
                        unit_size=Decimal(1),
                        unit_price=Decimal(0),
                        amount=Decimal(0),
                        dimensions={"model_name": requested_model_name, "provider": provider},
                    ),
                ),
                total=Decimal(0),
            ),
        }
        apply_provider_reported_total_cost(
            breakdown,
            total_cost_usd=provider_reported_cost.total_cost_usd,
            source=provider_reported_cost.source,
            reference=provider_reported_cost.reference,
        )
        breakdown["pricing_basis"] = _annotate_openrouter_pricing_basis(
            breakdown["pricing_basis"],
            requested_model_name=requested_model_name,
            observed_model_name=model_name,
            result=result,
            usage=usage,
            receipt=provider_reported_cost,
        )
        return breakdown, False

    if charge_plan is None or charge_plan.rate_card is None:
        raise ModelPricingMissingError(model_name)

    priced_model = _rate_card_accounting_model_name(
        model_name,
        charge_plan=charge_plan,
    )
    billable_input_tokens = input_tokens + cached_tokens + cache_write_tokens
    try:
        cache_write_quantities = _cache_write_quantities_for_pricing(
            priced_model,
            cache_write_tokens=cache_write_tokens,
            cache_write_5m_tokens=cache_write_5m_tokens,
            cache_write_1h_tokens=cache_write_1h_tokens,
            ttl_breakdown_present=cache_write_ttl_breakdown_present,
            requested_ttl=charge_plan.requested_cache_write_ttl,
        )
    except ValueError as exc:
        raise LLMUsageAccountingError(str(exc)) from exc

    charges: list[ExecutionCharge] = []
    base_quantities = {
        "input_tokens": Decimal(input_tokens),
        "output_tokens": Decimal(output_tokens),
        "cached_input_tokens": Decimal(cached_tokens),
    }
    base_dimensions = _captured_rate_card_dimensions(
        charge_plan=charge_plan,
        model=priced_model,
        service_tier=service_tier,
        billable_input_tokens=billable_input_tokens,
        cache_write_tokens=0,
        cache_write_ttl=None,
    )
    if any(base_quantities.values()) or not cache_write_tokens:
        try:
            base_charge = price_provider_rate_card(
                rate_card=charge_plan.rate_card,
                model=priced_model,
                operation=charge_plan.operation,
                request_dimensions=base_dimensions,
                meter_quantities=base_quantities,
            )
        except ProviderRateCardMissingEntryError as exc:
            # The card publishes no cached-read rate. Price the tokens at their
            # ceiling rather than failing a call the provider was already paid
            # for; input/output have no ceiling and still fail closed.
            if not cached_tokens:
                raise ModelPricingMissingError(model_name) from exc
            priced_quantities = {key: value for key, value in base_quantities.items() if key != "cached_input_tokens"}
            try:
                if any(priced_quantities.values()):
                    charges.append(
                        price_provider_rate_card(
                            rate_card=charge_plan.rate_card,
                            model=priced_model,
                            operation=charge_plan.operation,
                            request_dimensions=base_dimensions,
                            meter_quantities=priced_quantities,
                        )
                    )
                charges.append(
                    _ceiling_cache_charge(
                        rate_card=charge_plan.rate_card,
                        model=priced_model,
                        operation=charge_plan.operation,
                        request_dimensions=base_dimensions,
                        input_dimensions=base_dimensions,
                        bucket="cached",
                        meter="cached_input_tokens",
                        quantity=cached_tokens,
                    )
                )
            except ProviderRateCardMissingEntryError as inner:
                raise ModelPricingMissingError(model_name) from inner
            except ProviderRateCardPricingError as inner:
                raise LLMUsageAccountingError(str(inner)) from inner
        except ProviderRateCardPricingError as exc:
            raise LLMUsageAccountingError(str(exc)) from exc
        else:
            charges.append(base_charge)
    for cache_ttl, quantity in cache_write_quantities.items():
        if not quantity:
            continue
        try:
            cache_charge = price_provider_rate_card(
                rate_card=charge_plan.rate_card,
                model=priced_model,
                operation=charge_plan.operation,
                request_dimensions=_captured_rate_card_dimensions(
                    charge_plan=charge_plan,
                    model=priced_model,
                    service_tier=service_tier,
                    billable_input_tokens=billable_input_tokens,
                    cache_write_tokens=quantity,
                    cache_write_ttl=cache_ttl,
                ),
                meter_quantities={"cache_write_input_tokens": Decimal(quantity)},
            )
        except ProviderRateCardMissingEntryError:
            # No published cache-creation rate for this route or TTL. Bound it.
            try:
                cache_charge = _ceiling_cache_charge(
                    rate_card=charge_plan.rate_card,
                    model=priced_model,
                    operation=charge_plan.operation,
                    request_dimensions=_captured_rate_card_dimensions(
                        charge_plan=charge_plan,
                        model=priced_model,
                        service_tier=service_tier,
                        billable_input_tokens=billable_input_tokens,
                        cache_write_tokens=quantity,
                        cache_write_ttl=cache_ttl,
                    ),
                    input_dimensions=base_dimensions,
                    bucket="cache_write",
                    meter="cache_write_input_tokens",
                    quantity=quantity,
                )
            except ProviderRateCardMissingEntryError as inner:
                raise ModelPricingMissingError(model_name) from inner
            except ProviderRateCardPricingError as inner:
                raise LLMUsageAccountingError(str(inner)) from inner
        except ProviderRateCardPricingError as exc:
            raise LLMUsageAccountingError(str(exc)) from exc
        charges.append(cache_charge)
    # One bounded line makes the whole charge a bound: the source travels with
    # the charge and its digest so settlement can never present it as exact.
    priced_at_ceiling = any(partial.source == "estimated_ceiling" for partial in charges)
    charge = ExecutionCharge(
        source="estimated_ceiling" if priced_at_ceiling else "rate_card",
        source_reference=charge_plan.rate_card.rate_card_id,
        lines=tuple(line for partial in charges for line in partial.lines),
        total=sum((partial.total for partial in charges), Decimal(0)),
    )

    def meter_total(meter: str) -> Decimal:
        return sum((line.amount for line in charge.lines if line.meter == meter), Decimal(0))

    return (
        {
            "input_cost_usd": meter_total("input_tokens"),
            "output_cost_usd": meter_total("output_tokens"),
            "cached_cost_usd": meter_total("cached_input_tokens"),
            "cache_write_cost_usd": meter_total("cache_write_input_tokens"),
            "total_cost_usd": charge.total,
            "pricing_version": charge_plan.rate_card.source_version,
            "pricing_basis": {
                "model_name": priced_model,
                "provider": charge_plan.provider,
                "service_tier": service_tier or "default",
                "cache_write_5m_tokens": cache_write_5m_tokens,
                "cache_write_1h_tokens": cache_write_1h_tokens,
                "pricing_version": charge_plan.rate_card.source_version,
                "pricing_source": "provider_rate_card",
                "rate_card_id": charge_plan.rate_card.rate_card_id,
                "rate_card_source": charge_plan.rate_card.source,
                "rate_card_digest": charge_plan.rate_card.digest,
                "cost_source": "estimated_ceiling" if priced_at_ceiling else "published_rate",
            },
            "execution_charge": charge,
        },
        False,
    )


def _card_priced_ceiling(
    *,
    requested_model_name: str,
    charge_plan: ProviderChargePlan,
    input_tokens: int,
    output_tokens: int,
    cached_tokens: int,
    cache_write_tokens: int,
    service_tier: str | None,
    cache_write_5m_tokens: int,
    cache_write_1h_tokens: int,
    cache_write_ttl_breakdown_present: bool,
) -> CostBreakdown | None:
    """Price the observed tokens against the pre-dispatch card entry."""
    try:
        breakdown, _ = _cost_breakdown_for_exact_model(
            model_name=requested_model_name,
            requested_model_name=requested_model_name,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            cached_tokens=cached_tokens,
            cache_write_tokens=cache_write_tokens,
            service_tier=service_tier,
            cache_write_5m_tokens=cache_write_5m_tokens,
            cache_write_1h_tokens=cache_write_1h_tokens,
            cache_write_ttl_breakdown_present=cache_write_ttl_breakdown_present,
            charge_plan=charge_plan,
        )
    except LLMUsageAccountingError:
        # Even the pre-dispatch entry cannot price this shape; the caller
        # falls back to the reserved capacity rather than to nothing.
        return None
    return breakdown


def _estimated_ceiling_breakdown(
    *,
    requested_model_name: str,
    charge_plan: ProviderChargePlan | None,
    budget_reservations: _BudgetReservationBundle | None,
    input_tokens: int = 0,
    output_tokens: int = 0,
    cached_tokens: int = 0,
    cache_write_tokens: int = 0,
    service_tier: str | None = None,
    cache_write_5m_tokens: int = 0,
    cache_write_1h_tokens: int = 0,
    cache_write_ttl_breakdown_present: bool = False,
) -> CostBreakdown | None:
    """Bound spend the provider already took but would not price exactly.

    Two bases, in order of how much they know:

    1. The captured rate card, priced for the observed tokens against the
       REQUESTED model — the entry validated before dispatch. A served
       snapshot id the card has never seen carries no price of its own, and
       the requested entry is the schedule the tenant actually agreed to.
    2. The largest budget reservation the request held. Receipt-authoritative
       providers have no card at all, so when their receipt goes missing the
       reserved capacity is the only number bounding the charge.

    Returns ``None`` when neither basis exists — the caller then has nothing
    to record and its original error stands.
    """
    if charge_plan is not None and charge_plan.rate_card is not None:
        breakdown = _card_priced_ceiling(
            requested_model_name=requested_model_name,
            charge_plan=charge_plan,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            cached_tokens=cached_tokens,
            cache_write_tokens=cache_write_tokens,
            service_tier=service_tier,
            cache_write_5m_tokens=cache_write_5m_tokens,
            cache_write_1h_tokens=cache_write_1h_tokens,
            cache_write_ttl_breakdown_present=cache_write_ttl_breakdown_present,
        )
        if breakdown is not None:
            breakdown["execution_charge"] = as_estimated_ceiling(breakdown["execution_charge"])
            breakdown["pricing_basis"] = {
                **breakdown["pricing_basis"],
                "cost_source": "estimated_ceiling",
                "ceiling_basis": "captured_rate_card",
                "ceiling_priced_model": requested_model_name,
            }
            return breakdown

    reservation = _largest_budget_reservation(budget_reservations)
    if reservation is None:
        return None
    provider = charge_plan.provider if charge_plan is not None else provider_for_model(requested_model_name)
    dimensions = {"model_name": requested_model_name}
    if provider:
        dimensions["provider"] = provider
    return {
        "input_cost_usd": Decimal(0),
        "output_cost_usd": Decimal(0),
        "cached_cost_usd": Decimal(0),
        "cache_write_cost_usd": Decimal(0),
        "total_cost_usd": reservation.amount,
        "pricing_version": _RESERVATION_CEILING_PRICING_VERSION,
        "pricing_basis": {
            "model_name": requested_model_name,
            "provider": provider,
            "service_tier": service_tier or "default",
            "pricing_source": "budget_reservation_ceiling",
            "cost_source": "estimated_ceiling",
            "ceiling_basis": "budget_reservation",
        },
        "execution_charge": request_ceiling_charge(
            amount=reservation.amount,
            reference=f"budget_reservation:{reservation.reservation_id}",
            dimensions=dimensions,
        ),
    }


def _charge_allocates_across_meters(charge: ExecutionCharge | None, rate_card_id: str | None) -> bool:
    """True when the charge's component costs must sum to its total.

    Mirrors the durable envelope: exact card prices always allocate, a
    ceiling allocates only when it was priced from a card, and a request-total
    charge never does.
    """
    if charge is None:
        return False
    return charge.source == "rate_card" or (charge.source == "estimated_ceiling" and rate_card_id is not None)


def _charge_rate_card_id(charge: ExecutionCharge | None, charge_plan: ProviderChargePlan | None) -> str | None:
    """Name the captured card only when the charge was actually priced from it.

    A reservation-basis ceiling is not a card price even on a request that
    captured one, and the durable envelope rejects a charge that claims a card
    its source_reference does not name.
    """
    if charge is None or charge_plan is None or charge_plan.rate_card_id is None:
        return None
    return charge_plan.rate_card_id if charge.source_reference == charge_plan.rate_card_id else None


def _priced_execution_breakdown(
    *,
    requested_model: str,
    charge_plan: ProviderChargePlan | None,
    budget_reservations: _BudgetReservationBundle | None,
    tenant_id: str | None,
    operation: str,
    result: Any | None,
    usage: Any,
    input_tokens: int,
    output_tokens: int,
    cached_tokens: int,
    cache_write_tokens: int,
    service_tier: str | None,
    cache_write_5m_tokens: int = 0,
    cache_write_1h_tokens: int = 0,
    cache_write_ttl_breakdown_present: bool = False,
) -> tuple[CostBreakdown, str, ProviderCostReceipt | None]:
    """Price one already-paid provider execution, or bound it with a flagged ceiling.

    Exact pricing wins when the receipt or the captured card can supply it. An
    ``estimated_ceiling`` is never settled as spend: the usage writer marks the
    dispatch attempt ``unknown`` and the budget hold stays in place, so the
    charge reads as uncertain, never as a known amount. Only an execution with
    no ceiling basis at all raises.

    Returns the breakdown, the model id to record as served, and the receipt.
    """
    observed_model = _response_model_name(result, requested_model) if result is not None else requested_model
    try:
        receipt = _provider_cost_receipt_or_none(
            requested_model_name=requested_model,
            result=result,
            usage=usage,
        )
        accounting_model = _rate_card_accounting_model_name(observed_model, charge_plan=charge_plan)
        breakdown, _ = _cost_breakdown_for_exact_model(
            model_name=accounting_model,
            requested_model_name=requested_model,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            cached_tokens=cached_tokens,
            cache_write_tokens=cache_write_tokens,
            service_tier=service_tier,
            cache_write_5m_tokens=cache_write_5m_tokens,
            cache_write_1h_tokens=cache_write_1h_tokens,
            cache_write_ttl_breakdown_present=cache_write_ttl_breakdown_present,
            result=result,
            usage=usage,
            receipt=receipt,
            charge_plan=charge_plan,
        )
        if breakdown is None:
            raise ModelPricingMissingError(accounting_model)
        return breakdown, accounting_model, receipt
    except (ModelPricingMissingError, ProviderCostReceiptMissingError) as pricing_exc:
        ceiling = _estimated_ceiling_breakdown(
            requested_model_name=requested_model,
            charge_plan=charge_plan,
            budget_reservations=budget_reservations,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            cached_tokens=cached_tokens,
            cache_write_tokens=cache_write_tokens,
            service_tier=service_tier,
            cache_write_5m_tokens=cache_write_5m_tokens,
            cache_write_1h_tokens=cache_write_1h_tokens,
            cache_write_ttl_breakdown_present=cache_write_ttl_breakdown_present,
        )
        breakdown = _apply_estimated_ceiling(
            ceiling,
            exc=pricing_exc,
            model=requested_model,
            tenant_id=tenant_id,
            operation=operation,
        )
        return breakdown, observed_model, None


def _apply_estimated_ceiling(
    breakdown: CostBreakdown | None,
    *,
    exc: ModelPricingMissingError | ProviderCostReceiptMissingError,
    model: str,
    tenant_id: str | None,
    operation: str,
) -> CostBreakdown:
    """Log the degradation and hand back the ceiling; without one the charge is unknown.

    Every caller has already dispatched, so a missing price here is never the
    pre-dispatch refusal ``ModelPricingMissingError`` describes.
    """
    if breakdown is None:
        if isinstance(exc, ProviderChargeUnknownError):
            raise exc
        raise ProviderChargeUnknownError(
            model, f"Provider served {model!r} but AgentFlow has no price for it; spend was not recorded"
        ) from exc
    logger.warning(
        f"Provider was paid for '{model}' but would not price the request exactly; "
        f"bounding it at an unsettled estimated ceiling of {canonical_decimal(breakdown['total_cost_usd'])} USD",
        event="llm.cost_computation.estimated_ceiling_recorded",
        data={
            "model": model,
            "tenant_id": tenant_id,
            "operation": operation,
            "error_type": type(exc).__name__,
            "ceiling_basis": breakdown["pricing_basis"].get("ceiling_basis"),
            "ceiling_usd": canonical_decimal(breakdown["total_cost_usd"]),
        },
    )
    return breakdown


async def _increment_rate_limit_counter(key: str) -> tuple[int, int]:
    current_time = time.time()
    retry_after = max(1, _RATE_LIMIT_WINDOW_SECONDS - int(current_time % _RATE_LIMIT_WINDOW_SECONDS))
    r = _require_budget_redis()
    try:
        count = int(await r.eval(_RATE_LIMIT_INCREMENT_SCRIPT, 1, key, _RATE_LIMIT_WINDOW_SECONDS + 5))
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


async def check_llm_rate_limit(tenant_id: str | None, context: Any | None = None) -> None:
    """Enforce configured shared request-per-minute limits before provider calls."""
    await _check_llm_rate_limit_for_user(tenant_id, _resolve_usage_user_id(context))


async def record_llm_usage_event(
    *,
    tenant_id: str | None,
    context: Any | None,
    model: str,
    input_tokens: int,
    output_tokens: int,
    cached_tokens: int,
    cache_write_tokens: int,
    reasoning_tokens: int = 0,
    input_cost_usd: float | Decimal = 0.0,
    output_cost_usd: float | Decimal = 0.0,
    cached_cost_usd: float | Decimal = 0.0,
    cache_write_cost_usd: float | Decimal = 0.0,
    total_cost_usd: float | Decimal = 0.0,
    pricing_version: str | None = None,
    pricing_basis: dict[str, Any] | None = None,
    usage_event_key: str | None = None,
    duration_ms: int | None = None,
    success: bool,
    error_type: str | None = None,
    metadata: dict[str, Any] | None = None,
    budget_reservations: _BudgetReservationBundle | None = None,
    provider_budget_attempt: _ProviderBudgetAttempt | None = None,
    provider_dispatch_attempt: ProviderDispatchAttempt | None = None,
    event_created_at: datetime | None = None,
    execution_charge: ExecutionCharge | None = None,
    installation_id: str | None = None,
    billing_scope_id: str | None = None,
    credential_version_id: str | None = None,
    rate_card_id: str | None = None,
    billing_provider: str | None = None,
    requested_model_name: str | None = None,
    resolved_model_name: str | None = None,
    served_model_name: str | None = None,
) -> bool:
    billable = execution_charge is not None
    if (
        not success
        and error_type
        in {"BudgetLimitReached", "UserBudgetLimitReached", "RunBudgetReached", "BudgetEnforcementUnavailable"}
        and provider_dispatch_attempt is None
        and provider_budget_attempt is None
        and not billable
        and total_cost_usd == 0
        and not any((input_tokens, output_tokens, cached_tokens, cache_write_tokens, reasoning_tokens))
    ):
        # Admission failed before dispatch (retaining rejection if prepared). No provider
        # ran, so there is no usage to finalize. Enqueuing a synthetic usage row
        # would conflict with that rejection's terminal evidence digest.
        return False
    captured_snapshot = provider_dispatch_attempt.price_snapshot if provider_dispatch_attempt is not None else None
    if provider_dispatch_attempt is not None and provider_dispatch_attempt.usage_event_key != usage_event_key:
        raise LLMUsageAccountingError("Provider dispatch attempt does not match the usage event key")
    if provider_dispatch_attempt is not None and provider_dispatch_attempt.tenant_id != tenant_id:
        raise LLMUsageAccountingError("Provider dispatch attempt does not match the usage tenant")
    if (
        provider_dispatch_attempt is not None
        and isinstance(execution_charge, ExecutionCharge)
        and execution_charge.source == "estimated_ceiling"
    ):
        await record_provider_dispatch_unknown(provider_dispatch_attempt, reason="estimated_charge_not_measured")
        return False
    if success and not billable:
        require_provider_execution_accounting(enabled=True, tenant_id=tenant_id)
        raise LLMUsageAccountingError("Successful LLM usage requires a complete ExecutionCharge")
    if billable:
        require_provider_execution_accounting(enabled=True, tenant_id=tenant_id)
        if not isinstance(execution_charge, ExecutionCharge):
            raise LLMUsageAccountingError("Billable LLM usage requires a complete ExecutionCharge")
        identities = {
            "billing_scope_id": billing_scope_id,
            "credential_version_id": credential_version_id,
        }
        missing_identities = [name for name, value in identities.items() if type(value) is not str or not value]
        if missing_identities:
            raise LLMUsageAccountingError(
                f"Billable LLM usage requires billing identities: {', '.join(missing_identities)}"
            )
        try:
            recorded_total = _decimal_cost(total_cost_usd)
        except (InvalidOperation, TypeError, ValueError) as exc:
            raise ValueError("record_llm_usage payload 'total_cost_usd' must be numeric") from exc
        if execution_charge.total != recorded_total:
            raise LLMUsageAccountingError("ExecutionCharge total must equal total_cost_usd")
        if (
            captured_snapshot is not None
            and captured_snapshot.conservative
            and execution_charge.total > captured_snapshot.ceiling_usd
        ):
            overage = execution_charge.total - captured_snapshot.ceiling_usd
            pricing_basis = {
                **(pricing_basis or {}),
                "price_snapshot_ceiling_breached": True,
                "price_snapshot_ceiling_usd": canonical_decimal(captured_snapshot.ceiling_usd),
                "price_snapshot_actual_usd": canonical_decimal(execution_charge.total),
                "price_snapshot_ceiling_overage_usd": canonical_decimal(overage),
            }
            logger.error(
                "Provider execution charge exceeded its immutable pre-dispatch price ceiling; "
                "recording the exact charge with breach evidence",
                event="llm.cost_accounting.price_snapshot_ceiling_breached",
                data={
                    "tenant_id": tenant_id,
                    "usage_event_key": usage_event_key,
                    "model": model,
                    "price_snapshot_digest": captured_snapshot.digest,
                    "ceiling_usd": canonical_decimal(captured_snapshot.ceiling_usd),
                    "actual_usd": canonical_decimal(execution_charge.total),
                    "overage_usd": canonical_decimal(overage),
                },
            )
        if execution_charge.source == "rate_card" or (
            execution_charge.source == "estimated_ceiling" and rate_card_id is not None
        ):
            if rate_card_id is None and captured_snapshot is None:
                raise LLMUsageAccountingError("Card-priced execution charges require a captured price snapshot")
            if rate_card_id is not None and rate_card_id != execution_charge.source_reference:
                raise LLMUsageAccountingError("Card-priced execution charges require the matching rate_card_id")
        elif rate_card_id is not None:
            raise LLMUsageAccountingError("Request-total execution charges cannot carry rate_card_id")
    if not tenant_id:
        return False
    conversation_id = _resolve_usage_conversation_id(context)
    if pricing_version is None:
        # No precomputed cost breakdown (failure paths, zero-token calls):
        # stamp the rate snapshot in effect when the row is written.
        pricing_version = get_pricing_version()
    canonical_model = get_canonical_model_id(served_model_name or model) or served_model_name or model
    if (
        captured_snapshot is not None
        and captured_snapshot.provider == "openrouter"
        and canonical_model == captured_snapshot.model_name.removeprefix("openrouter/")
    ):
        # OpenRouter reports the routed model without LiteLLM's provider prefix.
        # This is the same identity, not permission to accept a different model.
        canonical_model = captured_snapshot.model_name
    if captured_snapshot is not None and captured_snapshot.provider == BEDROCK_PROVIDER_ID:
        # The usage calculator returns the foundation-model pricing key, but
        # retained evidence identifies the actual dispatch profile. Keep that
        # identity only after proving both resolve to the same pricing model.
        qualified_model = canonical_model if "/" in canonical_model else f"bedrock/{canonical_model}"
        if bedrock_pricing_model_id(qualified_model) == bedrock_pricing_model_id(captured_snapshot.model_name):
            canonical_model = captured_snapshot.model_name
    canonical_requested_model = (
        get_canonical_model_id(requested_model_name) or requested_model_name if requested_model_name else None
    )
    canonical_resolved_model = (
        get_canonical_model_id(resolved_model_name) or resolved_model_name if resolved_model_name else None
    )
    canonical_served_model = (
        get_canonical_model_id(served_model_name) or served_model_name if served_model_name else None
    )
    recorded_provider = billing_provider or get_model_provider(canonical_model)
    if type(recorded_provider) is not str or not recorded_provider:
        raise LLMUsageAccountingError(f"Cannot identify billing provider for model {canonical_model!r}")
    if metadata is not None and type(metadata) is not dict:
        raise ValueError(f"record_llm_usage payload 'metadata' must be a dict, got {type(metadata).__name__}")
    event_metadata = dict(metadata) if metadata is not None else {}
    reservation_identities = _budget_reservation_identities(budget_reservations)
    if reservation_identities:
        event_metadata[BUDGET_RESERVATION_METADATA_KEY] = {"budget_reservations": reservation_identities}
    usage_event = LlmUsageOutboxPayload(
        usage_event_key=usage_event_key or f"llm_usage_{uuid.uuid4().hex}",
        created_at=event_created_at
        or (
            provider_dispatch_attempt.funding.captured_at
            if provider_dispatch_attempt is not None and provider_dispatch_attempt.funding is not None
            else datetime.now(timezone.utc)
        ),
        tenant_name=tenant_id,
        user_id=resolve_usage_user_id(context),
        principal_type=get_usage_principal_type(),
        agent_id=_resolve_usage_agent_id(context),
        agent_name=_resolve_usage_agent_name(context),
        conversation_id=conversation_id,
        call_id=getattr(context, "call_id", None),
        provider=recorded_provider,
        model_name=canonical_model,
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        cached_tokens=cached_tokens,
        cache_write_tokens=cache_write_tokens,
        reasoning_tokens=reasoning_tokens,
        input_cost_usd=input_cost_usd,
        output_cost_usd=output_cost_usd,
        cached_cost_usd=cached_cost_usd,
        cache_write_cost_usd=cache_write_cost_usd,
        total_cost_usd=total_cost_usd,
        pricing_version=pricing_version,
        pricing_basis=pricing_basis if pricing_basis is not None else {},
        duration_ms=duration_ms,
        success=success,
        error_type=error_type,
        metadata=event_metadata,
        execution_charge=execution_charge,
        installation_id=installation_id,
        billing_scope_id=billing_scope_id,
        credential_version_id=credential_version_id,
        rate_card_id=rate_card_id,
        price_snapshot=captured_snapshot,
        requested_model_name=canonical_requested_model,
        resolved_model_name=canonical_resolved_model,
        served_model_name=canonical_served_model or canonical_model,
    )
    if provider_dispatch_attempt is not None and provider_dispatch_attempt.funding is not None:
        usage_event = provider_dispatch_attempt.funding.attribute(usage_event)
    payload = usage_event.to_payload()
    if provider_budget_attempt is not None:
        try:
            if billable:
                outcome = await provider_budget_attempt.manager.settle(
                    provider_budget_attempt.admitted,
                    usage_event=usage_event,
                )
                if not outcome.redis_reconciled:
                    logger.warning(
                        "Budget usage settled durably with Redis reconciliation pending",
                        event="llm.budget_reconciliation.pending",
                        data={
                            "tenant_id": tenant_id,
                            "operation_id": str(provider_budget_attempt.admitted.plan.operation_id),
                        },
                    )
                if budget_reservations is not None and budget_reservations.has_reservations:
                    await _release_budget_reservation_bundle(
                        budget_reservations,
                        model=model,
                        operation=usage_event.metadata.get("operation"),
                        raise_on_exhaustion=False,
                    )
            else:
                await provider_budget_attempt.manager.record_uncertain_outcome(
                    provider_budget_attempt.admitted,
                    usage_event=usage_event,
                )
            return True
        except Exception as exc:
            raise LLMUsageAccountingError(
                "LLM usage and its budget operation could not be committed atomically"
            ) from exc
    usage_recorded = await _enqueue_llm_usage_event_payload(
        tenant_id=tenant_id,
        model=model,
        payload=payload,
        budget_reservations=budget_reservations,
        provider_dispatch_attempt=provider_dispatch_attempt,
    )
    return usage_recorded


def _largest_budget_reservation(
    budget_reservations: _BudgetReservationBundle | None,
) -> _BudgetReservation | None:
    """Return the held reservation that bounds the request's spend."""
    if budget_reservations is None:
        return None
    held = [
        reservation for reservation in (budget_reservations.tenant, budget_reservations.user) if reservation is not None
    ]
    return max(held, key=lambda reservation: reservation.amount) if held else None


def _budget_reservation_ceiling(budget_reservations: _BudgetReservationBundle | None) -> str | None:
    reservation = _largest_budget_reservation(budget_reservations)
    return canonical_decimal(reservation.amount) if reservation is not None else None


def _budget_reservation_identities(
    budget_reservations: _BudgetReservationBundle | None,
) -> list[dict[str, str]]:
    if budget_reservations is None or not budget_reservations.has_reservations:
        return []
    return [
        {"key": reservation.key, "reservation_id": reservation.reservation_id}
        for reservation in (
            budget_reservations.tenant if budget_reservations is not None else None,
            budget_reservations.user if budget_reservations is not None else None,
        )
        if reservation is not None
    ]


async def arm_provider_dispatch_accounting(
    *,
    tenant_id: str | None,
    model: str,
    usage_event_key: str,
    budget_reservations: _BudgetReservationBundle | None,
    operation: str = "chat_completion",
    provider_request_id: str | None = None,
    charge_plan: ProviderChargePlan | None = None,
    price_snapshot: AttemptPriceSnapshot | None = None,
    request_params: Mapping[str, Any] | None = None,
    requested_model_name: str | None = None,
    resolved_model_name: str | None = None,
    context: Any | None = None,
) -> ProviderDispatchAttempt | None:
    from framework.evals.attempt import verify_eval_attempt
    from framework.extensions.eval_environments import EvalEnvironmentAttemptPhase

    await verify_eval_attempt(EvalEnvironmentAttemptPhase.PROVIDER)
    if tenant_id is None:
        raise BudgetEnforcementUnavailable("Redis admission requires a tenant before provider dispatch")
    require_provider_execution_accounting(enabled=True, tenant_id=tenant_id)
    principal = get_auth_principal()
    if principal is not None and principal.tenant_name != tenant_id:
        raise LLMUsageAccountingError("Provider dispatch tenant does not match the authenticated principal")
    funding = AttemptFundingEvidence(
        tenant_id=tenant_id,
        captured_at=datetime.now(timezone.utc),
        context=_budget_context_for_provider_attempt(context),
        user_id=get_usage_principal_id(),
        principal_type=get_usage_principal_type(),
        run_budget=principal.runtime_run_budget if principal is not None else None,
    )
    admission_fence = None
    admission_authority = None
    # A native provider batch is chat traffic submitted in bulk, so it follows
    # the same cap rollout switch as the local batch path's chat completions.
    enforce_budget = (
        operation not in {"chat_completion", "responses_api", PROVIDER_BATCH_DISPATCH_OPERATION}
        or config_settings.AGENTFLOW_CHAT_BUDGET_ENFORCEMENT_ENABLED
    )
    budget_log_data = {
        "tenant_id": tenant_id,
        "usage_event_key": usage_event_key,
        "operation": operation,
        "chat_budget_enforcement_enabled": config_settings.AGENTFLOW_CHAT_BUDGET_ENFORCEMENT_ENABLED,
        "enforced": enforce_budget,
    }
    logger.info(
        "Provider budget admission started",
        event="chat_budget_admission_started",
        data=budget_log_data,
    )
    from framework.budget.funder_authority import AuthorityUnavailable
    from framework.budget.funder_first_use import ensure_runtime_fence
    from framework.budget.funder_runtime import recover_runtime_authority, runtime_authority
    from framework.database.connection import get_async_session, tenant_context

    try:
        admission_authority = runtime_authority() if enforce_budget else await recover_runtime_authority()
        if funding.context is None:
            raise AuthorityUnavailable("Redis admission requires a trusted funding context")
        async with tenant_context(tenant_id):
            admission_fence = await ensure_runtime_fence(
                get_async_session, admission_authority, context=funding.context, instant=funding.captured_at
            )
    except AuthorityUnavailable as exc:
        # The rollout switch controls caps, not durable accounting. Without
        # enrollment an uncertain provider outcome cannot retain a hold and
        # would hard-stop recovery of every paid operation in this pool.
        logger.warning(
            "Provider budget admission blocked",
            event="chat_budget_admission_blocked",
            data={**budget_log_data, "reason": str(exc)},
        )
        raise BudgetEnforcementUnavailable(str(exc)) from exc
    reservations = _budget_reservation_identities(budget_reservations)
    if charge_plan is None:
        raise LLMUsageAccountingError("Provider dispatch evidence requires a captured charge plan")
    canonical_model = get_canonical_model_id(model) or model
    canonical_requested_model = (
        get_canonical_model_id(requested_model_name) or requested_model_name
        if requested_model_name
        else canonical_model
    )
    canonical_resolved_model = get_canonical_model_id(resolved_model_name or model) or resolved_model_name or model
    provider = charge_plan.provider if charge_plan is not None else get_model_provider(canonical_model)
    billing_scope_id = charge_plan.billing_scope_id
    credential_version_id = charge_plan.credential_version_id
    reservation_ceiling = _budget_reservation_ceiling(budget_reservations)
    if charge_plan is not None and charge_plan.requires_price_snapshot:
        if charge_plan.rate_card is None:
            raise LLMUsageAccountingError("Extension-priced Bedrock dispatch requires a captured rate schedule")
        if price_snapshot is None:
            price_snapshot = snapshot_provider_rate_card(
                rate_card=charge_plan.rate_card,
                model_name=canonical_model,
                operation=charge_plan.operation,
                request_dimensions=charge_plan.request_dimensions,
                ceiling_usd=Decimal(0),
                conservative=False,
                preserve_exact_bedrock_model=charge_plan.pricing_authority == "extension_model_spec",
            )
        if (
            price_snapshot.source_reference != charge_plan.rate_card.rate_card_id
            or price_snapshot.source_digest != charge_plan.rate_card.digest
            or price_snapshot.source_version != charge_plan.rate_card.source_version
            or price_snapshot.source_effective_at != charge_plan.rate_card.effective_from
            or price_snapshot.request_dimensions != charge_plan.request_dimensions
        ):
            raise LLMUsageAccountingError("Attempt price snapshot does not match the captured charge plan")
        if charge_plan.pricing_authority == "extension_model_spec" and (
            charge_plan.extension_pricing_digest is None
            or price_snapshot.source_reference != f"extension-model-spec:{charge_plan.extension_pricing_digest}"
        ):
            raise LLMUsageAccountingError("Attempt price snapshot does not match extension pricing provenance")
    # A Responses API turn is priced as a chat completion (as for OpenAI's
    # captured plan), so key off the charge plan's operation, not the transport.
    priced_operation = charge_plan.operation if charge_plan is not None else operation
    if price_snapshot is None and priced_operation == "chat_completion" and requires_exact_provider_cost_receipt(model):
        # Published catalog prices estimate the hold only. Keep the charge plan
        # receipt-authoritative: actual settlement still requires the provider's
        # receipt, including when it exceeds this request-sized estimate.
        try:
            estimate_card = published_catalog_rate_card(
                model=model,
                provider=provider,
                effective_at=charge_plan.effective_at if charge_plan is not None else datetime.now(timezone.utc),
            )
        except ProviderRateCardPricingError as exc:
            raise ModelPricingMissingError(model) from exc
        price_snapshot = snapshot_provider_rate_card(
            rate_card=estimate_card,
            model_name=canonical_model,
            operation=priced_operation,
            request_dimensions=charge_plan.request_dimensions if charge_plan is not None else {},
            ceiling_usd=Decimal(0),
            conservative=False,
        )
    if price_snapshot is None and charge_plan is not None and charge_plan.rate_card is not None:
        # Preserve the selected ES-258 prices before dispatch, not a later
        # control-DB lookup. Legacy fixed reservations are NOT certified
        # worst-case bounds; Redis admission must not treat them as such.
        price_snapshot = snapshot_provider_rate_card(
            rate_card=charge_plan.rate_card,
            model_name=canonical_model,
            operation=charge_plan.operation,
            request_dimensions=charge_plan.request_dimensions,
            ceiling_usd=Decimal(reservation_ceiling) if reservation_ceiling is not None else Decimal(0),
            conservative=False,
        )
    if price_snapshot is not None and (
        price_snapshot.provider != provider
        or price_snapshot.model_name != canonical_model
        or price_snapshot.operation != (charge_plan.operation if charge_plan is not None else operation)
    ):
        raise LLMUsageAccountingError("Attempt price snapshot identity does not match provider dispatch")
    reservation_estimate = None
    if price_snapshot is None:
        raise LLMUsageAccountingError("Provider dispatch requires captured reservation prices")
    from framework.billing.request_price_ceiling import (
        estimate_provider_batch_reservation,
        image_request_estimate,
        price_request_reservation,
        request_output_limit,
    )
    from framework.budget.funder_authority import AuthorityUnavailable

    try:
        params = request_params if request_params is not None else {}
        input_tokens = None
        if operation == PROVIDER_BATCH_DISPATCH_OPERATION:
            items = params.get("items")
            if (
                not isinstance(items, list)
                or not items
                or any(
                    not isinstance(messages, list)
                    or not messages
                    or any(not isinstance(message, Mapping) for message in messages)
                    for messages in items
                )
            ):
                raise AuthorityUnavailable("Provider batch admission requires every item's assembled messages")
            output_tokens = request_output_limit(params)
            try:
                item_input_tokens = await asyncio.to_thread(
                    lambda: [
                        _litellm_any.token_counter(
                            model=canonical_model, messages=messages, use_default_image_token_count=True
                        )
                        for messages in items
                    ]
                )
            except Exception as exc:
                raise AuthorityUnavailable("Provider batch admission could not estimate item input tokens") from exc
            reservation_estimate = {"item_input_tokens": item_input_tokens, "output_tokens": output_tokens}
            price_snapshot = estimate_provider_batch_reservation(
                price_snapshot, item_input_tokens=item_input_tokens, output_tokens=output_tokens
            )
        elif price_snapshot.operation == "chat_completion":
            messages = params.get("messages")
            if not isinstance(messages, list) or not messages or any(not isinstance(m, Mapping) for m in messages):
                raise AuthorityUnavailable("Chat admission requires the assembled request messages")
            try:
                # Count after request assembly/compaction, off the event loop.
                # Image estimates must never fetch user URLs during admission.
                input_tokens = await asyncio.to_thread(
                    _litellm_any.token_counter,
                    model=canonical_model,
                    messages=messages,
                    tools=params.get("tools"),
                    tool_choice=params.get("tool_choice"),
                    use_default_image_token_count=True,
                )
            except Exception as exc:
                raise AuthorityUnavailable("Chat admission could not estimate request input tokens") from exc
            reservation_estimate = {
                "input_tokens": input_tokens,
                "output_tokens": request_output_limit(params),
            }
        elif price_snapshot.operation == "image_generation":
            reservation_estimate = image_request_estimate(params)
        if operation != PROVIDER_BATCH_DISPATCH_OPERATION:
            # Always reprice the actual request; an earlier snapshot/hold is not
            # permission to reuse a different request's estimate.
            price_snapshot = price_request_reservation(
                price_snapshot,
                context_window=get_model_context_window(canonical_model),
                request_params=params,
                input_tokens=input_tokens,
            )
        reservation_ceiling = canonical_decimal(price_snapshot.ceiling_usd)
    except AuthorityUnavailable as exc:
        if admission_fence is not None:
            logger.warning(
                "Provider budget admission blocked",
                event="chat_budget_admission_blocked",
                data={**budget_log_data, "reason": str(exc)},
            )
            raise BudgetEnforcementUnavailable(str(exc)) from exc
        raise LLMUsageAccountingError("Provider dispatch could not capture a spending estimate") from exc
    release_payload = (
        {
            "usage_event_key": usage_event_key,
            "provider": provider,
            "model_name": canonical_model,
            "reservations": reservations,
        }
        if reservations
        else None
    )
    attempt = await arm_provider_dispatch_attempt(
        tenant_id=tenant_id,
        usage_event_key=usage_event_key,
        budget_reservation_release=release_payload,
        dispatchable=False,
        dispatch_evidence={
            "funding": funding.model_dump(mode="json", by_alias=True),
            "budget_enforcement_enabled": enforce_budget,
            "provider": provider,
            "model_name": canonical_model,
            "requested_model_name": canonical_requested_model or canonical_model,
            "resolved_model_name": canonical_resolved_model,
            "operation": operation,
            "pricing_operation": charge_plan.operation if charge_plan is not None else operation,
            "installation_id": charge_plan.installation_id,
            "billing_scope_id": billing_scope_id,
            "credential_version_id": credential_version_id,
            "principal_type": get_usage_principal_type(),
            "rate_card_id": charge_plan.rate_card_id if charge_plan is not None else None,
            # Exposure evidence only: uncertainty is never measured spend.
            "reservation_ceiling_usd": reservation_ceiling,
            "price_snapshot": price_snapshot.to_payload() if price_snapshot is not None else None,
            "reservation_estimate": reservation_estimate,
            "provider_request_id": provider_request_id,
            "conversation_id": _resolve_usage_conversation_id(context),
            "request_digest": _provider_request_digest(request_params or {"model": canonical_model}),
        },
    )
    redis_reservation_recorded = False
    if admission_fence is not None:
        from framework.budget.funder_admission import admit_prepared_attempt
        from framework.budget.funder_authority import AuthorityUnavailable, ReservationDenied
        from framework.budget.user_redis import UserReservationDenied

        if attempt is None or admission_authority is None:
            raise BudgetEnforcementUnavailable("Provider attempt was not durably prepared for admission")
        try:
            async with tenant_context(tenant_id):
                if enforce_budget:
                    redis_reservation_recorded = await admit_prepared_attempt(
                        get_async_session, admission_authority, attempt, admission_fence
                    )
                else:
                    redis_reservation_recorded = await admit_prepared_attempt(
                        get_async_session, admission_authority, attempt, admission_fence, enforce=False
                    )
        except ReservationDenied as exc:
            logger.warning(
                "Provider budget admission blocked",
                event="chat_budget_admission_blocked",
                data={**budget_log_data, "attempt_id": attempt.attempt_id, "reason": str(exc)},
            )
            if isinstance(exc, RunReservationDenied):
                raise RunBudgetReached() from exc
            if isinstance(exc, UserReservationDenied):
                raise UserBudgetLimitReached() from exc
            raise BudgetLimitReached() from exc
        except AuthorityUnavailable as exc:
            logger.warning(
                "Provider budget admission blocked",
                event="chat_budget_admission_blocked",
                data={**budget_log_data, "attempt_id": attempt.attempt_id, "reason": str(exc)},
            )
            raise BudgetEnforcementUnavailable(str(exc)) from exc
    logger.info(
        "Provider budget admission permitted dispatch; provider completion is not yet confirmed",
        event="chat_budget_dispatch_permitted",
        data={
            **budget_log_data,
            "attempt_id": attempt.attempt_id if attempt else None,
            "redis_reservation_recorded": redis_reservation_recorded,
            "accounting_recovery_required": not redis_reservation_recorded,
        },
    )
    if attempt is not None and budget_reservations is not None:
        budget_reservations.release_delegated = True
    return attempt


async def _enqueue_llm_usage_event_payload(
    *,
    tenant_id: str,
    model: str,
    payload: dict[str, Any],
    budget_reservations: _BudgetReservationBundle | None = None,
    provider_dispatch_attempt: ProviderDispatchAttempt | None = None,
) -> bool:
    try:
        from framework.budget.funder_runtime import deliver_committed_outcome
        from framework.database.connection import get_async_session, get_current_tenant, get_database, tenant_context

        if get_current_tenant() not in (None, tenant_id):
            raise ValueError("Usage tenant differs from the active tenant context")
        if provider_dispatch_attempt is not None and provider_dispatch_attempt.tenant_id != tenant_id:
            raise ValueError("Provider dispatch attempt tenant does not match the usage event tenant")
        async with _accounting_db_semaphore(tenant_id), tenant_context(tenant_id):
            if provider_dispatch_attempt is None:
                await enqueue_outbox(HANDLER_RECORD_LLM_USAGE, payload)
            else:
                database = await get_database()
                async with database.async_session_factory() as session:
                    changed = await prepare_provider_dispatch_finalization_in_session(
                        session,
                        provider_dispatch_attempt,
                        payload,
                    )
                    if not changed:
                        return True
                    outbox_id = await enqueue_outbox_in_session(session, HANDLER_RECORD_LLM_USAGE, payload)
                    await session.commit()
                schedule_outbox_apply(outbox_id, HANDLER_RECORD_LLM_USAGE, payload)
                # Swap the hold for the settled charge (or release it) now,
                # not on the next minute-long delivery poll.
                await deliver_committed_outcome(
                    get_async_session,
                    tenant_id=tenant_id,
                    attempt_id=uuid.UUID(provider_dispatch_attempt.attempt_id),
                )
        if budget_reservations is not None and budget_reservations.has_reservations:
            budget_reservations.accounting_failed = False
            budget_reservations.release_delegated = True
        return True
    except Exception as exc:  # noqa: BLE001 - convert durable accounting failures into a typed runtime error
        logger.warning(
            f"Failed to enqueue LLM usage event for tenant={tenant_id} model={model}: {exc}",
            event="llm_usage.enqueue_failed",
            data={"tenant": tenant_id, "model": model, "error": str(exc)},
        )
        if payload.get("success") is True:
            if budget_reservations is not None and budget_reservations.has_reservations:
                budget_reservations.accounting_failed = True
            reservation_detail = (
                "; the budget reservation will remain until its lease expires"
                if budget_reservations is not None and budget_reservations.has_reservations
                else ""
            )
            raise LLMUsageAccountingError(
                f"Successful LLM usage could not be durably recorded{reservation_detail}"
            ) from exc
        if Decimal(str(payload["total_cost_usd"])) > 0 and budget_reservations and budget_reservations.has_reservations:
            budget_reservations.accounting_failed = True
            raise LLMUsageAccountingError(
                "LLM usage could not be durably recorded; the budget reservation will remain until its lease expires"
            ) from exc
        return False


async def check_and_reserve_tenant_capacity(
    tenant_id: str | None,
    context: Any | None = None,
    *,
    response_metadata: dict[str, Any] | None = None,
) -> _BudgetReservationBundle:
    # Budget preflight reads durable month-to-date spend (usage rows plus
    # pending usage outbox rows), then reserves allowance for one in-flight
    # request before touching the provider. Completion releases the reservation;
    # it does not write a second month-to-date spend counter.
    #
    # Budget checks run BEFORE the rate-limit reservation
    # (counter-mutating), so a budget-exceeded request never consumes the
    # shared RPM allocation that other in-budget users depend on.
    #
    # Concurrency overshoot bound. Outstanding reservations are shared in Redis;
    # without Redis, budget enforcement fails closed before provider dispatch.
    if not tenant_id:
        return _BudgetReservationBundle()
    user_id = _resolve_usage_user_id(context)
    reservations = _BudgetReservationBundle()
    budget_result: dict[str, Any] = {"has_user_id": bool(user_id)}
    with _diagnostic_span(
        response_metadata,
        _PREPARE_MODEL_STREAM_DIAGNOSTIC,
        "budget_reservation",
        "Budget reservation",
        input_data=budget_result,
    ) as budget_span:
        budget_result["reserved"] = True
        if budget_span is not None:
            budget_span["result"] = dict(budget_result)

    async def _release_budget_reservation_bundle_with_trace(
        reservations: _BudgetReservationBundle,
        *,
        response_metadata: dict[str, Any] | None,
    ) -> None:
        with _diagnostic_span(
            response_metadata,
            _PREPARE_MODEL_STREAM_DIAGNOSTIC,
            "release_budget_reservation",
            "Release budget reservation",
        ):
            await _release_budget_reservation_bundle(reservations, operation="rate_limit_reservation")

    try:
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
    except (asyncio.CancelledError, Exception):
        await _release_budget_reservation_bundle_with_trace(
            reservations,
            response_metadata=response_metadata,
        )
        raise
    return reservations


async def reserve_tenant_budget_capacity(
    tenant_id: str | None,
    context: Any | None = None,  # noqa: ARG001 - retained call contract; arming owns reservation now.
) -> _BudgetReservationBundle:
    """Reserve one additional provider attempt without consuming another logical-request RPM slot."""
    if not tenant_id:
        return _BudgetReservationBundle()
    return _BudgetReservationBundle()


def _budget_context_for_provider_attempt(context: Any | None) -> BudgetContext | None:
    explicit = getattr(context, "budget_context", None)
    if isinstance(explicit, BudgetContext):
        return explicit
    ambient = get_current_budget_context()
    if ambient is not None:
        return ambient
    # Fall back to the bound principal, which is where the other two ultimately
    # come from: the middleware resolves it per credential and background
    # workers resolve it when they build theirs. Work that never assembles a
    # request context - sleep-time memory, wiki curation, batch and scheduled
    # jobs - would otherwise be refused for lack of a context that was resolved
    # and available all along.
    #
    # This is not a relaxation. A scoped session's principal carries the
    # subject sealed into its snapshot, so the fallback yields that subject
    # rather than a broader one, and an attempt with no principal at all is
    # still refused.
    principal = getattr(get_auth_principal(), "runtime_budget_context", None)
    if isinstance(principal, BudgetContext):
        return principal
    return None


async def _prepare_provider_budget_attempt(**_: Any) -> None:
    """Retired provider-extensible budget path; monthly capacity owns admission."""
    return None


def _provider_attempt_budget_manager(
    *,
    database: Any,
    tenant_id: str,
    redis_client: Any,
) -> ProviderAttemptBudgetManager:
    """Reuse one manager per tenant database so concurrent chats can batch safely."""

    cache = getattr(database, "_agentflow_budget_attempt_managers", None)
    if not isinstance(cache, dict):
        cache = {}
        database._agentflow_budget_attempt_managers = cache
    cache_key = (settings.ENVIRONMENT, tenant_id)
    cached = cache.get(cache_key)
    if isinstance(cached, tuple) and len(cached) == 2 and cached[0] is redis_client:
        return cached[1]
    manager = ProviderAttemptBudgetManager(
        session_factory=database.async_session_factory,
        shard=TenantShardIdentity.from_tenant_database(
            environment=settings.ENVIRONMENT,
            tenant_database=tenant_id,
        ),
        redis_client=redis_client,
    )
    cache[cache_key] = (redis_client, manager)
    return manager


async def prepare_provider_budget_attempt_with_reservation(
    *,
    tenant_id: str | None,
    context: Any | None,
    event_key: str,
    requested_model: str,
    resolved_model: str,
    reservation_usd: Decimal,
    operation: str,
    service_tier: str | None,
    pricing_version: str,
    reservation_ttl_seconds: int = 3600,
) -> _ProviderBudgetAttempt | None:
    """Retired. Budget enforcement is the legacy monthly-cap path again.

    This is the underlying admission entry point, and retiring it here is what
    makes the retirement complete. Embeddings, reranking and the embedding
    credential probe call it *directly* rather than through
    ``_prepare_provider_budget_attempt``, so neutering only that wrapper left
    those three paths still failing closed on a database with usage history --
    the exact outage this revert exists to end.

    Returns ``None`` unconditionally, not behind a setting. Every caller either
    guards on ``None`` or passes the result to
    ``mark_provider_budget_attempt_started``, which does.

    The signature is kept so callers need no change while the subsystem is out
    of service.
    """

    _ = (
        tenant_id,
        context,
        event_key,
        requested_model,
        resolved_model,
        reservation_usd,
        operation,
        service_tier,
        pricing_version,
        reservation_ttl_seconds,
    )
    return None


def provider_budget_attempt_reference(attempt: _ProviderBudgetAttempt) -> dict[str, str]:
    """Return the compact durable journal reference safe for batch metadata."""

    return {
        "period_start": attempt.admitted.plan.period.period_start.isoformat(),
        "operation_id": str(attempt.admitted.plan.operation_id),
    }


async def restore_provider_budget_attempts(
    *,
    tenant_id: str,
    references: list[dict[str, Any]],
) -> list[_ProviderBudgetAttempt]:
    """Restore durable attempts in one query and verify their active tenant shard."""

    from framework.budget.attempts import load_admitted_budget_attempts_in_session
    from framework.database.connection import get_database

    shard = TenantShardIdentity.from_tenant_database(
        environment=settings.ENVIRONMENT,
        tenant_database=tenant_id,
    )
    database = await get_database()
    async with database.async_session_factory() as session:
        admitted_attempts = await load_admitted_budget_attempts_in_session(session, references)
    if any(
        admitted.namespace.shard != shard or admitted.plan.tenant_shard_key != shard.tenant_shard_key
        for admitted in admitted_attempts
    ):
        raise BudgetEnforcementUnavailable("Budget attempt snapshot does not belong to the active tenant shard")
    manager = _provider_attempt_budget_manager(
        database=database,
        tenant_id=tenant_id,
        redis_client=_require_budget_redis(),
    )
    return [_ProviderBudgetAttempt(manager=manager, admitted=admitted) for admitted in admitted_attempts]


async def _mark_provider_budget_attempt_started(attempt: _ProviderBudgetAttempt | None) -> None:
    if attempt is not None:
        try:
            await attempt.manager.mark_provider_started(attempt.admitted)
        except Exception:
            await attempt.manager.abort_before_provider(attempt.admitted)
            raise


prepare_chat_provider_budget_attempt = _prepare_provider_budget_attempt
mark_provider_budget_attempt_started = _mark_provider_budget_attempt_started


async def _resolve_cached_litellm_credentials(
    tenant_id: str | None,
    *,
    target_model: str,
    response_metadata: dict[str, Any] | None = None,
) -> Any:
    with _diagnostic_span(
        response_metadata,
        _PREPARE_MODEL_STREAM_DIAGNOSTIC,
        "credential_lookup",
        "Credential lookup",
        input_data={"tenant_scoped": bool(tenant_id), "model": target_model},
    ) as credential_span:
        cached = cached_tenant_litellm_credentials(tenant_id, target_model)
        if cached is not None:
            if credential_span is not None:
                credential_span["result"] = {
                    "credential_param_count": len(cached.params),
                    "cache_hit": True,
                }
            return cached
        credentials = await resolve_tenant_litellm_credentials(tenant_id, target_model)
        store_tenant_litellm_credentials(tenant_id, target_model, credentials)
        if credential_span is not None:
            credential_span["result"] = {
                "credential_param_count": len(getattr(credentials, "params", {}) or {}),
                "cache_hit": False,
            }
        return credentials


async def record_raw_chat_completion_usage(
    *,
    tenant_id: str | None,
    context: Any | None,
    model: str,
    response: Any,
    duration_ms: int,
    usage_event_key: str | None = None,
    provider_budget_attempt: _ProviderBudgetAttempt | None = None,
    budget_reservations: _BudgetReservationBundle | None = None,
    provider_dispatch_attempt: ProviderDispatchAttempt | None = None,
    credential_version_reference: str | None = None,
    charge_plan: ProviderChargePlan | None = None,
    success: bool = True,
    error_type: str | None = None,
    operation: str = "chat_completion",
    requested_model_name: str | None = None,
    resolved_model_name: str | None = None,
    requested_service_tier: str | None = None,
) -> None:
    """Record a usage event for a non-streaming chat completion obtained from a
    raw ``litellm.acompletion`` call that bypasses ``create_chat_completion``.

    Reuses the same token/cost extraction as the service's non-streaming
    recording path (``_extract_cache_tokens`` / ``_extract_reasoning_tokens`` /
    ``_cost_breakdown_for_exact_model``) so probe calls bill identically to
    served traffic. ``context`` carries attribution (e.g. the ``System`` bucket
    for admin connectivity tests)."""
    # Keep this token/cost/record/spend sequence in sync with the service's
    # non-streaming recording path (``create_chat_completion``, search for
    # "Extract token/cost metrics"). It is intentionally NOT extracted into a
    # shared helper: the service copy interleaves these steps with
    # ``_record_context_metrics``, LLMObs span annotation, ``effective_service_tier``
    # and ``enable_cost_tracking`` gating that this probe path has no use for.
    del credential_version_reference
    if tenant_id is not None and charge_plan is None:
        raise LLMUsageAccountingError("Successful raw chat usage requires a captured provider charge plan")
    usage = getattr(response, "usage", None)
    input_tokens = usage_int(usage, "prompt_tokens", "input_tokens")
    output_tokens = usage_int(usage, "completion_tokens", "output_tokens")
    cache_usage = _extract_cache_tokens(usage)
    cache_read_tokens, cache_creation_tokens = cache_usage
    reasoning_tokens = _extract_reasoning_tokens(usage)
    usage_input_cost = 0.0
    output_cost = 0.0
    cached_cost = 0.0
    cache_write_cost = 0.0
    total_cost = 0.0
    pricing_version = get_pricing_version()
    pricing_basis: dict[str, Any] = {}
    exact_receipt = _provider_cost_receipt_or_none(requested_model_name=model, result=response, usage=usage)
    _require_rate_card_provider_usage(
        model=model,
        usage=usage,
        charge_plan=charge_plan,
        receipt=exact_receipt,
    )
    execution_charge: ExecutionCharge | None = None
    non_cached_input = max(0, input_tokens - cache_read_tokens - cache_creation_tokens)
    cost_model = _rate_card_accounting_model_name(
        _response_model_name(response, model),
        charge_plan=charge_plan,
    )
    breakdown, _ = _cost_breakdown_for_exact_model(
        model_name=cost_model,
        requested_model_name=model,
        input_tokens=non_cached_input,
        output_tokens=output_tokens,
        cached_tokens=cache_read_tokens,
        cache_write_tokens=cache_creation_tokens,
        service_tier=_service_tier_for_exact_accounting(
            model=model,
            charge_plan=charge_plan,
            requested_service_tier=requested_service_tier,
            provider_reported_service_tier=_provider_reported_service_tier(response),
        ),
        cache_write_5m_tokens=cache_usage.cache_write_5m_tokens,
        cache_write_1h_tokens=cache_usage.cache_write_1h_tokens,
        cache_write_ttl_breakdown_present=cache_usage.ttl_breakdown_present,
        result=response,
        usage=usage,
        receipt=exact_receipt,
        charge_plan=charge_plan,
    )
    if breakdown is None:
        raise ModelPricingMissingError(cost_model)
    usage_input_cost = breakdown["input_cost_usd"]
    output_cost = breakdown["output_cost_usd"]
    cached_cost = breakdown["cached_cost_usd"]
    cache_write_cost = breakdown["cache_write_cost_usd"]
    total_cost = breakdown["total_cost_usd"]
    pricing_version = breakdown["pricing_version"]
    pricing_basis = breakdown["pricing_basis"]
    execution_charge = breakdown["execution_charge"]

    recorded = await record_llm_usage_event(
        tenant_id=tenant_id,
        context=context,
        model=cost_model,
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        cached_tokens=cache_read_tokens,
        cache_write_tokens=cache_creation_tokens,
        reasoning_tokens=reasoning_tokens,
        input_cost_usd=usage_input_cost,
        output_cost_usd=output_cost,
        cached_cost_usd=cached_cost,
        cache_write_cost_usd=cache_write_cost,
        total_cost_usd=total_cost,
        pricing_version=pricing_version,
        pricing_basis=pricing_basis,
        usage_event_key=usage_event_key,
        duration_ms=duration_ms,
        success=success,
        error_type=error_type,
        metadata={"operation": operation, "stream": False, **_provider_response_metadata(response)},
        provider_budget_attempt=provider_budget_attempt,
        budget_reservations=budget_reservations,
        provider_dispatch_attempt=provider_dispatch_attempt,
        execution_charge=execution_charge,
        installation_id=charge_plan.installation_id if charge_plan is not None else None,
        billing_scope_id=charge_plan.billing_scope_id if charge_plan is not None else None,
        credential_version_id=charge_plan.credential_version_id if charge_plan is not None else None,
        rate_card_id=charge_plan.rate_card_id if charge_plan is not None else None,
        billing_provider=charge_plan.provider if charge_plan is not None else None,
        requested_model_name=requested_model_name or model,
        resolved_model_name=resolved_model_name or model,
        served_model_name=cost_model,
    )
    if tenant_id and not recorded:
        raise LLMUsageAccountingError("Billable raw chat usage could not be durably recorded")


async def record_raw_embedding_usage(
    *,
    tenant_id: str | None,
    context: Any | None,
    model: str,
    response: Any,
    duration_ms: int,
    usage_event_key: str | None = None,
    provider_budget_attempt: _ProviderBudgetAttempt | None = None,
    budget_reservations: _BudgetReservationBundle | None = None,
    provider_dispatch_attempt: ProviderDispatchAttempt | None = None,
    credential_version_reference: str | None = None,
    charge_plan: ProviderChargePlan | None = None,
    metadata: dict[str, Any] | None = None,
    requested_model_name: str | None = None,
    resolved_model_name: str | None = None,
) -> None:
    """Record a usage event for an embedding obtained from a raw
    ``litellm.aembedding`` call that bypasses the embedder pipeline.

    Direct providers use the request-time embedding rate card with Decimal
    arithmetic. Receipt-authoritative providers must return their exact charge
    in the completed response or accounting fails closed."""
    del credential_version_reference
    if tenant_id is not None and charge_plan is None:
        raise LLMUsageAccountingError("Successful raw embedding usage requires a captured provider charge plan")
    usage = getattr(response, "usage", None)
    event_metadata = {
        "operation": "embedding",
        **(metadata or {}),
        **_provider_usage_metadata(usage),
        **_provider_response_metadata(response),
    }
    usage_fields = ("prompt_tokens", "input_tokens", "total_tokens")
    input_tokens = usage_int(usage, *usage_fields)
    requested_model = requested_model_name or model
    resolved_model = resolved_model_name or model
    served_model = _response_model_name(response, resolved_model)
    accounting_model = served_model
    ceiling: CostBreakdown | None = None
    exact_receipt: ProviderCostReceipt | None = None
    try:
        exact_receipt = _provider_cost_receipt_or_none(requested_model_name=model, result=response, usage=usage)
        if exact_receipt is None and not any(usage_field(usage, field) is not None for field in usage_fields):
            raise LLMUsageAccountingError("Successful embedding response omitted billable token usage")
        if requires_exact_provider_cost_receipt(model) and exact_receipt is None:
            raise ProviderCostReceiptMissingError(model)
        if charge_plan is not None and charge_plan.rate_card is not None:
            accounting_model = _rate_card_accounting_model_name(served_model, charge_plan=charge_plan)
    except (ModelPricingMissingError, ProviderCostReceiptMissingError) as pricing_exc:
        # The embedding was produced and billed; only its exact price is
        # unavailable. The flagged bound marks the attempt unknown, never settled.
        exact_receipt = None
        ceiling = _apply_estimated_ceiling(
            _estimated_ceiling_breakdown(
                requested_model_name=model,
                charge_plan=charge_plan,
                budget_reservations=budget_reservations,
                input_tokens=input_tokens,
            ),
            exc=pricing_exc,
            model=model,
            tenant_id=tenant_id,
            operation="embedding",
        )
    pricing = embedding_input_pricing(accounting_model)
    if (
        ceiling is None
        and not requires_exact_provider_cost_receipt(model)
        and input_tokens > 0
        and pricing is None
        and (charge_plan is None or charge_plan.rate_card is None)
    ):
        # Preflight proved the REQUESTED embedding model priceable; the provider
        # served a model id we have no rate for. The embedding was produced and
        # billed, so bound the charge instead of dropping it. The ceiling still
        # re-raises when no basis exists at all.
        ceiling = _apply_estimated_ceiling(
            _estimated_ceiling_breakdown(
                requested_model_name=model,
                charge_plan=charge_plan,
                budget_reservations=budget_reservations,
                input_tokens=input_tokens,
            ),
            exc=ModelPricingMissingError(accounting_model),
            model=accounting_model,
            tenant_id=tenant_id,
            operation="embedding",
        )
    rate = pricing["rate"] if pricing is not None else None
    cost = Decimal(input_tokens) * rate if rate is not None and input_tokens > 0 else Decimal(0)
    pricing_version = pricing["pricing_version"] if pricing is not None else get_pricing_version()
    pricing_basis: dict[str, Any]
    execution_charge: ExecutionCharge | None = None
    rate_card_id: str | None = None
    if ceiling is not None:
        cost = ceiling["total_cost_usd"]
        pricing_version = ceiling["pricing_version"]
        pricing_basis = {**ceiling["pricing_basis"], "billable_units": input_tokens, "operation": "embedding"}
        execution_charge = ceiling["execution_charge"]
        rate_card_id = _charge_rate_card_id(execution_charge, charge_plan)
    elif exact_receipt is not None:
        breakdown, _ = _cost_breakdown_for_exact_model(
            model_name=accounting_model,
            requested_model_name=model,
            input_tokens=input_tokens,
            output_tokens=0,
            cached_tokens=0,
            cache_write_tokens=0,
            service_tier=None,
            result=response,
            usage=usage,
            receipt=exact_receipt,
            charge_plan=charge_plan,
        )
        if breakdown is None:
            raise ModelPricingMissingError(model)
        cost = breakdown["total_cost_usd"]
        pricing_version = breakdown["pricing_version"]
        pricing_basis = {**breakdown["pricing_basis"], "billable_units": input_tokens, "operation": "embedding"}
        execution_charge = breakdown["execution_charge"]
    elif charge_plan is not None and charge_plan.rate_card is not None:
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
            meter_quantities={"input_tokens": Decimal(input_tokens)},
        )
        cost = execution_charge.total
        pricing_version = charge_plan.rate_card.source_version
        rate_card_id = charge_plan.rate_card.rate_card_id
        pricing_basis = {
            "pricing_source": "provider_rate_card",
            "rate_card_id": rate_card_id,
            "rate_card_source": charge_plan.rate_card.source,
            "rate_card_digest": charge_plan.rate_card.digest,
            "billable_units": input_tokens,
            "operation": "embedding",
        }
    elif pricing is not None:
        pricing_basis = {
            **pricing,
            "rate": str(rate),
            "billable_units": input_tokens,
            "operation": "embedding",
        }
        execution_charge = ExecutionCharge(
            source="rate_card",
            source_reference=pricing_version,
            lines=(
                BillableLineItem(
                    meter="input_tokens",
                    quantity=Decimal(input_tokens),
                    unit="token",
                    unit_size=Decimal(1),
                    unit_price=rate,
                    amount=cost,
                    dimensions={
                        "model": get_canonical_model_id(accounting_model) or accounting_model,
                        "operation": "embedding",
                    },
                ),
            ),
            total=cost,
        )
    else:
        pricing_basis = {"pricing_source": "missing", "operation": "embedding"}

    # A request-total charge (a provider receipt, or a ceiling with no card
    # behind it) allocates nothing across meters.
    component_input_cost = cost if _charge_allocates_across_meters(execution_charge, rate_card_id) else Decimal(0)
    recorded = await record_llm_usage_event(
        tenant_id=tenant_id,
        context=context,
        model=accounting_model,
        input_tokens=input_tokens,
        output_tokens=0,
        cached_tokens=0,
        cache_write_tokens=0,
        input_cost_usd=component_input_cost,
        total_cost_usd=cost,
        pricing_version=pricing_version,
        pricing_basis=pricing_basis,
        usage_event_key=usage_event_key,
        duration_ms=duration_ms,
        success=True,
        metadata=event_metadata,
        provider_budget_attempt=provider_budget_attempt,
        budget_reservations=budget_reservations,
        provider_dispatch_attempt=provider_dispatch_attempt,
        execution_charge=execution_charge,
        installation_id=charge_plan.installation_id if charge_plan is not None else None,
        billing_scope_id=charge_plan.billing_scope_id if charge_plan is not None else None,
        credential_version_id=charge_plan.credential_version_id if charge_plan is not None else None,
        rate_card_id=rate_card_id,
        billing_provider=charge_plan.provider if charge_plan is not None else None,
        requested_model_name=requested_model,
        resolved_model_name=resolved_model,
        served_model_name=accounting_model,
    )
    if tenant_id and not recorded:
        if budget_reservations is not None:
            budget_reservations.accounting_failed = True
        raise LLMUsageAccountingError("Embedding usage could not be durably recorded")


async def record_provider_attempt_failure(
    *,
    tenant_id: str | None,
    context: Any | None,
    model: str,
    operation: str,
    usage_event_key: str,
    provider_budget_attempt: _ProviderBudgetAttempt | None = None,
    budget_reservations: _BudgetReservationBundle | None = None,
    provider_dispatch_attempt: ProviderDispatchAttempt | None = None,
    provider_started: bool = True,
    no_spend_proven: bool,
    provider_request_id: str | None = None,
    duration_ms: int,
    error_type: str,
    billing_provider: str | None = None,
    requested_model_name: str | None = None,
    resolved_model_name: str | None = None,
    served_model_name: str | None = None,
) -> bool:
    """Durably retain an attempted provider call as uncertain spend."""

    if provider_budget_attempt is not None:
        return await record_llm_usage_event(
            tenant_id=tenant_id,
            context=context,
            model=model,
            input_tokens=0,
            output_tokens=0,
            cached_tokens=0,
            cache_write_tokens=0,
            usage_event_key=usage_event_key,
            duration_ms=duration_ms,
            success=False,
            error_type=error_type,
            metadata={"operation": operation},
            provider_budget_attempt=provider_budget_attempt,
            billing_provider=billing_provider,
            requested_model_name=requested_model_name,
            resolved_model_name=resolved_model_name,
            served_model_name=served_model_name,
        )
    return await _record_failed_provider_attempt(
        tenant_id=tenant_id,
        context=context,
        model=model,
        usage_event_key=usage_event_key,
        duration_ms=duration_ms,
        error_type=error_type,
        operation=operation,
        stream=False,
        reasoning_effort=None,
        provider_started=provider_started,
        no_spend_proven=no_spend_proven,
        provider_request_id=provider_request_id,
        budget_reservations=budget_reservations,
        provider_dispatch_attempt=provider_dispatch_attempt,
        billing_provider=billing_provider,
        requested_model_name=requested_model_name,
        resolved_model_name=resolved_model_name,
        served_model_name=served_model_name,
    )


async def settle_unknown_attempt_from_receipt(
    attempt: ProviderDispatchAttempt,
    *,
    dispatch_evidence: dict[str, Any],
    receipt: ProviderCostReceipt,
    observed_model_name: str,
    input_tokens: int,
    output_tokens: int,
    cached_tokens: int,
    reasoning_tokens: int,
    unknown_reason: str,
) -> bool:
    """Settle a dispatched call whose charge was unknown from the provider's own later receipt.

    The call itself still failed from AgentFlow's side, so the usage row keeps
    ``success=False`` and the original unknown reason; only the charge is now exact.
    """
    model = dispatch_evidence["model_name"]
    breakdown, _ = _cost_breakdown_for_exact_model(
        model_name=observed_model_name,
        requested_model_name=model,
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        cached_tokens=cached_tokens,
        cache_write_tokens=0,
        service_tier=None,
        receipt=receipt,
    )
    assert breakdown is not None  # a receipt-priced model always returns its breakdown
    return await record_llm_usage_event(
        tenant_id=attempt.tenant_id,
        context=None,
        model=model,
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        cached_tokens=cached_tokens,
        cache_write_tokens=0,
        reasoning_tokens=reasoning_tokens,
        input_cost_usd=breakdown["input_cost_usd"],
        output_cost_usd=breakdown["output_cost_usd"],
        cached_cost_usd=breakdown["cached_cost_usd"],
        cache_write_cost_usd=breakdown["cache_write_cost_usd"],
        total_cost_usd=breakdown["total_cost_usd"],
        pricing_version=breakdown["pricing_version"],
        pricing_basis=breakdown["pricing_basis"],
        usage_event_key=attempt.usage_event_key,
        success=False,
        error_type=unknown_reason,
        metadata={"operation": dispatch_evidence["operation"], "charge_resolved_by": receipt.source},
        provider_dispatch_attempt=attempt,
        execution_charge=breakdown["execution_charge"],
        installation_id=dispatch_evidence["installation_id"],
        billing_scope_id=dispatch_evidence["billing_scope_id"],
        credential_version_id=dispatch_evidence["credential_version_id"],
        billing_provider=dispatch_evidence["provider"],
        requested_model_name=dispatch_evidence["requested_model_name"],
        resolved_model_name=dispatch_evidence["resolved_model_name"],
    )


def resolve_usage_user_id(context: Any | None = None) -> str | None:
    _ = context
    return get_usage_principal_id()


_resolve_usage_user_id = resolve_usage_user_id


def _resolve_usage_conversation_id(context: Any | None) -> str | None:
    """Link an attempt and its usage row to the same conversation, the key evaluation reports read spend by."""
    conversation_id = getattr(context, "conversation_id", None)
    if conversation_id is None:
        return get_conversation_id()
    return conversation_id


def _resolve_usage_agent_id(context: Any | None = None) -> str | None:
    context_agent_id = getattr(context, "agent_id", None)
    if context_agent_id:
        return str(context_agent_id)
    context_agent_name = getattr(context, "agent_name", None)
    if isinstance(context_agent_name, str) and context_agent_name.strip():
        return None
    metadata = getattr(context, "metadata", None)
    additional_data = getattr(metadata, "additional_data", None)
    if isinstance(additional_data, dict):
        if additional_data.get("agent_id"):
            return str(additional_data["agent_id"])
        agent_name = additional_data.get("agent_name")
        if isinstance(agent_name, str) and agent_name.strip():
            return None
    return get_agent_id()


def _resolve_usage_agent_name(context: Any | None = None) -> str | None:
    context_agent_name = getattr(context, "agent_name", None)
    if isinstance(context_agent_name, str) and context_agent_name.strip():
        return context_agent_name.strip()

    metadata = getattr(context, "metadata", None)
    additional_data = getattr(metadata, "additional_data", None)
    if isinstance(additional_data, dict):
        agent_name = additional_data.get("agent_name")
        if isinstance(agent_name, str) and agent_name.strip():
            return agent_name.strip()
    # Mirrors ``_resolve_usage_agent_id`` — when the LLM call's context
    # doesn't carry the name (which is the common path for Agent.run loops
    # whose ExecutionContext has no agent_name field), fall back to the
    # contextvar Agent.run sets at turn entry so sub-agent calls attribute
    # to the right agent in the cost dashboard.
    return get_agent_name()


_record_llm_usage_event = record_llm_usage_event


def normalize_llm_parameters(model_name: str, **params: Any) -> dict[str, Any]:
    """Normalize LLM parameters based on model-specific requirements.

    Currently only normalizes temperature via the model registry — kept as a
    function so both the chat-completions and responses code paths (and tests
    that patch it) share one entry point for future parameter coercions.
    """
    normalized = dict(params)
    normalized["temperature"] = _dispatch_temperature(model_name, normalized.get("temperature"))
    return normalized


_LOGGED_OUT_OF_RANGE_TEMPERATURES: set[tuple[str, float]] = set()


def _dispatch_temperature(model_name: str, temperature: float | None) -> float:
    """The temperature dispatched for ``model_name``, warning when a configured value is not honoured.

    A temperature outside the model's allowed range is replaced by the nearest
    allowed value; on a fixed-temperature model that means the configured value
    is dropped entirely. The warning is logged once per model and value and
    counted on every call.
    """
    normalized = normalize_temperature_for_model(model_name, temperature)
    if temperature is not None and normalized != temperature:
        spec = get_model_spec(model_name)
        allowed_range = [spec.min_temperature, spec.max_temperature] if spec is not None else None
        key = (model_name, float(temperature))
        if key not in _LOGGED_OUT_OF_RANGE_TEMPERATURES:
            _LOGGED_OUT_OF_RANGE_TEMPERATURES.add(key)
            logger.warning(
                f"Configured temperature {temperature} is outside the allowed range {allowed_range} for model "
                f"'{model_name}'; it is not applied (dispatching {normalized}).",
                event="llm.temperature_dropped",
                data={
                    "model": model_name,
                    "configured_temperature": temperature,
                    "dispatched_temperature": normalized,
                    "allowed_range": allowed_range,
                },
            )
        from framework.observability.metrics import safe_increment

        safe_increment("llm.temperature_dropped", tags=[f"provider:{_provider_tag_for_model(model_name)}"])
    return normalized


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


class InvalidPreviousResponseIdError(RuntimeError):
    """Raised when a stored Responses API continuation pointer is no longer valid.

    **Public contract.** Callers catch this exception type specifically to
    distinguish "retry without ``previous_response_id``" from generic
    upstream failures — a bare ``RuntimeError`` would force them to string-
    match the error message to decide whether the pointer is the culprit.

    The typical recovery path is: drop the cached ``previous_response_id``,
    rebuild the request with full message history, and retry once. Falling
    back to a full-history request is safe because the Responses API accepts
    either shape; only the token accounting and latency change.

    Exposed alongside :class:`framework.cancellation.OperationCancelled` as
    the two typed exceptions callers may rely on when integrating with the
    LLM service — see the module docstring for the full public-contract
    list. Attributes ``model``, ``previous_response_id``, and ``cause`` are
    surfaced for logging and metrics.
    """

    def __init__(self, *, model: str, previous_response_id: str, cause: Exception):
        self.model = model
        self.previous_response_id = previous_response_id
        self.cause = cause
        super().__init__(
            f"Responses API previous_response_id '{previous_response_id}' was not found for model '{model}'"
        )


def _normalize_content_part_for_openai_responses(part: Any) -> Any:
    """Map chat-completion content parts to OpenAI Responses API shape."""
    if not isinstance(part, dict):
        return part

    part_type = part.get("type")
    if part_type == "text":
        return {"type": "input_text", "text": part.get("text", "")}

    if part_type == "image_url":
        image_url = part.get("image_url")
        detail = None
        if isinstance(image_url, dict):
            detail = image_url.get("detail")
            image_url = image_url.get("url")

        if not isinstance(image_url, str) or not image_url:
            return part

        normalized_part: dict[str, Any] = {"type": "input_image", "image_url": image_url}
        if detail in {"low", "high", "auto"}:
            normalized_part["detail"] = detail
        return normalized_part

    return part


def _normalize_responses_input_content(content: Any, model_name: str | None) -> Any:
    """Normalize chat-completion content-part arrays for Responses API requests."""
    if not isinstance(model_name, str):
        return content

    if isinstance(content, dict):
        return [_normalize_content_part_for_openai_responses(content)]
    if isinstance(content, list):
        return [_normalize_content_part_for_openai_responses(part) for part in content]
    return content


def fold_thinking_delta(
    delta_blocks: Any,
    *,
    pending_text: list[str],
    buffer: list[dict[str, Any]],
) -> None:
    """Fold streaming Anthropic ``thinking_blocks`` frames into signed blocks.

    LiteLLM surfaces ``thinking_blocks`` on chat-completion deltas as
    partial frames: text-only entries during the thinking window, then a
    signature-bearing entry at the end. Anthropic requires the final
    combined ``{thinking, signature}`` block when replayed on a
    continuation turn that carries ``tool_use``, so we assemble frames
    eagerly rather than keeping raw deltas around.

    Mirrors ``ChunkProcessor.get_combined_thinking_content`` in LiteLLM
    (streaming_chunk_builder_utils.py) but runs inline on each delta so
    the caller doesn't need to buffer every chunk.

    Callers pass mutable ``pending_text`` and ``buffer`` lists; the
    function mutates both. ``pending_text`` holds accumulated text that
    has not yet received a signature and is cleared on flush / redacted
    frame. Partial blocks left in ``pending_text`` when the stream ends
    are dropped (no valid signature to pair with).
    """
    if not delta_blocks:
        return
    for raw_block in delta_blocks:
        if isinstance(raw_block, dict):
            block = raw_block
        elif hasattr(raw_block, "model_dump"):
            block = raw_block.model_dump()
        else:
            continue
        block_type = block.get("type")
        if block_type == "redacted_thinking":
            pending_text.clear()
            data = block.get("data")
            if data:
                buffer.append({"type": "redacted_thinking", "data": data})
        elif block_type == "thinking":
            text = block.get("thinking")
            if text:
                pending_text.append(text)
            signature = block.get("signature")
            if signature:
                buffer.append(
                    {
                        "type": "thinking",
                        "thinking": "".join(pending_text),
                        "signature": signature,
                    }
                )
                pending_text.clear()


_JSON_OBJECT_INSTRUCTION = "Return exactly one JSON object."


def _is_gemini_model(model_name: str | None) -> bool:
    """Return True when the model routes through LiteLLM's Gemini provider."""
    if not isinstance(model_name, str):
        return False
    return extract_provider(model_name, default=None) == "gemini"


def _validate_tool_support(model_name: str, tools: list[dict[str, Any]] | None) -> None:
    if not tools:
        return
    spec = get_model_spec(model_name)
    if spec is None or not spec.supports_tools:
        raise ValueError(f"Model '{model_name}' does not support tool calling")


def _provider_tag_for_model(model_name: str) -> str:
    provider = get_model_provider(model_name, default=None) or extract_provider(model_name, default=None)
    return provider or "unknown"


_OPTIONAL_CHAT_PARAMS_TO_PREFLIGHT: frozenset[str] = frozenset(
    {
        "seed",
        "top_p",
        "frequency_penalty",
        "presence_penalty",
        "stop",
        "response_format",
        "tool_choice",
    }
)
_LOGGED_UNSUPPORTED_PARAMS: set[tuple[str, str, str]] = set()

_REASONING_PROVENANCE_KEY = "reasoning_provenance"
_REASONING_REPLAY_SUPPRESSED_METRIC = "reasoning_blocks_replay_suppressed"


def _preserve_reasoning_content_for_dispatch(message: dict[str, Any], model: str) -> bool:
    """Keep DeepSeek V4 CoT on assistant tool-call turns for the next request."""
    return (
        model in DEEPSEEK_V4_REASONING_MODELS
        and message.get("role") == MessageRole.ASSISTANT
        and bool(message.get("tool_calls"))
        and isinstance(message.get("reasoning_content"), str)
    )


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


def _preflight_litellm_params(
    params: dict[str, Any],
    *,
    model_name: str,
    candidate_params: frozenset[str] = _OPTIONAL_CHAT_PARAMS_TO_PREFLIGHT,
    required_params: frozenset[str] = frozenset(),
) -> dict[str, Any]:
    try:
        supported_params = litellm.get_supported_openai_params(model=model_name)
    except Exception as exc:  # noqa: BLE001 - final drop_params still protects the provider call
        if required_params & params.keys():
            raise ValueError(f"Could not verify required LiteLLM parameters for model '{model_name}'") from exc
        logger.warning(
            f"Could not inspect LiteLLM supported params for model '{model_name}': {exc}",
            event="llm.param_support_lookup_failed",
            data={"model": model_name},
        )
        return params
    if supported_params is None:
        if required_params & params.keys():
            raise ValueError(f"Could not verify required LiteLLM parameters for model '{model_name}'")
        return params
    if not isinstance(supported_params, list | tuple | set | frozenset):
        if required_params & params.keys():
            raise ValueError(f"Could not verify required LiteLLM parameters for model '{model_name}'")
        return params

    supported = set(supported_params)
    unsupported = sorted(param for param in candidate_params if param in params and param not in supported)
    if not unsupported:
        return params

    unsupported_required = required_params.intersection(unsupported)
    if unsupported_required:
        names = ", ".join(sorted(unsupported_required))
        raise ValueError(f"Model '{model_name}' does not support required LiteLLM parameter(s): {names}")

    provider = _provider_tag_for_model(model_name)
    updated = dict(params)
    from framework.observability.metrics import safe_increment

    for param in unsupported:
        updated.pop(param, None)
        key = (provider, param, "provider_capability")
        if key not in _LOGGED_UNSUPPORTED_PARAMS:
            _LOGGED_UNSUPPORTED_PARAMS.add(key)
            logger.warning(
                f"LiteLLM parameter '{param}' is not supported by provider '{provider}' for model '{model_name}'; "
                "omitting it before provider dispatch.",
                event="llm.param_dropped",
                data={"model": model_name, "provider": provider, "param": param},
            )
        safe_increment("llm.param_dropped", tags=[f"param:{param}", f"provider:{provider}"])
    return updated


def _strip_internal_message_keys(
    message: dict[str, Any],
    *,
    keep_runtime_context_marker: bool = False,
    keep_reasoning_content: bool = False,
) -> None:
    """Remove AgentFlow-only message sidecars before provider dispatch."""
    # Internal hydration-retention marker on parent-agent continuation
    # injections; never a provider field.
    message.pop(INJECTED_CONTINUATION_KEY, None)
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
    message.pop(_REASONING_PROVENANCE_KEY, None)
    # Internal marker for the request-scoped runtime-context message. Prompt-cache
    # placement needs to see it so the message is not mistaken for stable
    # history, but provider dispatch must never receive it.
    if not keep_runtime_context_marker:
        message.pop(ACTIVE_TURN_RUNTIME_CONTEXT_KEY, None)


def _prepare_reasoning_blocks_for_dispatch(
    message: dict[str, Any],
    *,
    target_model: str,
    response_metadata: dict[str, Any],
) -> None:
    """Fence signed reasoning blocks to the exact model that produced them.

    Anthropic's signature is bound to the emitting model, so replaying blocks
    anywhere else is rejected. Every message carrying blocks states its
    provenance — the live same-turn message stamps it in ``ToolExecutor`` and
    rebuilt history stamps it (or the explicit legacy-missing marker) in
    ``history_rebuilder`` — so an absent or non-matching marker means the blocks
    did not come from this model, and they are dropped.
    """
    thinking_blocks = message.get("thinking_blocks")
    if not isinstance(thinking_blocks, list) or not thinking_blocks:
        return

    provenance = message.get(_REASONING_PROVENANCE_KEY)
    if (
        extract_provider(target_model, default=None) == "anthropic"
        and isinstance(provenance, dict)
        and provenance.get("model") == target_model
    ):
        return

    message.pop("thinking_blocks", None)
    message.pop(_REASONING_PROVENANCE_KEY, None)
    prior_count = response_metadata.get(_REASONING_REPLAY_SUPPRESSED_METRIC, 0)
    if not isinstance(prior_count, int):
        prior_count = 0
    response_metadata[_REASONING_REPLAY_SUPPRESSED_METRIC] = prior_count + 1
    if prior_count == 0:
        logger.warning(
            "Suppressed signed reasoning blocks before provider dispatch",
            event="llm.reasoning_blocks_replay_suppressed",
            data={"count": 1, "target_model": target_model},
        )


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


def split_gemini_thought_signature(tool_call_id: str) -> tuple[str, str | None]:
    """Split a Gemini thought signature out of a LiteLLM-encoded tool call id.

    LiteLLM embeds Gemini ``thoughtSignature`` payloads into chat-completion
    tool call ids (``call_<uuid>__thought__<base64>``) for the OpenAI-client
    protocol on both streamed deltas and non-stream messages. The
    signatures run to multiple KB and the raw id would flow into 255-char
    ``conversation_parts.call_id`` columns, SSE events, and job ids, so
    callers strip the suffix at capture time and carry the signature on the
    tool call's ``provider_specific_fields.thought_signature`` instead — the
    input field LiteLLM reads first when folding signatures back into Gemini
    ``functionCall`` parts (``_get_thought_signature_from_tool``).
    """
    if THOUGHT_SIGNATURE_SEPARATOR not in tool_call_id:
        return tool_call_id, None
    clean_id, signature = tool_call_id.split(THOUGHT_SIGNATURE_SEPARATOR, 1)
    return clean_id, signature or None


def _copy_with_updates(value: Any, updates: dict[str, Any]) -> Any:
    """Return a shallow copy of a response object with selected fields updated."""
    if hasattr(value, "model_copy"):
        return value.model_copy(update=updates)
    if isinstance(value, dict):
        return {**value, **updates}
    copied = copy.copy(value)
    for key, update in updates.items():
        setattr(copied, key, update)
    return copied


def _response_field(value: Any, field: str) -> Any:
    if isinstance(value, dict):
        return value.get(field)
    return getattr(value, field, None)


def _fold_encoded_thought_signatures(result: Any) -> Any:
    """Return a response with id-embedded Gemini thought signatures folded out.

    Non-stream analogue of the delta-time split the agent stream loop does:
    consumers of ``create_chat_completion(stream=False)`` see clean tool call
    ids, with the signature preserved in the exact field a replay request
    needs. Copies LiteLLM model objects only when a signature is found; no-op
    for responses whose ids carry no signature (every non-Gemini provider).
    """
    choices = _response_field(result, "choices") or []
    new_choices: list[Any] = []
    changed_result = False

    for choice in choices:
        message = _response_field(choice, "message")
        tool_calls = _response_field(message, "tool_calls") or []
        new_tool_calls: list[Any] = []
        changed_message = False

        for tool_call in tool_calls:
            tool_call_id = _response_field(tool_call, "id")
            if not isinstance(tool_call_id, str):
                new_tool_calls.append(tool_call)
                continue
            clean_id, signature = split_gemini_thought_signature(tool_call_id)
            if signature is None:
                new_tool_calls.append(tool_call)
                continue

            provider_fields = _response_field(tool_call, "provider_specific_fields")
            if isinstance(provider_fields, dict):
                updated_provider_fields = dict(provider_fields)
                updated_provider_fields.setdefault("thought_signature", signature)
            else:
                updated_provider_fields = {"thought_signature": signature}
            new_tool_calls.append(
                _copy_with_updates(
                    tool_call,
                    {
                        "id": clean_id,
                        "provider_specific_fields": updated_provider_fields,
                    },
                )
            )
            changed_message = True

        if changed_message:
            new_message = _copy_with_updates(message, {"tool_calls": new_tool_calls})
            new_choices.append(_copy_with_updates(choice, {"message": new_message}))
            changed_result = True
        else:
            new_choices.append(choice)

    if not changed_result:
        return result
    return _copy_with_updates(result, {"choices": new_choices})


def _tool_calls_without_thought_signatures(tool_calls: list[Any]) -> list[Any]:
    """Return tool_calls with Gemini ``thought_signature`` provider fields removed.

    Entries that carry a signature are copied — the originals are the same
    dicts held by the in-memory conversation history and the rebuild cache,
    and must keep their signatures for later Gemini requests. Returns the
    input list unchanged when nothing carries a signature.
    """
    cleaned: list[Any] = []
    changed = False
    for tool_call in tool_calls:
        provider_fields = tool_call.get("provider_specific_fields") if isinstance(tool_call, dict) else None
        if not isinstance(provider_fields, dict) or "thought_signature" not in provider_fields:
            cleaned.append(tool_call)
            continue
        stripped_fields = {key: value for key, value in provider_fields.items() if key != "thought_signature"}
        stripped_call = dict(tool_call)
        if stripped_fields:
            stripped_call["provider_specific_fields"] = stripped_fields
        else:
            del stripped_call["provider_specific_fields"]
        cleaned.append(stripped_call)
        changed = True
    return cleaned if changed else tool_calls


# Identity-keyed cache for ``_tools_to_responses_format``. Each entry is
# ``id(tools) -> (tools_ref, converted)``: the strong ``tools_ref`` keeps the
# key alive so its id can't be recycled, and the ``is tools`` check on hit
# guarantees we're looking at the same object not a coincidental id reuse.
# Soft FIFO at 32 entries covers every distinct tools list in-flight across
# concurrent agents in a process (steady state <10).
_TOOLS_TO_RESPONSES_CACHE: dict[int, tuple[list[dict], list[dict]]] = {}
_TOOLS_TO_RESPONSES_CACHE_MAX = 32


def _extract_cache_tokens(usage: Any) -> _CacheTokenUsage:
    """Extract aggregate cache usage plus exact Anthropic/Bedrock TTL writes.

    Anthropic (via the chat-completions bridge — the common Anthropic path)
    surfaces cache counters in two places on litellm's ``Usage`` object:
    the flat ``cache_read_input_tokens`` / ``cache_creation_input_tokens``
    attributes, AND nested on ``prompt_tokens_details`` as
    ``cached_tokens`` (read) and ``cache_creation_tokens`` (write). litellm
    populates the nested ``PromptTokensDetailsWrapper`` fields
    unconditionally in ``AnthropicConfig.calculate_usage`` (both streaming
    and non-streaming), whereas the flat top-level attributes only survive
    when litellm's pass-through ``params`` loop keeps them — a path the
    litellm source itself flags as unstable. So the nested
    ``cache_creation_tokens`` is the reliable read for cache-write tokens;
    missing it bills cache writes at the full input rate and corrupts the
    hit/partial/miss classification.

    OpenAI (both chat-completions and Responses API) nests the cache counter
    under ``prompt_tokens_details.cached_tokens`` or
    ``input_tokens_details.cached_tokens`` and reports no creation counter
    (caching is automatic, not explicit).

    Anthropic exposes ``cache_creation.ephemeral_5m_input_tokens`` and
    ``ephemeral_1h_input_tokens``. Bedrock Converse exposes the equivalent
    ``cacheDetails=[{ttl, inputTokens}]`` array. When either TTL breakdown is
    present, it must reconcile exactly to the aggregate write count.

    Missing fields return zero values; present malformed fields raise because
    cache counters feed billable token math. Iteration retains the historical
    ``(cache_read_tokens, cache_creation_tokens)`` interface for non-pricing
    callers.
    """
    if usage is None:
        return _CacheTokenUsage(0, 0)

    cache_read_field = usage_field(usage, "cache_read_input_tokens")
    if cache_read_field is None:
        cache_read_field = usage_field(usage, "cacheReadInputTokens")
    cache_create_field = usage_field(usage, "cache_creation_input_tokens")
    if cache_create_field is None:
        cache_create_field = usage_field(usage, "cacheWriteInputTokens")
    cache_read = (
        usage_int(usage, "cache_read_input_tokens", "cacheReadInputTokens") if cache_read_field is not None else None
    )
    cache_create = (
        usage_int(usage, "cache_creation_input_tokens", "cacheWriteInputTokens")
        if cache_create_field is not None
        else None
    )

    details = usage_details(usage, "prompt_tokens_details", "input_tokens_details")
    if details is not None:
        if cache_read is None:
            cache_read = usage_int(details, "cached_tokens")
        if cache_create is None:
            cache_create = usage_int(details, "cache_creation_tokens", "cache_write_tokens")

    ttl_breakdown: tuple[int, int] | None = None

    def accept_ttl_breakdown(five_minutes: int, one_hour: int) -> None:
        nonlocal ttl_breakdown
        candidate = (five_minutes, one_hour)
        if ttl_breakdown is not None and ttl_breakdown != candidate:
            raise ValueError("Provider cache-write TTL breakdowns disagree")
        ttl_breakdown = candidate

    for container in (usage, details):
        if container is None:
            continue
        cache_creation = usage_field(container, "cache_creation")
        if cache_creation is None:
            cache_creation = usage_field(container, "cache_creation_token_details")
        if cache_creation is not None:
            if not (
                isinstance(cache_creation, dict)
                or hasattr(cache_creation, "__dict__")
                or hasattr(cache_creation, "model_dump")
            ):
                raise ValueError("cache_creation must be an object")
            accept_ttl_breakdown(
                usage_int(cache_creation, "ephemeral_5m_input_tokens"),
                usage_int(cache_creation, "ephemeral_1h_input_tokens"),
            )
        cache_details = usage_field(container, "cache_details")
        if cache_details is None:
            cache_details = usage_field(container, "cacheDetails")
        if cache_details is not None:
            if not isinstance(cache_details, (list, tuple)):
                raise ValueError("cacheDetails must be a list")
            by_ttl = {"5m": 0, "1h": 0}
            for detail in cache_details:
                ttl = usage_field(detail, "ttl")
                tokens = usage_int(detail, "input_tokens", "inputTokens")
                if ttl not in by_ttl:
                    if tokens:
                        raise ValueError(f"Unsupported cacheDetails ttl {ttl!r}")
                    continue
                by_ttl[ttl] += tokens
            accept_ttl_breakdown(by_ttl["5m"], by_ttl["1h"])

    cache_read_tokens = cache_read or 0
    if ttl_breakdown is None:
        return _CacheTokenUsage(cache_read_tokens, cache_create or 0)
    five_minutes, one_hour = ttl_breakdown
    detailed_total = five_minutes + one_hour
    if cache_create is not None and cache_create != detailed_total:
        raise ValueError("Cache-write TTL breakdown does not equal cache_creation_input_tokens")
    return _CacheTokenUsage(
        cache_read_tokens,
        detailed_total,
        cache_write_5m_tokens=five_minutes,
        cache_write_1h_tokens=one_hour,
        ttl_breakdown_present=True,
    )


def _extract_reasoning_tokens(usage: Any) -> int:
    """Extract provider-reported reasoning tokens from common usage shapes."""
    if usage is None:
        return 0

    if usage_field(usage, "reasoning_tokens") is not None:
        return usage_int(usage, "reasoning_tokens")
    reasoning_tokens = 0
    for details_name in ("completion_tokens_details", "output_tokens_details"):
        details = usage_details(usage, details_name)
        if details is None:
            continue
        if usage_field(details, "reasoning_tokens") is not None:
            reasoning_tokens = usage_int(details, "reasoning_tokens")
            break
    return reasoning_tokens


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


class LiteLLMService:
    """
    LiteLLM service implementation supporting 100+ LLM providers.

    Drop-in replacement for OpenAICompletionService with multi-provider support:
    - OpenAI: openai/gpt-5.5, openai/gpt-5.4, openai/gpt-5.4-mini, openai/gpt-5.4-nano
    - Anthropic: anthropic/claude-opus-4-8, anthropic/claude-sonnet-4-6, anthropic/claude-haiku-4-5-20251001
    - Google: gemini/gemini-3.1-pro-preview, gemini/gemini-2.5-flash
    - xAI: xai/grok-4, xai/grok-3
    - And many more...
    """

    def __init__(
        self,
        default_model: str = "openai/gpt-5.4",
        retry_attempts: int = 3,
        enable_token_counting: bool = True,
        enable_cost_tracking: bool = True,
        request_timeout: int = 60,
        enable_overhead_monitoring: bool = True,
    ):
        """
        Initialize LiteLLM service.

        Args:
            default_model: Default model to use (e.g., "openai/gpt-5.4")
            retry_attempts: Number of retry attempts (LiteLLM handles retry logic internally)
            enable_token_counting: Enable token counting
            enable_cost_tracking: Enable cost tracking
            request_timeout: Request timeout in seconds
            enable_overhead_monitoring: Enable monitoring of LiteLLM processing overhead
        """
        self.default_model = default_model
        self.request_timeout = request_timeout

        # Configure LiteLLM settings. modify_params is left at LiteLLM's
        # safe default (off): with it on, LiteLLM silently rewrites the
        # message list (placeholder user/tool/assistant turns, empty-text
        # substitution, tool_result dedupe) and clamps max_tokens. That
        # masks malformed-request bugs and can shift the Anthropic cache
        # prefix our breakpoint helpers depend on. AgentFlow already
        # guarantees a well-formed transcript at construction time —
        # tool_calls are always paired with a matching tool result in
        # framework.agents.history_rebuilder — so any message LiteLLM
        # would have "fixed" is a real bug we want to fail loud on.
        _litellm_any.num_retries = retry_attempts
        _litellm_any.request_timeout = request_timeout
        _litellm_any.suppress_debug_info = True

        # Install shared HTTP/2-enabled client on LiteLLM so all provider
        # calls reuse a single connection pool. Idempotent across service
        # instances; first caller wins and subsequent services inherit.
        # ``install_shared_responses_client`` installs the shared client too
        # and additionally builds the handler ``create_response`` hands to
        # ``aresponses`` — the Responses path ignores ``aclient_session``.
        install_shared_responses_client(_litellm_any)

        # Cap concurrent outbound LLM calls to avoid flooding provider rate
        # limits. Sourced from config.settings so ops can tune via
        # LLM_CONCURRENCY_LIMIT env var and see the effective value at
        # init time (logged below) without digging into the service code.
        # ``BoundedSemaphore`` (not plain ``Semaphore``): slot ownership is
        # transferred between the open guard and ``_LLMSlotStream``, so a
        # logic error that releases twice would silently inflate concurrency
        # past the provider rate limit. The bounded variant raises instead,
        # surfacing any future over-release loudly.
        self._llm_semaphore = asyncio.BoundedSemaphore(DEFAULT_LLM_CONCURRENCY_LIMIT)
        logger.info(f"LiteLLM concurrency limit: {DEFAULT_LLM_CONCURRENCY_LIMIT} (tune via LLM_CONCURRENCY_LIMIT)")

        # Only enable verbose logging if explicitly requested
        if os.getenv("LITELLM_DEBUG", "0") == "1":
            _litellm_any.set_verbose = True

        self.enable_token_counting = enable_token_counting
        self.enable_cost_tracking = enable_cost_tracking
        self.enable_overhead_monitoring = enable_overhead_monitoring

        # LiteLLM exact-match (hash-based) request cache. Embeddings and
        # rerank calls are deterministic on their inputs and benefit;
        # completion calls are deliberately NOT cached — chat history +
        # per-request overrides make every hash miss, and provider-level
        # prompt caching (Anthropic cache_control, OpenAI auto cache) is
        # the right layer for chat turns.
        enable_llm_request_cache = (
            os.getenv("LITELLM_SEMANTIC_CACHE", str(DEFAULT_ENABLE_SEMANTIC_CACHE)).lower() == "true"
        )

        if enable_llm_request_cache:
            cache_call_types = [
                "embedding",
                "aembedding",
                "rerank",
                "arerank",
            ]
            try:
                enable_cache = getattr(_litellm_any, "enable_cache", None)
                if callable(enable_cache) and getattr(_litellm_any, "cache", None) is None:
                    if REDIS_URL:
                        parsed = urlparse(REDIS_URL)
                        enable_cache(
                            type="redis",
                            url=REDIS_URL,
                            supported_call_types=cache_call_types,
                        )
                        types = ",".join(cache_call_types)
                        logger.info(f"LiteLLM request cache: Redis ({parsed.hostname}:{parsed.port}) for {types}")
                    else:
                        enable_cache(type="local", supported_call_types=cache_call_types)
                        types = ",".join(cache_call_types)
                        logger.warning(
                            f"LiteLLM request cache: in-memory for {types} (set REDIS_URL for cross-replica sharing)",
                        )
            except (ConnectionError, TimeoutError, ValueError, RuntimeError) as e:
                logger.warning(f"Failed to enable LiteLLM request cache: {e}")

        logger.info(f"LiteLLMService initialized with model: {default_model}")

    def _wrap_stream_with_llm_slot(self, stream):
        """Release the LLM concurrency slot only after a provider stream is closed."""
        return _LLMSlotStream(stream, self._llm_semaphore)

    @staticmethod
    def _managed_stream_response(
        stream: Any,
        cleanup: Any,
        on_unstarted_close: Callable[[], Awaitable[None] | None] | None = None,
    ) -> _ManagedStream:
        return _ManagedStream(stream, cleanup, on_unstarted_close=on_unstarted_close)

    @contextlib.asynccontextmanager
    async def _llm_stream_slot(
        self,
        *,
        response_metadata: dict[str, Any] | None = None,
    ) -> AsyncIterator[_StreamSlotHandle]:
        """Acquire an LLM concurrency slot for a streaming open, releasing it
        exactly once.

        The streaming chat-completion and responses paths both: acquire a
        slot, open the provider stream, wrap it with ``_LLMSlotStream``, and
        return a managed stream that owns the slot. Until that wrapped stream
        exists the slot is "raw"; the moment it exists, ownership transfers to
        it (released on its ``aclose``). The caller assigns the wrapped stream
        to ``handle.slot_stream`` as soon as it is built.

        On the success path the caller ``return``s inside the ``async with``
        (no exception → no release here; the returned stream owns the slot).
        On any failure before/after the wrap, exactly one release runs:
        ``aclose`` the wrapped stream if it exists, else release the raw
        semaphore. This is the single source of truth for the precise
        slot-ownership handoff across both paths.
        """
        with _diagnostic_span(
            response_metadata,
            _PREPARE_MODEL_STREAM_DIAGNOSTIC,
            "llm_semaphore_wait",
            "LLM semaphore wait",
        ):
            await self._llm_semaphore.acquire()
        handle = _StreamSlotHandle()
        try:
            yield handle
        except (asyncio.CancelledError, Exception):
            if handle.slot_stream is not None:
                await handle.slot_stream.aclose()
            else:
                self._llm_semaphore.release()
            raise

    @staticmethod
    def _interactive_open_retry_config() -> dict[str, Any]:
        """Single jittered RetryManager config for the interactive stream open.

        litellm's *internal* retries are disabled (``num_retries=0``) on the
        interactive streaming path; this is the *one* layer that retries it.
        Reusing ``RetryManager``'s ``EXPONENTIAL`` strategy gets the jittered
        ``wait_random_exponential`` the codebase already standardised on
        (``retry_manager.py`` docstring) — concurrent callers that all hit a
        provider 429 back off on de-correlated schedules instead of colliding
        on the same retry tick. ``max_total_retry_time`` bounds the *whole*
        sequence (all opens + backoffs) via ``stop_after_delay`` so jittered
        retries cannot exceed the agent's total turn budget.
        """
        return RetryManager.configure_retry(
            strategy=RetryStrategy.EXPONENTIAL,
            max_retries=max(LLM_STREAM_RETRY_MAX_ATTEMPTS - 1, 0),
            retry_delay=LLM_STREAM_RETRY_BASE_DELAY,
            backoff_factor=LLM_STREAM_RETRY_BACKOFF_FACTOR,
            retry_on_exceptions=list(LLM_INTERACTIVE_RETRYABLE_EXCEPTIONS),
            max_retry_time=LLM_STREAM_RETRY_MAX_DELAY,
            max_total_retry_time=LLM_STREAM_RETRY_MAX_TOTAL,
        )

    async def _open_stream_with_retry(
        self,
        open_fn: Callable[[], Awaitable[Any]],
        *,
        response_metadata: dict[str, Any] | None = None,
    ) -> Any:
        """Retry the streaming-open seam through the single jittered layer.

        ``open_fn`` must perform exactly one open attempt: acquire a slot via
        ``_llm_stream_slot``, open the provider stream, wrap it, and ``return``
        the managed stream. This wrapper retries *only* the open — never a
        partially consumed stream:

        - On success ``open_fn`` returns inside its own ``_llm_stream_slot``
          ``async with``; the slot is owned by the returned stream and no
          retry runs.
        - On a transient open failure the exception propagates *out of*
          ``open_fn``, which means ``_llm_stream_slot``'s ``finally`` has
          already released that attempt's slot. Only then does the tenacity
          layer sleep (jittered backoff) and re-invoke ``open_fn``, which
          acquires a *fresh* slot. The slot is therefore never held across a
          backoff sleep, and the global pool is not pinned while waiting.
        - Non-transient errors (ContextWindowExceeded / Auth / budget) are not
          in the retry set, so they propagate immediately with their typed
          identity intact (preserving the #42 public-contract exceptions).
        """
        attempts = 0
        attempt_elapsed = 0.0
        total_started = time.perf_counter()

        async def _instrumented_open() -> Any:
            nonlocal attempts, attempt_elapsed
            attempts += 1
            attempt_started = time.perf_counter()
            try:
                return await open_fn()
            finally:
                attempt_elapsed += max(0.0, time.perf_counter() - attempt_started)

        try:
            return await RetryManager.execute_with_retry(
                _instrumented_open,
                self._interactive_open_retry_config(),
            )
        finally:
            total_elapsed = max(0.0, time.perf_counter() - total_started)
            _set_diagnostic_fields(
                response_metadata,
                _PREPARE_MODEL_STREAM_DIAGNOSTIC,
                retry_attempt_count=attempts,
                retry_backoff_ms=int(max(0.0, total_elapsed - attempt_elapsed) * 1000),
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
    ) -> _StreamUsageTokens:
        provider_usage = response_metadata.get("_usage")
        if provider_usage:
            return _StreamUsageTokens(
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
            cache_usage = _extract_cache_tokens(last_chunk_usage)
            cache_read_tokens, cache_creation_tokens = cache_usage
            return _StreamUsageTokens(
                input_tokens=getattr(last_chunk_usage, "prompt_tokens", 0),
                output_tokens=getattr(last_chunk_usage, "completion_tokens", 0),
                cache_read_tokens=cache_read_tokens,
                cache_creation_tokens=cache_creation_tokens,
                cache_write_5m_tokens=cache_usage.cache_write_5m_tokens,
                cache_write_1h_tokens=cache_usage.cache_write_1h_tokens,
                cache_write_ttl_breakdown_present=cache_usage.ttl_breakdown_present,
                reasoning_tokens=_extract_reasoning_tokens(last_chunk_usage),
                provider_reported=True,
            )
        if not self.enable_token_counting or not messages:
            return _StreamUsageTokens(0, 0, 0, 0, 0, 0, False, 0, False)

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
            return _StreamUsageTokens(0, 0, 0, 0, 0, 0, False, 0, False)
        return _StreamUsageTokens(input_tokens, output_tokens, 0, 0, 0, 0, False, 0, False)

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
        actual_service_tier: str | None,
        provider_reported_service_tier: str | None,
        llmobs_operation: str,
        tenant_id: str | None,
        completed: bool,
        stream_error_type: str | None,
        stream_start: float,
        first_token_time: float | None,
        usage_event_key: str | None = None,
        budget_reservations: _BudgetReservationBundle | None = None,
        provider_budget_attempt: _ProviderBudgetAttempt | None = None,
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
        usage_committed = False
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
            captured_receipt = response_metadata.get("_provider_cost_receipt")
            exact_receipt = (
                captured_receipt
                if isinstance(captured_receipt, ProviderCostReceipt)
                else _provider_cost_receipt_or_none(requested_model_name=model, usage=provider_usage)
            )
            billable_final = completed or provider_charge_final
            if not billable_final and requires_exact_provider_cost_receipt(model):
                # xAI's streaming receipt is a running subtotal until terminal
                # completion. No exact-receipt provider subtotal is safe to
                # persist as final spend after cancellation or interruption.
                exact_receipt = None

            accounting_model = observed_model
            non_cached_input = max(
                0,
                tokens.input_tokens - tokens.cache_read_tokens - tokens.cache_creation_tokens,
            )
            observed_tokens = bool(tokens.input_tokens or tokens.output_tokens)
            breakdown = None
            if self.enable_cost_tracking and model and (billable_final or observed_tokens):
                actual_service_tier = _service_tier_for_exact_accounting(
                    model=model,
                    charge_plan=charge_plan,
                    requested_service_tier=requested_service_tier,
                    provider_reported_service_tier=provider_reported_service_tier,
                )
                ceiling_arguments = {
                    "requested_model_name": model,
                    "charge_plan": charge_plan,
                    "budget_reservations": budget_reservations,
                    "input_tokens": non_cached_input,
                    "output_tokens": tokens.output_tokens,
                    "cached_tokens": tokens.cache_read_tokens,
                    "cache_write_tokens": tokens.cache_creation_tokens,
                    "service_tier": actual_service_tier,
                    "cache_write_5m_tokens": tokens.cache_write_5m_tokens,
                    "cache_write_1h_tokens": tokens.cache_write_1h_tokens,
                    "cache_write_ttl_breakdown_present": tokens.cache_write_ttl_breakdown_present,
                }
            if self.enable_cost_tracking and model and billable_final:
                if charge_plan is not None and charge_plan.rate_card is not None and not tokens.provider_reported:
                    raise ProviderBillableUsageMissingError(model)
                try:
                    accounting_model = _rate_card_accounting_model_name(observed_model, charge_plan=charge_plan)
                    breakdown, _ = _cost_breakdown_for_exact_model(
                        model_name=accounting_model,
                        requested_model_name=model,
                        input_tokens=non_cached_input,
                        output_tokens=tokens.output_tokens,
                        cached_tokens=tokens.cache_read_tokens,
                        cache_write_tokens=tokens.cache_creation_tokens,
                        service_tier=actual_service_tier,
                        cache_write_5m_tokens=tokens.cache_write_5m_tokens,
                        cache_write_1h_tokens=tokens.cache_write_1h_tokens,
                        cache_write_ttl_breakdown_present=tokens.cache_write_ttl_breakdown_present,
                        usage=(
                            provider_usage
                            if billable_final or not requires_exact_provider_cost_receipt(model)
                            else None
                        ),
                        receipt=exact_receipt,
                        charge_plan=charge_plan,
                    )
                    if breakdown is None:
                        raise ModelPricingMissingError(accounting_model)
                except (ModelPricingMissingError, ProviderCostReceiptMissingError) as pricing_exc:
                    accounting_model = observed_model
                    exact_receipt = None
                    breakdown = _apply_estimated_ceiling(
                        _estimated_ceiling_breakdown(**ceiling_arguments),
                        exc=pricing_exc,
                        model=model,
                        tenant_id=tenant_id,
                        operation=llmobs_operation,
                    )
            elif self.enable_cost_tracking and model and observed_tokens:
                # The stream ended early, but the provider produced these
                # tokens and will bill for them. A flagged ceiling marks the
                # attempt unknown (hold retained); it is never settled as spend.
                exact_receipt = None
                breakdown = _estimated_ceiling_breakdown(**ceiling_arguments)
                if breakdown is not None:
                    logger.warning(
                        f"Stream for '{model}' ended without a final charge; recording an estimated ceiling "
                        f"of {canonical_decimal(breakdown['total_cost_usd'])} USD for the observed tokens",
                        event="llm.cost_computation.estimated_ceiling_recorded",
                        data={
                            "model": model,
                            "tenant_id": tenant_id,
                            "operation": llmobs_operation,
                            "ceiling_basis": breakdown["pricing_basis"].get("ceiling_basis"),
                            "ceiling_usd": canonical_decimal(breakdown["total_cost_usd"]),
                        },
                    )
            if breakdown is not None:
                input_cost = _sum_costs(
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
                pricing_basis = _pricing_basis_with_service_tier_audit(
                    breakdown["pricing_basis"],
                    requested_service_tier=requested_service_tier,
                    actual_service_tier=actual_service_tier,
                    provider_reported_service_tier=provider_reported_service_tier,
                )
                pricing_basis = _annotate_openrouter_pricing_basis(
                    pricing_basis,
                    requested_model_name=model,
                    observed_model_name=accounting_model,
                    usage=provider_usage,
                    receipt=exact_receipt,
                )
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
                    provider_dispatch_attempt, reason="stream_ended_without_charge_evidence"
                )
            elif not completed or self.enable_cost_tracking:
                await _record_llm_usage_event(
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
                        **_provider_usage_metadata(provider_usage),
                        **response_metadata["_provider_response_metadata"],
                    },
                    budget_reservations=budget_reservations if charge_recorded else None,
                    provider_budget_attempt=provider_budget_attempt if charge_recorded else None,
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
                    rate_card_id=_charge_rate_card_id(execution_charge, charge_plan),
                    billing_provider=charge_plan.provider if charge_plan is not None else None,
                    requested_model_name=requested_model or model,
                    resolved_model_name=model,
                    served_model_name=accounting_model,
                )
            usage_committed = True

            if completed and context is not None and hasattr(context, "add_llm_metrics"):
                self._record_context_metrics(
                    context,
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
            if isinstance(accounting_exc, ProviderChargeUnknownError) and budget_reservations is not None:
                # The provider completed the request, but did not return the
                # authoritative charge. Keep the reservation lease as the
                # spend backstop instead of releasing capacity as though the
                # provider call had failed.
                budget_reservations.accounting_failed = True
            await _record_dispatched_charge_unknown(provider_dispatch_attempt, accounting_exc)
            if (
                not isinstance(accounting_exc, ProviderChargeUnknownError)
                and budget_reservations is not None
                and budget_reservations.has_reservations
                and not usage_committed
            ):
                try:
                    await _release_budget_reservation_bundle(
                        budget_reservations,
                        model=model,
                        operation=f"{llmobs_operation}:stream_accounting_failure",
                        raise_on_exhaustion=False,
                    )
                except Exception as release_exc:  # noqa: BLE001 - preserve the original accounting failure.
                    logger.error(
                        f"Failed to release stream budget lease after accounting failure: {release_exc}",
                        event="llm.stream_accounting.budget_release_failed",
                        data={"model": model, "operation": llmobs_operation},
                        exc_info=True,
                    )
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
        usage_event_key: str | None = None,
        budget_reservations: _BudgetReservationBundle | None = None,
        provider_budget_attempt: _ProviderBudgetAttempt | None = None,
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
        observed_service_tier = service_tier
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
            nonlocal last_chunk_usage, observed_model, observed_service_tier
            nonlocal provider_reported_service_tier, provider_charge_final
            provider_response_metadata.update(_provider_response_metadata(chunk))
            usage = usage_field(chunk, "usage")
            if usage:
                last_chunk_usage = usage
            receipt = _provider_cost_receipt_or_none(
                requested_model_name=model,
                result=chunk,
                usage=usage,
            )
            if receipt is not None:
                response_metadata["_provider_cost_receipt"] = receipt
                if _stream_chunk_has_terminal_provider_evidence(chunk, usage):
                    provider_charge_final = True
            generation_id = _openrouter_generation_id(chunk)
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
            observed_chunk_service_tier = _provider_reported_service_tier(chunk)
            if observed_chunk_service_tier is not None:
                observed_service_tier = observed_chunk_service_tier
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
            nonlocal provider_charge_final, stream_processing_span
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
                    await _drain_terminal_billing()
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
            await _close_async_resource(stream_iter)
            if stream_cleanup is not None:
                await _close_async_resource(stream_cleanup)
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
                success=completed,
                error=None if completed else stream_exception,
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
                        actual_service_tier=observed_service_tier,
                        provider_reported_service_tier=provider_reported_service_tier,
                        llmobs_operation=llmobs_operation,
                        tenant_id=tenant_id,
                        completed=completed,
                        provider_charge_final=provider_charge_final,
                        stream_error_type=stream_error_type,
                        stream_start=stream_start,
                        first_token_time=first_token_time,
                        usage_event_key=usage_event_key,
                        budget_reservations=budget_reservations,
                        provider_budget_attempt=provider_budget_attempt,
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
                    success=completed and observability_error is None,
                    error=stream_exception or observability_error,
                    result={"provider_chunk_count": provider_chunk_count},
                )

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
                                if tc_id:
                                    # Keep multi-KB Gemini signature blobs out
                                    # of llmobs span annotations; the agent
                                    # stream loop owns signature capture.
                                    tc_id, _ = split_gemini_thought_signature(tc_id)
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
        temperature: float,
        stream: bool = True,
        tools: list[dict] | None = None,
        tool_choice: str = "auto",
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
        reasoning_effort: str | None = None,
        reasoning: ReasoningConfig | None = None,
        include_reasoning: bool | None = None,
        tenant_id: str | None = None,
        service_tier: str | None = None,
        execution_role: str | None = None,
        allow_model_policy_fallback: bool = True,
        require_vision_model: bool = False,
        request_timeout: int | float | None = None,
        usage_event_key: str | None = None,
        _resolved_model: ResolvedTenantModel | None = None,
        _model_pricing_checked: bool = False,
        response_metadata: ResponseMetadata | None = None,
        _on_provider_dispatch: Callable[[], None] | None = None,
        show_reasoning: bool | None = None,
    ) -> Any:
        """
        Create chat completions using LiteLLM with tenant-aware API key injection.

        Features:
        - Multi-tenant API key management
        - Token counting and cost tracking
        - Performance monitoring with overhead tracking

        Args:
            tenant_id: Optional tenant identifier for API key lookup
        Maintains exact same interface as OpenAICompletionService for drop-in replacement.
        """
        target_model = model or self.default_model
        effective_request_timeout = _resolve_request_timeout(self.request_timeout, request_timeout)

        if not target_model:
            raise ValueError(
                "Model must be specified either as parameter or as default_model in LiteLLMCompletionService"
            )

        if tenant_id is None:
            tenant_id = get_tenant_id()
        require_provider_execution_accounting(enabled=self.enable_cost_tracking, tenant_id=tenant_id)
        if max_tokens is None:
            max_tokens = DEFAULT_AGENT_MAX_TOKENS
        if response_metadata is None:
            response_metadata = {}

        # Resolve the usage-event idempotency key once, here, so the usage event
        # and the request snapshot share it (and join) across the stream,
        # non-stream, and error paths below.
        usage_event_key = usage_event_key or f"llm_usage_{uuid.uuid4().hex}"

        # Resolve + price BEFORE reserving capacity. If the BYO policy remaps
        # to an unpriced model (or `resolve_tenant_model` raises), we'd
        # otherwise increment the shared RPM counter and never decrement it.
        # A pre-resolved model skips only the policy lookup. Pricing remains a
        # cheap local guard at this LLM boundary unless the immediate caller
        # already checked this same resolved model before delegating.
        resolved_model = _resolved_model
        if resolved_model is None:
            requested_model = target_model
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
                    target_model,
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
        target_model = resolved_model.model
        # Retained for caller compatibility; reasoning defaults are no longer
        # selected from execution position.
        _ = execution_role
        target_spec = get_model_spec(target_model)
        if target_spec is not None and target_spec.requires_responses_api:
            raise ResponsesAPIRequiredError(target_model)
        _validate_tool_support(target_model, tools)
        tool_catalog_diagnostics = _tool_catalog_diagnostics(tools)
        if reasoning is not None and reasoning_effort is not None:
            raise ValueError("reasoning and legacy reasoning_effort cannot both be supplied")
        reasoning_config = reasoning or ReasoningConfig.from_legacy(reasoning_effort)
        reasoning_decision = resolve_reasoning(reasoning_config, target_spec)
        effective_service_tier = service_tier_for_model(service_tier, target_model)
        _set_diagnostic_fields(
            response_metadata,
            _PREPARE_MODEL_STREAM_DIAGNOSTIC,
            operation="chat_completion",
            effective_model=target_model,
            model_provider=get_model_provider(target_model),
            service_tier=effective_service_tier,
            stream=stream,
            reasoning_mode=reasoning_config.mode,
            reasoning_decision=reasoning_decision.reason,
        )

        # Heal a stale shared httpx if it's been closed (the OpenAI client library's
        # ``AsyncOpenAI.close()`` call cascades into our shared client). The
        # call is a fast no-op when the client is alive; on a closed client
        # it rebuilds and clears LiteLLM's cached OpenAI clients so the next
        # ``litellm.acompletion`` doesn't reuse a dead instance.
        chat_http_client = _install_shared_http_client_for_request(
            path="chat_completion",
            model=target_model,
        )
        chat_client_kwargs = {"client": chat_http_client} if chat_http_client is not None else {}

        # Keep JSON-mode guidance out of the first system/developer slot so
        # Anthropic prompt-cache tagging still lands on the durable prompt.
        working_messages = list(messages)
        if response_format and response_format.get("type") == "json_object":
            insertion_index = 0
            for index, message in enumerate(working_messages):
                if isinstance(message, dict) and message.get("role") in {"system", "developer"}:
                    insertion_index = index + 1
                    break
            working_messages.insert(insertion_index, {"role": "system", "content": _JSON_OBJECT_INSTRUCTION})

        target_is_gemini = _is_gemini_model(target_model)
        normalized_messages: list[dict[str, Any]] = []
        for i, msg in enumerate(working_messages):
            if not isinstance(msg, dict):
                raise ValueError(f"Message {i} must be a dictionary, got {type(msg)}: {msg}")
            raw_role = msg.get("role")
            if not raw_role:
                raise ValueError(f"Message {i} missing required 'role' field: {msg}")
            if hasattr(raw_role, "value"):
                role: str = raw_role.value  # type: ignore[attr-defined]
            elif isinstance(raw_role, str):
                role = raw_role
            else:
                raise ValueError(f"Message {i} role must be string, got {type(raw_role)}: {raw_role}")
            nm = dict(msg)
            nm["role"] = role
            if role != "user":
                nm.pop("name", None)
            prepare_message_content(nm)
            _prepare_reasoning_blocks_for_dispatch(
                nm,
                target_model=target_model,
                response_metadata=response_metadata,
            )
            _strip_internal_message_keys(
                nm,
                keep_runtime_context_marker=True,
                keep_reasoning_content=_preserve_reasoning_content_for_dispatch(nm, target_model),
            )
            # Responses-API-only replay payload (OpenAI encrypted reasoning).
            # History rebuilt from a conversation that previously ran on an
            # OpenAI model can carry it into this path after a model switch;
            # chat-completions providers must never see it.
            nm.pop("reasoning_items", None)
            # Gemini thought signatures ride on tool_calls entries as
            # ``provider_specific_fields.thought_signature``; LiteLLM folds
            # them back into ``functionCall`` parts for Gemini targets. Every
            # other provider must never see the field — after a model switch,
            # history rebuilt from a Gemini conversation still carries it.
            if not target_is_gemini and isinstance(nm.get("tool_calls"), list):
                nm["tool_calls"] = _tool_calls_without_thought_signatures(nm["tool_calls"])
            if role == "assistant" and not any(
                nm.get(key) for key in ("content", "tool_calls", "thinking_blocks", "reasoning_content")
            ):
                continue
            normalized_messages.append(nm)

        if not normalized_messages:
            raise ValueError("LLM request contains no messages with a provider payload")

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
        if stream:
            litellm_params["stream_options"] = {"include_usage": True}

        # Add optional parameters. Tool definitions get Anthropic cache_control
        # stamped on the last entry so the tools array is cached as a single
        # stable prefix; no-op for non-Anthropic providers and for empty
        # lists. The helper never mutates the shared Tool._tool_definition
        # references.
        if tools:
            litellm_params["tools"] = _apply_anthropic_tool_cache(tools, target_model, ttls=cache_ttls)
            litellm_params["tool_choice"] = tool_choice if tool_choice else "auto"

        if response_format:
            validate_model_response_format(target_model, response_format)
            litellm_params["response_format"] = response_format

        mapped_verbosity = map_text_verbosity_for_model(verbosity, target_model)
        if mapped_verbosity is not None:
            litellm_params["verbosity"] = mapped_verbosity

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

        prompt_cache_key = _openai_prompt_cache_key(
            model=target_model,
            tenant_id=tenant_id,
            agent_name=get_agent_name(),
        )
        if get_model_provider(target_model, default=None) == OPENROUTER_PROVIDER_ID:
            conversation_id = getattr(context, "conversation_id", None)
            if conversation_id is None:
                conversation_id = get_conversation_id()
            if isinstance(conversation_id, str) and not conversation_id.strip():
                conversation_id = None
            prompt_cache_key = _openrouter_prompt_cache_key(
                model=target_model,
                tenant_id=tenant_id,
                agent_name=get_agent_name(),
                conversation_id=conversation_id,
            )
            if prompt_cache_key is not None:
                litellm_params["session_id" if conversation_id is not None else "prompt_cache_key"] = prompt_cache_key
        elif prompt_cache_key is not None:
            litellm_params["prompt_cache_key"] = prompt_cache_key
        elif extract_provider(target_model, default=None) == "xai":
            conversation_id = getattr(context, "conversation_id", None)
            if conversation_id is None:
                conversation_id = get_conversation_id()
            prompt_cache_key = _xai_prompt_cache_key(
                model=target_model,
                tenant_id=tenant_id,
                conversation_id=conversation_id,
            )
        cache_retention = _openai_prompt_cache_retention(target_model)
        if cache_retention is not None:
            litellm_params["prompt_cache_retention"] = cache_retention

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

        thinking_budget: int | None = None
        if target_spec is not None and target_spec.thinking_mechanism == "budget":
            # Budgeted Anthropic thinking needs a strict fit check. Adaptive
            # thinking has no budget_tokens; do not ask LiteLLM to infer the
            # mechanism from its mutable model map.
            if reasoning_config.mode == "budget":
                thinking_budget = reasoning_config.reasoning_budget_tokens
            elif reasoning_decision.effective_effort is not None:
                anthropic_thinking = AnthropicConfig._map_reasoning_effort(
                    reasoning_effort=reasoning_decision.effective_effort,
                    model=target_model,
                    custom_llm_provider=target_spec.provider,
                )
                thinking_budget = anthropic_thinking.get("budget_tokens") if anthropic_thinking else None
            if thinking_budget is not None and max_tokens is not None and max_tokens <= thinking_budget:
                raise ReasoningNotSupportedError(
                    f"max_tokens={max_tokens} must exceed reasoning budget {thinking_budget} for model '{target_model}'"
                )
        if (
            (reasoning_decision.effective_effort is not None or reasoning_config.mode == "budget")
            and target_spec is not None
            and target_spec.thinking_mechanism is not None
        ):
            _omit_sampling_params("anthropic_thinking_disallows_sampling_params")

        # ``include_reasoning`` only controls OpenRouter's ``reasoning.exclude``
        # flag. No other provider exposes reasoning-visibility control, so a
        # request that carries it for another model is rejected here rather
        # than silently dropped at the encoder.
        if include_reasoning is not None and (target_spec is None or target_spec.provider != OPENROUTER_PROVIDER_ID):
            raise ReasoningNotSupportedError(
                f"reasoning output visibility is an OpenRouter control; model '{target_model}' does not support it"
            )

        # ``thinking.display`` is visibility only: the persisted showReasoning
        # preference picks summarized or omitted thinking text on direct
        # Anthropic models without changing whether or how hard the model
        # reasons. It rides on a thinking object the decision already sends.
        anthropic_thinking_display: dict[str, str] = (
            {"display": "summarized" if show_reasoning else "omitted"}
            if show_reasoning is not None and target_spec is not None and target_spec.provider == "anthropic"
            else {}
        )

        # The resolver is the only semantic owner. OpenRouter receives its
        # unified object; existing direct-provider adapters retain their
        # legacy field only after the same decision has accepted the intent.
        if target_spec is not None and target_spec.provider == OPENROUTER_PROVIDER_ID:
            openrouter_reasoning = encode_openrouter_reasoning(reasoning_decision, target_spec)
            openrouter_reasoning.update(encode_openrouter_reasoning_visibility(include_reasoning, target_spec))
            if openrouter_reasoning:
                litellm_params["reasoning"] = openrouter_reasoning
        elif (
            target_spec is not None
            and target_spec.provider == "anthropic"
            and target_spec.thinking_mechanism == "adaptive"
        ):
            # The reviewed registry owns this contract even before LiteLLM's
            # model map recognizes a release. Send native controls unchanged;
            # its legacy effort mapper can otherwise invent budget_tokens.
            # Native thinking/output_config are still gated by its model map.
            # Register only the reviewed execution capabilities, never prices.
            native_capabilities = {
                "litellm_provider": "anthropic",
                "mode": "chat",
                "supports_reasoning": True,
                "supports_adaptive_thinking": True,
                "supports_output_config": True,
            }
            if reasoning_decision.effective_effort is not None:
                native_capabilities[f"supports_{reasoning_decision.effective_effort}_reasoning_effort"] = True
            litellm.register_model({target_model: native_capabilities})
            if reasoning_config.mode == "disabled":
                litellm_params["thinking"] = {"type": "disabled"}
            elif reasoning_decision.effective_effort is not None:
                litellm_params["thinking"] = {"type": "adaptive", **anthropic_thinking_display}
                litellm_params["output_config"] = {"effort": reasoning_decision.effective_effort}
            if response_format is not None and response_format.get("type") == "json_schema":
                # Unknown Claude IDs otherwise fall through to LiteLLM's
                # synthetic JSON tool. Current adaptive models require the
                # native format, which also avoids unsupported forced tools.
                native_format = AnthropicConfig().map_response_format_to_anthropic_output_format(response_format)
                litellm_params.pop("response_format")
                litellm_params.setdefault("output_config", {})["format"] = native_format
        elif thinking_budget is not None and (reasoning_config.mode == "budget" or anthropic_thinking_display):
            # Anthropic/Bedrock is the one direct provider with a native token
            # budget; send the caller's exact budget instead of rounding it
            # into an effort bucket. An effort's mapped budget goes out the
            # same way when a display preference must ride on it.
            litellm_params["thinking"] = {
                "type": "enabled",
                "budget_tokens": thinking_budget,
                **anthropic_thinking_display,
            }
        elif reasoning_decision.effective_effort is not None:
            litellm_params["reasoning_effort"] = reasoning_decision.effective_effort
        elif (
            reasoning_config.mode == "disabled"
            and target_spec is not None
            and target_spec.reasoning is not None
            and target_spec.reasoning.state in {"supported", "mandatory"}
        ):
            litellm_params["reasoning_effort"] = "none"

        if (
            target_spec is not None
            and target_spec.provider == "openai"
            and target_spec.reasoning is not None
            and target_spec.reasoning.state in {"supported", "mandatory"}
        ):
            # Reasoning models reject legacy max_tokens. Do not depend on
            # LiteLLM recognizing the model name to rename it or preserve the
            # reviewed reasoning control on a newly released model.
            if "max_tokens" in litellm_params:
                litellm_params["max_completion_tokens"] = litellm_params.pop("max_tokens")
            if "verbosity" in litellm_params:
                litellm_params.setdefault("extra_body", {})["verbosity"] = litellm_params.pop("verbosity")

        if (
            target_spec is not None
            and target_spec.provider in {"openai", "google", "xai"}
            and "reasoning_effort" in litellm_params
        ):
            # The reviewed capability owns reasoning support; LiteLLM's
            # downloaded model map can lag or be unavailable at startup.
            litellm_params["allowed_openai_params"] = ["reasoning_effort"]

        sampling_params_omission_reason = ",".join(sampling_omission_reasons) if sampling_omission_reasons else None

        with _diagnostic_span(
            response_metadata,
            _PREPARE_MODEL_STREAM_DIAGNOSTIC,
            "credential_capacity_reservation",
            "Credential/capacity reservation",
        ) as governance_span:
            credential_params = await _resolve_cached_litellm_credentials(
                tenant_id,
                target_model=target_model,
                response_metadata=response_metadata,
            )
            if governance_span is not None:
                governance_span["result"] = {
                    "credential_param_count": len(getattr(credential_params, "params", {}) or {}),
                }
        budget_reservations = _BudgetReservationBundle()
        litellm_params.update(credential_params.params)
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
        required_litellm_params = frozenset({"response_format"}) if response_format is not None else frozenset()
        litellm_params = _preflight_litellm_params(
            litellm_params,
            model_name=target_model,
            required_params=required_litellm_params,
        )
        provider_credential_version_reference = credential_params.credential_version_id
        if provider_credential_version_reference is not None:
            response_metadata["_provider_credential_version_id"] = provider_credential_version_reference
        provider_request_rate_dimensions = (
            _provider_request_rate_dimensions(
                model=target_model,
                params=litellm_params,
                service_tier=effective_service_tier,
            )
            if self.enable_cost_tracking
            else {}
        )
        provider_charge_plan = (
            await capture_provider_charge_plan(
                model=target_model,
                operation="chat_completion",
                credentials=credential_params,
                effective_at=datetime.now(timezone.utc),
                request_dimensions=provider_request_rate_dimensions,
                requested_cache_write_ttl=emitted_cache_write_ttl(
                    litellm_params["messages"], litellm_params.get("tools")
                ),
                tenant_id=tenant_id,
            )
            if self.enable_cost_tracking
            else None
        )
        # The snapshot blobs store the *pre-transformation* arrays this function
        # was handed; the wire payload below is what actually went to the
        # provider, after role normalization, Anthropic cache tagging, and
        # marker stripping. They are different bytes, so this is the only
        # record of the real request -- keep it whole, minus the credential
        # fields ``_provider_request_snapshot`` strips.
        snapshot_provider_request = _provider_request_snapshot(litellm_params)

        # Configure LiteLLM to drop unsupported parameters instead of failing
        litellm_params["drop_params"] = True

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
            f"Starting {operation_type} request to LiteLLM model '{target_model}' at {request_start:.3f}s "
            f"with temperature {litellm_params.get('temperature', 'default')}"
            f"{reasoning_info}{thinking_info}{sampling_info}{tools_info}{tool_choice_info}, "
            f"timeout={effective_request_timeout:g}s",
            event="llm.request.started",
            data={
                "model": target_model,
                "provider": get_model_provider(target_model),
                "operation": operation_type,
                "tool_choice": litellm_params.get("tool_choice"),
                **tool_catalog_diagnostics,
            },
        )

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
                usage_event_key=usage_event_key,
                messages=messages,
                tools=tools,
                params={
                    "model": target_model,
                    "stream": stream,
                    "temperature": litellm_params.get("temperature"),
                    "max_tokens": litellm_params.get("max_tokens"),
                    "top_p": litellm_params.get("top_p"),
                    "frequency_penalty": litellm_params.get("frequency_penalty"),
                    "presence_penalty": litellm_params.get("presence_penalty"),
                    "reasoning_effort": sent_reasoning_effort,
                    "reasoning": sent_reasoning,
                    "tool_choice": litellm_params.get("tool_choice"),
                    "service_tier": effective_service_tier,
                    "response_format": litellm_params.get("response_format"),
                    "history_windowed": history_windowed,
                    "provider_request": snapshot_provider_request,
                },
            )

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
        _cc_llmobs_span_handle: LLMObsSpanHandle | None = None

        if stream:
            provider_attempt_number = 0
            provider_failure_recorded = False
            # For streaming: manually manage the span so it stays open until
            # the stream is fully consumed in _wrap_stream_with_metrics.
            _llm_span_cm = start_span("llm.completion", resource=target_model, tags=_llm_span_tags)
            _llm_span = _llm_span_cm.__enter__()
            try:
                budget_reservations = await check_and_reserve_tenant_capacity(
                    tenant_id,
                    context=context,
                    response_metadata=response_metadata,
                )
                with annotation_context(prompt=_cc_llmobs_prompt):
                    _cc_llmobs_span_handle = start_llm_span(
                        name="llm",
                        ml_app=resolve_ml_app(use_service_fallback=False),
                        model_name=target_model,
                        model_provider=_cc_model_provider,
                        input_data=_cc_llmobs_input_data,
                        metadata=_cc_llmobs_metadata,
                        tags=_cc_llmobs_tags,
                    )
                    annotate_llmobs_span(
                        span=_cc_llmobs_span_handle.span,
                        input_data=_cc_llmobs_input_data,
                        metadata=_cc_llmobs_metadata,
                        tags=_cc_llmobs_tags,
                    )

                    async def _open_chat_stream() -> Any:
                        nonlocal provider_attempt_number, provider_failure_recorded
                        provider_attempt_number += 1
                        provider_event_key = (
                            usage_event_key
                            if provider_attempt_number == 1
                            else f"{usage_event_key}:retry:{provider_attempt_number}"
                        )
                        provider_budget_attempt: _ProviderBudgetAttempt | None = None
                        attempt_budget_reservations = (
                            budget_reservations
                            if provider_attempt_number == 1
                            else await reserve_tenant_budget_capacity(
                                tenant_id,
                                context,
                            )
                        )
                        attempt_params = _provider_attempt_params(litellm_params)
                        provider_request_id = attach_provider_request_correlation(attempt_params, target_model)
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
                        async with self._llm_stream_slot(response_metadata=response_metadata) as _slot:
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
                                    provider_budget_attempt = await _prepare_provider_budget_attempt(
                                        tenant_id=tenant_id,
                                        context=context,
                                        event_key=provider_event_key,
                                        requested_model=model,
                                        resolved_model=target_model,
                                        messages=normalized_messages,
                                        tools=litellm_params.get("tools"),
                                        max_output_tokens=litellm_params.get("max_tokens")
                                        or litellm_params.get("max_completion_tokens"),
                                        operation="chat_completion",
                                        service_tier=effective_service_tier,
                                        pricing_version=get_pricing_version(),
                                    )
                                    await _mark_provider_budget_attempt_started(provider_budget_attempt)
                                    provider_dispatch_attempt = await arm_provider_dispatch_accounting(
                                        context=context,
                                        tenant_id=tenant_id,
                                        model=target_model,
                                        usage_event_key=provider_event_key,
                                        budget_reservations=attempt_budget_reservations,
                                        operation="chat_completion",
                                        provider_request_id=provider_request_id,
                                        charge_plan=provider_charge_plan,
                                        request_params=attempt_params,
                                        requested_model_name=model,
                                        resolved_model_name=target_model,
                                    )
                                    provider_started = True
                                    if _on_provider_dispatch is not None:
                                        _on_provider_dispatch()
                                    result = await litellm.acompletion(
                                        **attempt_params,
                                        num_retries=0,
                                        **chat_client_kwargs,
                                    )
                                    result = await _prime_async_stream(result)
                                    _record_provider_open_timing(open_span, wire_timing)
                                except (asyncio.CancelledError, Exception) as exc:
                                    provider_failure_recorded = True
                                    await await_cancellation_safe(
                                        _record_failed_provider_attempt(
                                            tenant_id=tenant_id,
                                            context=context,
                                            model=target_model,
                                            usage_event_key=provider_event_key,
                                            duration_ms=int((time.perf_counter() - request_start) * 1000),
                                            error_type=type(exc).__name__,
                                            operation="chat_completion",
                                            stream=True,
                                            reasoning_effort=_sent_reasoning_effort(attempt_params),
                                            provider_started=provider_started,
                                            no_spend_proven=provider_rejection_proves_no_spend(exc),
                                            provider_request_id=provider_request_id,
                                            budget_reservations=attempt_budget_reservations,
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
                            _slot.slot_stream = self._wrap_stream_with_llm_slot(result)
                            metrics_stream = self._wrap_stream_with_metrics(
                                _slot.slot_stream,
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
                                usage_event_key=provider_event_key,
                                budget_reservations=attempt_budget_reservations,
                                provider_budget_attempt=provider_budget_attempt,
                                provider_dispatch_attempt=provider_dispatch_attempt,
                                charge_plan=provider_charge_plan,
                                requested_model=model,
                                stream_cleanup=_slot.slot_stream,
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
                                        _record_failed_provider_attempt(
                                            tenant_id=tenant_id,
                                            context=context,
                                            model=target_model,
                                            usage_event_key=provider_event_key,
                                            duration_ms=int((time.perf_counter() - request_start) * 1000),
                                            error_type="StreamNotConsumed",
                                            operation="chat_completion",
                                            stream=True,
                                            reasoning_effort=_sent_reasoning_effort(attempt_params),
                                            provider_started=True,
                                            no_spend_proven=False,
                                            provider_request_id=provider_request_id,
                                            budget_reservations=attempt_budget_reservations,
                                            provider_dispatch_attempt=provider_dispatch_attempt,
                                        )
                                    )
                                finally:
                                    if provider_dispatch_attempt is None:
                                        await _close_async_resource(_slot.slot_stream)
                                    with contextlib.suppress(Exception):
                                        _llm_span_cm.__exit__(None, None, None)
                                    if _cc_llmobs_span_handle is not None:
                                        finish_llm_span(_cc_llmobs_span_handle)

                            return self._managed_stream_response(
                                metrics_stream,
                                _slot.slot_stream,
                                on_unstarted_close=_cleanup_unstarted_chat_stream,
                            )

                    return await self._open_stream_with_retry(
                        _open_chat_stream,
                        response_metadata=response_metadata,
                    )
            except LLMUsageAccountingError as e:
                await _release_budget_after_accounting_error(
                    budget_reservations,
                    error=e,
                    model=target_model,
                    operation="chat_completion:accounting_error",
                )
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
                    await _record_llm_usage_event(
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
                        budget_reservations=budget_reservations,
                    )
                logger.error(
                    f"LiteLLM {operation_type} failed with model '{target_model}': {_redact_provider_diagnostic(e)}"
                )
                raise
        else:
            with _redacted_provider_span("llm.completion", resource=target_model, tags=_llm_span_tags) as _llm_span:
                provider_budget_attempt: _ProviderBudgetAttempt | None = None
                usage_committed = False
                provider_started = False
                provider_request_id: str | None = None
                provider_dispatch_attempt: ProviderDispatchAttempt | None = None
                result: Any | None = None
                try:
                    budget_reservations = await check_and_reserve_tenant_capacity(
                        tenant_id,
                        context=context,
                        response_metadata=response_metadata,
                    )
                    with annotation_context(prompt=_cc_llmobs_prompt):
                        _cc_llmobs_span_handle = start_llm_span(
                            name="llm",
                            ml_app=resolve_ml_app(use_service_fallback=False),
                            model_name=target_model,
                            model_provider=_cc_model_provider,
                            input_data=_cc_llmobs_input_data,
                            metadata=_cc_llmobs_metadata,
                            tags=_cc_llmobs_tags,
                        )
                        annotate_llmobs_span(
                            span=_cc_llmobs_span_handle.span,
                            input_data=_cc_llmobs_input_data,
                            metadata=_cc_llmobs_metadata,
                            tags=_cc_llmobs_tags,
                        )
                        async with self._llm_semaphore:
                            provider_budget_attempt = await _prepare_provider_budget_attempt(
                                tenant_id=tenant_id,
                                context=context,
                                event_key=usage_event_key,
                                requested_model=model,
                                resolved_model=target_model,
                                messages=normalized_messages,
                                tools=litellm_params.get("tools"),
                                max_output_tokens=litellm_params.get("max_tokens")
                                or litellm_params.get("max_completion_tokens"),
                                operation="chat_completion",
                                service_tier=effective_service_tier,
                                pricing_version=get_pricing_version(),
                            )
                            await _mark_provider_budget_attempt_started(provider_budget_attempt)
                            attempt_params = _provider_attempt_params(litellm_params)
                            provider_request_id = attach_provider_request_correlation(attempt_params, target_model)
                            provider_dispatch_attempt = await arm_provider_dispatch_accounting(
                                context=context,
                                tenant_id=tenant_id,
                                model=target_model,
                                usage_event_key=usage_event_key,
                                budget_reservations=budget_reservations,
                                operation="chat_completion",
                                provider_request_id=provider_request_id,
                                charge_plan=provider_charge_plan,
                                request_params=attempt_params,
                                requested_model_name=model,
                                resolved_model_name=target_model,
                            )
                            provider_started = True
                            if _on_provider_dispatch is not None:
                                _on_provider_dispatch()
                            result = await litellm.acompletion(
                                **attempt_params,
                                num_retries=0,
                                **chat_client_kwargs,
                            )

                    generation_id = _openrouter_generation_id(result)
                    if provider_dispatch_attempt is not None and generation_id is not None:
                        provider_dispatch_attempt.observe_provider_generation(generation_id)
                    result = _fold_encoded_thought_signatures(result)

                    _nonstream_content = None
                    if hasattr(result, "choices") and result.choices:
                        _choice = result.choices[0]
                        _msg = getattr(_choice, "message", None)
                        if _msg is not None:
                            _nonstream_content = getattr(_msg, "content", None)
                            if isinstance(_nonstream_content, str) and _nonstream_content:
                                original_content = _nonstream_content
                                split_content = _split_complete_thinking_tags_from_public_text(
                                    _nonstream_content,
                                    model=target_model,
                                )
                                if split_content.public_text != original_content:
                                    logger.info(
                                        "Split Bedrock thinking tags out of non-stream public assistant text",
                                        event="llm.bedrock.thinking_tags_split",
                                        data={"model": target_model, "operation": "chat_completion"},
                                    )
                                    _nonstream_content = split_content.public_text.lstrip()
                                    _msg.content = _nonstream_content
                                if split_content.reasoning_text:
                                    existing_reasoning = getattr(_msg, "reasoning_content", None)
                                    _msg.reasoning_content = (
                                        f"{existing_reasoning}{split_content.reasoning_text}"
                                        if isinstance(existing_reasoning, str)
                                        else split_content.reasoning_text
                                    )
                    if isinstance(_nonstream_content, str) and _nonstream_content:
                        _assert_public_text_delta(
                            _nonstream_content,
                            enabled_tool_names=expected_tool_names,
                            model=target_model,
                            operation="chat_completion",
                            event=result,
                        )

                    request_end = time.perf_counter()
                    request_duration = request_end - request_start

                    # Extract token/cost metrics — used for both context tracking and LLMObs annotation.
                    # Keep the token/cost/record/spend sequence below in sync with the
                    # module-level ``record_raw_chat_completion_usage`` probe path (which
                    # mirrors it for raw ``litellm.acompletion`` calls). Not shared via a
                    # helper because this copy interleaves the steps with context-metric,
                    # LLMObs, and service-tier/cost-tracking logic the probe path lacks.
                    usage = usage_field(result, "usage")
                    input_tokens = usage_int(usage, "prompt_tokens", "input_tokens") if usage else 0
                    output_tokens = usage_int(usage, "completion_tokens", "output_tokens") if usage else 0
                    total_tokens = input_tokens + output_tokens
                    cache_usage = _extract_cache_tokens(usage)
                    cache_read_tokens, cache_creation_tokens = cache_usage
                    reasoning_tokens = _extract_reasoning_tokens(usage)
                    provider_reported_service_tier = _provider_reported_service_tier(result)

                    cost: CostAmount = 0.0
                    input_cost_val: CostAmount | None = None
                    output_cost_val: CostAmount | None = None
                    usage_input_cost: CostAmount = 0.0
                    cached_cost: CostAmount = 0.0
                    cache_write_cost: CostAmount = 0.0
                    pricing_version = get_pricing_version()
                    pricing_basis: dict[str, Any] = {}
                    cost_accounting_failed = False
                    execution_charge: ExecutionCharge | None = None
                    exact_receipt = _provider_cost_receipt_or_default(
                        requested_model_name=target_model,
                        result=result,
                        usage=usage,
                    )
                    _require_rate_card_provider_usage(
                        model=target_model,
                        usage=usage,
                        charge_plan=provider_charge_plan,
                        receipt=exact_receipt,
                    )
                    actual_service_tier = _service_tier_for_exact_accounting(
                        model=target_model,
                        charge_plan=provider_charge_plan,
                        requested_service_tier=effective_service_tier,
                        provider_reported_service_tier=provider_reported_service_tier,
                    )
                    cost_model = _response_model_name(result, target_model)
                    if self.enable_cost_tracking and result:
                        non_cached_input = max(0, input_tokens - cache_read_tokens - cache_creation_tokens)
                        breakdown, cost_model, exact_receipt = _priced_execution_breakdown(
                            requested_model=target_model,
                            charge_plan=provider_charge_plan,
                            budget_reservations=budget_reservations,
                            tenant_id=tenant_id,
                            operation="chat_completion",
                            result=result,
                            usage=usage,
                            input_tokens=non_cached_input,
                            output_tokens=output_tokens,
                            cached_tokens=cache_read_tokens,
                            cache_write_tokens=cache_creation_tokens,
                            service_tier=actual_service_tier,
                            cache_write_5m_tokens=cache_usage.cache_write_5m_tokens,
                            cache_write_1h_tokens=cache_usage.cache_write_1h_tokens,
                            cache_write_ttl_breakdown_present=cache_usage.ttl_breakdown_present,
                        )
                        # Roll cached-read and cache-write into input_cost so the
                        # `input_cost + output_cost == total_cost` invariant
                        # downstream dashboards rely on stays intact. All three
                        # are input-side charges, just priced differently.
                        input_cost_val = _sum_costs(
                            breakdown["input_cost_usd"],
                            breakdown["cached_cost_usd"],
                            breakdown["cache_write_cost_usd"],
                        )
                        usage_input_cost = breakdown["input_cost_usd"]
                        output_cost_val = breakdown["output_cost_usd"]
                        cached_cost = breakdown["cached_cost_usd"]
                        cache_write_cost = breakdown["cache_write_cost_usd"]
                        cost = breakdown["total_cost_usd"]
                        pricing_version = breakdown["pricing_version"]
                        pricing_basis = _pricing_basis_with_service_tier_audit(
                            breakdown["pricing_basis"],
                            requested_service_tier=effective_service_tier,
                            actual_service_tier=actual_service_tier,
                            provider_reported_service_tier=provider_reported_service_tier,
                        )
                        pricing_basis = _annotate_openrouter_pricing_basis(
                            pricing_basis,
                            requested_model_name=target_model,
                            observed_model_name=cost_model,
                            result=result,
                            usage=usage,
                            receipt=exact_receipt,
                        )
                        execution_charge = breakdown["execution_charge"]

                    if self.enable_cost_tracking and not usage_committed:
                        usage_committed = True
                        await await_cancellation_safe(
                            _record_llm_usage_event(
                                tenant_id=tenant_id,
                                context=context,
                                model=cost_model,
                                input_tokens=int(input_tokens or 0),
                                output_tokens=int(output_tokens or 0),
                                cached_tokens=int(cache_read_tokens or 0),
                                cache_write_tokens=int(cache_creation_tokens or 0),
                                reasoning_tokens=int(reasoning_tokens or 0),
                                input_cost_usd=usage_input_cost,
                                output_cost_usd=output_cost_val or 0.0,
                                cached_cost_usd=cached_cost,
                                cache_write_cost_usd=cache_write_cost,
                                total_cost_usd=cost or 0.0,
                                pricing_version=pricing_version,
                                pricing_basis=pricing_basis,
                                usage_event_key=usage_event_key,
                                duration_ms=int(request_duration * 1000),
                                success=True,
                                metadata={
                                    "operation": "chat_completion",
                                    "stream": False,
                                    **reasoning_fields,
                                    **_provider_usage_metadata(usage),
                                    **_provider_response_metadata(result),
                                },
                                budget_reservations=budget_reservations,
                                provider_budget_attempt=provider_budget_attempt,
                                provider_dispatch_attempt=provider_dispatch_attempt,
                                execution_charge=execution_charge,
                                installation_id=(
                                    provider_charge_plan.installation_id if provider_charge_plan is not None else None
                                ),
                                billing_scope_id=(
                                    provider_charge_plan.billing_scope_id if provider_charge_plan is not None else None
                                ),
                                credential_version_id=(
                                    provider_charge_plan.credential_version_id
                                    if provider_charge_plan is not None
                                    else None
                                ),
                                rate_card_id=_charge_rate_card_id(execution_charge, provider_charge_plan),
                                billing_provider=(
                                    provider_charge_plan.provider if provider_charge_plan is not None else None
                                ),
                                requested_model_name=model,
                                resolved_model_name=target_model,
                                served_model_name=cost_model,
                            )
                        )
                        _LAST_EXECUTION_COST_USD.set(_decimal_cost(cost))

                    if context and hasattr(context, "add_llm_metrics"):
                        self._record_context_metrics(
                            context,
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
                            _result_content = None
                            _result_reasoning = None
                            _result_tool_calls = None
                            if hasattr(result, "choices") and result.choices:
                                _choice = result.choices[0]
                                _msg = getattr(_choice, "message", None)
                                if _msg:
                                    _result_content = getattr(_msg, "content", None)
                                    _result_reasoning = getattr(_msg, "reasoning_content", None)
                                    _raw_tc = getattr(_msg, "tool_calls", None)
                                    if isinstance(_raw_tc, list) and _raw_tc:
                                        _result_tool_calls = [_serialize_tool_call(tc) for tc in _raw_tc]
                            annotate_llmobs_span(
                                span=_cc_llmobs_span_handle.span,
                                output_data=build_output_data(
                                    content=_result_content,
                                    reasoning_summary=(
                                        _result_reasoning if isinstance(_result_reasoning, str) else None
                                    ),
                                    tool_calls=_result_tool_calls,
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
                    nonstream_counters = {"llm.cost_accounting.failed": 1} if cost_accounting_failed else None
                    _emit_llm_histograms_async(
                        model=target_model,
                        histograms=nonstream_histograms,
                        counters={"llm.calls": 1, **(nonstream_counters or {})},
                    )

                    # Anthropic prompt-cache hit/miss classification for W2.7.
                    # Counterpart of the streaming emission in
                    # ``_wrap_stream_with_metrics``. Gated on the same
                    # ``_supports_anthropic_prompt_cache`` predicate so non-Anthropic
                    # providers don't register as misses.
                    if _supports_anthropic_prompt_cache(target_model):
                        _emit_anthropic_cache_metric(target_model, cache_read_tokens, cache_creation_tokens)

                    # Monitor LiteLLM overhead from headers (conditionally)
                    if self.enable_overhead_monitoring:
                        self._monitor_overhead_header(result)

                    return result

                except LLMUsageAccountingError as e:
                    await _record_dispatched_charge_unknown(provider_dispatch_attempt, e)
                    await _release_budget_after_accounting_error(
                        budget_reservations,
                        error=e,
                        model=target_model,
                        operation="chat_completion:accounting_error",
                    )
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
                                provider_budget_attempt=provider_budget_attempt,
                                budget_reservations=budget_reservations,
                                provider_dispatch_attempt=provider_dispatch_attempt,
                                charge_plan=provider_charge_plan,
                                success=False,
                                error_type=type(e).__name__,
                                requested_model_name=model,
                                resolved_model_name=target_model,
                                requested_service_tier=effective_service_tier,
                            )
                        )
                        usage_committed = True
                    if not usage_committed:
                        await await_cancellation_safe(
                            _record_failed_provider_attempt(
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
                                provider_request_id=provider_request_id,
                                budget_reservations=budget_reservations,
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
        context_window = get_model_context_window(model) if self.enable_token_counting else None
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

    def _monitor_overhead_header(self, result: Any):
        """Monitor and log LiteLLM overhead duration from response headers."""
        try:
            overhead_ms = None

            # Try to access overhead header from response
            if hasattr(result, "headers"):
                overhead_ms = result.headers.get("x-litellm-overhead-duration-ms")
            elif hasattr(result, "_response") and hasattr(result._response, "headers"):
                overhead_ms = result._response.headers.get("x-litellm-overhead-duration-ms")

            if overhead_ms is not None:
                logger.debug(f"LiteLLM overhead: {float(overhead_ms):.1f}ms")
        except (ConnectionError, TimeoutError, ValueError, RuntimeError):
            pass  # Don't fail the request if monitoring fails

    def get_cache_stats(self) -> dict[str, Any]:
        """Get cache statistics."""
        return {
            "overhead_monitoring": {
                "status": "enabled" if self.enable_overhead_monitoring else "disabled",
                "description": "Basic overhead tracking via response headers",
            }
        }

    # ========================================================================
    # RESPONSES API
    # ========================================================================

    @staticmethod
    def _supports_previous_response_id(model: str) -> bool:
        """Check if provider manages conversation state server-side via previous_response_id."""
        provider = extract_provider(model)
        return provider in RESPONSE_CHAINING_PROVIDERS

    @staticmethod
    def _is_missing_previous_response_error(
        error: Exception,
        previous_response_id: str | None,
    ) -> bool:
        if not isinstance(previous_response_id, str) or not previous_response_id.strip():
            return False
        if not isinstance(error, litellm.exceptions.BadRequestError):
            return False
        if (
            error.status_code == 400
            and error.code == "previous_response_not_found"
            and error.param == "previous_response_id"
        ):
            return True

        message = str(error)
        return (
            f"Response with id={previous_response_id} not found" in message
            or f"Previous response with id '{previous_response_id}' not found" in message
        )

    @staticmethod
    def _latest_user_content(messages: list[dict]) -> Any | None:
        for msg in reversed(messages):
            if msg.get("role") == "user":
                return msg.get("content")
        return None

    @staticmethod
    def _messages_after_last_assistant(messages: list[dict]) -> list[dict]:
        """Return the messages not yet covered by ``previous_response_id``.

        Server-side Responses state includes everything up to and including
        the last assistant turn. Everything after it — tool outputs, injected
        user messages, turn-local system steering — is undelivered and must
        ship as continuation input, in original order. Stopping at the first
        non-tool message instead would silently drop pending
        ``function_call_output`` items whenever a user or system message
        trails the tool results.
        """
        last_assistant_index = -1
        for index, msg in enumerate(messages):
            if msg.get("role") == "assistant":
                last_assistant_index = index
        return messages[last_assistant_index + 1 :]

    @staticmethod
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

    @staticmethod
    def _tools_to_responses_format(tools: list[dict]) -> list[dict]:
        """Convert chat-completions tool definitions to Responses API shape.

        Result is memoized by input-list identity (see
        ``_TOOLS_TO_RESPONSES_CACHE``): the same ToolManager hands out the
        same cached list across many requests, so without this cache every
        request paid 10-25k tokens of JSON reshuffling for no reason.

        Returns the cached list by reference — required so downstream
        identity-cached layers (``_apply_anthropic_tool_cache``) can also
        hit. The sole caller is ``_apply_anthropic_tool_cache``, which
        creates its own fresh list (``list(tools)``) before mutating, so
        the cached entry stays intact.
        """
        cache = _TOOLS_TO_RESPONSES_CACHE
        key = id(tools)
        cached = cache.get(key)
        if cached is not None and cached[0] is tools:
            return cached[1]

        converted: list[dict] = []
        for tool in tools:
            func = tool.get("function")
            if func and isinstance(func, dict):
                converted.append(
                    {
                        "type": "function",
                        "name": func["name"],
                        "description": func.get("description", ""),
                        "parameters": copy.deepcopy(func.get("parameters", {})),
                        # Responses otherwise attempts strict normalization, making optional fields required.
                        "strict": func.get("strict", False),
                    }
                )
            else:
                converted.append(copy.deepcopy(tool))

        # key not in cache ⇒ genuine insert. If we're only refreshing a stale
        # entry (same id, different object), the size is already correct.
        if len(cache) >= _TOOLS_TO_RESPONSES_CACHE_MAX and key not in cache:
            cache.pop(next(iter(cache)))
        cache[key] = (tools, converted)
        return converted

    @staticmethod
    def _replayable_reasoning_by_anchor(msg: dict, model: str | None) -> dict[str | None, list[dict[str, Any]]]:
        """Group an assistant message's persisted reasoning items by anchor.

        Returns ``next_call_id -> [reasoning input items]`` (``None`` anchor
        = the assistant message itself / start of turn). Empty when the
        message carries no payload or the payload was produced by a
        different model — encrypted blobs only decrypt on the model that
        generated them, so a mid-conversation model switch must skip replay
        (valid input; mild quality degradation, same as today).
        """
        payload = msg.get("reasoning_items")
        if not isinstance(payload, dict) or payload.get("model") != model:
            return {}
        grouped: dict[str | None, list[dict[str, Any]]] = {}
        for entry in payload.get("items") or []:
            if not isinstance(entry, dict):
                logger.warning("Skipping malformed persisted reasoning item (not a dict)")
                continue
            item_id = entry.get("id")
            encrypted_content = entry.get("encrypted_content")
            if not isinstance(item_id, str) or not item_id or not isinstance(encrypted_content, str):
                logger.warning("Skipping malformed persisted reasoning item (missing id/encrypted_content)")
                continue
            summary = entry.get("summary")
            anchor = entry.get("next_call_id")
            grouped.setdefault(anchor if isinstance(anchor, str) else None, []).append(
                {
                    "type": "reasoning",
                    "id": item_id,
                    "summary": summary if isinstance(summary, list) else [],
                    "encrypted_content": encrypted_content,
                }
            )
        return grouped

    @staticmethod
    def _messages_to_responses_input(
        messages: list[dict],
        *,
        model: str | None = None,
    ) -> list[dict]:
        """Convert chat-completions messages to Responses API input items.

        Reasoning replay: assistant turns carry an optional
        ``reasoning_items`` payload (captured via
        ``include=["reasoning.encrypted_content"]`` and persisted per tool
        turn). It is replayed only for turns AFTER the last user message —
        the in-flight tool loop — matching what server-side
        ``previous_response_id`` chaining keeps in context (OpenAI discards
        prior-turn reasoning between user turns), and bounding the token
        cost of the blobs. Each reasoning item is inserted immediately
        before its original following item (anchor), which the Responses
        API enforces.

        Orphan repair: a ``function_call`` item with no matching
        ``function_call_output`` anywhere in the history is a provider 400.
        The persisted-history rebuilders already pair or strip these, so an
        unpaired call here means an in-memory history reached this function
        mid-interruption — synthesize a cancelled output rather than failing
        the whole conversation.
        """
        last_user_index = -1
        tool_output_call_ids: set[str] = set()
        for index, msg in enumerate(messages):
            msg_role = msg.get("role")
            if msg_role == "user":
                last_user_index = index
            elif msg_role == "tool":
                tool_call_id = msg.get("tool_call_id")
                if isinstance(tool_call_id, str) and tool_call_id.strip():
                    tool_output_call_ids.add(tool_call_id)

        items: list[Any] = []
        for index, msg in enumerate(messages):
            role = msg.get("role")
            content = msg.get("content", "")

            if role == "system":
                developer_item: dict[str, Any] = {
                    "role": "developer",
                    "content": _normalize_responses_input_content(content, model),
                }
                # Carry internal prompt-cache sidecars onto the developer item so
                # the Anthropic helpers can read them after conversion; dispatch
                # strip passes remove them before the provider call on every path.
                offset = msg.get(SYSTEM_CACHE_BREAKPOINT_OFFSET_KEY)
                if offset is not None:
                    developer_item[SYSTEM_CACHE_BREAKPOINT_OFFSET_KEY] = offset
                if msg.get(ACTIVE_TURN_RUNTIME_CONTEXT_KEY) is True:
                    developer_item[ACTIVE_TURN_RUNTIME_CONTEXT_KEY] = True
                items.append(developer_item)
            elif role == "user":
                items.append(
                    {
                        "role": role,
                        "content": _normalize_responses_input_content(content, model),
                    }
                )
            elif role == "assistant":
                # Replay only when the turn emits at least one item of its
                # own — a reasoning item with nothing of its turn after it
                # trips the Responses API "required following item" check.
                replay_reasoning = index > last_user_index and bool(
                    (content is not None and content != "") or msg.get("tool_calls")
                )
                reasoning_by_anchor: dict[str | None, list[dict[str, Any]]] = (
                    LiteLLMService._replayable_reasoning_by_anchor(msg, model) if replay_reasoning else {}
                )
                items.extend(reasoning_by_anchor.pop(None, []))
                if content is not None and content != "":
                    items.append(
                        {
                            "role": role,
                            "content": _normalize_responses_input_content(content, model),
                        }
                    )

                tool_calls = msg.get("tool_calls")
                if tool_calls:
                    for tool_call in tool_calls:
                        function = tool_call.get("function")
                        call_id = tool_call.get("id")
                        if not isinstance(function, dict):
                            raise ValueError("Assistant tool_call missing function payload")
                        name = function.get("name")
                        if not isinstance(call_id, str) or not call_id.strip():
                            raise ValueError("Assistant tool_call missing required id")
                        if not isinstance(name, str) or not name.strip():
                            raise ValueError("Assistant tool_call missing required function.name")
                        arguments = function.get("arguments", "")
                        items.extend(reasoning_by_anchor.pop(call_id, []))
                        items.append(
                            {
                                "type": "function_call",
                                "call_id": call_id,
                                "name": name,
                                "arguments": arguments,
                            }
                        )
                        if call_id not in tool_output_call_ids:
                            logger.warning(
                                f"Repairing unpaired function_call in Responses input: synthesizing cancelled "
                                f"output (call_id={call_id!r}, tool={name!r})"
                            )
                            items.append(
                                {
                                    "type": "function_call_output",
                                    "call_id": call_id,
                                    "output": json.dumps(
                                        {
                                            "status": "cancelled",
                                            "tool_call_id": call_id,
                                            "detail": "Tool execution was interrupted before producing output.",
                                        }
                                    ),
                                }
                            )
                if reasoning_by_anchor:
                    dropped = [r["id"] for anchored in reasoning_by_anchor.values() for r in anchored]
                    logger.warning(
                        f"Dropping persisted reasoning items with no matching function_call anchor: {dropped}"
                    )
            elif role == "tool":
                tool_call_id = msg.get("tool_call_id")
                if not isinstance(tool_call_id, str) or not tool_call_id.strip():
                    raise ValueError("Tool message missing required tool_call_id")
                items.append(
                    {
                        "type": "function_call_output",
                        "call_id": tool_call_id,
                        "output": content,
                    }
                )
            else:
                raise ValueError(f"Unsupported message role for Responses API: {role!r}")
        return items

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
        (OpenAI). Each entry records ``next_call_id`` — the ``call_id`` of the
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
        response_metadata.setdefault("_provider_response_metadata", {}).update(_provider_response_metadata(response))
        generation_id = _openrouter_generation_id(response)
        if generation_id is not None:
            response_metadata["_provider_generation_id"] = generation_id
        request_id = openrouter_request_id(response)
        if request_id is not None:
            response_metadata["_provider_request_id"] = request_id
        service_tier = _response_service_tier(response, None)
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
            "compaction_item_count": sum(1 for item_type in output_types if item_type == "compaction"),
        }
        self._extract_reasoning_from_output(output, response_metadata)
        reasoning_items = self._encrypted_reasoning_items(output)
        if reasoning_items:
            response_metadata["reasoning_items"] = {"model": model, "items": reasoning_items}
        if response_metadata["_responses_terminal"]["compaction_item_count"]:
            from framework.observability.metrics import safe_increment

            safe_increment(
                "context_ledger.events",
                tags=["decision:compaction", "outcome:applied"],
                include_tenant=False,
            )
        # Surface provider-reported usage so _wrap_stream_with_metrics can use
        # it instead of manually counting tokens. Cache counters come from the
        # same payload: Anthropic exposes flat cache_{read,creation}_input_tokens
        # fields, and OpenAI nests cached_tokens under a details sub-object. See
        # _extract_cache_tokens for the normalised reader.
        usage = usage_field(response, "usage")
        if usage:
            receipt = _provider_cost_receipt_or_none(
                requested_model_name=model,
                result=response,
                usage=usage,
            )
            if receipt is not None:
                response_metadata["_provider_cost_receipt"] = receipt
            provider_usage = _json_safe_provider_usage(usage)
            cache_usage = _extract_cache_tokens(usage)
            cache_read, cache_create = cache_usage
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
                "reasoning_tokens": _extract_reasoning_tokens(usage),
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

        Handles events from both native providers (OpenAI, XAI) and LiteLLM's
        internal bridge for non-native providers (Anthropic, Gemini, etc.).

        Populates *response_metadata* with response_id and reasoning_summary
        as the stream is consumed. Marks *responses_event_heartbeat* on every raw event —
        including ones that yield no adapted chunk — so the idle-timeout
        logic in ``_await_stream_chunk`` measures Responses-event heartbeat rather
        than adapter output.
        """
        tool_calls_by_index: dict[int, dict[str, Any]] = {}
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
                responses_visible_output_empty=visible_output_empty,
                responses_reasoning_only_output=reasoning_only_output,
                responses_public_text_chunk_count=public_text_chunk_count,
                responses_reasoning_chunk_count=reasoning_chunk_count,
                responses_tool_call_count=len(tool_calls_by_index),
                responses_terminal_message_item_count=terminal_message_items,
                responses_terminal_function_item_count=terminal_function_items,
                responses_terminal_reasoning_item_count=terminal_reasoning_items,
            )

        async for event in stream:
            et = _event_type_value(event)
            response = usage_field(event, "response")
            if response is not None:
                response_metadata.setdefault("_provider_response_metadata", {}).update(
                    _provider_response_metadata(response)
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
                if idx not in tool_calls_by_index:
                    tool_calls_by_index[idx] = {
                        "id": getattr(event, "item_id", ""),
                        "function": {"name": "", "arguments": "", "_argument_parts": []},
                    }
                delta = _responses_string_attr(event, "delta", "function-call argument delta")
                function_payload = tool_calls_by_index[idx]["function"]
                argument_parts = function_payload.setdefault("_argument_parts", [])
                if not argument_parts and function_payload.get("arguments"):
                    argument_parts.append(function_payload["arguments"])
                    function_payload["arguments"] = ""
                argument_parts.append(delta)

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
                    _call_id = item_dict.get("call_id", item_dict.get("id", ""))
                    _name = item_dict.get("name", "")
                    _existing = tool_calls_by_index.get(idx)
                    if _existing is not None:
                        _existing["id"] = _call_id or _existing["id"]
                        _existing["function"]["name"] = _name or _existing["function"]["name"]
                    else:
                        arguments = item_dict.get("arguments", "")
                        tool_calls_by_index[idx] = {
                            "id": _call_id,
                            "function": {
                                "name": _name,
                                "arguments": arguments,
                                "_argument_parts": [arguments] if arguments else [],
                            },
                        }

            # --- Function-call arguments done (finalize name) ---
            elif et == _RESPONSES_FUNCTION_CALL_ARGUMENTS_DONE:
                idx = _responses_output_index(event)
                output_item_type = output_item_types_by_index.get(idx)
                if output_item_type is not None and output_item_type != _RESPONSES_FUNCTION_ITEM_TYPE:
                    raise LLMProtocolError(
                        "Responses stream finalized function-call arguments for non-function output item "
                        f"(event_type={et!r}, output_index={idx}, item_type={output_item_type!r}, "
                        f"event={_event_diagnostic(event)})"
                    )
                if idx in tool_calls_by_index:
                    arguments = _responses_string_attr(event, "arguments", "function-call arguments.done")
                    tool_calls_by_index[idx]["function"]["arguments"] = arguments
                    tool_calls_by_index[idx]["function"].pop("_argument_parts", None)

            # --- Response completed (capture metadata) ---
            elif et == _RESPONSES_COMPLETED:
                saw_terminal_event = True
                terminal_event_type = et
                resp = getattr(event, "response", None)
                if resp:
                    self._capture_responses_terminal_metadata(resp, response_metadata, model=model)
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
            if allow_pre_output_eof_retry and public_text_chunk_count == 0 and reasoning_chunk_count == 0:
                # Function calls remain buffered until a recognized terminal.
                raise ResponsesPreOutputEOFError("Responses stream ended without a terminal event", model=model)
            raise LLMProtocolError("Responses stream ended without a terminal event")

        # After stream exhaustion, emit accumulated tool calls as a final chunk
        # so Agent.chat() can process them with the same logic it uses today.
        flushed_text = public_text_gate.flush()
        if flushed_text:
            public_text_chunk_count += 1
            yield self._make_stream_chunk(content=flushed_text)

        _record_terminal_trace()

        if tool_calls_by_index:
            materialized_tool_calls: list[tuple[int, dict[str, Any]]] = []
            for idx, tc in sorted(tool_calls_by_index.items()):
                function_payload = dict(tc["function"])
                argument_parts = function_payload.pop("_argument_parts", None)
                if argument_parts is not None:
                    function_payload["arguments"] = "".join(argument_parts)
                materialized_tool_calls.append((idx, {**tc, "function": function_payload}))
            tc_list = [
                SimpleNamespace(
                    index=idx,
                    id=tc["id"],
                    type="function",
                    function=SimpleNamespace(
                        name=tc["function"]["name"],
                        arguments=tc["function"]["arguments"],
                    ),
                )
                for idx, tc in materialized_tool_calls
            ]
            yield self._make_stream_chunk(tool_calls=tc_list, finish_reason="tool_calls")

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
        temperature: float,
        stream: bool = True,
        tools: list[dict] | None = None,
        tool_choice: str = "auto",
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
        reasoning_effort: str | None = None,
        reasoning: ReasoningConfig | None = None,
        include_reasoning: bool | None = None,
        reasoning_summary: str | None = None,
        tenant_id: str | None = None,
        response_metadata: ResponseMetadata | None = None,
        service_tier: str | None = None,
        store: bool | None = None,
        execution_role: str | None = None,
        usage_event_key: str | None = None,
        allow_model_policy_fallback: bool = True,
        require_vision_model: bool = False,
        request_timeout: int | float | None = None,
        _resolved_model: ResolvedTenantModel | None = None,
        show_reasoning: bool | None = None,
    ) -> Any:
        """
        Create a response via litellm.aresponses() for native chaining providers.

        Providers without server-side response chaining dispatch through
        create_chat_completion so their native chat-completion adapters stay in
        control. OpenRouter is intentionally chat-only in v1.

        When previous_response_id is available and the provider manages
        server-side state (OpenAI, XAI), only the minimal continuation input
        is sent. Otherwise the full message history is converted.

        The caller passes a mutable *response_metadata* dict.
        - Input key: previous_response_id
        - Output keys: response_id, reasoning_summary

        Reasoning is omitted unless the caller supplies an explicit canonical
        reasoning intent. The same model capability resolver is applied before
        either the native Responses or chat-completions transport is selected.
        """
        target_model = model or self.default_model
        effective_request_timeout = _resolve_request_timeout(self.request_timeout, request_timeout)
        if not target_model:
            raise ValueError("Model must be specified")

        if tenant_id is None:
            tenant_id = get_tenant_id()
        require_provider_execution_accounting(enabled=self.enable_cost_tracking, tenant_id=tenant_id)
        if max_tokens is None:
            max_tokens = DEFAULT_AGENT_MAX_TOKENS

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
            resolved_model = _resolved_model
            if resolved_model is None:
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
                        target_model,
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
            target_model = resolved_model.model
            if reasoning is not None and reasoning_effort is not None:
                raise ValueError("reasoning and legacy reasoning_effort cannot both be supplied")
            reasoning_config = reasoning or ReasoningConfig.from_legacy(reasoning_effort)
            reasoning_decision = resolve_reasoning(reasoning_config, get_model_spec(target_model))
            effective_service_tier = service_tier_for_model(service_tier, target_model)
            _set_diagnostic_fields(
                response_metadata,
                _PREPARE_MODEL_STREAM_DIAGNOSTIC,
                operation="responses_api",
                requested_model=requested_model,
                effective_model=target_model,
                model_provider=get_model_provider(target_model),
                service_tier=effective_service_tier,
                stream=stream,
                reasoning_mode=reasoning_config.mode,
                reasoning_decision=reasoning_decision.reason,
            )

            use_chat_completions = not self._supports_previous_response_id(target_model)
            if use_chat_completions:
                self._assert_pending_tool_history_carries_tools(messages, tools, target_model)
            else:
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
        # response_metadata because it also carries shared trace diagnostics;
        # ResponseChainManager ignores response ids outside chaining providers.
        if use_chat_completions:
            return await self.create_chat_completion(
                messages=messages,
                model=resolved_model.model,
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
                reasoning=reasoning_config,
                include_reasoning=include_reasoning,
                show_reasoning=show_reasoning,
                tenant_id=tenant_id,
                service_tier=service_tier,
                execution_role=execution_role,
                usage_event_key=usage_event_key,
                allow_model_policy_fallback=False,
                require_vision_model=False,
                request_timeout=effective_request_timeout,
                _resolved_model=resolved_model,
                _model_pricing_checked=bool(self.enable_cost_tracking),
                response_metadata=response_metadata,
            )

        # Native Responses API path only (non-chaining providers returned above via
        # create_chat_completion, which owns its own key). Resolve the usage-event
        # idempotency key once here so the usage event and the request snapshot
        # share it across the stream / non-stream / error paths below.
        usage_event_key = usage_event_key or f"llm_usage_{uuid.uuid4().hex}"

        previous_response_id = response_metadata.get("previous_response_id")

        with _diagnostic_span(
            response_metadata,
            _PREPARE_MODEL_STREAM_DIAGNOSTIC,
            "input_tool_conversion",
            "Input/tool conversion",
            input_data={"message_count": len(messages), "tool_count": len(tools or [])},
        ) as conversion_span:
            normalized_messages: list[dict[str, Any]] = []
            for i, msg in enumerate(messages):
                if not isinstance(msg, dict):
                    raise ValueError(f"Message {i} must be a dictionary, got {type(msg)}: {msg}")

                raw_role = msg.get("role")
                if not raw_role:
                    raise ValueError(f"Message {i} missing required 'role' field: {msg}")

                if type(raw_role) is not str and not isinstance(raw_role, MessageRole):
                    allowed_roles = ", ".join(role.value for role in MessageRole)
                    raise ValueError(f"Message {i} role must be one of {allowed_roles}; got {raw_role!r}")

                try:
                    role = MessageRole(raw_role).value
                except (TypeError, ValueError):
                    allowed_roles = ", ".join(role.value for role in MessageRole)
                    raise ValueError(f"Message {i} role must be one of {allowed_roles}; got {raw_role!r}") from None

                normalized_message = dict(msg)
                normalized_message["role"] = role
                if role != "user" and "name" in normalized_message:
                    normalized_message.pop("name", None)
                prepare_message_content(normalized_message)
                _prepare_reasoning_blocks_for_dispatch(
                    normalized_message,
                    target_model=target_model,
                    response_metadata=response_metadata,
                )
                _strip_internal_message_keys(normalized_message, keep_runtime_context_marker=True)
                if role == "assistant" and not any(
                    normalized_message.get(key)
                    for key in ("content", "tool_calls", "thinking_blocks", "reasoning_items")
                ):
                    continue
                normalized_messages.append(normalized_message)

            if not normalized_messages:
                raise ValueError("LLM request contains no messages with a provider payload")

            # Build input: minimal continuation for server-side state, full history otherwise
            use_previous = previous_response_id and self._supports_previous_response_id(target_model)
            if use_previous:
                pending_messages = self._messages_after_last_assistant(normalized_messages)
                self._assert_pending_tool_history_carries_tools(pending_messages, tools, target_model)
                if pending_messages:
                    api_input: Any = self._messages_to_responses_input(pending_messages, model=target_model)
                else:
                    latest_user_content = self._latest_user_content(normalized_messages)
                    if latest_user_content is None:
                        raise ValueError(
                            "previous_response_id requires either undelivered trailing messages or a latest user "
                            "message"
                        )
                    api_input = [
                        {
                            "type": "message",
                            "role": "user",
                            "content": _normalize_responses_input_content(latest_user_content, target_model),
                        }
                    ]
            else:
                self._assert_pending_tool_history_carries_tools(normalized_messages, tools, target_model)
                api_input = self._messages_to_responses_input(normalized_messages, model=target_model)

            # Anthropic prompt caching on the Responses path: tag the developer
            # (system) role item with an ephemeral cache_control marker so
            # multi-turn conversations hit the server-side cache on turn 2+, and
            # (opt-in via ANTHROPIC_PRIOR_TURN_CACHE) place up to two sliding
            # history breakpoints in one pass — the prior-turn breakpoint caches
            # the conversation up to turn N-1, and an intermediate anchor keeps
            # it inside Anthropic's 20-block lookback window on tool-heavy turns.
            # LiteLLM's Responses→Anthropic bridge forwards cache_control markers
            # into the Messages API request. No-op for non-Anthropic providers
            # and no-op when ``previous_response_id`` chains state server-side
            # instead (OpenAI/xAI).
            # One TTL resolution per dispatch, before any marker is built --
            # see the chat path. Resolved unconditionally so the charge plan
            # records it even when ``use_previous`` skips the markers.
            cache_ttls = resolve_anthropic_cache_ttls(target_model)
            if not use_previous:
                api_input = _apply_anthropic_prompt_cache(api_input, target_model, ttls=cache_ttls)
                api_input = _apply_anthropic_history_cache(api_input, target_model, ttls=cache_ttls)
            # Strip internal cache/runtime sidecars on every path (the Anthropic
            # split already drops the cache offset; this covers non-Anthropic and
            # ``use_previous`` paths too) so no provider receives internal keys.
            api_input = _strip_system_cache_breakpoint_offset(api_input)
            api_input = _strip_runtime_context_marker(api_input)

            params: dict[str, Any] = {
                "model": target_model,
                "input": api_input,
                "stream": stream,
                "timeout": effective_request_timeout,
            }
            if extract_provider(target_model) == "openai":
                context_window = get_model_context_window(target_model)
                if context_window is None:
                    raise LLMProtocolError(
                        f"OpenAI native compaction requires a known context window for {target_model}"
                    )
                params["context_management"] = [
                    {
                        "type": "compaction",
                        "compact_threshold": int(context_window * HISTORY_COMPACTION_THRESHOLD_PCT / 100),
                    }
                ]

            if temperature is not None:
                temperature = _dispatch_temperature(target_model, temperature)

            spec = get_model_spec(target_model)
            supported_sampling_params = spec.supported_sampling_params if spec is not None else frozenset()
            has_variable_temperature = spec is None or spec.min_temperature != spec.max_temperature
            if has_variable_temperature and "temperature" in supported_sampling_params:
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

            if use_previous:
                params["previous_response_id"] = previous_response_id

            if tools:
                # Convert OpenAI chat-completions tool shape to Responses-API
                # shape, then mark the last entry with Anthropic ``cache_control``
                # so the tools array is cached as a single stable prefix when
                # talking to Claude via LiteLLM's Responses → Anthropic bridge.
                # No-op for non-Anthropic providers.
                params["tools"] = _apply_anthropic_tool_cache(
                    self._tools_to_responses_format(tools),
                    target_model,
                    ttls=cache_ttls,
                )
                if tool_choice:
                    params["tool_choice"] = tool_choice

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
                        {"role": "developer", "content": _JSON_OBJECT_INSTRUCTION},
                        *api_input,
                    ]
            mapped_verbosity = map_text_verbosity_for_model(verbosity, target_model)
            if mapped_verbosity is not None:
                text_params["verbosity"] = mapped_verbosity
            if text_params:
                params["text"] = text_params

            if effective_service_tier is not None:
                params["service_tier"] = effective_service_tier

            # ``store`` controls whether OpenAI retains the response for
            # ``previous_response_id`` chaining. Omit it by default so provider
            # default behavior is preserved; set LLM_RESPONSES_STORE explicitly when
            # a deployment needs to force retention on or off.
            if store is not None:
                params["store"] = store
            elif (env_store := os.getenv("LLM_RESPONSES_STORE")) is not None and env_store.strip():
                params["store"] = env_store.strip().lower() in {"1", "true", "yes", "on"}

            # Ask OpenAI for the opaque encrypted reasoning blob on every
            # response so the agent can persist it per turn and replay it on a
            # later non-chained rebuild (stale previous_response_id, interrupted
            # turn). Chained continuations never replay — the server already
            # holds the reasoning state. xAI also chains via
            # previous_response_id but does not document encrypted reasoning
            # round-trip, so it is gated out.
            if extract_provider(target_model) == "openai":
                params["include"] = ["reasoning.encrypted_content"]

            prompt_cache_key = _openai_prompt_cache_key(
                model=target_model,
                tenant_id=tenant_id,
                agent_name=get_agent_name(),
            )
            if prompt_cache_key is not None:
                params["prompt_cache_key"] = prompt_cache_key
            elif extract_provider(target_model, default=None) == "xai":
                conversation_id = getattr(context, "conversation_id", None)
                if conversation_id is None:
                    conversation_id = get_conversation_id()
                prompt_cache_key = _xai_prompt_cache_key(
                    model=target_model,
                    tenant_id=tenant_id,
                    conversation_id=conversation_id,
                )
            cache_retention = _openai_prompt_cache_retention(target_model)
            if cache_retention is not None:
                params["prompt_cache_retention"] = cache_retention

            reasoning_disabled_reason: str | None = None
            if reasoning_decision.effective_effort is not None or reasoning_config.mode == "disabled":
                effective_summary = reasoning_summary or "auto"
                effective_effort = reasoning_decision.effective_effort or "none"
                # Hidden reasoning is billed against ``max_output_tokens``, so a
                # tiny output cap plus low reasoning returns an empty response.
                # Disable reasoning for very small caps on models that support
                # ``none`` so hidden reasoning cannot consume the entire budget
                # and leave no visible text/tool call. Higher explicit caller
                # reasoning still wins.
                if (
                    effective_effort == "low"
                    and max_tokens is not None
                    and max_tokens < _RESPONSES_LOW_REASONING_MIN_OUTPUT_TOKENS
                    and spec is not None
                    and spec.reasoning is not None
                    and spec.reasoning.supports_disabled
                ):
                    effective_effort = "none"
                    reasoning_disabled_reason = "low_reasoning_tight_output_budget"
                params["reasoning"] = {"effort": effective_effort, "summary": effective_summary}
            if conversion_span is not None:
                conversion_span["result"] = {
                    "message_count": len(normalized_messages),
                    "input_item_count": len(api_input) if isinstance(api_input, list) else 1,
                    "tool_count": len(params.get("tools", []) or []),
                    "uses_previous_response_id": bool(use_previous),
                    "has_response_format": response_format is not None,
                    "reasoning_mode": reasoning_config.mode,
                    "reasoning_decision": reasoning_decision.reason,
                    "reasoning_effort": _sent_reasoning_effort(params),
                    "reasoning_disabled_reason": reasoning_disabled_reason,
                }

        with _diagnostic_span(
            response_metadata,
            _PREPARE_MODEL_STREAM_DIAGNOSTIC,
            "credential_capacity_reservation",
            "Credential/capacity reservation",
        ) as governance_span:
            credential_params = await _resolve_cached_litellm_credentials(
                tenant_id,
                target_model=target_model,
                response_metadata=response_metadata,
            )
            if governance_span is not None:
                governance_span["result"] = {
                    "credential_param_count": len(getattr(credential_params, "params", {}) or {}),
                }
        budget_reservations = _BudgetReservationBundle()
        params.update(credential_params.params)
        if prompt_cache_key is not None and extract_provider(target_model, default=None) == "xai":
            params["prompt_cache_key"] = prompt_cache_key
        params = _preflight_litellm_params(
            params,
            model_name=target_model,
            candidate_params=_OPTIONAL_CHAT_PARAMS_TO_PREFLIGHT - {"response_format"},
        )
        provider_credential_version_reference = credential_params.credential_version_id
        if provider_credential_version_reference is not None:
            response_metadata["_provider_credential_version_id"] = provider_credential_version_reference
        provider_request_rate_dimensions = (
            _provider_request_rate_dimensions(
                model=target_model,
                params=params,
                service_tier=effective_service_tier,
            )
            if self.enable_cost_tracking
            else {}
        )
        provider_charge_plan = (
            await capture_provider_charge_plan(
                model=target_model,
                operation="chat_completion",
                credentials=credential_params,
                effective_at=datetime.now(timezone.utc),
                request_dimensions=provider_request_rate_dimensions,
                requested_cache_write_ttl=emitted_cache_write_ttl(params["input"], params.get("tools")),
                tenant_id=tenant_id,
            )
            if self.enable_cost_tracking
            else None
        )
        # The snapshot blobs store the *pre-transformation* arrays this function
        # was handed; the wire payload below is what actually went to the
        # provider, after the Responses-API input and tool
        # transformations. They are different bytes, so this is the only
        # record of the real request -- keep it whole, minus the credential
        # fields ``_provider_request_snapshot`` strips.
        snapshot_provider_request = _provider_request_snapshot(params)

        params["drop_params"] = True

        request_start = time.perf_counter()
        reasoning_param = params.get("reasoning")
        sent_reasoning_effort = _sent_reasoning_effort(params)
        reasoning_fields = _reasoning_intent_fields(reasoning_config, sent_reasoning_effort)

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
                usage_event_key=usage_event_key,
                messages=messages,
                tools=tools,
                params={
                    "api": "responses",
                    "model": target_model,
                    "stream": stream,
                    "temperature": params.get("temperature"),
                    "max_tokens": max_tokens,
                    "top_p": params.get("top_p"),
                    "reasoning": reasoning_param,
                    "reasoning_effort": sent_reasoning_effort,
                    "tool_choice": params.get("tool_choice"),
                    "service_tier": effective_service_tier,
                    "response_format": response_format,
                    "uses_previous_response_id": bool(previous_response_id),
                    "history_windowed": history_windowed,
                    "provider_request": snapshot_provider_request,
                },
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
            tag_operation="responses_api",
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
            uses_previous_response_id=bool(previous_response_id),
            tool_count=len(params.get("tools", []) or []),
        )
        llmobs_span_handle: LLMObsSpanHandle | None = None
        _resp_span_cm = None
        logger.info(
            f"Starting responses-api request to '{target_model}' "
            f"(previous_response_id={'yes' if previous_response_id else 'no'}, "
            f"reasoning={reasoning_param})",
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
                provider_budget_attempt: _ProviderBudgetAttempt | None = None
                usage_committed = False
                provider_started = False
                provider_request_id: str | None = None
                provider_dispatch_attempt: ProviderDispatchAttempt | None = None
                result: Any | None = None
                try:
                    budget_reservations = await check_and_reserve_tenant_capacity(
                        tenant_id,
                        context=context,
                        response_metadata=response_metadata,
                    )
                    with annotation_context(prompt=llmobs_prompt):
                        llmobs_span_handle = start_llm_span(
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
                        annotate_llmobs_span(
                            span=llmobs_span_handle.span,
                            input_data=llmobs_input_data,
                            metadata={
                                "model_name": target_model,
                                "model_provider": llmobs_model_provider,
                                "stream": stream,
                                "operation": "responses_api",
                            },
                            tags=llmobs_tags,
                        )
                        async with self._llm_semaphore:
                            responses_http_client = _install_shared_http_client_for_request(
                                path="responses_api",
                            )
                            provider_budget_attempt = await _prepare_provider_budget_attempt(
                                tenant_id=tenant_id,
                                context=context,
                                event_key=usage_event_key,
                                requested_model=model,
                                resolved_model=target_model,
                                messages=normalized_messages,
                                tools=params.get("tools"),
                                max_output_tokens=params.get("max_output_tokens"),
                                operation="responses_api",
                                service_tier=effective_service_tier,
                                pricing_version=get_pricing_version(),
                            )
                            await _mark_provider_budget_attempt_started(provider_budget_attempt)
                            request_params = dict(params)
                            provider_request_id = attach_provider_request_correlation(request_params, target_model)
                            provider_dispatch_attempt = await arm_provider_dispatch_accounting(
                                context=context,
                                tenant_id=tenant_id,
                                model=target_model,
                                usage_event_key=usage_event_key,
                                budget_reservations=budget_reservations,
                                operation="responses_api",
                                provider_request_id=provider_request_id,
                                charge_plan=provider_charge_plan,
                                # Estimate full assembled history, not just the Responses
                                # continuation input. Keep accounting fields off the wire.
                                request_params={
                                    **request_params,
                                    "messages": normalized_messages,
                                    "tools": tools or [],
                                },
                                requested_model_name=model,
                                resolved_model_name=target_model,
                            )
                            provider_started = True
                            result = await _litellm_any.aresponses(
                                **request_params,
                                num_retries=0,
                                client=responses_http_client,
                            )

                    request_duration = time.perf_counter() - request_start
                    expected_tool_names = _tool_names_from_response_tools(params.get("tools"))
                    _assert_responses_nonstream_output_contract(
                        result,
                        enabled_tool_names=expected_tool_names,
                        model=target_model,
                    )
                    response_id = usage_field(result, "id")
                    if response_id:
                        response_metadata["response_id"] = response_id
                    provider_reported_service_tier = _provider_reported_service_tier(result)
                    self._extract_reasoning_from_output(usage_field(result, "output") or [], response_metadata)

                    usage = usage_field(result, "usage")
                    input_tokens = usage_int(usage, "input_tokens", "prompt_tokens") if usage else 0
                    output_tokens = usage_int(usage, "output_tokens", "completion_tokens") if usage else 0
                    cache_usage = _extract_cache_tokens(usage)
                    cache_read_tokens, cache_creation_tokens = cache_usage
                    reasoning_tokens = _extract_reasoning_tokens(usage)
                    total_tokens = input_tokens + output_tokens

                    total_cost: CostAmount | None = None
                    input_cost: CostAmount | None = None
                    output_cost: CostAmount | None = None
                    usage_input_cost: CostAmount = 0.0
                    cached_cost: CostAmount = 0.0
                    cache_write_cost: CostAmount = 0.0
                    pricing_version = get_pricing_version()
                    pricing_basis: dict[str, Any] = {}
                    cost_accounting_failed = False
                    execution_charge: ExecutionCharge | None = None
                    exact_receipt = _provider_cost_receipt_or_default(
                        requested_model_name=target_model,
                        result=result,
                        usage=usage,
                    )
                    _require_rate_card_provider_usage(
                        model=target_model,
                        usage=usage,
                        charge_plan=provider_charge_plan,
                        receipt=exact_receipt,
                    )
                    actual_service_tier = _service_tier_for_exact_accounting(
                        model=target_model,
                        charge_plan=provider_charge_plan,
                        requested_service_tier=effective_service_tier,
                        provider_reported_service_tier=provider_reported_service_tier,
                    )
                    if actual_service_tier is not None:
                        response_metadata["service_tier"] = actual_service_tier
                    cost_model = _response_model_name(result, target_model)
                    if self.enable_cost_tracking:
                        non_cached_input = max(0, input_tokens - cache_read_tokens - cache_creation_tokens)
                        breakdown, cost_model, exact_receipt = _priced_execution_breakdown(
                            requested_model=target_model,
                            charge_plan=provider_charge_plan,
                            budget_reservations=budget_reservations,
                            tenant_id=tenant_id,
                            operation="responses_api",
                            result=result,
                            usage=usage,
                            input_tokens=non_cached_input,
                            output_tokens=output_tokens,
                            cached_tokens=cache_read_tokens,
                            cache_write_tokens=cache_creation_tokens,
                            service_tier=actual_service_tier,
                            cache_write_5m_tokens=cache_usage.cache_write_5m_tokens,
                            cache_write_1h_tokens=cache_usage.cache_write_1h_tokens,
                            cache_write_ttl_breakdown_present=cache_usage.ttl_breakdown_present,
                        )
                        input_cost = _sum_costs(
                            breakdown["input_cost_usd"],
                            breakdown["cached_cost_usd"],
                            breakdown["cache_write_cost_usd"],
                        )
                        output_cost = breakdown["output_cost_usd"]
                        usage_input_cost = breakdown["input_cost_usd"]
                        cached_cost = breakdown["cached_cost_usd"]
                        cache_write_cost = breakdown["cache_write_cost_usd"]
                        total_cost = breakdown["total_cost_usd"]
                        pricing_version = breakdown["pricing_version"]
                        pricing_basis = _pricing_basis_with_service_tier_audit(
                            breakdown["pricing_basis"],
                            requested_service_tier=effective_service_tier,
                            actual_service_tier=actual_service_tier,
                            provider_reported_service_tier=provider_reported_service_tier,
                        )
                        pricing_basis = _annotate_openrouter_pricing_basis(
                            pricing_basis,
                            requested_model_name=target_model,
                            observed_model_name=cost_model,
                            result=result,
                            usage=usage,
                            receipt=exact_receipt,
                        )
                        execution_charge = breakdown["execution_charge"]

                    if self.enable_cost_tracking and not usage_committed:
                        usage_committed = True
                        await await_cancellation_safe(
                            _record_llm_usage_event(
                                tenant_id=tenant_id,
                                context=context,
                                model=cost_model,
                                input_tokens=int(input_tokens or 0),
                                output_tokens=int(output_tokens or 0),
                                cached_tokens=int(cache_read_tokens or 0),
                                cache_write_tokens=int(cache_creation_tokens or 0),
                                reasoning_tokens=int(reasoning_tokens or 0),
                                input_cost_usd=usage_input_cost,
                                output_cost_usd=output_cost or 0.0,
                                cached_cost_usd=cached_cost,
                                cache_write_cost_usd=cache_write_cost,
                                total_cost_usd=total_cost or 0.0,
                                pricing_version=pricing_version,
                                pricing_basis=pricing_basis,
                                usage_event_key=usage_event_key,
                                duration_ms=int(request_duration * 1000),
                                success=True,
                                metadata={
                                    "operation": "responses_api",
                                    "stream": False,
                                    **reasoning_fields,
                                    **_provider_usage_metadata(usage),
                                    **_provider_response_metadata(result),
                                },
                                budget_reservations=budget_reservations,
                                provider_budget_attempt=provider_budget_attempt,
                                provider_dispatch_attempt=provider_dispatch_attempt,
                                execution_charge=execution_charge,
                                installation_id=(
                                    provider_charge_plan.installation_id if provider_charge_plan is not None else None
                                ),
                                billing_scope_id=(
                                    provider_charge_plan.billing_scope_id if provider_charge_plan is not None else None
                                ),
                                credential_version_id=(
                                    provider_charge_plan.credential_version_id
                                    if provider_charge_plan is not None
                                    else None
                                ),
                                rate_card_id=_charge_rate_card_id(execution_charge, provider_charge_plan),
                                billing_provider=(
                                    provider_charge_plan.provider if provider_charge_plan is not None else None
                                ),
                                requested_model_name=model,
                                resolved_model_name=target_model,
                                served_model_name=cost_model,
                            )
                        )

                    if context is not None and hasattr(context, "add_llm_metrics"):
                        self._record_context_metrics(
                            context,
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
                    counters = {"llm.calls": 1}
                    if cost_accounting_failed:
                        counters["llm.cost_accounting.failed"] = 1
                    _emit_llm_histograms_async(model=target_model, histograms=histograms, counters=counters)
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
                    await _release_budget_after_accounting_error(
                        budget_reservations,
                        error=e,
                        model=target_model,
                        operation="responses_api:accounting_error",
                    )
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
                                provider_budget_attempt=provider_budget_attempt,
                                budget_reservations=budget_reservations,
                                provider_dispatch_attempt=provider_dispatch_attempt,
                                charge_plan=provider_charge_plan,
                                success=False,
                                error_type=type(e).__name__,
                                operation="responses_api",
                                requested_model_name=model,
                                resolved_model_name=target_model,
                                requested_service_tier=effective_service_tier,
                            )
                        )
                        usage_committed = True
                    if use_previous and self._is_missing_previous_response_error(e, previous_response_id):
                        if not usage_committed:
                            usage_committed = True
                            await await_cancellation_safe(
                                _record_llm_usage_event(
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
                                        "operation": "responses_api",
                                        "stream": False,
                                        "reasoning_effort": sent_reasoning_effort,
                                        "invalid_previous_response_id": True,
                                    },
                                    budget_reservations=budget_reservations,
                                    provider_budget_attempt=provider_budget_attempt,
                                    provider_dispatch_attempt=provider_dispatch_attempt,
                                )
                            )
                        raise InvalidPreviousResponseIdError(
                            model=target_model,
                            previous_response_id=previous_response_id,
                            cause=e,
                        ) from e
                    if not usage_committed:
                        usage_committed = True
                        await await_cancellation_safe(
                            _record_failed_provider_attempt(
                                tenant_id=tenant_id,
                                context=context,
                                model=target_model,
                                usage_event_key=usage_event_key,
                                duration_ms=int((time.perf_counter() - request_start) * 1000),
                                error_type=type(e).__name__,
                                operation="responses_api",
                                stream=False,
                                reasoning_effort=sent_reasoning_effort,
                                provider_started=provider_started,
                                no_spend_proven=provider_rejection_proves_no_spend(e),
                                provider_request_id=provider_request_id,
                                budget_reservations=budget_reservations,
                                provider_dispatch_attempt=provider_dispatch_attempt,
                            )
                        )
                    redacted_error = _redact_provider_diagnostic(e)
                    logger.error(f"Responses API non-stream request failed for '{target_model}': {redacted_error}")
                    raise

        provider_attempt_number = 0
        provider_failure_recorded = False
        provider_dispatch_attempt_for_failure: ProviderDispatchAttempt | None = None
        provider_request_id_for_failure: str | None = None
        try:
            budget_reservations = await check_and_reserve_tenant_capacity(
                tenant_id,
                context=context,
                response_metadata=response_metadata,
            )
            _resp_span_cm = start_span(
                "llm.response",
                resource=target_model,
                tags=llmobs_tags,
            )
            _resp_span = _resp_span_cm.__enter__()
            with annotation_context(prompt=llmobs_prompt):
                llmobs_span_handle = start_llm_span(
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
                annotate_llmobs_span(
                    span=llmobs_span_handle.span,
                    input_data=llmobs_input_data,
                    metadata={
                        "model_name": target_model,
                        "model_provider": llmobs_model_provider,
                        "stream": stream,
                        "operation": "responses_api",
                    },
                    tags=llmobs_tags,
                )

                async def _open_responses_stream() -> Any:
                    nonlocal provider_attempt_number, provider_failure_recorded
                    nonlocal provider_dispatch_attempt_for_failure, provider_request_id_for_failure
                    provider_attempt_number += 1
                    provider_event_key = (
                        usage_event_key
                        if provider_attempt_number == 1
                        else f"{usage_event_key}:retry:{provider_attempt_number}"
                    )
                    provider_budget_attempt: _ProviderBudgetAttempt | None = None
                    attempt_budget_reservations = (
                        budget_reservations
                        if provider_attempt_number == 1
                        else await reserve_tenant_budget_capacity(
                            tenant_id,
                            context,
                        )
                    )
                    provider_started = False
                    provider_request_id: str | None = None
                    provider_dispatch_attempt: ProviderDispatchAttempt | None = None
                    # One open attempt; slot scoped to this ``async with``.
                    # ``num_retries=0`` disables litellm's internal retry so
                    # this is the single retry owner (jittered, no stacking);
                    # on a transient open failure the slot is released by
                    # ``_llm_stream_slot``'s ``finally`` *before* the retry
                    # layer's backoff. A stale ``previous_response_id`` is a
                    # BadRequest-class error (not in the retry set), so it
                    # propagates immediately and the outer handler maps it to
                    # the typed ``InvalidPreviousResponseIdError`` unchanged.
                    async with self._llm_stream_slot(response_metadata=response_metadata) as _slot:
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
                            responses_http_client = _install_shared_http_client_for_request(
                                path="responses_api",
                            )
                            try:
                                provider_budget_attempt = await _prepare_provider_budget_attempt(
                                    tenant_id=tenant_id,
                                    context=context,
                                    event_key=provider_event_key,
                                    requested_model=model,
                                    resolved_model=target_model,
                                    messages=normalized_messages,
                                    tools=params.get("tools"),
                                    max_output_tokens=params.get("max_output_tokens"),
                                    operation="responses_api",
                                    service_tier=effective_service_tier,
                                    pricing_version=get_pricing_version(),
                                )
                                await _mark_provider_budget_attempt_started(provider_budget_attempt)
                                request_params = dict(params)
                                provider_request_id = attach_provider_request_correlation(request_params, target_model)
                                provider_request_id_for_failure = provider_request_id
                                provider_dispatch_attempt = await arm_provider_dispatch_accounting(
                                    context=context,
                                    tenant_id=tenant_id,
                                    model=target_model,
                                    usage_event_key=provider_event_key,
                                    budget_reservations=attempt_budget_reservations,
                                    operation="responses_api",
                                    provider_request_id=provider_request_id,
                                    charge_plan=provider_charge_plan,
                                    # The wire input may contain only a continuation;
                                    # admission still prices the full assembled history.
                                    request_params={
                                        **request_params,
                                        "messages": normalized_messages,
                                        "tools": tools or [],
                                    },
                                    requested_model_name=model,
                                    resolved_model_name=target_model,
                                )
                                provider_dispatch_attempt_for_failure = provider_dispatch_attempt
                                provider_started = True
                                raw_stream = await _litellm_any.aresponses(
                                    **request_params,
                                    num_retries=0,
                                    client=responses_http_client,
                                )
                                raw_stream = await _prime_async_stream(raw_stream)
                                _record_provider_open_timing(open_span, wire_timing)
                            except (asyncio.CancelledError, Exception) as exc:
                                if use_previous and self._is_missing_previous_response_error(exc, previous_response_id):
                                    raise
                                provider_failure_recorded = True
                                await await_cancellation_safe(
                                    _record_failed_provider_attempt(
                                        tenant_id=tenant_id,
                                        context=context,
                                        model=target_model,
                                        usage_event_key=provider_event_key,
                                        duration_ms=int((time.perf_counter() - request_start) * 1000),
                                        error_type=type(exc).__name__,
                                        operation="responses_api",
                                        stream=True,
                                        reasoning_effort=sent_reasoning_effort,
                                        provider_started=provider_started,
                                        no_spend_proven=provider_rejection_proves_no_spend(exc),
                                        provider_request_id=provider_request_id,
                                        budget_reservations=attempt_budget_reservations,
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

                        _slot.slot_stream = self._wrap_stream_with_llm_slot(raw_stream)
                        expected_tool_names = _tool_names_from_response_tools(params.get("tools"))
                        responses_event_heartbeat = _ResponsesEventHeartbeat()
                        request_tools = request_params.get("tools")
                        function_tools_only = request_tools is None or (
                            isinstance(request_tools, list)
                            and all(isinstance(tool, dict) and tool.get("type") == "function" for tool in request_tools)
                        )
                        adapted = self._adapt_responses_stream(
                            _slot.slot_stream,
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
                            usage_event_key=provider_event_key,
                            budget_reservations=attempt_budget_reservations,
                            provider_budget_attempt=provider_budget_attempt,
                            provider_dispatch_attempt=provider_dispatch_attempt,
                            charge_plan=provider_charge_plan,
                            requested_model=model,
                            stream_cleanup=_slot.slot_stream,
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
                                    _record_failed_provider_attempt(
                                        tenant_id=tenant_id,
                                        context=context,
                                        model=target_model,
                                        usage_event_key=provider_event_key,
                                        duration_ms=int((time.perf_counter() - request_start) * 1000),
                                        error_type="StreamNotConsumed",
                                        operation="responses_api",
                                        stream=True,
                                        reasoning_effort=sent_reasoning_effort,
                                        provider_started=True,
                                        no_spend_proven=False,
                                        provider_request_id=provider_request_id,
                                        budget_reservations=attempt_budget_reservations,
                                        provider_dispatch_attempt=provider_dispatch_attempt,
                                    )
                                )
                            finally:
                                if provider_dispatch_attempt is None:
                                    await _close_async_resource(_slot.slot_stream)
                                with contextlib.suppress(Exception):
                                    _resp_span_cm.__exit__(None, None, None)
                                if llmobs_span_handle is not None:
                                    finish_llm_span(llmobs_span_handle)

                        return self._managed_stream_response(
                            metrics_stream,
                            _slot.slot_stream,
                            on_unstarted_close=_cleanup_unstarted_responses_stream,
                        )

                return await self._open_stream_with_retry(
                    _open_responses_stream,
                    response_metadata=response_metadata,
                )
        except LLMUsageAccountingError as e:
            await _release_budget_after_accounting_error(
                budget_reservations,
                error=e,
                model=target_model,
                operation="responses_api:accounting_error",
            )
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
            if use_previous and self._is_missing_previous_response_error(e, previous_response_id):
                if not provider_failure_recorded:
                    provider_failure_recorded = True
                    await await_cancellation_safe(
                        _record_llm_usage_event(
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
                                "operation": "responses_api",
                                "stream": True,
                                "reasoning_effort": sent_reasoning_effort,
                                "invalid_previous_response_id": True,
                            },
                            budget_reservations=budget_reservations,
                            provider_dispatch_attempt=provider_dispatch_attempt_for_failure,
                        )
                    )
                logger.warning(
                    f"Responses API previous_response_id {previous_response_id!r} was not found for {target_model!r}"
                )
                raise InvalidPreviousResponseIdError(
                    model=target_model,
                    previous_response_id=previous_response_id,
                    cause=e,
                ) from e
            if not provider_failure_recorded:
                provider_failure_recorded = True
                await await_cancellation_safe(
                    _record_failed_provider_attempt(
                        tenant_id=tenant_id,
                        context=context,
                        model=target_model,
                        usage_event_key=usage_event_key,
                        duration_ms=int((time.perf_counter() - request_start) * 1000),
                        error_type=type(e).__name__,
                        operation="responses_api",
                        stream=True,
                        reasoning_effort=sent_reasoning_effort,
                        provider_started=provider_dispatch_attempt_for_failure is not None,
                        no_spend_proven=provider_rejection_proves_no_spend(e),
                        provider_request_id=provider_request_id_for_failure,
                        budget_reservations=budget_reservations,
                        provider_dispatch_attempt=provider_dispatch_attempt_for_failure,
                    )
                )
            logger.error(f"Responses API request failed for '{target_model}': {_redact_provider_diagnostic(e)}")
            raise

    async def create_batch_completion(
        self,
        message_sets: list[list[dict]],
        model: str,
        temperature: float,
        max_concurrent: int = 10,
        stream: bool = False,
        tools: list[dict] | None = None,
        tool_choice: str = "auto",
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
    ) -> list[dict[str, Any]]:
        """
        Create multiple chat completions in parallel with concurrency control.

        Args:
            message_sets: List of message lists (one per item to process)
            model: Model to use for all completions
            temperature: Temperature for all completions
            max_concurrent: Maximum concurrent LLM calls (default: 10)
            stream: Whether to stream responses (default: False for batch)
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

        if stream:
            logger.warning("Streaming not recommended for batch operations - using non-streaming mode")
            stream = False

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
                            reasoning=reasoning,
                            tenant_id=tenant_id,
                            usage_event_key=usage_event_key,
                            context=context,
                        )
                        exact_execution_cost = _LAST_EXECUTION_COST_USD.get()
                    finally:
                        _LAST_EXECUTION_COST_USD.reset(cost_token)

                    # Extract content and usage
                    content: str | None = None
                    usage: dict | None = None
                    cost: CostAmount | None = None
                    effective_model = (
                        result.get("model", model) if isinstance(result, dict) else getattr(result, "model", model)
                    ) or model

                    try:
                        if not isinstance(result, dict) and hasattr(result, "choices") and result.choices:
                            choice0 = result.choices[0]
                            if hasattr(choice0, "message") and hasattr(choice0.message, "content"):
                                content = choice0.message.content
                        elif isinstance(result, dict):
                            choices = result.get("choices", [])
                            if choices:
                                msg = choices[0].get("message", {})
                                content = msg.get("content", "")
                    except (ConnectionError, TimeoutError, ValueError, RuntimeError):
                        content = None

                    try:
                        usage_obj = getattr(result, "usage", None)
                        if usage_obj:
                            usage = {
                                "prompt_tokens": getattr(usage_obj, "prompt_tokens", None),
                                "completion_tokens": getattr(usage_obj, "completion_tokens", None),
                                "total_tokens": getattr(usage_obj, "total_tokens", None),
                            }

                            if self.enable_cost_tracking:
                                if exact_execution_cost is None:
                                    raise LLMUsageAccountingError(
                                        "Successful batch item omitted its exact execution charge"
                                    )
                                cost = exact_execution_cost
                        elif isinstance(result, dict) and result.get("usage"):
                            usage = result.get("usage")
                    except (ConnectionError, TimeoutError, ValueError, RuntimeError):
                        usage = None

                    return {
                        "success": True,
                        "content": content,
                        "usage": usage,
                        "cost": cost,
                        "model": effective_model,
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
        usage_keys = usage_event_keys or [None] * len(message_sets)
        tasks = [
            process_single(messages, usage_key) for messages, usage_key in zip(message_sets, usage_keys, strict=True)
        ]
        results = await asyncio.gather(*tasks, return_exceptions=True)

        # Convert any unexpected exceptions to error results
        final_results = []
        for _i, result in enumerate(results):
            if isinstance(result, Exception):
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
