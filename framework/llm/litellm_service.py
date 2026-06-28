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
from collections import OrderedDict
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
import contextlib
import contextvars
import copy
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import inspect
import json
import math
import os
import re
import time
from types import SimpleNamespace
from typing import Any, TypedDict, cast
from urllib.parse import urlparse
import uuid
import warnings

import litellm
from litellm.litellm_core_utils.prompt_templates.factory import THOUGHT_SIGNATURE_SEPARATOR
from litellm.llms.anthropic.chat.transformation import AnthropicConfig
import sqlalchemy as sa

from config.settings import (
    DEFAULT_CHAT_REASONING_EFFORT,
    DEFAULT_ENABLE_SEMANTIC_CACHE,
    DEFAULT_LLM_CONCURRENCY_LIMIT,
    LLM_BUDGET_PER_USER,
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
)
from framework.billing.pricing import CostBreakdown, compute_cost, get_pricing_version
from framework.cancellation import OperationCancelled
from framework.context.tool_context import (
    get_agent_id,
    get_agent_name,
    get_tenant_id,
    get_user_id,
)
from framework.llm.http_client import install_shared_http_client
from framework.llm.model_registry import (
    get_canonical_model_id,
    get_model_context_window,
    get_model_provider,
    get_model_spec,
    map_reasoning_effort_for_model,
    map_text_verbosity_for_model,
    normalize_temperature_for_model,
    supports_json_schema_response_format,
)
from framework.llm.provider_ids import OPENROUTER_PROVIDER_ID
from framework.llm.response_formats import to_responses_text_format
from framework.llm.retry_manager import RetryManager
from framework.llm.service_tier import service_tier_for_model
from framework.llm.usage_helpers import embedding_input_pricing, usage_details, usage_field, usage_int
from framework.llm.utils import RESPONSE_CHAINING_PROVIDERS, extract_provider
from framework.logging.enhanced_logger import get_logger
from framework.models.core_models import RetryStrategy
from framework.models.enums import INJECTED_CONTINUATION_KEY, SYSTEM_CACHE_BREAKPOINT_OFFSET_KEY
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
from framework.observability.usage_context import request_principal_type, request_user_id
from framework.security.redaction import redact_text
from framework.services.bedrock_llm import BEDROCK_PROVIDER_ID
from framework.services.outbox_handlers import HANDLER_RECORD_LLM_USAGE
from framework.services.outbox_service import enqueue_outbox
from framework.services.tenant_llm_service import (
    ResolvedTenantModel,
    resolve_tenant_api_key as resolve_tenant_api_key,  # noqa: F401 - compatibility patch target for existing tests
    resolve_tenant_litellm_credentials,
    resolve_tenant_model,
)
from framework.utils.async_tasks import fire_and_forget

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
    - ``_usage`` (output): provider-reported token usage forwarded from
      ``response.completed``; underscore-prefixed so it is treated as an
      internal channel between ``create_response`` and the streaming-metrics
      wrapper (``_wrap_stream_with_metrics``) rather than a public field.
    - ``_trace_diagnostics`` (output): internal latency breakdown consumed by
      the agent trace phase emitter. Contains only timings and non-secret
      request shape fields.
    """

    previous_response_id: str
    response_id: str
    service_tier: str
    reasoning_summary: str
    reasoning_items: dict[str, Any]
    _usage: dict[str, int]
    _trace_diagnostics: dict[str, Any]


_TRACE_DIAGNOSTICS_KEY = "_trace_diagnostics"
_OPEN_MODEL_STREAM_DIAGNOSTIC = "open_model_stream"
_STREAM_MODEL_RESPONSE_DIAGNOSTIC = "stream_model_response"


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


def _start_diagnostic_span(
    response_metadata: dict[str, Any] | None,
    section: str,
    name: str,
    label: str,
    *,
    input_data: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    section_payload = _diagnostics_section(response_metadata, section)
    if section_payload is None:
        return None
    return {
        "name": name,
        "label": label,
        "started_at": datetime.now(timezone.utc).isoformat(),
        "input": dict(input_data or {}),
        "_started_perf": time.perf_counter(),
        "_section_payload": section_payload,
    }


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
    started_perf = span.pop("_started_perf", None)
    section_payload = span.pop("_section_payload", None)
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
    if not isinstance(section_payload, dict):
        return
    spans = section_payload.get("spans")
    if not isinstance(spans, list):
        spans = []
        section_payload["spans"] = spans
    spans.append(span)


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


class LLMProtocolError(RuntimeError):
    """Raised when provider data violates AgentFlow's LLM response channel contract."""


def _redact_provider_diagnostic(error: BaseException | str) -> str:
    return redact_text(str(error))


def _event_type_value(event: Any) -> str:
    raw_type = getattr(event, "type", "")
    return raw_type.value if hasattr(raw_type, "value") else str(raw_type)


def _object_to_mapping(value: Any) -> dict[str, Any]:
    if isinstance(value, dict):
        return dict(value)
    if hasattr(value, "model_dump"):
        dumped = value.model_dump()
        return dict(dumped) if isinstance(dumped, dict) else {}
    if hasattr(value, "__dict__"):
        return dict(value.__dict__)
    return {}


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


def _assert_public_text_delta(
    text: str,
    *,
    enabled_tool_names: set[str],
    model: str,
    operation: str,
    event: Any | None = None,
) -> None:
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
    """Validate streamed public text before releasing text that could form leaked tool protocol."""

    def __init__(self, *, enabled_tool_names: set[str], model: str, operation: str) -> None:
        self._enabled_tool_names = enabled_tool_names
        self._model = model
        self._operation = operation
        self._pending = ""

    def push(self, text: str, *, event: Any | None = None) -> str:
        if not self._enabled_tool_names:
            return text
        candidate = f"{self._pending}{text}"
        _assert_public_text_delta(
            candidate,
            enabled_tool_names=self._enabled_tool_names,
            model=self._model,
            operation=self._operation,
            event=event,
        )
        hold_start = _public_text_protocol_hold_start(candidate, self._enabled_tool_names)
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
        return released


def _thinking_tag_partial_suffix_length(text: str, tag: str) -> int:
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
class _StreamUsageTokens:
    input_tokens: int
    output_tokens: int
    cache_read_tokens: int
    cache_creation_tokens: int
    reasoning_tokens: int


@dataclass(frozen=True)
class _StreamAccountingResult:
    input_tokens: int
    output_tokens: int
    reasoning_tokens: int
    total_cost: float | None
    input_cost: float | None
    output_cost: float | None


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
                    keep = _thinking_tag_partial_suffix_length(candidate[cursor:], self._CLOSE_TAG)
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
                keep = _thinking_tag_partial_suffix_length(candidate[cursor:], self._OPEN_TAG)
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
    """Async iterator that can clean up an inner provider stream before first iteration."""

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
            await _close_async_resource(self._stream)
        finally:
            try:
                if not self._started and self._on_unstarted_close is not None:
                    try:
                        maybe_awaitable = self._on_unstarted_close()
                        if inspect.isawaitable(maybe_awaitable):
                            await maybe_awaitable
                    except Exception as exc:  # noqa: BLE001 - cleanup must continue.
                        logger.error(
                            f"Failed to run unstarted LLM stream cleanup callback: {exc}",
                            exc_info=True,
                            event="llm.stream_unstarted_close.failed",
                        )
            finally:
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


def _litellm_token_counter(*, model: str, messages: list[dict] | None = None, text: str | None = None) -> int:
    fn = getattr(_litellm_any, "token_counter", None)
    if not callable(fn):
        return 0
    if messages is not None:
        return int(cast(Any, fn(model=model, messages=messages)))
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


def _anthropic_model_family(model: str) -> str:
    """Coarsen an Anthropic model identifier to a bounded-cardinality family.

    DataDog custom metric tag cardinality is billed per unique value. The
    full Anthropic model string embeds a date suffix
    (``claude-sonnet-4-5-20250929``), which rolls over on every model
    release and fragments the dashboard. Bucket to ``haiku`` / ``sonnet``
    / ``opus`` so hit-rate stays comparable across model upgrades, with
    ``other`` as a catch-all for unrecognised names.
    """
    lowered = model.lower()
    if "haiku" in lowered:
        return "haiku"
    if "sonnet" in lowered:
        return "sonnet"
    if "opus" in lowered:
        return "opus"
    return "other"


def _emit_anthropic_cache_metric(
    model: str,
    cache_read_tokens: int,
    cache_creation_tokens: int,
) -> None:
    """Emit Anthropic prompt-cache hit/miss/partial metrics for one response.

    Two counters: ``anthropic_prompt_cache{event}`` (one per response)
    and ``anthropic_prompt_cache.tokens{kind}`` (value-bearing token
    totals, emitted only when non-zero). Tag cardinality is bounded —
    no tenant tag, deliberately, to keep DataDog billing in check;
    per-tenant hit-rate lives on LLM span attributes instead. Both
    paths go through never-raise wrappers so a metrics outage can't
    propagate into the LLM request.
    """
    from framework.observability.metrics import MetricsClient, safe_increment

    if cache_read_tokens > 0 and cache_creation_tokens > 0:
        event = "partial"
    elif cache_read_tokens > 0:
        event = "hit"
    else:
        event = "miss"

    family = _anthropic_model_family(model)
    safe_increment(
        "anthropic_prompt_cache",
        tags=[f"event:{event}", f"model:{family}"],
    )

    # safe_increment is value=1; for value-bearing tokens use
    # MetricsClient.increment directly with a suppress() wrapper.
    if cache_read_tokens > 0:
        with contextlib.suppress(Exception):
            MetricsClient.get().increment(
                "anthropic_prompt_cache.tokens",
                value=cache_read_tokens,
                tags=["kind:read_tokens", f"model:{family}"],
            )
    if cache_creation_tokens > 0:
        with contextlib.suppress(Exception):
            MetricsClient.get().increment(
                "anthropic_prompt_cache.tokens",
                value=cache_creation_tokens,
                tags=["kind:creation_tokens", f"model:{family}"],
            )


# --- Per-tenant budget enforcement ---
# Actual spend is read from durable usage state (llm_usage_events plus pending
# record_llm_usage outbox rows). Redis/in-memory state is reservation-only: it
# bounds concurrent in-flight calls without becoming a second spend ledger.

_budget_reservation_balances: dict[str, float] = {}
_rate_limit_counts: dict[str, tuple[int, float]] = {}
_budget_locks: OrderedDict[str, asyncio.Lock] = OrderedDict()
_budget_redis: Any = None
_budget_redis_checked = False

_BUDGET_KEY_TTL = 32 * 86400  # 32 days — covers any monthly window
_BUDGET_LOCK_MAX_KEYS = 4096
_RATE_LIMIT_WINDOW_SECONDS = 60
_RATE_LIMIT_INCREMENT_SCRIPT = """
local count = redis.call("INCR", KEYS[1])
if count == 1 then
  redis.call("EXPIRE", KEYS[1], ARGV[1])
end
return count
"""


def _alert_inmemory_budget_fallback(*, operation: str, reason: str) -> None:
    """Emit a metric every time a budget/RPM check resolves against the
    per-process in-memory map instead of shared Redis.

    The in-memory path is fail-open by design (a Redis outage must not
    take down LLM traffic), but it makes spend caps and RPM limits
    diverge per replica: every process counts only its own requests, so
    the effective ceiling is roughly ``limit x replica_count`` and a
    tenant can overshoot its monthly cap by up to ``per_call_cost x
    concurrent_replicas`` before any single process notices. A log line
    alone is invisible on dashboards; this counter lets ops alert on
    ``reason:redis_error`` (real divergence — Redis was expected but
    failed) separately from ``reason:no_redis`` (single-process
    deployments where in-memory is the intended mode).

    Fire-and-forget: never raises, so it is safe in the hot path and
    cannot itself break the fail-open guarantee.
    """
    from framework.observability.metrics import safe_increment

    safe_increment(
        "llm_budget.inmemory_fallback",
        tags=[f"operation:{operation}", f"reason:{reason}"],
    )


@dataclass(frozen=True)
class _BudgetReservation:
    key: str
    amount: float


_tenant_budget_reservations: contextvars.ContextVar[tuple[_BudgetReservation, ...]] = contextvars.ContextVar(
    "tenant_budget_reservations",
    default=(),
)
_user_budget_reservations: contextvars.ContextVar[tuple[_BudgetReservation, ...]] = contextvars.ContextVar(
    "user_budget_reservations",
    default=(),
)


def _get_budget_redis() -> Any:
    global _budget_redis, _budget_redis_checked
    if _budget_redis_checked:
        return _budget_redis
    _budget_redis_checked = True
    if not REDIS_URL:
        return None
    try:
        import redis.asyncio as aioredis

        _budget_redis = aioredis.from_url(REDIS_URL, decode_responses=True)
        logger.info(f"Budget enforcement: Redis-backed ({REDIS_URL.split('@')[-1]})")
    except Exception as e:  # noqa: BLE001 - Redis is optional, fall back to in-memory
        logger.warning(f"Budget enforcement: Redis unavailable ({e}), using in-memory")
    return _budget_redis


async def close_budget_redis() -> None:
    """Close the Redis client used for budget/rate-limit counters."""
    global _budget_redis, _budget_redis_checked
    redis_client = _budget_redis
    _budget_redis = None
    _budget_redis_checked = False
    if redis_client is not None:
        from framework.utils.redis_pool import close_redis_client

        await close_redis_client(redis_client)


def _budget_no_client_fallback_reason() -> str:
    """Reason tag for in-memory fallback when no Redis client is available."""
    return "redis_error" if REDIS_URL else "no_redis"


def _llmobs_payloads_enabled() -> bool:
    return llmobs_active() or getattr(annotation_context, "__module__", "") != "framework.observability.llmobs"


def _budget_key(tenant_id: str) -> str:
    return f"budget_reservation:{tenant_id}:{datetime.now(timezone.utc).strftime('%Y-%m')}"


def _budget_key_prefix(tenant_id: str) -> str:
    return f"budget_reservation:{tenant_id}:"


def _user_budget_key(tenant_id: str, user_id: str) -> str:
    return f"budget_reservation:user:{tenant_id}:{user_id}:{datetime.now(timezone.utc).strftime('%Y-%m')}"


def _user_budget_key_prefix(tenant_id: str, user_id: str) -> str:
    return f"budget_reservation:user:{tenant_id}:{user_id}:"


def _budget_reservation_amount(cap: float, current: float) -> float:
    if LLM_BUDGET_RESERVATION_USD <= 0 or cap <= current:
        return 0.0
    return max(0.0, min(LLM_BUDGET_RESERVATION_USD, cap - current))


async def _recorded_monthly_usage_spend(tenant_id: str | None, user_id: str | None = None) -> float:
    """Return current-month durable LLM spend plus pending durable usage intents.

    This is the spend source used by budget enforcement. Redis/in-memory budget
    keys are reservation-only and must never be treated as month-to-date cost.
    Pending ``record_llm_usage`` outbox rows are included so an enqueued usage
    event protects the cap even before the outbox worker/inline task lands the
    corresponding ``llm_usage_events`` row.
    """
    if not tenant_id:
        return 0.0

    from framework.database.connection import get_current_tenant, tenant_context

    if get_current_tenant() != tenant_id:
        try:
            async with tenant_context(tenant_id):
                return await _recorded_monthly_usage_spend_in_current_tenant(tenant_id, user_id)
        except Exception as exc:  # noqa: BLE001 - budget enforcement remains fail-open on DB lookup failure
            logger.warning(
                f"Recorded LLM spend lookup failed for tenant {tenant_id}; "
                f"falling back to $0.00 for enforcement: {exc}",
                event="budget.recorded_spend_lookup_failed",
                data={"tenant": tenant_id, "has_user_id": bool(user_id), "error": str(exc)},
            )
            return 0.0

    try:
        return await _recorded_monthly_usage_spend_in_current_tenant(tenant_id, user_id)
    except Exception as exc:  # noqa: BLE001 - budget enforcement remains fail-open on DB lookup failure
        logger.warning(
            f"Recorded LLM spend lookup failed for tenant {tenant_id}; falling back to $0.00 for enforcement: {exc}",
            event="budget.recorded_spend_lookup_failed",
            data={"tenant": tenant_id, "has_user_id": bool(user_id), "error": str(exc)},
        )
        return 0.0


async def _recorded_monthly_usage_spend_in_current_tenant(tenant_id: str, user_id: str | None) -> float:
    from framework.database.connection import get_database

    month = datetime.now(timezone.utc)
    month_since = datetime(month.year, month.month, 1, tzinfo=timezone.utc)
    event_user_filter = "AND user_id = :user_id" if user_id is not None else ""
    outbox_user_filter = "AND outbox.payload ->> 'user_id' = :user_id" if user_id is not None else ""
    sql = sa.text(
        f"""
        SELECT
            COALESCE((
                SELECT SUM(total_cost_usd)
                FROM llm_usage_events
                WHERE tenant_name = :tenant
                  AND created_at >= :month_since
                  {event_user_filter}
            ), 0)
            +
            COALESCE((
                SELECT SUM(CAST(NULLIF(outbox.payload ->> 'total_cost_usd', '') AS DOUBLE PRECISION))
                FROM persistence_outbox outbox
                WHERE outbox.handler = :usage_handler
                  AND COALESCE(
                        CAST(NULLIF(outbox.payload ->> 'created_at', '') AS TIMESTAMPTZ),
                        outbox.created_at
                      ) >= :month_since
                  AND outbox.payload ->> 'tenant_name' = :tenant
                  AND NULLIF(outbox.payload ->> 'usage_event_key', '') IS NOT NULL
                  {outbox_user_filter}
                  AND NOT EXISTS (
                    SELECT 1
                    FROM llm_usage_events landed
                    WHERE landed.tenant_name = :tenant
                      AND landed.usage_event_key = outbox.payload ->> 'usage_event_key'
                  )
            ), 0) AS spend_usd
        """
    )
    params: dict[str, object] = {
        "tenant": tenant_id,
        "month_since": month_since,
        "usage_handler": HANDLER_RECORD_LLM_USAGE,
    }
    if user_id is not None:
        params["user_id"] = user_id

    db = await get_database()
    async with db.async_session_factory() as session:
        return float((await session.execute(sql, params)).scalar_one() or 0.0)


def _budget_lock_month(key: str) -> str | None:
    suffix = key.rsplit(":", 1)[-1]
    if len(suffix) == 7 and suffix[4] == "-" and suffix[:4].isdigit() and suffix[5:].isdigit():
        return suffix
    return None


def _prune_budget_locks(*, protected_key: str | None = None) -> None:
    current_month = datetime.now(timezone.utc).strftime("%Y-%m")
    for key, lock in list(_budget_locks.items()):
        month = _budget_lock_month(key)
        if key != protected_key and month is not None and month < current_month and not lock.locked():
            _budget_locks.pop(key, None)

    attempts = 0
    while len(_budget_locks) > _BUDGET_LOCK_MAX_KEYS and attempts < len(_budget_locks):
        attempts += 1
        key, lock = next(iter(_budget_locks.items()))
        if key == protected_key or lock.locked():
            _budget_locks.move_to_end(key)
            continue
        _budget_locks.pop(key, None)


def _budget_lock(key: str) -> asyncio.Lock:
    _prune_budget_locks()
    lock = _budget_locks.get(key)
    if lock is None:
        lock = asyncio.Lock()
        _budget_locks[key] = lock
        _prune_budget_locks(protected_key=key)
    else:
        _budget_locks.move_to_end(key)
    return lock


