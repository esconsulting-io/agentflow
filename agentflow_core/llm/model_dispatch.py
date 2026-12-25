# pyright: reportArgumentType=false, reportOptionalMemberAccess=false
"""Resolve tenant models, prepare request messages and record dispatch diagnostics."""

from __future__ import annotations

import asyncio
from collections.abc import Iterator, Mapping
import contextlib
import contextvars
import copy
from datetime import datetime, timezone
from decimal import Decimal
import itertools
import math
import time
from types import MappingProxyType
from typing import Any, Literal, TypedDict
import uuid

from agentflow_core.budget import provider_dispatch_attempt as dispatch_attempts
from agentflow_core.budget.errors import BudgetEnforcementUnavailable
from agentflow_core.budget.provider_dispatch_attempt import ProviderDispatchAttempt
from agentflow_core.context.child_notice import render_child_notice_message
from agentflow_core.context.message_roles import (
    ACTIVE_TURN_RUNTIME_CONTEXT_KEY,
    INJECTED_CONTINUATION_KEY,
    PENDING_ARTIFACT_CORRECTION_KEY,
    USER_TURN_STARTED_AT_KEY,
    MessageRole,
)
from agentflow_core.context.tool_context import get_auth_principal, get_tenant_id
from agentflow_core.database.connection import require_matching_tenant_identity
from agentflow_core.execution_contract import CACHED_TOOL_RESULT_KEY
from agentflow_core.llm import counter_redis
from agentflow_core.llm._prompt_cache import emitted_cache_write_ttl
from agentflow_core.llm.billing import (
    provider_charge_plan as charge_plans,
    usage_recording,
)
from agentflow_core.llm.billing.bedrock_billing_dimensions import (
    BedrockBillingDimensionError,
    bedrock_billing_dimensions,
)
from agentflow_core.llm.billing.errors import (
    LLMUsageAccountingError,
    ProviderChargeUnknownError,
)
from agentflow_core.llm.billing.provider_charge_plan import ProviderChargePlan
from agentflow_core.llm.billing.provider_receipts import (
    ProviderCostReceipt,
    provider_for_model,
)
from agentflow_core.llm.billing.provider_usage_recording import record_raw_chat_completion_usage
from agentflow_core.llm.llm_clock import llm_clock
from agentflow_core.llm.message_content import prepare_message_content
from agentflow_core.llm.model_registry import (
    ModelSpec,
    get_model_provider,
    get_model_spec,
    temperature_range_error,
)
from agentflow_core.llm.provider_request_ledger import ProviderRequestLedger
from agentflow_core.llm.providers.gemini import (
    decode_gemini_history_ids,
    tool_calls_without_thought_signatures,
)
from agentflow_core.llm.reasoning import (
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
from agentflow_core.llm.tenant_llm_types import ResolvedLiteLLMCredentials
from agentflow_core.llm.tenant_resolution import (
    ResolvedTenantModel,
    resolve_tenant_litellm_credentials,
    resolve_tenant_model,
)
from agentflow_core.llm.utils import extract_provider
from agentflow_core.model_requests.message_metadata import (
    MESSAGE_PROVENANCE_KEYS,
    NATIVE_COMPACTION_KEY,
    REASONING_PROVENANCE_KEY,
)
from agentflow_core.model_requests.provider_request import provider_reasoning_effort
from agentflow_core.observability import llmobs, metrics
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.provider_catalog.provider_ids import BEDROCK_PROVIDER_ID, OPENROUTER_PROVIDER_ID
from agentflow_core.security.redaction import redact_text
from agentflow_core.utils.async_tasks import await_cancellation_safe
from agentflow_core.utils.lru_cache import LruCache
from agentflow_core.utils.rate_limit import increment_window_counter

logger = get_logger()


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
    prompt = llmobs.build_prompt_metadata(
        messages=normalized_messages,
        model=target_model,
        stream=stream,
        tool_choice=tool_choice,
        tool_count=len(tools or []),
        reasoning_effort=reasoning_effort,
        reasoning_summary=reasoning_summary,
        operation=prompt_operation,
    )
    input_data = llmobs.build_input_data(normalized_messages)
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
# Same shape as ``_OPEN_PHASE_CALL_IDS`` in ``framework/execution/trace_phases.py``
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
        "started_at": (started_at or llm_clock().utcnow()).isoformat(),
        "input": dict(input_data or {}),
        # Persisted, unlike the ``_``-prefixed keys, because the consumer that
        # turns spans into phases needs them to rebuild the tree.
        "span_id": span_id,
        "parent_span_id": (
            (open_span_ids[-1] if open_span_ids else None) if parent_span_id is _PARENT_SPAN_UNSET else parent_span_id
        ),
        "_started_perf": llm_clock().perf_counter() if started_perf is None else started_perf,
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
    completed_at = llm_clock().utcnow()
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
    duration_seconds = llm_clock().perf_counter() - started_perf if isinstance(started_perf, float) else 0.0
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
    opened_at = llm_clock().perf_counter()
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


# --- Per-tenant rate limits (counters live in framework.llm.counter_redis) ---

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
    reasoning_effort = provider_reasoning_effort(params)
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
    return await charge_plans.capture_provider_charge_plan(
        model=model,
        operation="chat_completion",
        credentials=credentials,
        tenant_id=tenant_id,
        effective_at=datetime.now(timezone.utc),
        request_dimensions=_provider_request_rate_dimensions(model=model, params=params, service_tier=service_tier),
        requested_cache_write_ttl=emitted_cache_write_ttl(params[input_field], params.get("tools")),
        native_compaction=native_compaction,
    )


def _llmobs_payloads_enabled() -> bool:
    return llmobs.llmobs_active() or getattr(llmobs.annotation_context, "__module__", "") != llmobs.__name__


def _require_budget_redis() -> Any:
    redis_client = counter_redis.get_llm_counter_redis()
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
        unknown = dispatch_attempts.record_provider_dispatch_unknown(attempt, reason=type(error).__name__)
        await await_cancellation_safe(unknown)
    except Exception as record_error:  # noqa: BLE001 - the accounting failure itself must still surface.
        # Recovery parks a still-dispatchable attempt as unknown after its window.
        logger.error(
            "Could not record the unknown provider charge",
            event="llm.cost_computation.unknown_charge_record_failed",
            data={"model": error.model_name, "error_type": type(record_error).__name__},
            exc_info=True,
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
    except Exception:  # noqa: BLE001 - retry-after refinement must not break rollback
        logger.warning("Redis LLM rate-limit TTL lookup failed", event="llm.rate_limit.ttl_failed", exc_info=True)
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

    metrics.safe_increment("llm.temperature_dropped", tags=[f"provider:{_provider_tag_for_model(model_name)}"])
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


_LOGGED_UNSUPPORTED_PARAMS: LruCache[tuple[str, str, str], bool] = LruCache(max_weight=1024)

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
    if _LOGGED_UNSUPPORTED_PARAMS.add(key, True):
        logger.warning(
            f"Sampling parameter '{param_name}' is not supported by the AgentFlow capability contract for "
            f"model '{model_name}'; omitting it before provider dispatch.",
            event="llm.param_dropped",
            data={"model": model_name, "provider": provider, "param": param_name, "reason": "model_capability"},
        )

    metrics.safe_increment("llm.param_dropped", tags=[f"param:{param_name}", f"provider:{provider}"])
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


def _request_ledger(**fields: Any) -> ProviderRequestLedger:
    """Bind this module's recorders and clock, so a request's accounting goes through the names callers patch."""
    return ProviderRequestLedger(
        **fields,
        record_failure=usage_recording.record_provider_attempt_failure,
        record_usage=record_raw_chat_completion_usage,
        clock=llm_clock().perf_counter,
    )
