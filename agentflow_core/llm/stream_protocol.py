# pyright: reportArgumentType=false, reportOptionalMemberAccess=false
"""Validate provider output and separate public text, reasoning and tool calls."""

from __future__ import annotations

from collections.abc import Iterator
import contextlib
from dataclasses import dataclass
import hashlib
import json
import re
from typing import Any

from agentflow_core.llm.model_registry import (
    get_model_provider,
    get_model_spec,
)
from agentflow_core.llm.providers.errors import LLMProtocolError
from agentflow_core.llm.usage_helpers import (
    usage_field,
    usage_int,
)
from agentflow_core.observability import tracing
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.provider_catalog.provider_ids import BEDROCK_PROVIDER_ID
from agentflow_core.security.redaction import redact_text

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
    span_cm = tracing.start_span(*args, **kwargs)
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