async def _reserve_budget_amount(key: str, *, cap: float, recorded_spend: float) -> tuple[bool, float, float]:
    """Atomically reserve the remaining preflight allowance for one request.

    Returns ``(reserved, current_after_check, reserved_amount)``. The reserved
    amount is intentionally capped to the remaining budget. ``current`` is
    durable recorded spend plus outstanding reservations; the reservation store
    itself never accumulates finalized spend.
    """
    r = _get_budget_redis()
    if r is not None:
        try:
            result = await r.eval(
                """
                local key = KEYS[1]
                local recorded = tonumber(ARGV[1])
                local cap = tonumber(ARGV[2])
                local desired = tonumber(ARGV[3])
                local ttl = tonumber(ARGV[4])
                local reservation_current = tonumber(redis.call('GET', key) or '0')
                local current = recorded + reservation_current
                if current >= cap then
                  return {0, tostring(current), '0'}
                end
                local remaining = cap - current
                local amount = desired
                if amount > remaining then
                  amount = remaining
                end
                if amount < 0 then
                  amount = 0
                end
                if amount > 0 then
                  reservation_current = redis.call('INCRBYFLOAT', key, amount)
                  redis.call('EXPIRE', key, ttl)
                  current = recorded + reservation_current
                end
                return {1, tostring(current), tostring(amount)}
                """,
                1,
                key,
                max(recorded_spend, 0.0),
                cap,
                LLM_BUDGET_RESERVATION_USD,
                _BUDGET_KEY_TTL,
            )
            reserved = bool(int(result[0]))
            return reserved, float(result[1]), float(result[2])
        except Exception as e:  # noqa: BLE001 - Redis is optional, fall back to in-memory
            logger.error(
                f"Redis budget reservation failed for key={key}; refusing in-memory fallback after "
                f"an indeterminate Redis mutation: {e}",
                event="budget.reservation.redis_failed",
                data={"budget_key": key, "error": str(e)},
            )
            raise RuntimeError("Redis budget reservation failed") from e

    _alert_inmemory_budget_fallback(
        operation="reserve_budget",
        reason=_budget_no_client_fallback_reason(),
    )
    async with _budget_lock(key):
        reservation_current = _budget_reservation_balances.get(key, 0.0)
        current = max(recorded_spend, 0.0) + reservation_current
        if current >= cap:
            return False, current, 0.0
        amount = _budget_reservation_amount(cap, current)
        if amount > 0:
            reservation_current += amount
            current += amount
        _budget_reservation_balances[key] = reservation_current
        return True, current, amount


async def _reserve_tenant_and_user_budget_amounts_redis(
    *,
    tenant_key: str,
    tenant_cap: float,
    tenant_recorded_spend: float,
    user_key: str,
    user_cap: float,
    user_recorded_spend: float,
) -> tuple[tuple[bool, float, float], tuple[bool, float, float]] | None:
    r = _get_budget_redis()
    if r is None:
        return None
    try:
        result = await r.eval(
            """
            local tenant_key = KEYS[1]
            local user_key = KEYS[2]
            local tenant_recorded = tonumber(ARGV[1])
            local tenant_cap = tonumber(ARGV[2])
            local user_recorded = tonumber(ARGV[3])
            local user_cap = tonumber(ARGV[4])
            local desired = tonumber(ARGV[5])
            local ttl = tonumber(ARGV[6])

            local tenant_reservation_current = tonumber(redis.call('GET', tenant_key) or '0')
            local user_reservation_current = tonumber(redis.call('GET', user_key) or '0')
            local tenant_current = tenant_recorded + tenant_reservation_current
            local user_current = user_recorded + user_reservation_current
            if tenant_current >= tenant_cap then
              return {0, tostring(tenant_current), '0', 1, tostring(user_current), '0'}
            end
            if user_current >= user_cap then
              return {1, tostring(tenant_current), '0', 0, tostring(user_current), '0'}
            end

            local tenant_amount = desired
            local tenant_remaining = tenant_cap - tenant_current
            if tenant_amount > tenant_remaining then
              tenant_amount = tenant_remaining
            end
            if tenant_amount < 0 then
              tenant_amount = 0
            end

            local user_amount = desired
            local user_remaining = user_cap - user_current
            if user_amount > user_remaining then
              user_amount = user_remaining
            end
            if user_amount < 0 then
              user_amount = 0
            end

            if tenant_amount > 0 then
              tenant_reservation_current = redis.call('INCRBYFLOAT', tenant_key, tenant_amount)
              redis.call('EXPIRE', tenant_key, ttl)
              tenant_current = tenant_recorded + tenant_reservation_current
            end
            if user_amount > 0 then
              user_reservation_current = redis.call('INCRBYFLOAT', user_key, user_amount)
              redis.call('EXPIRE', user_key, ttl)
              user_current = user_recorded + user_reservation_current
            end

            return {
              1, tostring(tenant_current), tostring(tenant_amount),
              1, tostring(user_current), tostring(user_amount)
            }
            """,
            2,
            tenant_key,
            user_key,
            max(tenant_recorded_spend, 0.0),
            tenant_cap,
            max(user_recorded_spend, 0.0),
            user_cap,
            LLM_BUDGET_RESERVATION_USD,
            _BUDGET_KEY_TTL,
        )
        return (
            (bool(int(result[0])), float(result[1]), float(result[2])),
            (bool(int(result[3])), float(result[4]), float(result[5])),
        )
    except Exception as e:  # noqa: BLE001 - Redis is optional, but a failed mutation is indeterminate.
        logger.error(
            f"Redis combined budget reservation failed for tenant key={tenant_key} user key={user_key}; "
            f"refusing in-memory fallback after an indeterminate Redis mutation: {e}",
            event="budget.reservation.combined_redis_failed",
            data={"tenant_budget_key": tenant_key, "user_budget_key": user_key, "error": str(e)},
        )
        raise RuntimeError("Redis budget reservation failed") from e


async def _adjust_budget_counter(key: str, delta: float) -> None:
    if delta == 0:
        return
    r = _get_budget_redis()
    if r is not None:
        try:
            await r.eval(
                """
                local key = KEYS[1]
                local delta = tonumber(ARGV[1])
                local ttl = tonumber(ARGV[2])
                local current = tonumber(redis.call('GET', key) or '0') + delta
                if current < 0 then
                  current = 0
                end
                redis.call('SET', key, current)
                redis.call('EXPIRE', key, ttl)
                return tostring(current)
                """,
                1,
                key,
                delta,
                _BUDGET_KEY_TTL,
            )
            return
        except Exception as e:  # noqa: BLE001 - Redis is optional, fall back to in-memory
            logger.error(
                f"Redis budget adjustment failed for key={key}; refusing in-memory fallback after "
                f"an indeterminate Redis mutation: {e}",
                event="budget.adjustment.redis_failed",
                data={"budget_key": key, "delta": delta, "error": str(e)},
            )
            raise RuntimeError("Redis budget adjustment failed") from e

    _alert_inmemory_budget_fallback(
        operation="adjust_budget",
        reason=_budget_no_client_fallback_reason(),
    )
    async with _budget_lock(key):
        _budget_reservation_balances[key] = max(0.0, _budget_reservation_balances.get(key, 0.0) + delta)


def _push_reservation(
    var: contextvars.ContextVar[tuple[_BudgetReservation, ...]],
    reservation: _BudgetReservation,
) -> None:
    var.set((*var.get(), reservation))


def _pop_reservation(
    var: contextvars.ContextVar[tuple[_BudgetReservation, ...]],
    key: str,
    *,
    fallback_key_prefix: str | None = None,
) -> _BudgetReservation | None:
    reservations = list(var.get())
    for index in range(len(reservations) - 1, -1, -1):
        reservation = reservations[index]
        if reservation.key == key:
            reservations.pop(index)
            var.set(tuple(reservations))
            return reservation
    if fallback_key_prefix is not None:
        for index in range(len(reservations) - 1, -1, -1):
            reservation = reservations[index]
            if reservation.key.startswith(fallback_key_prefix):
                reservations.pop(index)
                var.set(tuple(reservations))
                return reservation
    return None


async def _settle_budget_reservation(
    var: contextvars.ContextVar[tuple[_BudgetReservation, ...]],
    key: str,
    _actual_cost: float,
    *,
    fallback_key_prefix: str | None = None,
) -> bool:
    reservation = _pop_reservation(var, key, fallback_key_prefix=fallback_key_prefix)
    if reservation is None:
        return False
    await _adjust_budget_counter(reservation.key, -reservation.amount)
    return True


async def release_budget_reservation(tenant_id: str | None, user_id: str | None = None) -> None:
    """Release active preflight reservations for failed or zero-cost calls."""
    if not tenant_id:
        return
    await _settle_budget_reservation(
        _tenant_budget_reservations,
        _budget_key(tenant_id),
        0.0,
        fallback_key_prefix=_budget_key_prefix(tenant_id),
    )
    if user_id:
        await _settle_budget_reservation(
            _user_budget_reservations,
            _user_budget_key(tenant_id, user_id),
            0.0,
            fallback_key_prefix=_user_budget_key_prefix(tenant_id, user_id),
        )


async def _release_budget_reservation_for_unstarted_stream(
    tenant_id: str | None,
    user_id: str | None,
    *,
    operation: str,
) -> None:
    try:
        await release_budget_reservation(tenant_id, user_id)
    except Exception as exc:  # noqa: BLE001 - cleanup must continue to close tracing spans
        logger.error(
            f"Failed to release budget reservation while closing unstarted {operation} stream: {exc}",
            event="llm.stream_unstarted_close.budget_release_failed",
            data={"operation": operation, "tenant_id": tenant_id, "has_user_id": bool(user_id)},
        )


@contextlib.contextmanager
def suppress_budget_reservation_settlement():
    """Run child work without inherited budget reservations.

    ``ContextVar`` values are copied into ``asyncio`` child tasks. A parent
    request that reserves once and then fans out provider calls must not let
    every child task settle the same copied reservation.
    """
    tenant_token = _tenant_budget_reservations.set(())
    user_token = _user_budget_reservations.set(())
    try:
        yield
    finally:
        _user_budget_reservations.reset(user_token)
        _tenant_budget_reservations.reset(tenant_token)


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
        current_spend: float,
        limit: float,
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
        current_spend: float,
        limit: float,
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


class ModelPricingMissingError(RuntimeError):
    """Raised when cost-tracked chat traffic targets an unpriced model."""

    def __init__(self, model_name: str) -> None:
        self.model_name = model_name
        super().__init__(f"Model {model_name!r} is missing pricing in the AgentFlow model registry")


class StreamTokenCountingError(RuntimeError):
    """Raised when the tiktoken fallback fails on a completed streaming turn.

    The provider returned no usage object, so manual token counting is the
    only accounting source. Swallowing the failure would record a real
    completion as ``input_tokens=0, cost=0``, so it is surfaced instead.
    """

    def __init__(self, model_name: str) -> None:
        self.model_name = model_name
        super().__init__(f"Fallback token counting failed for model {model_name!r} on a completed streaming turn")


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


async def _effective_budget_cap(tenant_id: str) -> float:
    """Resolve the per-tenant monthly LLM cap, falling back to the env default.

    Single source of truth lives in
    :func:`framework.services.tenant_config_service.get_effective_monthly_budget`
    so admin-dashboard reporting and enforcement can't drift apart.
    Reads go through a short-TTL cache because this runs in the LLM
    hot path.

    Tenant resolution: ``tenant_id`` is what the caller resolved from
    :func:`framework.context.tool_context.get_tenant_id` (the
    ``current_tenant_id`` ContextVar). The ``tenant_config`` DB read
    goes through :func:`framework.database.connection.get_database`,
    which keys on the sibling ``_current_tenant`` ContextVar. Auth
    middleware sets both together; some background workers and ingestion
    flows only set one. When they diverge we temporarily scope the DB
    read to ``tenant_id`` so configured caps are still enforced without
    reading from the wrong tenant database.
    """
    # Import locally to avoid a module-load cycle: tenant_config_service
    # imports from framework.database.connection, which (indirectly, via
    # lifespan startup) imports from framework.llm.litellm_service.
    from config.settings import LLM_BUDGET_PER_TENANT
    from framework.database.connection import get_current_tenant, tenant_context
    from framework.services.tenant_config_service import get_effective_monthly_budget

    db_tenant = get_current_tenant()
    if db_tenant != tenant_id:
        logger.warning(
            f"Tenant ContextVar mismatch resolving budget cap; "
            f"using explicit tenant DB scope. "
            f"tool_context tenant_id={tenant_id!r}, db connection tenant={db_tenant!r}",
            event="budget.cap.context_mismatch",
            data={
                "tool_context_tenant": tenant_id,
                "db_connection_tenant": db_tenant,
            },
        )
        try:
            async with tenant_context(tenant_id):
                return await get_effective_monthly_budget()
        except Exception as e:  # noqa: BLE001 - DB failure must not block LLM calls
            logger.warning(
                f"Budget cap explicit tenant DB lookup failed for tenant {tenant_id}; "
                f"falling back to env default ${LLM_BUDGET_PER_TENANT:.2f}: {e}",
                event="budget.cap.explicit_tenant_fallback",
                data={"tenant": tenant_id, "fallback_cap": LLM_BUDGET_PER_TENANT, "error": str(e)},
            )
            return LLM_BUDGET_PER_TENANT

    # Fail open on DB failure — the cap was a hard-coded constant before
    # PR #379 and could never raise, so an unreachable tenant DB or a
    # rolling deployment that hasn't yet run migration 0030_tenant_config
    # would otherwise 500 every LLM call. Mirror the resilience pattern
    # used by the Redis spend-tracking path: log a warning and fall back
    # to the env default. Admin endpoints intentionally do NOT swallow —
    # they surface the failure so an operator notices.
    try:
        return await get_effective_monthly_budget()
    except Exception as e:  # noqa: BLE001 - DB failure must not block LLM calls
        logger.warning(
            f"Budget cap DB lookup failed for tenant {tenant_id}; "
            f"falling back to env default ${LLM_BUDGET_PER_TENANT:.2f}: {e}",
            event="budget.cap.db_fallback",
            data={"tenant": tenant_id, "fallback_cap": LLM_BUDGET_PER_TENANT, "error": str(e)},
        )
        return LLM_BUDGET_PER_TENANT


async def _effective_user_budget_cap(tenant_id: str, user_id: str) -> float | None:
    from framework.database.connection import get_current_tenant, tenant_context
    from framework.services.user_budget_service import get_effective_user_monthly_budget

    db_tenant = get_current_tenant()
    if db_tenant != tenant_id:
        logger.warning(
            f"Tenant ContextVar mismatch resolving user budget cap; "
            f"using explicit tenant DB scope. "
            f"tool_context tenant_id={tenant_id!r}, db connection tenant={db_tenant!r}",
            event="user_budget.cap.context_mismatch",
            data={
                "tool_context_tenant": tenant_id,
                "db_connection_tenant": db_tenant,
                "user_id": user_id,
            },
        )
        try:
            async with tenant_context(tenant_id):
                return await get_effective_user_monthly_budget(user_id)
        except Exception as e:  # noqa: BLE001 - DB failure must not block LLM calls
            logger.warning(
                f"User budget cap explicit tenant DB lookup failed for tenant {tenant_id} user {user_id}; "
                f"falling back to env default ${LLM_BUDGET_PER_USER:.2f}: {e}",
                event="user_budget.cap.explicit_tenant_fallback",
                data={
                    "tenant": tenant_id,
                    "user_id": user_id,
                    "fallback_cap": LLM_BUDGET_PER_USER,
                    "error": str(e),
                },
            )
            return LLM_BUDGET_PER_USER

    try:
        return await get_effective_user_monthly_budget(user_id)
    except Exception as e:  # noqa: BLE001 - DB failure must not block LLM calls
        logger.warning(
            f"User budget cap DB lookup failed for tenant {tenant_id} user {user_id}; "
            f"falling back to env default ${LLM_BUDGET_PER_USER:.2f}: {e}",
            event="user_budget.cap.db_fallback",
            data={
                "tenant": tenant_id,
                "user_id": user_id,
                "fallback_cap": LLM_BUDGET_PER_USER,
                "error": str(e),
            },
        )
        return LLM_BUDGET_PER_USER


async def get_user_spend(tenant_id: str | None, user_id: str | None) -> float:
    """Return a user's current-month recorded LLM spend in USD."""
    if not tenant_id or not user_id:
        return 0.0
    return await _recorded_monthly_usage_spend(tenant_id, user_id)


async def get_user_spends(tenant_id: str | None, user_ids: list[str]) -> dict[str, float]:
    """Return current-month recorded LLM spend for each requested user."""
    if not tenant_id:
        return {}
    normalized_user_ids = [user_id for user_id in dict.fromkeys(user_ids) if user_id]
    if not normalized_user_ids:
        return {}
    return {user_id: await _recorded_monthly_usage_spend(tenant_id, user_id) for user_id in normalized_user_ids}


async def check_user_budget(tenant_id: str | None, user_id: str | None) -> None:
    if not tenant_id or not user_id:
        return
    cap = await _effective_user_budget_cap(tenant_id, user_id)
    if cap is None:
        return
    key = _user_budget_key(tenant_id, user_id)
    recorded_spend = await _recorded_monthly_usage_spend(tenant_id, user_id)
    reserved, current, amount = await _reserve_budget_amount(key, cap=cap, recorded_spend=recorded_spend)
    if not reserved:
        raise UserBudgetExceeded(
            tenant_id=tenant_id,
            user_id=user_id,
            current_spend=current,
            limit=cap,
        )
    if amount > 0:
        _push_reservation(_user_budget_reservations, _BudgetReservation(key=key, amount=amount))


async def _rollback_budget_reservation_amount(key: str | None, amount: float) -> None:
    if key is not None and amount > 0:
        await _adjust_budget_counter(key, -amount)


async def _reserve_tenant_and_user_budget(tenant_id: str, user_id: str | None) -> None:
    tenant_key = _budget_key(tenant_id)
    tenant_cap_task = asyncio.create_task(_effective_budget_cap(tenant_id))
    tenant_spend_task = asyncio.create_task(_recorded_monthly_usage_spend(tenant_id))
    user_cap_task = asyncio.create_task(_effective_user_budget_cap(tenant_id, user_id)) if user_id is not None else None
    user_spend_task = (
        asyncio.create_task(_recorded_monthly_usage_spend(tenant_id, user_id)) if user_id is not None else None
    )

    if user_cap_task is None:
        tenant_cap, tenant_recorded_spend = await asyncio.gather(tenant_cap_task, tenant_spend_task)
        user_cap: float | None = None
        user_recorded_spend = 0.0
        user_cap_error: BaseException | None = None
    else:
        (
            tenant_cap_result,
            tenant_recorded_spend_result,
            user_cap_result,
            user_recorded_spend_result,
        ) = await asyncio.gather(
            tenant_cap_task,
            tenant_spend_task,
            user_cap_task,
            user_spend_task,
            return_exceptions=True,
        )
        if isinstance(tenant_cap_result, BaseException):
            raise tenant_cap_result
        if isinstance(tenant_recorded_spend_result, BaseException):
            raise tenant_recorded_spend_result
        tenant_cap = tenant_cap_result
        tenant_recorded_spend = tenant_recorded_spend_result
        user_cap = None if isinstance(user_cap_result, BaseException) else user_cap_result
        user_recorded_spend = (
            0.0 if isinstance(user_recorded_spend_result, BaseException) else user_recorded_spend_result
        )
        user_cap_error = user_cap_result if isinstance(user_cap_result, BaseException) else None

    user_key = _user_budget_key(tenant_id, user_id) if user_id is not None and user_cap is not None else None
    if user_key is not None and user_id is not None and user_cap is not None:
        combined_result = await _reserve_tenant_and_user_budget_amounts_redis(
            tenant_key=tenant_key,
            tenant_cap=tenant_cap,
            tenant_recorded_spend=tenant_recorded_spend,
            user_key=user_key,
            user_cap=user_cap,
            user_recorded_spend=user_recorded_spend,
        )
        if combined_result is not None:
            tenant_result, user_result = combined_result
            tenant_reserved, tenant_current, tenant_amount = tenant_result
            user_reserved, user_current, user_amount = user_result
            if not tenant_reserved:
                raise TenantBudgetExceeded(
                    tenant_id=tenant_id,
                    current_spend=tenant_current,
                    limit=tenant_cap,
                )
            if not user_reserved:
                raise UserBudgetExceeded(
                    tenant_id=tenant_id,
                    user_id=user_id,
                    current_spend=user_current,
                    limit=user_cap,
                )
            if tenant_amount > 0:
                _push_reservation(_tenant_budget_reservations, _BudgetReservation(key=tenant_key, amount=tenant_amount))
            if user_amount > 0:
                _push_reservation(_user_budget_reservations, _BudgetReservation(key=user_key, amount=user_amount))
            return

    tenant_result_task = asyncio.create_task(
        _reserve_budget_amount(tenant_key, cap=tenant_cap, recorded_spend=tenant_recorded_spend)
    )
    user_result_task = (
        asyncio.create_task(_reserve_budget_amount(user_key, cap=user_cap, recorded_spend=user_recorded_spend))
        if user_key is not None and user_cap is not None
        else None
    )

    if user_result_task is None:
        tenant_result = await tenant_result_task
        user_result: tuple[bool, float, float] | BaseException | None = None
    else:
        tenant_result, user_result = await asyncio.gather(
            tenant_result_task,
            user_result_task,
            return_exceptions=True,
        )

    user_amount = 0.0
    if isinstance(user_result, tuple):
        _user_reserved, _user_current, user_amount = user_result

    if isinstance(tenant_result, BaseException):
        await _rollback_budget_reservation_amount(user_key, user_amount)
        raise tenant_result

    tenant_reserved, tenant_current, tenant_amount = tenant_result

    if user_cap_error is not None:
        await _rollback_budget_reservation_amount(tenant_key, tenant_amount)
        raise user_cap_error

    if isinstance(user_result, BaseException):
        await _rollback_budget_reservation_amount(tenant_key, tenant_amount)
        raise user_result

    if not tenant_reserved:
        await _rollback_budget_reservation_amount(user_key, user_amount)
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
            await _rollback_budget_reservation_amount(tenant_key, tenant_amount)
            raise UserBudgetExceeded(
                tenant_id=tenant_id,
                user_id=user_id,
                current_spend=user_current,
                limit=user_cap,
            )
        if user_amount > 0:
            _push_reservation(_user_budget_reservations, _BudgetReservation(key=user_key, amount=user_amount))

    if tenant_amount > 0:
        _push_reservation(_tenant_budget_reservations, _BudgetReservation(key=tenant_key, amount=tenant_amount))


def _require_model_pricing(model_name: str, *, service_tier: str | None = None) -> None:
    try:
        compute_cost(model_name=model_name, input_tokens=0, output_tokens=0, service_tier=service_tier)
    except KeyError as exc:
        raise ModelPricingMissingError(model_name) from exc


def _response_model_name(result: Any, requested_model: str) -> str:
    """Return the provider-reported model when present, otherwise the requested model."""
    provider_model = usage_field(result, "model")
    if isinstance(provider_model, str) and provider_model:
        return provider_model
    return requested_model


def _provider_reported_service_tier(result: Any) -> str | None:
    provider_tier = usage_field(result, "service_tier")
    if isinstance(provider_tier, str) and provider_tier:
        return provider_tier
    return None


def _response_service_tier(result: Any, requested_service_tier: str | None) -> str | None:
    """Return the tier to price with: provider-reported tier, then requested tier."""
    provider_tier = _provider_reported_service_tier(result)
    if provider_tier is not None:
        return provider_tier
    return requested_service_tier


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


def _cache_write_ttl_for_pricing(model_name: str, cache_write_tokens: int) -> str | None:
    """Return the Anthropic cache-write TTL that affects billing, if any."""
    if cache_write_tokens <= 0:
        return None
    provider = get_model_provider(model_name, default=None)
    if provider in {"anthropic", "bedrock"}:
        return _effective_anthropic_cache_ttl()
    return None


def _is_openrouter_model(model: str) -> bool:
    canonical_model = get_canonical_model_id(model) or model
    return extract_provider(canonical_model, default=None) == OPENROUTER_PROVIDER_ID


def _hidden_additional_headers(result: Any) -> dict[str, Any]:
    hidden_params = getattr(result, "_hidden_params", None)
    if not isinstance(hidden_params, dict):
        return {}
    headers = hidden_params.get("additional_headers")
    return headers if isinstance(headers, dict) else {}


def _openrouter_reported_cost(result: Any | None = None, usage: Any | None = None) -> float | None:
    """Return OpenRouter's diagnostic cost when usage or response headers expose it.

    Streaming paths can provide final usage without a response object, while
    non-stream paths can expose cost only through LiteLLM's hidden response
    headers. Missing or unparsable values intentionally return ``None``.
    """
    raw_cost = usage_field(usage, "cost") if usage is not None else None
    if raw_cost is None and result is not None:
        raw_cost = _hidden_additional_headers(result).get("llm_provider-x-litellm-response-cost")
    if isinstance(raw_cost, bool) or raw_cost is None:
        return None
    if isinstance(raw_cost, (int, float)):
        return float(raw_cost)
    if isinstance(raw_cost, str):
        try:
            return float(raw_cost)
        except ValueError:
            return None
    return None


def _openrouter_generation_id(result: Any | None = None) -> str | None:
    if result is None:
        return None
    headers = _hidden_additional_headers(result)
    for key in ("x-generation-id", "X-Generation-Id"):
        value = headers.get(key)
        if isinstance(value, str) and value:
            return value
    return None


def _annotate_openrouter_pricing_basis(
    pricing_basis: dict[str, Any],
    *,
    requested_model_name: str,
    observed_model_name: str,
    result: Any | None = None,
    usage: Any | None = None,
) -> dict[str, Any]:
    if not _is_openrouter_model(requested_model_name):
        return pricing_basis
    annotated = dict(pricing_basis)
    annotated["router_provider"] = OPENROUTER_PROVIDER_ID
    annotated["requested_model_name"] = requested_model_name
    if observed_model_name and observed_model_name != requested_model_name:
        annotated["observed_provider_model_name"] = observed_model_name
    reported_cost = _openrouter_reported_cost(result=result, usage=usage)
    if reported_cost is not None:
        annotated["openrouter_reported_cost_usd"] = reported_cost
        annotated["openrouter_reported_cost_is_diagnostic"] = True
    generation_id = _openrouter_generation_id(result=result)
    if generation_id is not None:
        annotated["openrouter_generation_id"] = generation_id
    return annotated


# Private helper shared by stream and non-stream accounting; the old stream-only
# name was intentionally retired when non-stream provider drift started using it.
def _cost_breakdown_with_requested_floor(
    *,
    model_name: str,
    requested_model_name: str,
    input_tokens: int,
    output_tokens: int,
    cached_tokens: int,
    cache_write_tokens: int,
    service_tier: str | None,
    cache_write_ttl: str | None = None,
) -> tuple[CostBreakdown | None, bool]:
    """Compute cost, falling back to requested-model pricing after provider drift.

    Provider responses can report variant IDs that the registry does not know
    even though AgentFlow routed to a priced requested model. In that case,
    charge the requested/resolved model's rate as a floor and emit a
    cost-accounting failure counter for the drift.
    """
    if _is_openrouter_model(requested_model_name):
        try:
            breakdown = compute_cost(
                model_name=requested_model_name,
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                cached_tokens=cached_tokens,
                cache_write_tokens=cache_write_tokens,
                service_tier=service_tier,
            )
        except KeyError:
            logger.error(
                f"Pricing missing for requested OpenRouter model '{requested_model_name}' during cost computation",
                event="llm.cost_computation.pricing_missing",
                data={"model": requested_model_name, "observed_model": model_name},
            )
            raise ModelPricingMissingError(requested_model_name) from None
        breakdown["pricing_basis"] = _annotate_openrouter_pricing_basis(
            breakdown["pricing_basis"],
            requested_model_name=requested_model_name,
            observed_model_name=model_name,
        )
        return breakdown, False

    try:
        return (
            compute_cost(
                model_name=model_name,
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                cached_tokens=cached_tokens,
                cache_write_tokens=cache_write_tokens,
                service_tier=service_tier,
                cache_write_ttl=cache_write_ttl,
            ),
            False,
        )
    except KeyError:
        if requested_model_name and requested_model_name != model_name:
            try:
                fallback = compute_cost(
                    model_name=requested_model_name,
                    input_tokens=input_tokens,
                    output_tokens=output_tokens,
                    cached_tokens=cached_tokens,
                    cache_write_tokens=cache_write_tokens,
                    service_tier=service_tier,
                    cache_write_ttl=cache_write_ttl,
                )
            except KeyError:
                logger.error(
                    f"Pricing missing for provider model '{model_name}' and requested fallback "
                    f"'{requested_model_name}' during cost computation",
                    event="llm.cost_computation.pricing_missing",
                    data={
                        "model": model_name,
                        "requested_model": requested_model_name,
                    },
                )
                raise ModelPricingMissingError(model_name) from None
            fallback["pricing_basis"] = {
                **fallback["pricing_basis"],
                "cost_accounting_fallback": "requested_model_floor",
                "unpriced_provider_model_name": model_name,
                "requested_model_name": requested_model_name,
            }
            return fallback, True
        logger.error(
            f"Pricing missing for model '{model_name}' and no distinct requested-model fallback is available",
            event="llm.cost_computation.pricing_missing",
            data={"model": model_name},
        )
        raise ModelPricingMissingError(model_name) from None


async def _increment_rate_limit_counter(key: str, *, now: float | None = None) -> tuple[int, int]:
    current_time = time.time() if now is None else now
    retry_after = max(1, _RATE_LIMIT_WINDOW_SECONDS - int(current_time % _RATE_LIMIT_WINDOW_SECONDS))
    r = _get_budget_redis()
    reason = _budget_no_client_fallback_reason()
    if r is not None:
        # The increment and the TTL refresh are tracked separately. If
        # `incr` succeeds, the counter is committed in Redis — falling
        # through to the in-memory path on a later `expire`/`ttl` failure
        # would double-count this request (once in Redis, once locally),
        # and `_decrement_rate_limit_counter` only rolls back Redis so
        # the in-memory leak would persist until the window expired.
        try:
            if hasattr(r, "eval"):
                count = int(await r.eval(_RATE_LIMIT_INCREMENT_SCRIPT, 1, key, _RATE_LIMIT_WINDOW_SECONDS + 5))
            else:
                count = int(await r.incr(key))
                if count == 1:
                    try:
                        await r.expire(key, _RATE_LIMIT_WINDOW_SECONDS + 5)
                    except Exception as ttl_error:  # noqa: BLE001 - Redis counter already committed
                        logger.warning(f"Redis LLM rate-limit TTL refresh failed: {ttl_error}")
        except Exception as e:  # noqa: BLE001 - Redis is optional, fall back to in-memory
            logger.warning(f"Redis LLM rate-limit incr failed, using in-memory fallback: {e}")
            reason = "redis_error"
        else:
            return count, retry_after

    _alert_inmemory_budget_fallback(operation="rate_limit_incr", reason=reason)
    for stale_key, (_, expires_at) in list(_rate_limit_counts.items()):
        if expires_at <= current_time:
            _rate_limit_counts.pop(stale_key, None)

    window_start = current_time - (current_time % _RATE_LIMIT_WINDOW_SECONDS)
    expires_at = window_start + _RATE_LIMIT_WINDOW_SECONDS
    count, _ = _rate_limit_counts.get(key, (0, expires_at))
    count += 1
    _rate_limit_counts[key] = (count, expires_at)
    return count, max(1, int(expires_at - current_time))


async def _rate_limit_retry_after_from_redis(key: str, fallback: int) -> int:
    r = _get_budget_redis()
    if r is None:
        return fallback
    try:
        ttl = int(await r.ttl(key))
    except Exception as e:  # noqa: BLE001 - retry-after refinement must not break rollback
        logger.warning(f"Redis LLM rate-limit ttl lookup failed for over-limit key: {e}")
        return fallback
    if ttl > 0:
        return max(1, ttl)
    return fallback


async def _decrement_rate_limit_counter(key: str, *, now: float | None = None) -> None:
    current_time = time.time() if now is None else now
    r = _get_budget_redis()
    reason = _budget_no_client_fallback_reason()
    if r is not None:
        try:
            count = int(await r.decr(key))
            if count <= 0:
                await r.delete(key)
            return
        except Exception as e:  # noqa: BLE001 - Redis is optional, fall back to in-memory
            logger.warning(f"Redis LLM rate-limit rollback failed, using in-memory fallback: {e}")
            reason = "redis_error"

    _alert_inmemory_budget_fallback(operation="rate_limit_decr", reason=reason)
    value = _rate_limit_counts.get(key)
    if value is None:
        return
    count, expires_at = value
    if expires_at <= current_time or count <= 1:
        _rate_limit_counts.pop(key, None)
        return
    _rate_limit_counts[key] = (count - 1, expires_at)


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


async def check_llm_rate_limit(tenant_id: str | None, context: Any | None = None) -> None:
    """Enforce configured shared request-per-minute limits before provider calls."""
    if not tenant_id:
        return

    user_id = _resolve_usage_user_id(context)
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
    except LLMRateLimitExceeded:
        for key in reversed(reserved_keys):
            await _decrement_rate_limit_counter(key)
        raise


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
    input_cost_usd: float = 0.0,
    output_cost_usd: float = 0.0,
    cached_cost_usd: float = 0.0,
    cache_write_cost_usd: float = 0.0,
    total_cost_usd: float = 0.0,
    pricing_version: str | None = None,
    pricing_basis: dict[str, Any] | None = None,
    usage_event_key: str | None = None,
    duration_ms: int | None = None,
    success: bool,
    error_type: str | None = None,
    metadata: dict[str, Any] | None = None,
) -> bool:
    if not tenant_id:
        return False
    for field_name, value in (
        ("input_tokens", input_tokens),
        ("output_tokens", output_tokens),
        ("cached_tokens", cached_tokens),
        ("cache_write_tokens", cache_write_tokens),
        ("reasoning_tokens", reasoning_tokens),
    ):
        if type(value) is not int or value < 0:
            raise ValueError(f"LLM usage {field_name} must be a non-negative int")
    for field_name, value in (
        ("input_cost_usd", input_cost_usd),
        ("output_cost_usd", output_cost_usd),
        ("cached_cost_usd", cached_cost_usd),
        ("cache_write_cost_usd", cache_write_cost_usd),
        ("total_cost_usd", total_cost_usd),
    ):
        if isinstance(value, bool) or not isinstance(value, (int, float)) or value < 0:
            raise ValueError(f"LLM usage {field_name} must be a non-negative number")
    if pricing_basis is not None and not isinstance(pricing_basis, dict):
        raise ValueError("LLM usage pricing_basis must be a dict when provided")
    if metadata is not None and not isinstance(metadata, dict):
        raise ValueError("LLM usage metadata must be a dict when provided")
    if not isinstance(success, bool):
        raise ValueError("LLM usage success must be a bool")
    if total_cost_usd <= 0:
        await release_budget_reservation(tenant_id, resolve_usage_user_id(context))
    if pricing_version is None:
        # No precomputed cost breakdown (failure paths, zero-token calls):
        # stamp the rate snapshot in effect when the row is written.
        pricing_version = get_pricing_version()
    canonical_model = get_canonical_model_id(model) or model
    payload = {
        "usage_event_key": usage_event_key or f"llm_usage_{uuid.uuid4().hex}",
        "created_at": datetime.now(timezone.utc).isoformat(),
        "tenant_name": tenant_id,
        "user_id": resolve_usage_user_id(context),
        "principal_type": request_principal_type.get(),
        "agent_id": _resolve_usage_agent_id(context),
        "agent_name": _resolve_usage_agent_name(context),
        "conversation_id": getattr(context, "conversation_id", None),
        "call_id": getattr(context, "call_id", None),
        "provider": get_model_provider(canonical_model),
        "model_name": canonical_model,
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "cached_tokens": cached_tokens,
        "cache_write_tokens": cache_write_tokens,
        "reasoning_tokens": reasoning_tokens,
        "input_cost_usd": input_cost_usd,
        "output_cost_usd": output_cost_usd,
        "cached_cost_usd": cached_cost_usd,
        "cache_write_cost_usd": cache_write_cost_usd,
        "total_cost_usd": total_cost_usd,
        "pricing_version": pricing_version,
        "pricing_basis": pricing_basis if pricing_basis is not None else {},
        "duration_ms": duration_ms,
        "success": success,
        "error_type": error_type,
        "metadata": metadata if metadata is not None else {},
    }
    return await _enqueue_llm_usage_event_payload(tenant_id=tenant_id, model=model, payload=payload)


async def _enqueue_llm_usage_event_payload(*, tenant_id: str, model: str, payload: dict[str, Any]) -> bool:
    try:
        from framework.database.connection import tenant_context

        async with tenant_context(tenant_id):
            await enqueue_outbox(HANDLER_RECORD_LLM_USAGE, payload)
        return True
    except Exception as exc:  # noqa: BLE001 - usage telemetry must not break LLM calls
        logger.warning(
            f"Failed to enqueue LLM usage event for tenant={tenant_id} model={model}: {exc}",
            event="llm_usage.enqueue_failed",
            data={"tenant": tenant_id, "model": model, "error": str(exc)},
        )
        if float(payload["total_cost_usd"]) > 0:
            try:
                await release_budget_reservation(tenant_id, payload.get("user_id"))
            except Exception as release_exc:  # noqa: BLE001 - preserve the provider response
                logger.error(
                    f"Failed to release LLM budget reservation after usage enqueue failure: {release_exc}",
                    exc_info=True,
                    event="llm_usage.enqueue_failed.budget_release_failed",
                    data={"tenant": tenant_id, "model": model, "has_user_id": bool(payload.get("user_id"))},
                )
        return False


async def check_and_reserve_tenant_capacity(tenant_id: str | None, context: Any | None = None) -> None:
    # Budget preflight reads durable month-to-date spend (usage rows plus
    # pending usage outbox rows), then reserves allowance for one in-flight
    # request before touching the provider. Completion releases the reservation;
    # it does not write a second month-to-date spend counter.
    #
    # Budget checks run BEFORE the rate-limit reservation
    # (counter-mutating), so a budget-exceeded request never consumes the
    # shared RPM allocation that other in-budget users depend on.
    #
    # Concurrency overshoot bound. Outstanding reservations are shared in
    # Redis when available; without Redis, reservations are per-process and
    # concurrent replicas can overshoot by their in-flight reservation windows.
    # That divergence is surfaced as ``llm_budget.inmemory_fallback`` so ops can
    # alert on ``reason:redis_error``.
    if not tenant_id:
        return
    user_id = _resolve_usage_user_id(context)
    await _reserve_tenant_and_user_budget(tenant_id, user_id)
    try:
        await check_llm_rate_limit(tenant_id, context=context)
    except (asyncio.CancelledError, Exception):
        await release_budget_reservation(tenant_id, user_id)
        raise


async def _resolve_litellm_credentials_with_governance(
    tenant_id: str | None,
    *,
    context: Any | None,
    target_model: str,
) -> Any:
    credential_task = asyncio.create_task(resolve_tenant_litellm_credentials(tenant_id, target_model))
    try:
        await check_and_reserve_tenant_capacity(tenant_id, context=context)
    except (asyncio.CancelledError, Exception):
        if not credential_task.done():
            credential_task.cancel()
        await asyncio.gather(credential_task, return_exceptions=True)
        raise

    try:
        return await credential_task
    except (asyncio.CancelledError, Exception):
        await release_budget_reservation(tenant_id, _resolve_usage_user_id(context))
        raise


async def record_tenant_spend(tenant_id: str | None, cost: float) -> None:
    """Release the tenant budget reservation for a completed usage event.

    ``cost`` is accepted for compatibility with existing call sites, but actual
    month-to-date spend is read from ``llm_usage_events`` and pending usage
    outbox rows. This function must not increment Redis/in-memory spend.
    """
    if not tenant_id:
        return
    key = _budget_key(tenant_id)
    await _settle_budget_reservation(
        _tenant_budget_reservations,
        key,
        max(cost, 0.0),
        fallback_key_prefix=_budget_key_prefix(tenant_id),
    )


async def record_user_spend(tenant_id: str | None, user_id: str | None, cost: float) -> None:
    """Release the user budget reservation for a completed usage event."""
    if not tenant_id or not user_id:
        return
    key = _user_budget_key(tenant_id, user_id)
    await _settle_budget_reservation(
        _user_budget_reservations,
        key,
        max(cost, 0.0),
        fallback_key_prefix=_user_budget_key_prefix(tenant_id, user_id),
    )


async def record_spend_after_usage(
    *,
    tenant_id: str | None,
    user_id: str | None,
    cost: float | None,
    model: str,
    operation: str,
) -> None:
    """Release budget reservations after durable usage is enqueued."""
    if cost is None:
        return
    try:
        # Keep these sequential: both legacy-named helpers mutate ContextVar-backed
        # reservations that must be popped from the caller's context, not from
        # child task copies created by asyncio.gather/create_task.
        await record_tenant_spend(tenant_id, cost)
        await record_user_spend(tenant_id, user_id, cost)
    except Exception as exc:  # noqa: BLE001 - usage enqueue already started; preserve the provider response.
        logger.error(
            f"Failed to release LLM budget reservations for model '{model}' after usage event enqueue; "
            f"preserving successful provider response: {exc}",
            exc_info=True,
            event="llm.budget_reservation_release.failed",
            data={
                "tenant_id": tenant_id,
                "user_id": user_id,
                "operation": operation,
                "cost": cost,
                "usage_event_enqueue_started": True,
            },
        )
        _emit_llm_histograms_async(
            model=model,
            histograms={},
            counters={"llm.budget_reservation_release.failed": 1},
        )


async def record_raw_chat_completion_usage(
    *,
    tenant_id: str | None,
    context: Any | None,
    model: str,
    response: Any,
    duration_ms: int,
) -> None:
    """Record a usage event for a non-streaming chat completion obtained from a
    raw ``litellm.acompletion`` call that bypasses ``create_chat_completion``.

    Reuses the same token/cost extraction as the service's non-streaming
    recording path (``_extract_cache_tokens`` / ``_extract_reasoning_tokens`` /
    ``_cost_breakdown_with_requested_floor``) so probe calls bill identically to
    served traffic. ``context`` carries attribution (e.g. the ``System`` bucket
    for admin connectivity tests)."""
    # Keep this token/cost/record/spend sequence in sync with the service's
    # non-streaming recording path (``create_chat_completion``, search for
    # "Extract token/cost metrics"). It is intentionally NOT extracted into a
    # shared helper: the service copy interleaves these steps with
    # ``_record_context_metrics``, LLMObs span annotation, ``effective_service_tier``
    # and ``enable_cost_tracking`` gating that this probe path has no use for.
    usage = getattr(response, "usage", None)
    input_tokens = usage_int(usage, "prompt_tokens", "input_tokens")
    output_tokens = usage_int(usage, "completion_tokens", "output_tokens")
    cache_read_tokens, cache_creation_tokens = _extract_cache_tokens(usage)
    reasoning_tokens = _extract_reasoning_tokens(usage)
    total_tokens = input_tokens + output_tokens

    usage_input_cost = 0.0
    output_cost = 0.0
    cached_cost = 0.0
    cache_write_cost = 0.0
    total_cost = 0.0
    pricing_version = get_pricing_version()
    pricing_basis: dict[str, Any] = {}
    if total_tokens > 0:
        non_cached_input = max(0, input_tokens - cache_read_tokens - cache_creation_tokens)
        cost_model = _response_model_name(response, model)
        breakdown, _ = _cost_breakdown_with_requested_floor(
            model_name=cost_model,
            requested_model_name=model,
            input_tokens=non_cached_input,
            output_tokens=output_tokens,
            cached_tokens=cache_read_tokens,
            cache_write_tokens=cache_creation_tokens,
            service_tier=None,
            cache_write_ttl=_cache_write_ttl_for_pricing(cost_model, cache_creation_tokens),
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

    usage_recorded = await record_llm_usage_event(
        tenant_id=tenant_id,
        context=context,
        model=model,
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
        duration_ms=duration_ms,
        success=True,
        metadata={"operation": "chat_completion", "stream": False},
    )
    if usage_recorded:
        await record_spend_after_usage(
            tenant_id=tenant_id,
            user_id=_resolve_usage_user_id(context),
            cost=total_cost,
            model=model,
            operation="chat_completion",
        )


async def record_raw_embedding_usage(
    *,
    tenant_id: str | None,
    context: Any | None,
    model: str,
    response: Any,
    duration_ms: int,
) -> None:
    """Record a usage event for an embedding obtained from a raw
    ``litellm.aembedding`` call that bypasses the embedder pipeline.

    Like ``LiteLLMEmbedder._record_embedding_usage``, bills input tokens only at
    ``embedding_input_cost_per_token`` and stamps the ``operation='embedding'``
    marker so the by-agent usage rollup keeps excluding embeddings (they stay in
    totals/by-model only). It differs deliberately in how reservation cleanup is
    guarded: this function routes through ``record_spend_after_usage``, which logs
    reservation-release failures while preserving the provider response."""
    usage = getattr(response, "usage", None)
    input_tokens = usage_int(usage, "prompt_tokens", "input_tokens", "total_tokens")
    pricing = embedding_input_pricing(model)
    if input_tokens > 0 and pricing is None:
        raise ModelPricingMissingError(model)
    rate = pricing["rate"] if pricing is not None else None
    cost = input_tokens * rate if rate is not None and input_tokens > 0 else 0.0

    usage_recorded = await record_llm_usage_event(
        tenant_id=tenant_id,
        context=context,
        model=model,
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
            "operation": "embedding",
        }
        if pricing is not None
        else {"pricing_source": "missing", "operation": "embedding"},
        duration_ms=duration_ms,
        success=True,
        metadata={"operation": "embedding", "pricing_source": "litellm.model_cost"},
    )
    if usage_recorded:
        await record_spend_after_usage(
            tenant_id=tenant_id,
            user_id=_resolve_usage_user_id(context),
            cost=cost,
            model=model,
            operation="embedding",
        )


async def get_tenant_spend(tenant_id: str | None) -> float:
    """Return the tenant's current-month recorded LLM spend in USD."""
    return await _recorded_monthly_usage_spend(tenant_id)


def resolve_usage_user_id(context: Any | None = None) -> str | None:
    return request_user_id.get() or getattr(context, "user_id", None) or get_user_id()


_resolve_usage_user_id = resolve_usage_user_id


def _resolve_usage_agent_id(context: Any | None = None) -> str | None:
    context_agent_id = getattr(context, "agent_id", None)
    if context_agent_id:
        return str(context_agent_id)
    metadata = getattr(context, "metadata", None)
    additional_data = getattr(metadata, "additional_data", None)
    if isinstance(additional_data, dict) and additional_data.get("agent_id"):
        return str(additional_data["agent_id"])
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
    normalized["temperature"] = normalize_temperature_for_model(model_name, normalized.get("temperature"))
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


def _effective_reasoning_effort(reasoning_effort: str | None, model_use_case: str | None) -> str | None:
    if reasoning_effort is not None:
        return reasoning_effort
    if model_use_case == "sub_agent":
        return None
    return DEFAULT_CHAT_REASONING_EFFORT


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


def _uses_openai_responses_content_schema(model_name: str) -> bool:
    """Return True when the target model expects Responses API content part types."""
    normalized = model_name.strip().lower()
    if "/" in normalized:
        provider, model = normalized.split("/", 1)
        return provider == "openai" and model.startswith("gpt-5")
    return normalized.startswith("gpt-5")


def _normalize_content_part_for_openai_responses(part: Any) -> Any:
    """Map legacy chat content parts to OpenAI Responses API shape."""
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
    """Normalize legacy chat content-part arrays for Responses API requests."""
    if not isinstance(model_name, str):
        return content

    if isinstance(content, dict):
        return [_normalize_content_part_for_openai_responses(content)]
    if isinstance(content, list):
        return [_normalize_content_part_for_openai_responses(part) for part in content]
    return content


def _supports_anthropic_prompt_cache(model_name: str | None) -> bool:
    """Return True when the target model should honour Anthropic prompt caching.

    Direct Anthropic models all accept ``cache_control`` markers. Bedrock
    serves Claude through the Converse API, where LiteLLM converts the
    markers to ``cachePoint`` blocks — but AWS enables prompt caching per
    model, so Bedrock models are gated on registry data
    (``ModelSpec.supports_prompt_caching``).
    """
    if not isinstance(model_name, str):
        return False
    provider = extract_provider(model_name, default=None)
    if provider == "anthropic":
        return True
    if provider == "bedrock":
        spec = get_model_spec(model_name)
        if spec is None:
            return False
        return spec.supports_prompt_caching
    return False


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
            if signature and pending_text:
                buffer.append(
                    {
                        "type": "thinking",
                        "thinking": "".join(pending_text),
                        "signature": signature,
                    }
                )
                pending_text.clear()


def _is_gemini_model(model_name: str | None) -> bool:
    """Return True when the model routes through LiteLLM's Gemini provider."""
    if not isinstance(model_name, str):
        return False
    return extract_provider(model_name, default=None) == "gemini"


def _require_supported_response_format(response_format: dict[str, Any] | None, model_name: str) -> None:
    if not response_format or response_format.get("type") != "json_schema":
        return
    if supports_json_schema_response_format(model_name):
        return
    raise ValueError(
        f"Model '{model_name}' does not support strict json_schema response_format. "
        "Use a model with declared JSON-schema support or request response_format={'type':'json_object'}."
    )


def _provider_tag_for_model(model_name: str) -> str:
    provider = get_model_provider(model_name, default=None) or extract_provider(model_name, default=None)
    return provider or "unknown"


def _prompt_cache_key_part(value: Any, *, fallback: str, max_len: int) -> str:
    cleaned = re.sub(r"[^a-z0-9_-]+", "-", str(value or fallback).strip().lower()).strip("-_")
    return (cleaned or fallback)[:max_len]


def _openai_prompt_cache_key(
    *,
    model: str,
    tenant_id: str | None,
    agent_name: str | None,
    model_use_case: str | None,
) -> str | None:
    if extract_provider(model) != "openai":
        return None
    tenant_key = hashlib.blake2s(tenant_id.encode("utf-8"), digest_size=5).hexdigest() if tenant_id else "no-tenant"
    model_part = _prompt_cache_key_part(model.rsplit("/", 1)[-1], fallback="model", max_len=18)
    agent_part = _prompt_cache_key_part(agent_name, fallback="agent", max_len=14)
    use_case_part = _prompt_cache_key_part(model_use_case, fallback="chat", max_len=12)
    return f"af:{tenant_key}:{model_part}:{agent_part}:{use_case_part}"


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
_LOGGED_UNSUPPORTED_LITELLM_PARAMS: set[tuple[str, str]] = set()


def _strip_unsupported_litellm_params(
    params: dict[str, Any],
    *,
    model_name: str,
    candidate_params: frozenset[str] = _OPTIONAL_CHAT_PARAMS_TO_PREFLIGHT,
) -> dict[str, Any]:
    try:
        supported_params = litellm.get_supported_openai_params(model=model_name)
    except Exception as exc:  # noqa: BLE001 - final drop_params still protects the provider call
        logger.warning(
            f"Could not inspect LiteLLM supported params for model '{model_name}': {exc}",
            event="llm.param_support_lookup_failed",
            data={"model": model_name},
        )
        return params
    if supported_params is None:
        return params
    if not isinstance(supported_params, list | tuple | set | frozenset):
        return params

    supported = set(supported_params)
    unsupported = sorted(param for param in candidate_params if param in params and param not in supported)
    if not unsupported:
        return params

    provider = _provider_tag_for_model(model_name)
    updated = dict(params)
    from framework.observability.metrics import safe_increment

    for param in unsupported:
        updated.pop(param, None)
        key = (provider, param)
        if key not in _LOGGED_UNSUPPORTED_LITELLM_PARAMS:
            _LOGGED_UNSUPPORTED_LITELLM_PARAMS.add(key)
            logger.warning(
                f"LiteLLM parameter '{param}' is not supported by provider '{provider}' for model '{model_name}'; "
                "omitting it before provider dispatch.",
                event="llm.param_dropped",
                data={"model": model_name, "provider": provider, "param": param},
            )
        safe_increment("llm.param_dropped", tags=[f"param:{param}", f"provider:{provider}"])
    return updated


def split_gemini_thought_signature(tool_call_id: str) -> tuple[str, str | None]:
    """Split a Gemini thought signature out of a LiteLLM-encoded tool call id.

    LiteLLM embeds Gemini ``thoughtSignature`` payloads into chat-completion
    tool call ids (``call_<uuid>__thought__<base64>``) for OpenAI-client
    compatibility — on both streamed deltas and non-stream messages. The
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


# Anthropic prompt-cache TTL: 5m by default, 1h via opt-in. 5m writes cost
# 1.25x base vs 1h's 2x, and stay warm off reads inside active sub-5-minute
# sessions; 1h only helps across pauses longer than 5 minutes. Toggle via
# ANTHROPIC_CACHE_TTL.
_VALID_ANTHROPIC_CACHE_TTLS: frozenset[str] = frozenset({"5m", "1h"})


def _effective_anthropic_cache_ttl() -> str:
    """Return the Anthropic prompt-cache TTL AgentFlow will send.

    Defaults to 5m when unset; ``ANTHROPIC_CACHE_TTL=1h`` opts into the long
    TTL. A set-but-unrecognized value fails loud rather than silently
    reverting, so an ops typo can't quietly change cache cost — matching the
    sibling ``_prior_turn_cache_min_turns``.
    """
    raw = os.environ.get("ANTHROPIC_CACHE_TTL", "").strip().lower()
    if not raw:
        return "5m"
    if raw not in _VALID_ANTHROPIC_CACHE_TTLS:
        raise ValueError(f"ANTHROPIC_CACHE_TTL={raw!r} is not supported (valid: {sorted(_VALID_ANTHROPIC_CACHE_TTLS)})")
    return raw


def _cache_control_marker() -> dict[str, Any]:
    """Build the Anthropic ``cache_control`` marker, honouring
    ANTHROPIC_CACHE_TTL (default 5m, opt into 1h via ANTHROPIC_CACHE_TTL=1h).
    Env is read each call so deployments can rotate without restart and tests
    can monkeypatch; cost is one os.environ.get. A set-but-unrecognized value
    raises ``ValueError`` (see :func:`_effective_anthropic_cache_ttl`).
    """
    if _effective_anthropic_cache_ttl() == "5m":
        return {"type": "ephemeral"}
    return {"type": "ephemeral", "ttl": "1h"}


# Identity-keyed cache for ``_tools_to_responses_format``. Each entry is
# ``id(tools) -> (tools_ref, converted)``: the strong ``tools_ref`` keeps the
# key alive so its id can't be recycled, and the ``is tools`` check on hit
# guarantees we're looking at the same object not a coincidental id reuse.
# Soft FIFO at 32 entries covers every distinct tools list in-flight across
# concurrent agents in a process (steady state <10).
_TOOLS_TO_RESPONSES_CACHE: dict[int, tuple[list[dict], list[dict]]] = {}
_TOOLS_TO_RESPONSES_CACHE_MAX = 32


def _mark_content_parts_for_cache(content: Any) -> Any:
    """Return a content value with a ``cache_control`` marker on the last
    text-like part, converting a bare string into a single text part.

    The marker shape is resolved by :func:`_cache_control_marker` so the
    caller doesn't need to think about 5m vs 1h TTL configuration.

    Returns the content unchanged when it is empty/whitespace-only or when no
    text-typed part exists (non-text single parts are left alone — tool output
    or image-only content gains no caching benefit on Anthropic).
    """
    if isinstance(content, str):
        if not content.strip():
            return content
        return [{"type": "text", "text": content, "cache_control": _cache_control_marker()}]

    if isinstance(content, list):
        new_parts: list[Any] = []
        marked = False
        for part in reversed(content):
            if not marked and isinstance(part, dict) and part.get("type") in ("text", "input_text"):
                new_parts.append({**part, "cache_control": _cache_control_marker()})
                marked = True
                continue
            new_parts.append(part)
        new_parts.reverse()
        return new_parts if marked else content

    return content


def _apply_anthropic_prompt_cache(messages: list[dict[str, Any]], model_name: str) -> list[dict[str, Any]]:
    """Return a message list with Anthropic ``cache_control`` markers on the
    longest stable prefix, or the input unchanged when the model is not
    Anthropic.

    Strategy (first cache breakpoint):

    - When the first system/developer message carries a
      ``SYSTEM_CACHE_BREAKPOINT_OFFSET_KEY`` sidecar, split its string content
      at that character offset into two text parts and place ``cache_control``
      on the FIRST (agent-static) part only. The prompt mixin sets the offset at
      the end of the agent-static prefix (base system prompt + custom
      instructions), identical across every user of an agent, so the cached
      prefix is cross-user-shareable while per-user identity/preferences in the
      second part stay outside it.
    - Without the sidecar (single-segment system prompt), the whole content is
      wrapped in one text part and marked.

    The sidecar key is stripped from the returned system/developer message on
    every branch; callers also run an unconditional strip pass so non-Anthropic
    dispatch (where this helper is a no-op) never forwards it to a provider.

    Anthropic supports up to 4 breakpoints total. Other breakpoints layer
    in via dedicated helpers: tool definitions via
    ``_apply_anthropic_tool_cache``, prior conversation turns (and the
    intermediate lookback-window anchor) via ``_apply_anthropic_history_cache``
    (opt-in). Each lives or dies on its own measurable hit rate.

    The returned list is a shallow copy with the system/developer entry
    replaced if caching applied; other entries keep their original dict
    reference (callers must not mutate them in place).
    """
    if not _supports_anthropic_prompt_cache(model_name) or not messages:
        return messages

    updated: list[dict[str, Any]] = []
    applied = False
    for msg in messages:
        if applied:
            updated.append(msg)
            continue
        role = msg.get("role")
        role_str = role.value if hasattr(role, "value") else str(role) if role is not None else ""
        if role_str not in ("system", "developer"):
            updated.append(msg)
            continue
        content = msg.get("content")
        offset = msg.get(SYSTEM_CACHE_BREAKPOINT_OFFSET_KEY)
        if isinstance(offset, int) and isinstance(content, str):
            # Split at the agent-static/session-static boundary; cache_control on
            # the agent-static prefix only so it caches across users.
            marked_content: Any = [
                {"type": "text", "text": content[:offset], "cache_control": _cache_control_marker()},
                {"type": "text", "text": content[offset:]},
            ]
        else:
            marked_content = _mark_content_parts_for_cache(content)
            if marked_content is content:
                updated.append(_without_cache_breakpoint_offset(msg))
                continue
        # Always a fresh copy: never mutate the caller's message in place.
        new_msg = dict(msg)
        new_msg.pop(SYSTEM_CACHE_BREAKPOINT_OFFSET_KEY, None)
        new_msg["content"] = marked_content
        updated.append(new_msg)
        applied = True
    return updated


def _without_cache_breakpoint_offset(msg: dict[str, Any]) -> dict[str, Any]:
    """Return a shallow copy of ``msg`` with the cache-breakpoint sidecar key
    removed, or the input unchanged when the key is absent."""
    if SYSTEM_CACHE_BREAKPOINT_OFFSET_KEY not in msg:
        return msg
    stripped = dict(msg)
    stripped.pop(SYSTEM_CACHE_BREAKPOINT_OFFSET_KEY, None)
    return stripped


def _strip_system_cache_breakpoint_offset(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Remove the ``SYSTEM_CACHE_BREAKPOINT_OFFSET_KEY`` sidecar from every
    system/developer message before dispatch.

    Only ``_apply_anthropic_prompt_cache`` reads the sidecar (and it already
    drops the key when it splits). This unconditional pass covers the
    non-Anthropic path, where the cache helper is a no-op, so no provider ever
    receives the internal key. Returns the input unchanged when no message
    carries it.
    """
    stripped: list[dict[str, Any]] = []
    changed = False
    for msg in messages:
        role = msg.get("role")
        role_str = role.value if hasattr(role, "value") else str(role) if role is not None else ""
        if role_str in ("system", "developer") and SYSTEM_CACHE_BREAKPOINT_OFFSET_KEY in msg:
            stripped.append(_without_cache_breakpoint_offset(msg))
            changed = True
            continue
        stripped.append(msg)
    return stripped if changed else messages


# Identity-keyed cache for ``_apply_anthropic_tool_cache``. Same shape as
# ``_TOOLS_TO_RESPONSES_CACHE`` — strong ``tools_ref`` in the value keeps
# the key alive, ``is tools`` check on hit guards against id recycling.
# The cache_control marker (5m vs 1h ephemeral) is folded into the key as
# a tuple so a mid-process TTL rotation (``ANTHROPIC_CACHE_TTL`` env flip)
# misses this cache and rebuilds — the whole point of making
# ``_cache_control_marker`` read env every call. Model name is NOT in the
# key because the output is byte-identical across Anthropic models.
_ANTHROPIC_TOOL_CACHE_OUTPUTS: dict[
    tuple[int, tuple[tuple[str, Any], ...]],
    tuple[list[dict[str, Any]], list[dict[str, Any]]],
] = {}
_ANTHROPIC_TOOL_CACHE_OUTPUTS_MAX = 32


def _apply_anthropic_tool_cache(
    tools: list[dict[str, Any]] | None,
    model_name: str,
) -> list[dict[str, Any]] | None:
    """Mark the last tool definition with ``cache_control: ephemeral`` for
    Anthropic, caching the entire tools array as one stable prefix.

    Anthropic honours a single cache breakpoint set on the last tool in the
    array: cache_control placed there covers tools[0] through tools[-1] as
    one content-hash-keyed block. LiteLLM preserves the ``cache_control``
    field when translating through the ``anthropic/*`` bridge in both the
    chat-completions and Responses-API code paths.

    The input list is shape-agnostic (OpenAI chat-completions
    ``{"type": "function", "function": {...}}`` and Responses-API
    ``{"type": "function", "name": ..., ...}`` both work): we add
    ``cache_control`` to the top-level tool dict without touching the
    nested ``function`` sub-dict, which matches LiteLLM's expected
    location.

    Tool-definition caching is especially valuable because the tool block
    is typically the *largest* stable segment of the request (often
    10-25k tokens for a full agent) — the biggest win after caching the
    system prompt in ``_apply_anthropic_prompt_cache``.

    Output is memoized by (id(tools), marker) — see
    ``_ANTHROPIC_TOOL_CACHE_OUTPUTS``. Never mutates the input list or
    shared ``Tool._tool_definition`` references.
    """
    if not tools or not _supports_anthropic_prompt_cache(model_name):
        return tools

    marker = _cache_control_marker()
    cache = _ANTHROPIC_TOOL_CACHE_OUTPUTS
    # dict isn't hashable; freeze it as sorted tuple items for the key.
    key = (id(tools), tuple(sorted(marker.items())))
    cached = cache.get(key)
    if cached is not None and cached[0] is tools:
        return cached[1]

    updated = list(tools)
    last = updated[-1]
    if not isinstance(last, dict):
        return tools
    updated[-1] = {**last, "cache_control": marker}

    if len(cache) >= _ANTHROPIC_TOOL_CACHE_OUTPUTS_MAX and key not in cache:
        cache.pop(next(iter(cache)))
    cache[key] = (tools, updated)
    return updated


def _extract_cache_tokens(usage: Any) -> tuple[int, int]:
    """Extract ``(cache_read_tokens, cache_creation_tokens)`` from a provider
    usage payload, handling both Anthropic and OpenAI naming conventions.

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

    Missing fields return ``(0, 0)``; present malformed fields raise because
    cache counters feed billable token math.
    """
    if usage is None:
        return 0, 0

    cache_read = (
        usage_int(usage, "cache_read_input_tokens")
        if usage_field(usage, "cache_read_input_tokens") is not None
        else None
    )
    cache_create = (
        usage_int(usage, "cache_creation_input_tokens")
        if usage_field(usage, "cache_creation_input_tokens") is not None
        else None
    )

    if cache_read is None or cache_create is None:
        details = usage_details(usage, "prompt_tokens_details", "input_tokens_details")
        if details is not None:
            if cache_read is None:
                cache_read = usage_int(details, "cached_tokens")
            if cache_create is None:
                cache_create = usage_int(details, "cache_creation_tokens")

    return cache_read or 0, cache_create or 0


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


def _is_message_user_role(msg: dict[str, Any]) -> bool:
    """Return True when an outbound message dict represents a user turn.

    Works for both chat-completions shape (``role`` key present) and
    Responses-API shape (some items have ``type`` instead of ``role`` —
    those are ``function_call`` / ``function_call_output`` helpers and are
    NOT user turns).
    """
    role = msg.get("role")
    if role is None:
        return False
    role_str = role.value if hasattr(role, "value") else str(role)
    return role_str == "user"


def _is_message_tool_role(msg: dict[str, Any]) -> bool:
    role = msg.get("role")
    if role is not None:
        role_str = role.value if hasattr(role, "value") else str(role)
        return role_str == "tool"
    return msg.get("type") == "function_call_output"


def _prior_turn_cache_enabled() -> bool:
    """Return True when the prior-turn cache breakpoint is turned on.

    Defaults to **on** because multi-turn chat is the dominant workload and
    each additional turn re-sends the entire conversation history; without
    this breakpoint the prior turns pay full input cost every time past
    the tools/system prefix. Set ``ANTHROPIC_PRIOR_TURN_CACHE=0`` (or
    ``false``/``no``/``off``) to disable for workloads where single-turn
    requests dominate and the per-turn write cost outweighs cache hits.
    """
    raw = os.environ.get("ANTHROPIC_PRIOR_TURN_CACHE", "").strip().lower()
    return raw not in {"0", "false", "no", "off"}


_DEFAULT_PRIOR_TURN_CACHE_MIN_TURNS = 4


def _prior_turn_cache_min_turns() -> int:
    """Minimum number of completed user turns before the sliding prior-turn
    cache breakpoint is placed.

    The prior-turn breakpoint marks the last non-user message before the
    active turn, so its position slides forward by one turn on every
    request. Each new position is a cache *write* (Anthropic bills cache
    writes at the 1.25x premium), and that write only pays back if a
    *later* turn reuses the prefix. For short chats that stop after one or
    two exchanges the write is never reused, so the breakpoint is pure
    loss on top of the already-cached system/tools prefix.

    Gating on a minimum prior-turn count defers the first sliding write
    until the session is long enough that continued reuse is statistically
    likely. The system-prompt and tool-definition breakpoints are
    unaffected — they cover the large stable prefix on turn 2+ regardless.

    Tunable via ``ANTHROPIC_PRIOR_TURN_CACHE_MIN_TURNS`` (default 4). A
    malformed value fails loud rather than silently reverting so an ops
    typo can't quietly disable the gate.
    """
    raw = os.environ.get("ANTHROPIC_PRIOR_TURN_CACHE_MIN_TURNS", "").strip()
    if not raw:
        return _DEFAULT_PRIOR_TURN_CACHE_MIN_TURNS
    try:
        value = int(raw)
    except ValueError as exc:
        raise ValueError(f"ANTHROPIC_PRIOR_TURN_CACHE_MIN_TURNS must be an integer, got {raw!r}") from exc
    if value < 1:
        raise ValueError(f"ANTHROPIC_PRIOR_TURN_CACHE_MIN_TURNS must be >= 1, got {value}")
    return value


def _count_user_turns(messages: list[dict[str, Any]]) -> int:
    """Count user-role messages — one per completed user turn.

    The trailing user message(s) are the active turn; every earlier user
    message represents a prior round-trip whose response is now stable
    history eligible for the prior-turn breakpoint.
    """
    return sum(1 for msg in messages if _is_message_user_role(msg))


def _content_already_cache_marked(content: Any) -> bool:
    """Return True when *content* already carries a ``cache_control`` marker
    on any text-like part.

    Used by ``_apply_anthropic_history_cache`` to detect messages that
    ``_apply_anthropic_prompt_cache`` (or a previous pass) has already
    tagged, so the history walk doesn't redundantly re-mark the same
    position and waste the breakpoint budget.

    A bare string is never "already marked" — only list-shaped content
    carries cache_control markers.
    """
    if not isinstance(content, list):
        return False
    for part in content:
        if not isinstance(part, dict):
            continue
        if part.get("type") in ("text", "input_text") and "cache_control" in part:
            return True
    return False


def _count_message_content_blocks(msg: dict[str, Any]) -> int:
    """Count the Anthropic content blocks a single outbound message contributes.

    Anthropic's prompt-cache lookback window is measured in **content
    blocks**, not messages: each text / image / tool_use / tool_result part
    is one block. This mirrors how AgentFlow's outbound message shapes expand
    into Anthropic Messages-API content blocks:

    - an assistant ``tool_calls`` list → one ``tool_use`` block per call,
      plus a text block when the message also carries non-empty text content;
    - a ``tool`` role message (chat shape) or ``function_call_output`` item
      (Responses shape) → one ``tool_result`` block;
    - a ``function_call`` item (Responses shape) → one ``tool_use`` block;
    - string ``content`` → one text block (empty/whitespace-only → zero);
    - list ``content`` → one block per part.

    Used by ``_apply_anthropic_history_cache`` to position the intermediate
    breakpoint the same way Anthropic walks the lookback window.
    """
    item_type = msg.get("type")
    if item_type == "function_call":
        return 1
    if _is_message_tool_role(msg):  # role == tool OR type == function_call_output
        return 1

    count = 0
    tool_calls = msg.get("tool_calls")
    if isinstance(tool_calls, list):
        count += len(tool_calls)

    content = msg.get("content")
    if isinstance(content, str):
        if content.strip():
            count += 1
    elif isinstance(content, list):
        count += len(content)
    return count


_HISTORY_INTERMEDIATE_BACK_BLOCKS = 18
_HISTORY_LOOKBACK_BLOCKS = 20


def _apply_anthropic_history_cache(
    messages: list[dict[str, Any]],
    model_name: str,
) -> list[dict[str, Any]]:
    """Place up to two sliding ``cache_control`` breakpoints over the
    conversation history in a single backward pass: a *prior-turn* breakpoint
    that caches the whole history up to turn N-1, and an *intermediate*
    breakpoint that keeps the prior-turn breakpoint inside Anthropic's
    20-content-block cache lookback window on tool-heavy turns.

    Two-breakpoint strategy
    -----------------------
    Anthropic resolves a cache *read* by walking back at most **20 content
    blocks** from each ``cache_control`` breakpoint to find a prior cache
    write. Multi-turn chat re-sends the entire history every request, so a
    breakpoint on the last stable (non-active) message lets turn N+1 pay the
    ~0.1x cached-token rate on everything up to turn N-1 instead of full input
    price. That is the **prior-turn** breakpoint; it slides forward one turn
    per request.

    In an agentic loop a single round-trip can append ~20 blocks at once (e.g.
    10 parallel ``tool_use`` + 10 ``tool_result``). That slides the prior-turn
    breakpoint 20+ blocks past its previous write, the lookback misses, and the
    ENTIRE history silently re-writes (1.25x) instead of reading (0.1x). The
    **intermediate** breakpoint, anchored ``_HISTORY_INTERMEDIATE_BACK_BLOCKS``
    (18) blocks back from the prior-turn one, adds a second anchor with its own
    20-block lookback.

    Covered range and the dead-band residual
    -----------------------------------------
    Two anchors ~18 blocks apart, each carrying a 20-block lookback, tolerate a
    per-turn growth of up to ~36 content blocks before both reads miss —
    roughly double the ~20 the prior-turn breakpoint provides alone. The
    intermediate is placed only when a markable anchor lands in the window
    ``[_HISTORY_INTERMEDIATE_BACK_BLOCKS, _HISTORY_LOOKBACK_BLOCKS]`` (18-20
    blocks back): closer than 18 wastes the slot (the prior-turn lookback
    already covers it), and an anchor more than 20 blocks back would sit
    outside the prior-turn breakpoint's lookback, leaving an irreducible
    dead-band of turn sizes that *neither* breakpoint can read. When the only
    markable candidate falls in that dead-band, the intermediate is not placed
    — an accepted, documented partial miss, not full coverage.

    Breakpoint budget
    -----------------
    Anthropic allows at most **4** ``cache_control`` breakpoints per request.
    This pass places at most two (prior-turn + intermediate); together with the
    system-prompt breakpoint (``_apply_anthropic_prompt_cache``) and the
    tool-definition breakpoint (``_apply_anthropic_tool_cache``) that is exactly
    the budget. The intermediate walk stops at the front (already-marked system)
    breakpoint and at message index 0, so it can never cross the system
    breakpoint, mark the same message twice, or exceed the budget.

    Gating and no-ops
    -----------------
    Returns the input unchanged for non-Anthropic models, conversations shorter
    than 3 messages, when ``_prior_turn_cache_enabled`` is off, when the
    conversation has fewer than ``_prior_turn_cache_min_turns`` completed user
    turns, and when no markable non-user content distinct from the system
    breakpoint exists. The "only place the intermediate when stable history
    exceeds 20 blocks" rule falls out of the single walk: if the front
    breakpoint (or index 0) is reached before 18 blocks accumulate, the front's
    own 20-block lookback already reaches the prior-turn breakpoint and no
    intermediate is placed.

    The returned list is a shallow copy with only the marked messages replaced
    by new dicts; the caller's list and message dicts are never mutated.
    """
    if not _supports_anthropic_prompt_cache(model_name) or len(messages) < 3:
        return messages
    if not _prior_turn_cache_enabled():
        return messages
    if _count_user_turns(messages) < _prior_turn_cache_min_turns():
        return messages

    # Skip the trailing active turn once: the trailing user message(s) plus any
    # tool-result tail are the new input and must not be cached.
    idx = len(messages) - 1
    while idx >= 0 and (_is_message_user_role(messages[idx]) or _is_message_tool_role(messages[idx])):
        idx -= 1

    # Prior-turn breakpoint: continue back, skipping user messages and the
    # already-marked system breakpoint, and mark the first markable non-user
    # message. Skipping already-marked content avoids re-placing on the slot
    # ``_apply_anthropic_prompt_cache`` owns (Anthropic treats a second mark at
    # the same position as one breakpoint — a wasted slot).
    prior_turn_idx: int | None = None
    prior_turn_content: Any = None
    while idx >= 0:
        target = messages[idx]
        if _is_message_user_role(target):
            idx -= 1
            continue
        content = target.get("content")
        if _content_already_cache_marked(content):
            idx -= 1
            continue
        marked = _mark_content_parts_for_cache(content)
        if marked is not content:
            prior_turn_idx = idx
            prior_turn_content = marked
            break
        idx -= 1

    if prior_turn_idx is None:
        # No markable non-user content distinct from the system breakpoint.
        return messages

    # Intermediate breakpoint: keep stepping back from the prior-turn position,
    # accumulating the content-block distance of each message stepped over.
    # Place the first markable, non-user, not-already-marked message whose
    # distance lands in [BACK_BLOCKS, LOOKBACK_BLOCKS] (18-20). Stop at the
    # front breakpoint (already-marked system) or index 0, and stop if the
    # distance overshoots LOOKBACK_BLOCKS before a candidate is found (the
    # dead-band: a marker past 20 blocks is unreadable by the prior-turn
    # breakpoint).
    intermediate_idx: int | None = None
    intermediate_content: Any = None
    distance = 0
    m = prior_turn_idx - 1
    while m >= 0:
        candidate = messages[m]
        candidate_content = candidate.get("content")
        if _content_already_cache_marked(candidate_content):
            # Reached the front (system) breakpoint — never cross it.
            break
        distance += _count_message_content_blocks(messages[m + 1])
        if distance > _HISTORY_LOOKBACK_BLOCKS:
            break
        if distance >= _HISTORY_INTERMEDIATE_BACK_BLOCKS and not _is_message_user_role(candidate):
            marked = _mark_content_parts_for_cache(candidate_content)
            if marked is not candidate_content:
                intermediate_idx = m
                intermediate_content = marked
                break
        m -= 1

    updated = list(messages)
    updated[prior_turn_idx] = {**messages[prior_turn_idx], "content": prior_turn_content}
    if intermediate_idx is not None:
        updated[intermediate_idx] = {**messages[intermediate_idx], "content": intermediate_content}
    return updated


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
        install_shared_http_client(_litellm_any)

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
                if callable(enable_cache):
                    if REDIS_URL:
                        parsed = urlparse(REDIS_URL)
                        enable_cache(
                            type="redis",
                            host=parsed.hostname or "localhost",
                            port=parsed.port or 6379,
                            password=parsed.password or None,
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
            _OPEN_MODEL_STREAM_DIAGNOSTIC,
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
                _OPEN_MODEL_STREAM_DIAGNOSTIC,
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
                reasoning_tokens=provider_usage["reasoning_tokens"],
            )
        if last_chunk_usage:
            cache_read_tokens, cache_creation_tokens = _extract_cache_tokens(last_chunk_usage)
            return _StreamUsageTokens(
                input_tokens=getattr(last_chunk_usage, "prompt_tokens", 0),
                output_tokens=getattr(last_chunk_usage, "completion_tokens", 0),
                cache_read_tokens=cache_read_tokens,
                cache_creation_tokens=cache_creation_tokens,
                reasoning_tokens=_extract_reasoning_tokens(last_chunk_usage),
            )
        if not self.enable_token_counting or not messages:
            return _StreamUsageTokens(0, 0, 0, 0, 0)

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
            return _StreamUsageTokens(0, 0, 0, 0, 0)
        return _StreamUsageTokens(input_tokens, output_tokens, 0, 0, 0)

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
        reasoning_effort: str | None,
        requested_service_tier: str | None,
        actual_service_tier: str | None,
        provider_reported_service_tier: str | None,
        llmobs_operation: str,
        tenant_id: str | None,
        model_use_case: str,
        completed: bool,
        stream_error_type: str | None,
        stream_start: float,
        first_token_time: float | None,
    ) -> _StreamAccountingResult:
        usage_cost_span = _start_diagnostic_span(
            response_metadata,
            _STREAM_MODEL_RESPONSE_DIAGNOSTIC,
            "usage_cost_accounting",
            "Usage/cost accounting",
            input_data={"model": model, "operation": llmobs_operation},
        )
        input_cost: float | None = None
        output_cost: float | None = None
        usage_input_cost = 0.0
        cached_cost = 0.0
        cache_write_cost = 0.0
        total_cost: float | None = None
        pricing_version = get_pricing_version()
        pricing_basis: dict[str, Any] = {}
        cost_accounting_failed = False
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

            if self.enable_cost_tracking and total_tokens > 0 and model:
                non_cached_input = max(
                    0,
                    tokens.input_tokens - tokens.cache_read_tokens - tokens.cache_creation_tokens,
                )
                breakdown, cost_accounting_failed = _cost_breakdown_with_requested_floor(
                    model_name=observed_model,
                    requested_model_name=model,
                    input_tokens=non_cached_input,
                    output_tokens=tokens.output_tokens,
                    cached_tokens=tokens.cache_read_tokens,
                    cache_write_tokens=tokens.cache_creation_tokens,
                    service_tier=actual_service_tier,
                    cache_write_ttl=_cache_write_ttl_for_pricing(observed_model, tokens.cache_creation_tokens),
                )
                if cost_accounting_failed:
                    logger.warning(
                        f"Streaming cost accounting fell back for provider model '{observed_model}' "
                        f"requested as '{model}'",
                        event="llm.cost_computation.pricing_missing",
                        data={"model": observed_model, "requested_model": model, "tenant_id": tenant_id},
                    )
                    if breakdown is None:
                        raise ModelPricingMissingError(observed_model)
                if breakdown is not None:
                    input_cost = (
                        breakdown["input_cost_usd"] + breakdown["cached_cost_usd"] + breakdown["cache_write_cost_usd"]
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
                        observed_model_name=observed_model,
                        usage=last_chunk_usage,
                    )

            usage_recorded = await _record_llm_usage_event(
                tenant_id=tenant_id,
                context=context,
                model=model,
                input_tokens=int(tokens.input_tokens or 0),
                output_tokens=int(tokens.output_tokens or 0),
                cached_tokens=int(tokens.cache_read_tokens or 0),
                cache_write_tokens=int(tokens.cache_creation_tokens or 0),
                reasoning_tokens=int(tokens.reasoning_tokens or 0),
                input_cost_usd=float(usage_input_cost),
                output_cost_usd=float(output_cost or 0.0),
                cached_cost_usd=float(cached_cost),
                cache_write_cost_usd=float(cache_write_cost),
                total_cost_usd=float(total_cost or 0.0),
                pricing_version=pricing_version,
                pricing_basis=pricing_basis,
                duration_ms=int((time.perf_counter() - stream_start) * 1000),
                success=completed,
                error_type=stream_error_type,
                metadata={
                    "operation": llmobs_operation,
                    "stream": True,
                    "reasoning_effort": reasoning_effort,
                    "model_use_case": model_use_case,
                },
            )

            if usage_recorded:
                await record_spend_after_usage(
                    tenant_id=tenant_id,
                    user_id=_resolve_usage_user_id(context),
                    cost=total_cost,
                    model=model,
                    operation=llmobs_operation,
                )

            if completed and context is not None and hasattr(context, "add_llm_metrics"):
                self._record_context_metrics(
                    context,
                    model=model,
                    input_tokens=tokens.input_tokens,
                    output_tokens=tokens.output_tokens,
                    total_tokens=total_tokens,
                    cost=total_cost or 0.0,
                    reasoning_effort=reasoning_effort,
                    label="streaming",
                    cache_read_tokens=tokens.cache_read_tokens,
                    cache_creation_tokens=tokens.cache_creation_tokens,
                    input_cost_usd=float(usage_input_cost),
                    output_cost_usd=float(output_cost or 0.0),
                    cached_cost_usd=float(cached_cost),
                    cache_write_cost_usd=float(cache_write_cost),
                    total_cost_usd=float(total_cost or 0.0),
                )

            stream_histograms: dict[str, float] = {
                "llm.input_tokens": tokens.input_tokens,
                "llm.output_tokens": tokens.output_tokens,
                "llm.cache_read_tokens": tokens.cache_read_tokens,
                "llm.cache_creation_tokens": tokens.cache_creation_tokens,
            }
            if total_cost is not None:
                stream_histograms["llm.cost"] = total_cost
            if first_token_time is not None:
                stream_histograms["llm.ttft_seconds"] = first_token_time - stream_start
            if tokens.input_tokens > 0:
                stream_histograms["llm.cache_hit_ratio"] = tokens.cache_read_tokens / tokens.input_tokens
            stream_counters = {"llm.cost_accounting.failed": 1} if cost_accounting_failed else None
            _emit_llm_histograms_async(model=model, histograms=stream_histograms, counters=stream_counters)

            if _supports_anthropic_prompt_cache(model):
                _emit_anthropic_cache_metric(model, tokens.cache_read_tokens, tokens.cache_creation_tokens)
        except BaseException as accounting_exc:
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
                "total_cost": float(total_cost or 0.0),
                "cost_accounting_failed": cost_accounting_failed,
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
    ) -> None:
        if llmobs_span is None:
            return

        llmobs_finalization_span = _start_diagnostic_span(
            response_metadata,
            _STREAM_MODEL_RESPONSE_DIAGNOSTIC,
            "llmobs_finalization",
            "LLMObs finalization",
            input_data={"model": model, "operation": llmobs_operation},
        )
        llmobs_finalization_error: BaseException | None = None
        try:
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
                        },
                        metrics=build_metrics(
                            input_tokens=accounting.input_tokens,
                            output_tokens=accounting.output_tokens,
                            total_cost=accounting.total_cost,
                            input_cost=accounting.input_cost,
                            output_cost=accounting.output_cost,
                            time_to_first_token=(
                                first_token_time - stream_start if first_token_time is not None else None
                            ),
                        ),
                        tags={
                            "llm.model": model,
                            "llm.stream": str(stream),
                            "llm.operation": llmobs_operation,
                        },
                    )
            except BaseException as exc:
                llmobs_finalization_error = exc
                raise
        finally:
            try:
                finish_llm_span(llmobs_span)
            except BaseException as exc:
                if llmobs_finalization_error is None:
                    llmobs_finalization_error = exc
                raise
            finally:
                _finish_diagnostic_span(
                    llmobs_finalization_span,
                    success=llmobs_finalization_error is None,
                    error=llmobs_finalization_error,
                )

    async def _wrap_stream_with_metrics(
        self,
        stream_generator,
        messages,
        model,
        context,
        stream: bool,
        request_start=None,
        reasoning_effort: str | None = None,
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
        model_use_case: str = "chat",
    ):
        """Wrap streaming response to calculate metrics after completion.

        Token counts come from the provider's response.completed usage data
        (surfaced via response_metadata["_usage"]) rather than manual counting.
        This avoids blocking the first token on expensive token_counter calls.
        """
        if response_metadata is None:
            response_metadata = {}
        first_token_time = None
        stream_start = request_start or time.perf_counter()
        stream_iteration_start = time.perf_counter()
        last_chunk_usage = None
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
        first_chunk_wait_span = _start_diagnostic_span(
            response_metadata,
            _STREAM_MODEL_RESPONSE_DIAGNOSTIC,
            "first_chunk_wait",
            "First chunk wait",
            input_data={"model": model, "operation": llmobs_operation},
        )
        provider_stream_span = _start_diagnostic_span(
            response_metadata,
            _STREAM_MODEL_RESPONSE_DIAGNOSTIC,
            "provider_stream_duration",
            "Provider stream duration",
            input_data={"model": model, "operation": llmobs_operation},
        )
        _set_diagnostic_fields(
            response_metadata,
            _STREAM_MODEL_RESPONSE_DIAGNOSTIC,
            operation=llmobs_operation,
            effective_model=model,
            service_tier=service_tier,
            reasoning_effort=reasoning_effort,
            stream=True,
        )

        def _record_adapter_processing(started_at: float) -> None:
            nonlocal adapter_processing_seconds
            adapter_processing_seconds += max(0.0, time.perf_counter() - started_at)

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
        seen_first_chunk = False
        try:
            while True:
                chunk_timeout = LLM_STREAM_IDLE_TIMEOUT if seen_first_chunk else LLM_STREAM_FIRST_CHUNK_TIMEOUT
                try:
                    chunk = await _await_stream_chunk(
                        stream_iter,
                        model=model,
                        timeout=chunk_timeout,
                        stage="inter_chunk" if seen_first_chunk else "first_chunk",
                        responses_event_heartbeat=responses_event_heartbeat,
                    )
                except StopAsyncIteration:
                    break
                provider_chunk_count += 1
                adapter_processing_started = time.perf_counter()
                if not seen_first_chunk:
                    _finish_diagnostic_span(
                        first_chunk_wait_span,
                        result={"chunk_received": True, "provider_chunk_count": provider_chunk_count},
                    )
                    first_chunk_wait_span = None
                seen_first_chunk = True
                last_stream_chunk_for_protocol_gate = chunk

                # Check cancellation on each chunk for responsive cancellation
                if (
                    context is not None
                    and hasattr(context, "cancellation_token")
                    and context.cancellation_token
                    and context.cancellation_token.is_set()
                ):
                    raise OperationCancelled(getattr(context, "call_id", "unknown"))

                if first_token_time is None and chunk and hasattr(chunk, "choices") and chunk.choices:
                    first_token_time = time.perf_counter()
                    ttft = first_token_time - stream_start
                    logger.info(f"TTFT for model '{model}': {ttft:.3f}s")

                usage = usage_field(chunk, "usage")
                if usage:
                    last_chunk_usage = usage
                observed_chunk_model = usage_field(chunk, "model")
                if isinstance(observed_chunk_model, str) and observed_chunk_model:
                    observed_model = observed_chunk_model
                observed_chunk_service_tier = _provider_reported_service_tier(chunk)
                if observed_chunk_service_tier is not None:
                    observed_service_tier = observed_chunk_service_tier
                    provider_reported_service_tier = observed_chunk_service_tier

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
        except OperationCancelled as exc:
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
            await _close_async_resource(stream_iter)
            if first_chunk_wait_span is not None:
                _finish_diagnostic_span(
                    first_chunk_wait_span,
                    success=stream_exception is None,
                    error=stream_exception,
                    result={"chunk_received": False, "provider_chunk_count": provider_chunk_count},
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

            accounting = await self._record_stream_usage_accounting(
                response_metadata=response_metadata,
                last_chunk_usage=last_chunk_usage,
                messages=messages,
                collected_content=collected_content,
                collected_reasoning=collected_reasoning,
                tool_call_slots=tool_call_slots,
                model=model,
                observed_model=observed_model,
                context=context,
                reasoning_effort=reasoning_effort,
                requested_service_tier=service_tier,
                actual_service_tier=observed_service_tier,
                provider_reported_service_tier=provider_reported_service_tier,
                llmobs_operation=llmobs_operation,
                tenant_id=tenant_id,
                model_use_case=model_use_case,
                completed=completed,
                stream_error_type=stream_error_type,
                stream_start=stream_start,
                first_token_time=first_token_time,
            )

            try:
                if span is not None:
                    span.set_tag("llm.input_tokens", accounting.input_tokens)
                    span.set_tag("llm.output_tokens", accounting.output_tokens)
                    if accounting.total_cost is not None:
                        span.set_tag("llm.cost", accounting.total_cost)
                    if first_token_time is not None:
                        span.set_tag("llm.ttft_seconds", first_token_time - stream_start)
                if span_cm is not None:
                    span_cm.__exit__(None, None, None)
            except (ConnectionError, TimeoutError, ValueError, RuntimeError):
                pass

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
                stream_consumption_ms=int(max(0.0, time.perf_counter() - stream_iteration_start) * 1000),
            )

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
        reasoning_effort: str | None = None,
        tenant_id: str | None = None,
        service_tier: str | None = None,
        model_use_case: str = "chat",
        allow_model_policy_fallback: bool = True,
        require_vision_model: bool = False,
        request_timeout: int | float | None = None,
        usage_event_key: str | None = None,
        _resolved_model: ResolvedTenantModel | None = None,
        response_metadata: ResponseMetadata | None = None,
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
        if response_metadata is None:
            response_metadata = {}

        # Resolve + price BEFORE reserving capacity. If the BYO policy remaps
        # to an unpriced model (or `resolve_tenant_model` raises), we'd
        # otherwise increment the shared RPM counter and never decrement it.
        # create_response passes `_resolved_model` when it already paid this
        # DB/pricing cost for fallback providers.
        resolved_model = _resolved_model
        requires_pricing_check = resolved_model is None
        if resolved_model is None:
            requested_model = target_model
            with _diagnostic_span(
                response_metadata,
                _OPEN_MODEL_STREAM_DIAGNOSTIC,
                "model_policy",
                "Model policy",
                input_data={
                    "requested_model": requested_model,
                    "allow_fallback": allow_model_policy_fallback,
                    "require_vision": require_vision_model,
                },
            ) as model_policy_span:
                resolved_model = await resolve_tenant_model(
                    tenant_id,
                    target_model,
                    allow_fallback=allow_model_policy_fallback,
                    require_vision=require_vision_model,
                )
                if model_policy_span is not None:
                    model_policy_span["result"] = {
                        "requested_model": requested_model,
                        "effective_model": resolved_model.model,
                        "fallback_applied": resolved_model.model != requested_model,
                    }
            target_model = resolved_model.model
        target_model = resolved_model.model
        target_spec = get_model_spec(target_model)
        if (
            target_spec is None
            and reasoning_effort not in (None, "none")
            and extract_provider(target_model) == "anthropic"
        ):
            raise ValueError(
                f"reasoning_effort='{reasoning_effort}' requires a registered Anthropic model spec for "
                f"model '{target_model}'"
            )
        effective_service_tier = service_tier_for_model(service_tier, target_model)
        if requires_pricing_check and self.enable_cost_tracking:
            _require_model_pricing(target_model, service_tier=effective_service_tier)
        _set_diagnostic_fields(
            response_metadata,
            _OPEN_MODEL_STREAM_DIAGNOSTIC,
            operation="chat_completion",
            effective_model=target_model,
            model_provider=get_model_provider(target_model),
            service_tier=effective_service_tier,
            model_use_case=model_use_case,
            stream=stream,
        )

        # Heal a stale shared httpx if it's been closed (the OpenAI client library's
        # ``AsyncOpenAI.close()`` call cascades into our shared client). The
        # call is a fast no-op when the client is alive; on a closed client
        # it rebuilds and clears LiteLLM's cached OpenAI clients so the next
        # ``litellm.acompletion`` doesn't reuse a dead instance.
        install_shared_http_client(_litellm_any)

        # Keep JSON-mode guidance out of the first system/developer slot so
        # Anthropic prompt-cache tagging still lands on the durable prompt.
        working_messages = list(messages)
        if response_format and response_format.get("type") == "json_object":
            insertion_index = 0
            for index, message in enumerate(working_messages):
                if isinstance(message, dict) and message.get("role") in {"system", "developer"}:
                    insertion_index = index + 1
                    break
            working_messages.insert(insertion_index, {"role": "system", "content": "Return ONLY valid JSON."})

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
            # Internal hydration-retention marker on parent-agent continuation
            # injections; never a provider field.
            nm.pop(INJECTED_CONTINUATION_KEY, None)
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
            normalized_messages.append(nm)

        # Anthropic prompt caching: split the system message at the agent-static
        # boundary and tag the agent-static prefix with an ephemeral
        # cache_control marker so multi-turn conversations pay ~10% cached-token
        # cost on turn 2+ and the prefix caches across users, then (opt-in) place
        # up to two sliding history breakpoints in one pass — the prior-turn
        # breakpoint caches the conversation up to turn N-1, and an intermediate
        # anchor keeps it inside Anthropic's 20-block cache lookback window on
        # tool-heavy turns. Both helpers are no-ops for non-Anthropic providers.
        # The strip pass then drops the internal cache-breakpoint sidecar key so
        # no provider ever receives it.
        cache_tagged_messages = _apply_anthropic_prompt_cache(normalized_messages, target_model)
        cache_tagged_messages = _apply_anthropic_history_cache(cache_tagged_messages, target_model)
        cache_tagged_messages = _strip_system_cache_breakpoint_offset(cache_tagged_messages)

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
            litellm_params["tools"] = _apply_anthropic_tool_cache(tools, target_model)
            litellm_params["tool_choice"] = tool_choice if tool_choice else "auto"

        if response_format:
            _require_supported_response_format(response_format, target_model)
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
            model_use_case=model_use_case,
        )
        if prompt_cache_key is not None:
            litellm_params["prompt_cache_key"] = prompt_cache_key

        # Normalize parameters based on model-specific requirements
        litellm_params = normalize_llm_parameters(target_model, **litellm_params)

        # Claude Opus 4.7+ removed sampling parameters from the API: any
        # request carrying temperature/top_p is rejected regardless of
        # thinking. LiteLLM records this (supports_sampling_params=false in
        # its model map) but still forwards the values verbatim, so omit
        # them here.
        sampling_params_omitted = False
        omitted_sampling_params: list[str] = []
        sampling_params_omission_reason: str | None = None

        def _omit_sampling_params(reason: str) -> None:
            nonlocal sampling_params_omitted, sampling_params_omission_reason
            if sampling_params_omitted:
                return
            for param_name in ("temperature", "top_p"):
                if param_name in litellm_params:
                    omitted_sampling_params.append(param_name)
                litellm_params.pop(param_name, None)
            sampling_params_omitted = True
            if omitted_sampling_params:
                sampling_params_omission_reason = reason

        if target_spec is not None and not target_spec.supports_sampling_params:
            _omit_sampling_params("model_disallows_sampling_params")

        # Add reasoning parameters with model-specific mapping
        effective_reasoning_effort = _effective_reasoning_effort(reasoning_effort, model_use_case)

        if effective_reasoning_effort is not None:
            # Map reasoning effort based on model capabilities via model registry
            mapped_effort = map_reasoning_effort_for_model(effective_reasoning_effort, target_model)

            if mapped_effort is not None:
                send_reasoning_effort = True
                thinking_efforts = (
                    target_spec.supported_reasoning_efforts
                    if target_spec is not None and target_spec.thinking_mechanism is not None
                    else None
                )
                if thinking_efforts is not None:
                    # LiteLLM translates reasoning_effort into Anthropic's
                    # "thinking" parameter; resolve the same mapping here to
                    # enforce the API constraints LiteLLM forwards verbatim.
                    # "budget" specs map to {"type": "enabled", "budget_tokens": N}
                    # and need the budget fitted under max_tokens; "adaptive"
                    # specs map to {"type": "adaptive"} with no budget_tokens,
                    # so the clamp below never engages for them.
                    anthropic_thinking = AnthropicConfig._map_reasoning_effort(
                        reasoning_effort=mapped_effort,
                        model=target_model,
                    )
                    thinking_budget = (
                        anthropic_thinking.get("budget_tokens") if anthropic_thinking is not None else None
                    )
                    if thinking_budget is not None and max_tokens is not None and max_tokens <= thinking_budget:
                        # Anthropic requires budget_tokens < max_tokens (and
                        # budget_tokens >= 1024). Saturating clamp: degrade to
                        # the largest declared effort whose budget fits under
                        # max_tokens; if even the smallest budget cannot fit,
                        # the request runs without thinking.
                        fitting: list[tuple[int, str]] = []
                        for candidate_effort in thinking_efforts:
                            candidate_thinking = AnthropicConfig._map_reasoning_effort(
                                reasoning_effort=candidate_effort,
                                model=target_model,
                            )
                            candidate_budget = (
                                candidate_thinking.get("budget_tokens") if candidate_thinking is not None else None
                            )
                            if candidate_budget is not None and candidate_budget < max_tokens:
                                fitting.append((candidate_budget, candidate_effort))
                        if fitting:
                            clamped_budget, clamped_effort = max(fitting)
                            logger.warning(
                                f"Clamping reasoning_effort='{mapped_effort}' to '{clamped_effort}' for model "
                                f"'{target_model}': max_tokens={max_tokens} cannot fit thinking "
                                f"budget_tokens={thinking_budget}; using budget_tokens={clamped_budget}"
                            )
                            mapped_effort = clamped_effort
                            # Anthropic rejects sampling overrides alongside
                            # extended thinking: temperature must be 1/unset
                            # and top_p unset. LiteLLM forwards both verbatim
                            # into the request, so drop them here.
                            _omit_sampling_params("anthropic_thinking_disallows_sampling_params")
                        else:
                            send_reasoning_effort = False
                            logger.warning(
                                f"Skipping reasoning_effort='{mapped_effort}' for model '{target_model}': "
                                f"max_tokens={max_tokens} cannot fit any declared thinking budget "
                                f"(requested budget_tokens={thinking_budget})"
                            )
                    elif anthropic_thinking is not None and not sampling_params_omitted:
                        # Anthropic rejects sampling overrides alongside
                        # thinking (budgeted or adaptive): temperature must
                        # be 1/unset and top_p unset. LiteLLM forwards both
                        # verbatim into the request, so drop them here.
                        _omit_sampling_params("anthropic_thinking_disallows_sampling_params")
                if send_reasoning_effort:
                    litellm_params["reasoning_effort"] = mapped_effort

        with _diagnostic_span(
            response_metadata,
            _OPEN_MODEL_STREAM_DIAGNOSTIC,
            "credential_capacity_reservation",
            "Credential/capacity reservation",
        ) as governance_span:
            credential_params = await _resolve_litellm_credentials_with_governance(
                tenant_id,
                context=context,
                target_model=target_model,
            )
            if governance_span is not None:
                governance_span["result"] = {
                    "credential_param_count": len(getattr(credential_params, "params", {}) or {}),
                    "capacity_reserved": bool(tenant_id),
                }
        litellm_params.update(credential_params.params)
        litellm_params = _strip_unsupported_litellm_params(litellm_params, model_name=target_model)

        # Configure LiteLLM to drop unsupported parameters instead of failing
        litellm_params["drop_params"] = True

        operation_type = "stream" if stream else "completion"
        request_start = time.perf_counter()

        sent_reasoning_effort = litellm_params.get("reasoning_effort")
        sent_thinking_mechanism = (
            target_spec.thinking_mechanism
            if sent_reasoning_effort and sent_reasoning_effort != "none" and target_spec is not None
            else None
        )
        omitted_sampling_params_csv = ",".join(omitted_sampling_params)
        reasoning_info = f", reasoning_effort={sent_reasoning_effort}" if sent_reasoning_effort else ""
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
            f"timeout={effective_request_timeout:g}s"
        )

        _llm_span_tags = {
            "llm.model": target_model,
            "llm.stream": str(stream),
            "llm.operation": operation_type,
        }
        if sent_thinking_mechanism is not None:
            _llm_span_tags["llm.thinking_mechanism"] = sent_thinking_mechanism
        if omitted_sampling_params and sampling_params_omission_reason is not None:
            _llm_span_tags["llm.omitted_sampling_params"] = omitted_sampling_params_csv
            _llm_span_tags["llm.sampling_omission_reason"] = sampling_params_omission_reason

        with _diagnostic_span(
            response_metadata,
            _OPEN_MODEL_STREAM_DIAGNOSTIC,
            "llmobs_setup",
            "LLMObs setup",
        ) as llmobs_setup_span:
            _cc_model_provider, _cc_llmobs_prompt, _cc_llmobs_input_data, _cc_llmobs_tags = _llmobs_setup(
                target_model=target_model,
                normalized_messages=normalized_messages,
                stream=stream,
                tool_choice=tool_choice if tools else None,
                tools=tools,
                reasoning_effort=effective_reasoning_effort,
                reasoning_summary=None,
                tag_operation="chat_completion",
                prompt_operation="create_chat_completion",
            )
            if llmobs_setup_span is not None:
                llmobs_setup_span["result"] = {
                    "payload_capture_enabled": bool(_cc_llmobs_prompt or _cc_llmobs_input_data),
                    "tag_count": len(_cc_llmobs_tags),
                }
        _set_diagnostic_fields(
            response_metadata,
            _OPEN_MODEL_STREAM_DIAGNOSTIC,
            effective_model=target_model,
            service_tier=effective_service_tier,
            prompt_cache_key=prompt_cache_key,
            reasoning_effort=sent_reasoning_effort,
            tool_count=len(litellm_params.get("tools", []) or []),
        )
        _cc_llmobs_metadata = {
            "model_name": target_model,
            "model_provider": _cc_model_provider,
            "stream": stream,
            "operation": "chat_completion",
        }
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
            # For streaming: manually manage the span so it stays open until
            # the stream is fully consumed in _wrap_stream_with_metrics.
            _llm_span_cm = start_span("llm.completion", resource=target_model, tags=_llm_span_tags)
            _llm_span = _llm_span_cm.__enter__()
            try:
                with annotation_context(prompt=_cc_llmobs_prompt):
                    with _diagnostic_span(
                        response_metadata,
                        _OPEN_MODEL_STREAM_DIAGNOSTIC,
                        "llmobs_stream_setup",
                        "LLMObs stream setup",
                    ):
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
                        # One open attempt. The slot lives entirely inside this
                        # ``async with``: on success the returned stream owns
                        # it; on a transient failure ``_llm_stream_slot``'s
                        # ``finally`` releases it *before* the retry layer
                        # sleeps, so no slot is pinned across backoff.
                        # ``num_retries=0`` makes litellm's internal retry a
                        # no-op — this is the single retry owner for the
                        # interactive path (no stacking, jittered backoff).
                        async with self._llm_stream_slot(response_metadata=response_metadata) as _slot:
                            with _diagnostic_span(
                                response_metadata,
                                _OPEN_MODEL_STREAM_DIAGNOSTIC,
                                "provider_stream_open",
                                "Provider stream open",
                                input_data={"operation": "chat_completion", "model": target_model},
                            ):
                                result = await litellm.acompletion(
                                    **litellm_params,
                                    num_retries=0,
                                )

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
                                reasoning_effort=litellm_params.get("reasoning_effort"),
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
                                model_use_case=model_use_case,
                            )

                            async def _cleanup_unstarted_chat_stream() -> None:
                                await _release_budget_reservation_for_unstarted_stream(
                                    tenant_id,
                                    _resolve_usage_user_id(context),
                                    operation="chat_completion",
                                )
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
            except (asyncio.CancelledError, Exception) as e:
                redacted_exc_info = _redacted_provider_exc_info(e)
                with contextlib.suppress(Exception):
                    _llm_span_cm.__exit__(*redacted_exc_info)
                if _cc_llmobs_span_handle is not None:
                    finish_llm_span(_cc_llmobs_span_handle, exc_info=redacted_exc_info)
                await _record_llm_usage_event(
                    tenant_id=tenant_id,
                    context=context,
                    model=target_model,
                    input_tokens=0,
                    output_tokens=0,
                    cached_tokens=0,
                    cache_write_tokens=0,
                    duration_ms=int((time.perf_counter() - request_start) * 1000),
                    success=False,
                    error_type=type(e).__name__,
                    metadata={
                        "operation": "chat_completion",
                        "stream": True,
                        "reasoning_effort": litellm_params.get("reasoning_effort"),
                        "model_use_case": model_use_case,
                    },
                )
                logger.error(
                    f"LiteLLM {operation_type} failed with model '{target_model}': {_redact_provider_diagnostic(e)}"
                )
                raise
        else:
            with _redacted_provider_span("llm.completion", resource=target_model, tags=_llm_span_tags) as _llm_span:
                try:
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
                            result = await litellm.acompletion(**litellm_params)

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
                    cache_read_tokens, cache_creation_tokens = _extract_cache_tokens(usage)
                    reasoning_tokens = _extract_reasoning_tokens(usage)
                    provider_reported_service_tier = _provider_reported_service_tier(result)
                    actual_service_tier = provider_reported_service_tier or effective_service_tier

                    cost = 0.0
                    input_cost_val: float | None = None
                    output_cost_val: float | None = None
                    usage_input_cost = 0.0
                    cached_cost = 0.0
                    cache_write_cost = 0.0
                    pricing_version = get_pricing_version()
                    pricing_basis: dict[str, Any] = {}
                    cost_accounting_failed = False
                    if self.enable_cost_tracking and result and total_tokens > 0:
                        non_cached_input = max(0, input_tokens - cache_read_tokens - cache_creation_tokens)
                        cost_model = _response_model_name(result, target_model)
                        breakdown, cost_accounting_failed = _cost_breakdown_with_requested_floor(
                            model_name=cost_model,
                            requested_model_name=target_model,
                            input_tokens=non_cached_input,
                            output_tokens=output_tokens,
                            cached_tokens=cache_read_tokens,
                            cache_write_tokens=cache_creation_tokens,
                            service_tier=actual_service_tier,
                            cache_write_ttl=_cache_write_ttl_for_pricing(cost_model, cache_creation_tokens),
                        )
                        if cost_accounting_failed:
                            logger.warning(
                                f"Non-stream cost accounting fell back for provider model '{cost_model}' "
                                f"requested as '{target_model}'",
                                event="llm.cost_computation.pricing_missing",
                                data={"model": cost_model, "requested_model": target_model, "tenant_id": tenant_id},
                            )
                            if breakdown is None:
                                raise ModelPricingMissingError(cost_model)
                        if breakdown is not None:
                            # Roll cached-read and cache-write into input_cost so the
                            # `input_cost + output_cost == total_cost` invariant
                            # downstream dashboards rely on stays intact. All three
                            # are input-side charges, just priced differently.
                            input_cost_val = (
                                breakdown["input_cost_usd"]
                                + breakdown["cached_cost_usd"]
                                + breakdown["cache_write_cost_usd"]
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
                            )
                        elif cost_accounting_failed:
                            raise ModelPricingMissingError(cost_model)

                    usage_recorded = await _record_llm_usage_event(
                        tenant_id=tenant_id,
                        context=context,
                        model=target_model,
                        input_tokens=int(input_tokens or 0),
                        output_tokens=int(output_tokens or 0),
                        cached_tokens=int(cache_read_tokens or 0),
                        cache_write_tokens=int(cache_creation_tokens or 0),
                        reasoning_tokens=int(reasoning_tokens or 0),
                        input_cost_usd=float(usage_input_cost),
                        output_cost_usd=float(output_cost_val or 0.0),
                        cached_cost_usd=float(cached_cost),
                        cache_write_cost_usd=float(cache_write_cost),
                        total_cost_usd=float(cost or 0.0),
                        pricing_version=pricing_version,
                        pricing_basis=pricing_basis,
                        usage_event_key=usage_event_key,
                        duration_ms=int(request_duration * 1000),
                        success=True,
                        metadata={
                            "operation": "chat_completion",
                            "stream": False,
                            "reasoning_effort": litellm_params.get("reasoning_effort"),
                            "model_use_case": model_use_case,
                        },
                    )

                    if usage_recorded:
                        await record_spend_after_usage(
                            tenant_id=tenant_id,
                            user_id=_resolve_usage_user_id(context),
                            cost=cost,
                            model=target_model,
                            operation="chat_completion",
                        )

                    if context and hasattr(context, "add_llm_metrics"):
                        self._record_context_metrics(
                            context,
                            model=target_model,
                            input_tokens=input_tokens,
                            output_tokens=output_tokens,
                            total_tokens=total_tokens,
                            cost=cost,
                            reasoning_effort=litellm_params.get("reasoning_effort"),
                            label="non-stream",
                            cache_read_tokens=cache_read_tokens,
                            cache_creation_tokens=cache_creation_tokens,
                            input_cost_usd=float(usage_input_cost),
                            output_cost_usd=float(output_cost_val or 0.0),
                            cached_cost_usd=float(cached_cost),
                            cache_write_cost_usd=float(cache_write_cost),
                            total_cost_usd=float(cost),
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
                    _llm_span.set_tag("llm.ttft_seconds", request_duration)
                    nonstream_histograms: dict[str, float] = {
                        "llm.ttft_seconds": request_duration,
                        # Prompt cache counters: emit unconditionally so
                        # dashboards see zero-hit calls as cache misses.
                        "llm.cache_read_tokens": cache_read_tokens,
                        "llm.cache_creation_tokens": cache_creation_tokens,
                    }
                    _llm_span.set_tag("llm.input_tokens", input_tokens)
                    _llm_span.set_tag("llm.output_tokens", output_tokens)
                    _llm_span.set_tag("llm.total_cost", cost)
                    nonstream_histograms["llm.input_tokens"] = input_tokens
                    nonstream_histograms["llm.output_tokens"] = output_tokens
                    nonstream_histograms["llm.cost"] = cost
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

                except (asyncio.CancelledError, Exception) as e:
                    redacted_exc_info = _redacted_provider_exc_info(e)
                    if _cc_llmobs_span_handle is not None:
                        finish_llm_span(_cc_llmobs_span_handle, exc_info=redacted_exc_info)
                    await _record_llm_usage_event(
                        tenant_id=tenant_id,
                        context=context,
                        model=target_model,
                        input_tokens=0,
                        output_tokens=0,
                        cached_tokens=0,
                        cache_write_tokens=0,
                        duration_ms=int((time.perf_counter() - request_start) * 1000),
                        success=False,
                        error_type=type(e).__name__,
                        metadata={
                            "operation": "chat_completion",
                            "stream": False,
                            "reasoning_effort": litellm_params.get("reasoning_effort"),
                            "model_use_case": model_use_case,
                        },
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
        input_tokens: int,
        output_tokens: int,
        total_tokens: int,
        cost: float,
        reasoning_effort: str | None,
        label: str,
        cache_read_tokens: int,
        cache_creation_tokens: int,
        input_cost_usd: float = 0.0,
        output_cost_usd: float = 0.0,
        cached_cost_usd: float = 0.0,
        cache_write_cost_usd: float = 0.0,
        total_cost_usd: float | None = None,
    ) -> None:
        context_window = get_model_context_window(model) if self.enable_token_counting else None
        context_usage_pct = (total_tokens / context_window * 100.0) if context_window and total_tokens else None
        context.add_llm_metrics(input_tokens, output_tokens, cost, model, context_window, context_usage_pct)
        self._record_primary_metrics(
            context,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            total_tokens=total_tokens,
            model=model,
            context_window_size=context_window,
            context_usage_percentage=context_usage_pct,
            reasoning_effort=reasoning_effort,
            label=label,
            cache_read_tokens=cache_read_tokens,
            cache_creation_tokens=cache_creation_tokens,
            input_cost_usd=input_cost_usd,
            output_cost_usd=output_cost_usd,
            cached_cost_usd=cached_cost_usd,
            cache_write_cost_usd=cache_write_cost_usd,
            total_cost_usd=total_cost_usd if total_cost_usd is not None else cost,
        )

    def _record_primary_metrics(
        self,
        context: Any,
        *,
        input_tokens: int,
        output_tokens: int,
        total_tokens: int,
        model: str,
        context_window_size: int | None,
        context_usage_percentage: float | None,
        reasoning_effort: str | None,
        label: str,
        cache_read_tokens: int = 0,
        cache_creation_tokens: int = 0,
        input_cost_usd: float = 0.0,
        output_cost_usd: float = 0.0,
        cached_cost_usd: float = 0.0,
        cache_write_cost_usd: float = 0.0,
        total_cost_usd: float = 0.0,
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
        context.add_custom_metric("primary_model", model)
        provider = get_model_provider(get_canonical_model_id(model) or model, default=None)
        if provider:
            context.add_custom_metric("primary_provider", provider)
        context.add_custom_metric("primary_context_window_size", context_window_size or 0)
        context.add_custom_metric("primary_context_usage_percentage", context_usage_percentage or 0.0)
        context.add_custom_metric("primary_cache_read_tokens", cache_read_tokens)
        context.add_custom_metric("primary_cache_creation_tokens", cache_creation_tokens)
        context.add_custom_metric("primary_input_cost_usd", input_cost_usd)
        context.add_custom_metric("primary_output_cost_usd", output_cost_usd)
        context.add_custom_metric("primary_cached_cost_usd", cached_cost_usd)
        context.add_custom_metric("primary_cache_write_cost_usd", cache_write_cost_usd)
        context.add_custom_metric("primary_total_cost_usd", total_cost_usd)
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
        message = str(error).lower()
        response_marker = f"response with id={previous_response_id}".lower()
        return "not found" in message and (response_marker in message or "response with id=" in message)

    @staticmethod
    def _normalize_message_role(raw_role: Any) -> str:
        role = raw_role
        if hasattr(role, "value"):
            role = role.value
        return str(role)

    @staticmethod
    def _latest_user_content(messages: list[dict]) -> Any | None:
        for msg in reversed(messages):
            if LiteLLMService._normalize_message_role(msg.get("role")) == "user":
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
            if LiteLLMService._normalize_message_role(msg.get("role")) == "assistant":
                last_assistant_index = index
        return messages[last_assistant_index + 1 :]

    @staticmethod
    def _assert_pending_tool_history_carries_tools(messages: list[dict], tools: list[dict] | None, model: str) -> None:
        """Reject pending tool-call traffic without tool definitions."""
        if tools:
            return
        for msg in reversed(messages):
            role = LiteLLMService._normalize_message_role(msg.get("role"))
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
            msg_role = LiteLLMService._normalize_message_role(msg.get("role"))
            if msg_role == "user":
                last_user_index = index
            elif msg_role == "tool":
                tool_call_id = msg.get("tool_call_id")
                if isinstance(tool_call_id, str) and tool_call_id.strip():
                    tool_output_call_ids.add(tool_call_id)

        items: list[Any] = []
        for index, msg in enumerate(messages):
            role = LiteLLMService._normalize_message_role(msg.get("role"))
            content = msg.get("content", "")

            if role == "system":
                developer_item: dict[str, Any] = {
                    "role": "developer",
                    "content": _normalize_responses_input_content(content, model),
                }
                # Carry the cache-breakpoint sidecar onto the developer item so
                # the Anthropic split can read it after conversion; the dispatch
                # strip pass removes it before the provider call on every path.
                offset = msg.get(SYSTEM_CACHE_BREAKPOINT_OFFSET_KEY)
                if offset is not None:
                    developer_item[SYSTEM_CACHE_BREAKPOINT_OFFSET_KEY] = offset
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
        service_tier = _response_service_tier(response, None)
        if service_tier is not None:
            response_metadata["service_tier"] = service_tier
        output = usage_field(response, "output") or []
        self._extract_reasoning_from_output(output, response_metadata)
        reasoning_items = self._encrypted_reasoning_items(output)
        if reasoning_items:
            response_metadata["reasoning_items"] = {"model": model, "items": reasoning_items}
        # Surface provider-reported usage so _wrap_stream_with_metrics can use
        # it instead of manually counting tokens. Cache counters come from the
        # same payload: Anthropic exposes flat cache_{read,creation}_input_tokens
        # fields, and OpenAI nests cached_tokens under a details sub-object. See
        # _extract_cache_tokens for the normalised reader.
        usage = usage_field(response, "usage")
        if usage:
            cache_read, cache_create = _extract_cache_tokens(usage)
            input_tokens = usage_int(usage, "input_tokens", "prompt_tokens")
            output_tokens = usage_int(usage, "output_tokens", "completion_tokens")
            response_metadata["_usage"] = {  # type: ignore[misc]
                "input_tokens": input_tokens,
                "output_tokens": output_tokens,
                "cache_read_tokens": cache_read,
                "cache_creation_tokens": cache_create,
                "reasoning_tokens": _extract_reasoning_tokens(usage),
                "service_tier": service_tier,
            }

    async def _adapt_responses_stream(
        self,
        stream,
        response_metadata: ResponseMetadata,
        *,
        expected_tool_names: set[str] | None = None,
        model: str = "unknown",
        responses_event_heartbeat: _ResponsesEventHeartbeat | None = None,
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

        async for event in stream:
            et = _event_type_value(event)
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
                    yield self._make_stream_chunk(content=released_delta)

            # --- Reasoning summary deltas ---
            elif et in _RESPONSES_REASONING_DELTA_TYPES:
                delta = _responses_string_attr(event, "delta", "reasoning delta")
                yield self._make_stream_chunk(
                    reasoning_content=delta,
                    reasoning_summary_index=getattr(event, "summary_index", None),
                    reasoning_item_id=getattr(event, "item_id", None),
                )

            elif et == _RESPONSES_REFUSAL_DELTA:
                delta = _responses_string_attr(event, "delta", "refusal delta")
                released_delta = public_text_gate.push(delta, event=event)
                if released_delta:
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
                resp = getattr(event, "response", None)
                if resp:
                    self._capture_responses_terminal_metadata(resp, response_metadata, model=model)
            elif et == _RESPONSES_INCOMPLETE:
                saw_terminal_event = True
                resp = getattr(event, "response", None)
                if resp:
                    self._capture_responses_terminal_metadata(resp, response_metadata, model=model)
                flushed_text = public_text_gate.flush()
                if flushed_text:
                    yield self._make_stream_chunk(content=flushed_text)
                yield self._make_stream_chunk(finish_reason="length")
                return
            elif et in _RESPONSES_FAILURE_EVENT_TYPES:
                saw_terminal_event = True
                resp = getattr(event, "response", None)
                if resp:
                    self._capture_responses_terminal_metadata(resp, response_metadata, model=model)
                raise LLMProtocolError(
                    f"Responses stream ended with provider failure event (event_type={et!r}, "
                    f"event={_event_diagnostic(event)})"
                )
            elif et in _RESPONSES_IGNORED_EVENT_TYPES:
                continue
            elif getattr(event, "delta", None) is not None or getattr(event, "item", None) is not None:
                raise LLMProtocolError(
                    f"Unsupported Responses stream event with output payload (event_type={et!r}, "
                    f"event={_event_diagnostic(event)})"
                )

        if not saw_terminal_event:
            raise LLMProtocolError("Responses stream ended without a terminal event")

        # After stream exhaustion, emit accumulated tool calls as a final chunk
        # so Agent.chat() can process them with the same logic it uses today.
        flushed_text = public_text_gate.flush()
        if flushed_text:
            yield self._make_stream_chunk(content=flushed_text)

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
        reasoning_effort: str | None = None,
        reasoning_summary: str | None = None,
        tenant_id: str | None = None,
        response_metadata: ResponseMetadata | None = None,
        service_tier: str | None = None,
        store: bool | None = None,
        model_use_case: str = "chat",
        allow_model_policy_fallback: bool = True,
        require_vision_model: bool = False,
        request_timeout: int | float | None = None,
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

        For models that support reasoning, Responses calls intentionally mirror
        chat-completions defaults for primary chat: omitting
        *reasoning_effort* sends ``DEFAULT_CHAT_REASONING_EFFORT`` in the raw
        LiteLLM ``reasoning`` and ``reasoning_effort`` kwargs. Sub-agent calls
        omit reasoning params by default; pass a sub-agent reasoning override
        when a supported model should reason.
        """
        target_model = model or self.default_model
        effective_request_timeout = _resolve_request_timeout(self.request_timeout, request_timeout)
        if not target_model:
            raise ValueError("Model must be specified")

        if tenant_id is None:
            tenant_id = get_tenant_id()

        if response_metadata is None:
            response_metadata = {}

        requested_model = target_model
        with _diagnostic_span(
            response_metadata,
            _OPEN_MODEL_STREAM_DIAGNOSTIC,
            "model_policy",
            "Model policy",
            input_data={
                "requested_model": requested_model,
                "allow_fallback": allow_model_policy_fallback,
                "require_vision": require_vision_model,
            },
        ) as model_policy_span:
            resolved_model = await resolve_tenant_model(
                tenant_id,
                target_model,
                allow_fallback=allow_model_policy_fallback,
                require_vision=require_vision_model,
            )
            if model_policy_span is not None:
                model_policy_span["result"] = {
                    "requested_model": requested_model,
                    "effective_model": resolved_model.model,
                    "fallback_applied": resolved_model.model != requested_model,
                }
        target_model = resolved_model.model
        # Guard pricing for *every* model entering create_response, not
        # just chainable ones. Non-chainable providers fall through to
        # create_chat_completion below — that path has its own guard,
        # so the double-check is a cheap safety net if a future routing
        # change ever lets a non-chainable model proceed past the
        # dispatch (e.g. a new Responses-API provider that doesn't
        # support previous_response_id). Guard the *resolved* model since
        # BYO tenant policy can remap to a different model with different
        # pricing, and the downstream `compute_cost` uses the resolved name.
        effective_service_tier = service_tier_for_model(service_tier, target_model)
        if self.enable_cost_tracking:
            _require_model_pricing(target_model, service_tier=effective_service_tier)
        _set_diagnostic_fields(
            response_metadata,
            _OPEN_MODEL_STREAM_DIAGNOSTIC,
            operation="responses_api",
            requested_model=requested_model,
            effective_model=target_model,
            model_provider=get_model_provider(target_model),
            service_tier=effective_service_tier,
            model_use_case=model_use_case,
            stream=stream,
        )

        # Non-Responses-API providers (Anthropic/Gemini/DeepSeek/Bedrock/OpenRouter)
        # use chat completions: LiteLLM's Responses→chat bridge drops
        # provider-native reasoning payloads on input — Anthropic
        # thinking_blocks lose their signatures, silently downgrading
        # extended thinking after turn 1. response_metadata is NOT
        # forwarded; it carries Responses-API-only fields (response_id,
        # response.completed reasoning_summary) and ResponseChainManager
        # is a no-op outside RESPONSE_CHAINING_PROVIDERS. Dispatch here,
        # before
        # tenant/budget so create_chat_completion's own gate runs once.
        if not self._supports_previous_response_id(target_model):
            self._assert_pending_tool_history_carries_tools(messages, tools, target_model)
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
                reasoning_effort=reasoning_effort,
                tenant_id=tenant_id,
                service_tier=service_tier,
                model_use_case=model_use_case,
                allow_model_policy_fallback=False,
                require_vision_model=False,
                request_timeout=effective_request_timeout,
                _resolved_model=resolved_model,
                response_metadata=response_metadata,
            )

        # Heal stale shared httpx (cached AsyncOpenAI may carry a closed http_client).
        install_shared_http_client(_litellm_any)

        previous_response_id = response_metadata.get("previous_response_id")

        with _diagnostic_span(
            response_metadata,
            _OPEN_MODEL_STREAM_DIAGNOSTIC,
            "input_tool_conversion",
            "Input/tool conversion",
            input_data={"message_count": len(messages), "tool_count": len(tools or [])},
        ) as conversion_span:
            normalized_messages: list[dict[str, Any]] = []
            for i, msg in enumerate(messages):
                if not isinstance(msg, dict):
                    raise ValueError(f"Message {i} must be a dictionary, got {type(msg)}: {msg}")

                role = msg.get("role")
                if not role:
                    raise ValueError(f"Message {i} missing required 'role' field: {msg}")

                if hasattr(role, "value"):
                    role = role.value  # type: ignore[assignment]

                if not isinstance(role, str):
                    raise ValueError(f"Message {i} role must be string, got {type(role)}: {role}")

                normalized_message = dict(msg)
                normalized_message["role"] = role
                if role != "user" and "name" in normalized_message:
                    normalized_message.pop("name", None)
                # Internal hydration-retention marker on parent-agent continuation
                # injections; never a provider field.
                normalized_message.pop(INJECTED_CONTINUATION_KEY, None)
                normalized_messages.append(normalized_message)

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
            if not use_previous:
                api_input = _apply_anthropic_prompt_cache(api_input, target_model)
                api_input = _apply_anthropic_history_cache(api_input, target_model)
            # Strip the internal cache-breakpoint sidecar on every path (the
            # Anthropic split already drops it; this covers the non-Anthropic and
            # ``use_previous`` paths) so no provider receives the internal key.
            api_input = _strip_system_cache_breakpoint_offset(api_input)

            params: dict[str, Any] = {
                "model": target_model,
                "input": api_input,
                "stream": stream,
                "timeout": effective_request_timeout,
            }

            if temperature is not None:
                temperature = normalize_temperature_for_model(target_model, temperature)

            spec = get_model_spec(target_model)
            has_variable_temperature = spec is None or spec.min_temperature != spec.max_temperature
            if has_variable_temperature:
                params["temperature"] = temperature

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
                )
                if tool_choice:
                    params["tool_choice"] = tool_choice

            params.update(
                _optional_generation_params(
                    max_tokens=max_tokens,
                    top_p=top_p,
                    frequency_penalty=frequency_penalty,
                    presence_penalty=presence_penalty,
                    stop=stop,
                    seed=seed,
                    max_tokens_key="max_output_tokens",
                )
            )

            text_params: dict[str, Any] = {}
            if response_format is not None:
                _require_supported_response_format(response_format, target_model)
                text_params["format"] = to_responses_text_format(response_format)
            mapped_verbosity = map_text_verbosity_for_model(verbosity, target_model)
            if mapped_verbosity is not None:
                text_params["verbosity"] = mapped_verbosity
            if text_params:
                params["text"] = text_params

            if effective_service_tier is not None:
                params["service_tier"] = effective_service_tier

            # ``store`` controls whether OpenAI retains the response for
            # ``previous_response_id`` chaining. Omit it by default so provider
            # behavior remains compatible; set LLM_RESPONSES_STORE explicitly when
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
                model_use_case=model_use_case,
            )
            if prompt_cache_key is not None:
                params["prompt_cache_key"] = prompt_cache_key

            # Primary chat defaults to low reasoning; sub-agent calls leave
            # reasoning unset unless the caller provides a sub-agent override.
            # OpenAI also receives a reasoning summary request when reasoning is
            # enabled so streamed summary deltas become visible when emitted.
            effective_reasoning_effort = _effective_reasoning_effort(reasoning_effort, model_use_case)
            if effective_reasoning_effort is not None:
                mapped = map_reasoning_effort_for_model(effective_reasoning_effort, target_model)
                if mapped is not None:
                    effective_summary = reasoning_summary or "auto"
                    params["reasoning"] = {"effort": mapped, "summary": effective_summary}
                    params["reasoning_effort"] = mapped
            if conversion_span is not None:
                conversion_span["result"] = {
                    "message_count": len(normalized_messages),
                    "input_item_count": len(api_input) if isinstance(api_input, list) else 1,
                    "tool_count": len(params.get("tools", []) or []),
                    "uses_previous_response_id": bool(use_previous),
                    "has_response_format": response_format is not None,
                }

        with _diagnostic_span(
            response_metadata,
            _OPEN_MODEL_STREAM_DIAGNOSTIC,
            "credential_capacity_reservation",
            "Credential/capacity reservation",
        ) as governance_span:
            credential_params = await _resolve_litellm_credentials_with_governance(
                tenant_id,
                context=context,
                target_model=target_model,
            )
            if governance_span is not None:
                governance_span["result"] = {
                    "credential_param_count": len(getattr(credential_params, "params", {}) or {}),
                    "capacity_reserved": bool(tenant_id),
                }
        params.update(credential_params.params)
        params = _strip_unsupported_litellm_params(
            params,
            model_name=target_model,
            candidate_params=_OPTIONAL_CHAT_PARAMS_TO_PREFLIGHT - {"response_format"},
        )

        params["drop_params"] = True

        request_start = time.perf_counter()
        reasoning_param = params.get("reasoning")
        sent_reasoning_effort = params.get("reasoning_effort")
        with _diagnostic_span(
            response_metadata,
            _OPEN_MODEL_STREAM_DIAGNOSTIC,
            "llmobs_setup",
            "LLMObs setup",
        ) as llmobs_setup_span:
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
            if llmobs_setup_span is not None:
                llmobs_setup_span["result"] = {
                    "payload_capture_enabled": bool(llmobs_prompt or llmobs_input_data),
                    "tag_count": len(llmobs_tags),
                }
        _set_diagnostic_fields(
            response_metadata,
            _OPEN_MODEL_STREAM_DIAGNOSTIC,
            effective_model=target_model,
            service_tier=effective_service_tier,
            prompt_cache_key=prompt_cache_key,
            reasoning_effort=sent_reasoning_effort,
            uses_previous_response_id=bool(previous_response_id),
            tool_count=len(params.get("tools", []) or []),
        )
        llmobs_span_handle: LLMObsSpanHandle | None = None
        _resp_span_cm = None
        logger.info(
            f"Starting responses-api request to '{target_model}' "
            f"(previous_response_id={'yes' if previous_response_id else 'no'}, "
            f"reasoning={reasoning_param})",
        )

        if not stream:
            with _redacted_provider_span("llm.response", resource=target_model, tags=llmobs_tags) as _resp_span:
                try:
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
                            # Non-streaming: inherit ``litellm.num_retries``
                            # like the non-stream chat path. The slot is
                            # scoped to this single await, so retries/backoff
                            # don't pin it beyond this call.
                            result = await _litellm_any.aresponses(**params)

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
                    actual_service_tier = provider_reported_service_tier or effective_service_tier
                    if actual_service_tier is not None:
                        response_metadata["service_tier"] = actual_service_tier
                    self._extract_reasoning_from_output(usage_field(result, "output") or [], response_metadata)

                    usage = usage_field(result, "usage")
                    input_tokens = usage_int(usage, "input_tokens", "prompt_tokens") if usage else 0
                    output_tokens = usage_int(usage, "output_tokens", "completion_tokens") if usage else 0
                    cache_read_tokens, cache_creation_tokens = _extract_cache_tokens(usage)
                    reasoning_tokens = _extract_reasoning_tokens(usage)
                    total_tokens = input_tokens + output_tokens

                    total_cost: float | None = None
                    input_cost: float | None = None
                    output_cost: float | None = None
                    usage_input_cost = 0.0
                    cached_cost = 0.0
                    cache_write_cost = 0.0
                    pricing_version = get_pricing_version()
                    pricing_basis: dict[str, Any] = {}
                    cost_accounting_failed = False
                    if self.enable_cost_tracking and total_tokens > 0:
                        non_cached_input = max(0, input_tokens - cache_read_tokens - cache_creation_tokens)
                        cost_model = _response_model_name(result, target_model)
                        breakdown, cost_accounting_failed = _cost_breakdown_with_requested_floor(
                            model_name=cost_model,
                            requested_model_name=target_model,
                            input_tokens=non_cached_input,
                            output_tokens=output_tokens,
                            cached_tokens=cache_read_tokens,
                            cache_write_tokens=cache_creation_tokens,
                            service_tier=actual_service_tier,
                            cache_write_ttl=_cache_write_ttl_for_pricing(cost_model, cache_creation_tokens),
                        )
                        if cost_accounting_failed:
                            logger.warning(
                                f"Responses cost accounting fell back for provider model '{cost_model}' "
                                f"requested as '{target_model}'",
                                event="llm.cost_computation.pricing_missing",
                                data={"model": cost_model, "requested_model": target_model, "tenant_id": tenant_id},
                            )
                        if breakdown is not None:
                            input_cost = (
                                breakdown["input_cost_usd"]
                                + breakdown["cached_cost_usd"]
                                + breakdown["cache_write_cost_usd"]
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
                            )
                        elif cost_accounting_failed:
                            raise ModelPricingMissingError(cost_model)

                    usage_recorded = await _record_llm_usage_event(
                        tenant_id=tenant_id,
                        context=context,
                        model=target_model,
                        input_tokens=int(input_tokens or 0),
                        output_tokens=int(output_tokens or 0),
                        cached_tokens=int(cache_read_tokens or 0),
                        cache_write_tokens=int(cache_creation_tokens or 0),
                        reasoning_tokens=int(reasoning_tokens or 0),
                        input_cost_usd=float(usage_input_cost),
                        output_cost_usd=float(output_cost or 0.0),
                        cached_cost_usd=float(cached_cost),
                        cache_write_cost_usd=float(cache_write_cost),
                        total_cost_usd=float(total_cost or 0.0),
                        pricing_version=pricing_version,
                        pricing_basis=pricing_basis,
                        duration_ms=int(request_duration * 1000),
                        success=True,
                        metadata={
                            "operation": "responses_api",
                            "stream": False,
                            "reasoning_effort": sent_reasoning_effort,
                            "model_use_case": model_use_case,
                        },
                    )

                    if usage_recorded:
                        await record_spend_after_usage(
                            tenant_id=tenant_id,
                            user_id=_resolve_usage_user_id(context),
                            cost=total_cost,
                            model=target_model,
                            operation="responses_api",
                        )

                    if context is not None and hasattr(context, "add_llm_metrics"):
                        self._record_context_metrics(
                            context,
                            model=target_model,
                            input_tokens=input_tokens,
                            output_tokens=output_tokens,
                            total_tokens=total_tokens,
                            cost=total_cost or 0.0,
                            reasoning_effort=sent_reasoning_effort,
                            label="non-stream-responses",
                            cache_read_tokens=cache_read_tokens,
                            cache_creation_tokens=cache_creation_tokens,
                            input_cost_usd=float(usage_input_cost),
                            output_cost_usd=float(output_cost or 0.0),
                            cached_cost_usd=float(cached_cost),
                            cache_write_cost_usd=float(cache_write_cost),
                            total_cost_usd=float(total_cost or 0.0),
                        )

                    _resp_span.set_tag("llm.ttft_seconds", request_duration)
                    _resp_span.set_tag("llm.input_tokens", input_tokens)
                    _resp_span.set_tag("llm.output_tokens", output_tokens)
                    if total_cost is not None:
                        _resp_span.set_tag("llm.cost", total_cost)

                    histograms: dict[str, float] = {
                        "llm.ttft_seconds": request_duration,
                        "llm.input_tokens": input_tokens,
                        "llm.output_tokens": output_tokens,
                        "llm.cache_read_tokens": cache_read_tokens,
                        "llm.cache_creation_tokens": cache_creation_tokens,
                    }
                    if total_cost is not None:
                        histograms["llm.cost"] = total_cost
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
                                },
                                metrics=build_metrics(
                                    input_tokens=input_tokens,
                                    output_tokens=output_tokens,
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
                except (asyncio.CancelledError, Exception) as e:
                    redacted_exc_info = _redacted_provider_exc_info(e)
                    if llmobs_span_handle is not None:
                        finish_llm_span(llmobs_span_handle, exc_info=redacted_exc_info)
                    if use_previous and self._is_missing_previous_response_error(e, previous_response_id):
                        await _record_llm_usage_event(
                            tenant_id=tenant_id,
                            context=context,
                            model=target_model,
                            input_tokens=0,
                            output_tokens=0,
                            cached_tokens=0,
                            cache_write_tokens=0,
                            duration_ms=int((time.perf_counter() - request_start) * 1000),
                            success=False,
                            error_type=type(e).__name__,
                            metadata={
                                "operation": "responses_api",
                                "stream": False,
                                "reasoning_effort": sent_reasoning_effort,
                                "invalid_previous_response_id": True,
                                "model_use_case": model_use_case,
                            },
                        )
                        raise InvalidPreviousResponseIdError(
                            model=target_model,
                            previous_response_id=previous_response_id,
                            cause=e,
                        ) from e
                    await _record_llm_usage_event(
                        tenant_id=tenant_id,
                        context=context,
                        model=target_model,
                        input_tokens=0,
                        output_tokens=0,
                        cached_tokens=0,
                        cache_write_tokens=0,
                        duration_ms=int((time.perf_counter() - request_start) * 1000),
                        success=False,
                        error_type=type(e).__name__,
                        metadata={
                            "operation": "responses_api",
                            "stream": False,
                            "reasoning_effort": sent_reasoning_effort,
                            "model_use_case": model_use_case,
                        },
                    )
                    redacted_error = _redact_provider_diagnostic(e)
                    logger.error(f"Responses API non-stream request failed for '{target_model}': {redacted_error}")
                    raise

        try:
            _resp_span_cm = start_span(
                "llm.response",
                resource=target_model,
                tags=llmobs_tags,
            )
            _resp_span = _resp_span_cm.__enter__()
            with annotation_context(prompt=llmobs_prompt):
                with _diagnostic_span(
                    response_metadata,
                    _OPEN_MODEL_STREAM_DIAGNOSTIC,
                    "llmobs_stream_setup",
                    "LLMObs stream setup",
                ):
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
                        with _diagnostic_span(
                            response_metadata,
                            _OPEN_MODEL_STREAM_DIAGNOSTIC,
                            "provider_stream_open",
                            "Provider stream open",
                            input_data={"operation": "responses_api", "model": target_model},
                        ):
                            raw_stream = await _litellm_any.aresponses(
                                **params,
                                num_retries=0,
                            )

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
                        adapted = self._adapt_responses_stream(
                            _slot.slot_stream,
                            response_metadata,
                            expected_tool_names=expected_tool_names,
                            model=target_model,
                            responses_event_heartbeat=responses_event_heartbeat,
                        )
                        metrics_stream = self._wrap_stream_with_metrics(
                            adapted,
                            messages,
                            target_model,
                            context,
                            stream,
                            request_start,
                            reasoning_effort=sent_reasoning_effort,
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
                            model_use_case=model_use_case,
                        )

                        async def _cleanup_unstarted_responses_stream() -> None:
                            await _release_budget_reservation_for_unstarted_stream(
                                tenant_id,
                                _resolve_usage_user_id(context),
                                operation="responses",
                            )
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
        except (asyncio.CancelledError, Exception) as e:
            redacted_exc_info = _redacted_provider_exc_info(e)
            if _resp_span_cm is not None:
                with contextlib.suppress(Exception):
                    _resp_span_cm.__exit__(*redacted_exc_info)
            if llmobs_span_handle is not None:
                finish_llm_span(llmobs_span_handle, exc_info=redacted_exc_info)
            if use_previous and self._is_missing_previous_response_error(e, previous_response_id):
                await _record_llm_usage_event(
                    tenant_id=tenant_id,
                    context=context,
                    model=target_model,
                    input_tokens=0,
                    output_tokens=0,
                    cached_tokens=0,
                    cache_write_tokens=0,
                    duration_ms=int((time.perf_counter() - request_start) * 1000),
                    success=False,
                    error_type=type(e).__name__,
                    metadata={
                        "operation": "responses_api",
                        "stream": True,
                        "reasoning_effort": sent_reasoning_effort,
                        "invalid_previous_response_id": True,
                        "model_use_case": model_use_case,
                    },
                )
                logger.warning(
                    f"Responses API previous_response_id {previous_response_id!r} was not found for {target_model!r}"
                )
                raise InvalidPreviousResponseIdError(
                    model=target_model,
                    previous_response_id=previous_response_id,
                    cause=e,
                ) from e
            await _record_llm_usage_event(
                tenant_id=tenant_id,
                context=context,
                model=target_model,
                input_tokens=0,
                output_tokens=0,
                cached_tokens=0,
                cache_write_tokens=0,
                duration_ms=int((time.perf_counter() - request_start) * 1000),
                success=False,
                error_type=type(e).__name__,
                metadata={
                    "operation": "responses_api",
                    "stream": True,
                    "reasoning_effort": sent_reasoning_effort,
                    "model_use_case": model_use_case,
                },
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
        reasoning_effort: str | None = None,
        tenant_id: str | None = None,
        model_use_case: str = "batch",
        cancellation_token: asyncio.Event | None = None,
        usage_event_keys: list[str | None] | None = None,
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
                        reasoning_effort=reasoning_effort,
                        tenant_id=tenant_id,
                        model_use_case=model_use_case,
                        usage_event_key=usage_event_key,
                    )

                    # Extract content and usage
                    content: str | None = None
                    usage: dict | None = None
                    cost: float | None = None

                    try:
                        if hasattr(result, "choices") and result.choices:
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

                            # Calculate cost. ``create_chat_completion`` ran
                            # ``_require_model_pricing`` against the resolved
                            # model before the provider call, so the resolved
                            # model is guaranteed priced here — the only way
                            # this lookup misses is provider-returned-name
                            # drift (e.g. ``gpt-4o-2024-08-06`` for a
                            # ``gpt-4o`` request). Degrade to ``cost = None``
                            # rather than discarding the successful provider
                            # response (which has already had its spend
                            # recorded inside ``create_chat_completion``).
                            if self.enable_cost_tracking:
                                prompt_tokens_val = usage["prompt_tokens"] or 0
                                completion_tokens_val = usage["completion_tokens"] or 0
                                cache_read, cache_creation = _extract_cache_tokens(usage_obj)
                                non_cached_input = max(0, prompt_tokens_val - cache_read - cache_creation)
                                used_model = getattr(result, "model", model) or model
                                try:
                                    cost = compute_cost(
                                        model_name=used_model,
                                        input_tokens=non_cached_input,
                                        output_tokens=completion_tokens_val,
                                        cached_tokens=cache_read,
                                        cache_write_tokens=cache_creation,
                                        cache_write_ttl=_cache_write_ttl_for_pricing(used_model, cache_creation),
                                    )["total_cost_usd"]
                                except KeyError:
                                    if get_model_provider(used_model, default="") != BEDROCK_PROVIDER_ID:
                                        logger.warning(
                                            "Batch completion priced provider response under "
                                            f"unrecognized model name {used_model!r} (requested {model!r}); "
                                            "returning result with cost=None"
                                        )
                                    cost = None
                        elif isinstance(result, dict) and result.get("usage"):
                            usage = result.get("usage")
                    except (ConnectionError, TimeoutError, ValueError, RuntimeError):
                        usage = None

                    return {
                        "success": True,
                        "content": content,
                        "usage": usage,
                        "cost": cost,
                        "model": getattr(result, "model", model) or model,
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
