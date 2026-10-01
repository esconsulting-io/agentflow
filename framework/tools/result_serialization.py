"""
Tool result serialization helpers.

This module centralizes JSON-safe serialization for tool outputs so the same
logic is used across event streaming and REST responses (via safe_json_serialize),
and for tool messages persisted into conversation history (via JSON strings).
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
import json
import os
import re
from typing import Any

from framework.artifacts.markers import ARTIFACT_ID_PATTERN
from framework.knowledge.kb_search_model_view import (
    KB_SEARCH_TOOL_NAME,
    build_kb_search_model_view,
    is_kb_search_result,
)
from framework.llm.litellm_service import _litellm_token_counter
from framework.llm.model_registry import get_model_context_window
from framework.logging.enhanced_logger import get_logger
from framework.models.core_models import ToolResponse
from framework.security.redaction import redact_text
from framework.utils.sse import safe_json_serialize

logger = get_logger()

MAX_ERROR_LENGTH = 10_000
KEEP_CHARS = 5_000
MAX_TOOL_HISTORY_RESULT_CHARS = int(os.getenv("AGENTFLOW_TOOL_HISTORY_MAX_CHARS", "100000"))
HISTORY_RESULT_BUDGET_CHARS = max(2048, MAX_TOOL_HISTORY_RESULT_CHARS // 2)
HISTORY_RESULT_PREVIEW_CHARS = min(12_000, max(1024, MAX_TOOL_HISTORY_RESULT_CHARS // 4))
MAX_HISTORY_CONTAINER_ITEMS = 50
MAX_HISTORY_CONTAINER_KEYS = 80
TRUNCATED_TOOL_RESULT_TYPE = "tool_result_truncated_preview"
TRUNCATED_TOOL_RESULT_SCHEMA_VERSION = 1
_COMPACT_ERROR_RESULT_KEYS = frozenset({"error_message", "error_type", "retryable"})
VALID_RETRIEVAL_SOURCES = frozenset({"tool_response", "sub_agent_response"})
KB_DOCUMENT_CONTEXT_WINDOW_FRACTION = 0.25
KB_DOCUMENT_RESPONSE_RESERVE_FRACTION = 0.10
KB_DOCUMENT_MESSAGE_OVERHEAD_TOKENS = 256
# Readers page their source in windows of at most this many characters (about 8k tokens of prose).
READ_PAGE_CHARS = 32_000
_KB_DOCUMENT_PAGE_HEADER = re.compile(
    r"(?:\*\*Next:\*\* start_line=\d+\n)?"
    r"\*\*Lines:\*\* (?P<start>\d+)-(?P<end>\d+) of (?P<total>\d+)\n\n\*\*Content:\*\*\n"
)
_KB_DOCUMENT_PAGE_TRAILER = re.compile(r"\n\n\*\*Next:\*\* start_line=\d+\Z")
_RETRIEVAL_SOURCE_WITHOUT_HINT_ERROR = (
    "retrieval_source requires include_retrieval_hint=True; "
    "only pass retrieval_source when a retrieval hint should be emitted."
)


class ToolResultContractError(ValueError):
    """Raised when a reserved tool-result field violates its exact contract."""


def tool_result_artifact_ids(result: Any) -> list[str] | None:
    """Return the exact reserved artifact IDs, rejecting malformed values."""
    if not isinstance(result, dict) or "artifact_ids" not in result:
        return None
    artifact_ids = result["artifact_ids"]
    if not isinstance(artifact_ids, list) or not all(
        isinstance(artifact_id, str) and ARTIFACT_ID_PATTERN.fullmatch(artifact_id) for artifact_id in artifact_ids
    ):
        raise ToolResultContractError("artifact_ids must be a list of canonical art_ IDs")
    return artifact_ids


def validate_retrieval_source(retrieval_source: str) -> str:
    if retrieval_source not in VALID_RETRIEVAL_SOURCES:
        raise ValueError(f"Unsupported retrieval source: {retrieval_source!r}")
    return retrieval_source


def completed_without_output_tool_result(tool_name: str | None) -> dict[str, Any]:
    note = (
        f"Tool '{tool_name}' completed without returning any output."
        if tool_name
        else "Tool completed without returning any output."
    )
    return {
        "status": "completed",
        "result": None,
        "note": note,
    }


class _HistoryBudget:
    def __init__(self, max_chars: int) -> None:
        self.remaining = max_chars
        self.truncated = False

    def consume(self, amount: int) -> bool:
        if self.remaining <= 0:
            self.truncated = True
            return False
        self.remaining -= max(0, amount)
        if self.remaining < 0:
            self.truncated = True
            return False
        return True


def _truncate_head_tail(text: str) -> str:
    """Keep the first and last KEEP_CHARS of a long string.

    Error beginnings typically contain the error type/message; endings
    contain the deepest stack frames.  Both matter for diagnosis.
    """
    if len(text) <= MAX_ERROR_LENGTH:
        return text
    omitted = len(text) - (KEEP_CHARS * 2)
    return f"{text[:KEEP_CHARS]}\n\n... [{omitted} characters truncated] ...\n\n{text[-KEEP_CHARS:]}"


def _is_compact_error_result(result: Any) -> bool:
    return (
        isinstance(result, dict)
        and "error_message" in result
        and "error_type" in result
        and set(result).issubset(_COMPACT_ERROR_RESULT_KEYS)
    )


def tool_result_to_jsonable(result: Any) -> Any:
    """Convert a tool result to a JSON-serializable Python structure."""
    return safe_json_serialize(result)


def model_visible_tool_result(result: Any, *, tool_name: str | None) -> Any:
    """Return the part of a successful tool result the model reads.

    The streamed and persisted tool output stays the full result for the UI.
    A knowledge-base search is projected onto its model view; every other tool
    result is already what the model reads. A retrieval outcome that is not a
    search result -- the completed-without-output marker, a cancellation, a
    denial, a size-capped preview -- passes through unchanged, as does a search
    result the view cannot project, so the model reads the raw bounded result
    it read before the view existed rather than a serialization failure. Both
    decisions depend only on the result, so a live turn and its replay render
    the same bytes. Callers pass only successful results: a failed call's error
    payload reaches the model as the error it is.
    """
    if tool_name != KB_SEARCH_TOOL_NAME:
        return result
    # The JSON form is what persists and replays; rendering from it keeps the
    # live message and the rebuilt one on the same path.
    jsonable = tool_result_to_jsonable(result)
    if not is_kb_search_result(jsonable):
        return jsonable
    try:
        return build_kb_search_model_view(jsonable)
    except Exception as exc:  # noqa: BLE001 - the raw result is always a valid rendering
        logger.warning(
            f"KB search model view failed; rendering the raw result: {exc}",
            event="tool_result.kb_model_view_failed",
            data={"tool_name": tool_name, "error_type": type(exc).__name__},
        )
        return jsonable


def _truncate_for_history(text: str, budget: _HistoryBudget) -> str:
    if len(text) <= HISTORY_RESULT_PREVIEW_CHARS and budget.consume(len(text)):
        return text
    budget.truncated = True
    omitted = max(0, len(text) - HISTORY_RESULT_PREVIEW_CHARS)
    return f"{text[:HISTORY_RESULT_PREVIEW_CHARS]}\n\n... [{omitted} characters truncated] ..."


def _bound_value_for_history(value: Any, budget: _HistoryBudget, *, depth: int = 0) -> Any:
    if value is None or isinstance(value, bool):
        budget.consume(4)
        return value
    if isinstance(value, (int, float)):
        budget.consume(len(str(value)))
        return value
    if isinstance(value, str):
        return _truncate_for_history(value, budget)
    if depth >= 6:
        budget.truncated = True
        return f"<{type(value).__name__}>"

    if isinstance(value, dict):
        output: dict[str, Any] = {}
        # Key order is not part of a result: a persisted result comes back from
        # JSONB in a different order than the tool produced it. Walking keys in
        # a fixed order keeps a truncated preview's surviving keys identical
        # for the live result and its replay.
        items = sorted(value.items(), key=lambda item: str(item[0]))
        scalar_items = [(key, item) for key, item in items if not isinstance(item, (dict, list, tuple, set))]
        container_items = [(key, item) for key, item in items if isinstance(item, (dict, list, tuple, set))]
        ordered_items = scalar_items + container_items
        for index, (raw_key, raw_item) in enumerate(ordered_items):
            if index >= MAX_HISTORY_CONTAINER_KEYS or not budget.consume(len(str(raw_key)) + 8):
                budget.truncated = True
                output["__omitted_keys__"] = len(ordered_items) - len(output)
                break
            output[str(raw_key)] = _bound_value_for_history(raw_item, budget, depth=depth + 1)
        return output

    if isinstance(value, (list, tuple, set)):
        items = list(value)
        output_list: list[Any] = []
        for index, raw_item in enumerate(items):
            if index >= MAX_HISTORY_CONTAINER_ITEMS or budget.remaining <= 0:
                budget.truncated = True
                return {
                    "preview": output_list,
                    "total_items": len(items),
                    "omitted_items": len(items) - index,
                }
            output_list.append(_bound_value_for_history(raw_item, budget, depth=depth + 1))
        return output_list

    return safe_json_serialize(value)


def _retrieval_hint_for_history(
    *,
    tool_call_id: str | None,
    include_retrieval_hint: bool,
    retrieval_source: str | None,
) -> dict[str, str] | None:
    if retrieval_source is not None and not include_retrieval_hint:
        raise ValueError(_RETRIEVAL_SOURCE_WITHOUT_HINT_ERROR)
    if not include_retrieval_hint or not tool_call_id or retrieval_source is None:
        return None
    # get_cached_result's only parameter is cache_id; it resolves a tool_call_id
    # value from persisted execution response output_data. Live callers that
    # expose the hint before the async outbox applies must ensure missing rows
    # produce a retryable response instead of a hard failure.
    return {
        "tool": "get_cached_result",
        "source": validate_retrieval_source(retrieval_source),
        "cache_id": tool_call_id,
    }


def _bound_payload_for_history(
    payload: Any,
    *,
    tool_name: str | None,
    tool_call_id: str | None,
    include_retrieval_hint: bool,
    retrieval_source: str | None,
) -> Any:
    bounded, truncated = _bound_payload_value_for_history(payload)
    if not truncated:
        return bounded

    logger.info(
        f"Tool result for '{tool_name or 'unknown'}' exceeded the LLM-history size limit; serialized a bounded preview",
        event="tool_result.history_truncated",
        data={
            "tool_name": tool_name,
            "tool_call_id": tool_call_id,
            "has_retrieval_hint": bool(include_retrieval_hint and tool_call_id and retrieval_source is not None),
            "max_history_chars": MAX_TOOL_HISTORY_RESULT_CHARS,
            "budget_chars": HISTORY_RESULT_BUDGET_CHARS,
            "preview_chars": HISTORY_RESULT_PREVIEW_CHARS,
        },
    )
    result: dict[str, Any] = {
        "tool_result_type": TRUNCATED_TOOL_RESULT_TYPE,
        "tool_result_schema_version": TRUNCATED_TOOL_RESULT_SCHEMA_VERSION,
        "tool_result_truncated": True,
        "reason": "Tool result exceeded the LLM-history size limit.",
        "tool_name": tool_name,
        "preview": bounded,
    }
    retrieval_hint = _retrieval_hint_for_history(
        tool_call_id=tool_call_id,
        include_retrieval_hint=include_retrieval_hint,
        retrieval_source=retrieval_source,
    )
    if retrieval_hint is not None:
        result["retrieval"] = retrieval_hint
    artifact_ids = tool_result_artifact_ids(payload)
    if artifact_ids is not None:
        result["artifact_ids"] = artifact_ids
    return result


def _bound_payload_value_for_history(payload: Any) -> tuple[Any, bool]:
    """Return the serializer's bounded value and whether it lost content."""
    artifact_ids = tool_result_artifact_ids(payload)
    artifact_ids_chars = len(json.dumps(artifact_ids)) if artifact_ids is not None else 0
    payload_to_bound = (
        {key: value for key, value in payload.items() if key != "artifact_ids"} if artifact_ids is not None else payload
    )

    if payload is None or isinstance(payload, (bool, int, float)):
        return payload, False
    if isinstance(payload, str):
        budget = _HistoryBudget(max(0, HISTORY_RESULT_BUDGET_CHARS - artifact_ids_chars))
        bounded = _truncate_for_history(payload, budget)
        if not budget.truncated:
            return bounded, False
    else:
        budget = _HistoryBudget(max(0, HISTORY_RESULT_BUDGET_CHARS - artifact_ids_chars))
        bounded = _bound_value_for_history(payload_to_bound, budget)
        if not budget.truncated:
            if artifact_ids is not None:
                bounded["artifact_ids"] = artifact_ids
            return bounded, False
    return bounded, True


def tool_result_fits_history(result: Any) -> bool:
    """Whether history serialization can preserve this result completely."""
    _, truncated = _bound_payload_value_for_history(result)
    return not truncated


def largest_fitting_window(
    text: str,
    offset: int,
    render: Callable[[int], str],
    *,
    fits: Callable[[str], bool] = tool_result_fits_history,
    cap: int = READ_PAGE_CHARS,
) -> int:
    """Return the end of the largest page ``text[offset:end]`` (at most ``cap`` characters) whose rendering fits.

    ``render(end)`` renders the page ending at ``end``; ``fits`` is the history predicate the rendered page must
    satisfy, by default the one history serialization applies, so a page always enters history whole. Unless the
    page reaches the end of ``text``, it ends after the last newline in its second half (otherwise it is cut raw), so
    every page advances and continuation offsets stay line-aligned.
    """
    limit = min(len(text), offset + cap)
    if limit <= offset:
        return offset
    if fits(render(limit)):
        end = limit
    else:
        if not fits(render(offset + 1)):
            raise ValueError("No page of the source fits in history alongside its header")
        low, high = offset + 1, limit - 1
        while low < high:
            middle = (low + high + 1) // 2
            if fits(render(middle)):
                low = middle
            else:
                high = middle - 1
        end = low
    if end < len(text):
        newline = text.rfind("\n", offset + (end - offset) // 2, end)
        if newline >= 0:
            end = newline + 1
    return end


@dataclass(frozen=True)
class _ContextBoundToolResult:
    """A string already token-bounded for the next model request."""

    value: str
    error_type: str | None = None


def kb_document_context_budget_unavailable() -> _ContextBoundToolResult:
    """Return a compact failure when safe token accounting is unavailable."""
    return _ContextBoundToolResult(
        "The document could not be loaded safely because the model context budget could not be determined. "
        "Try again with a smaller max_lines value.",
        error_type="ContextBudgetUnavailable",
    )


def fit_kb_document_result_to_context_window(
    result: str,
    *,
    model: str,
    occupied_context_tokens: int = 0,
    response_reserve_tokens: int | None = None,
) -> _ContextBoundToolResult | str:
    """Fit a KB source result to the safe room remaining for the next request."""
    try:
        context_window = get_model_context_window(model)
    except Exception:  # noqa: BLE001 - never inject an unmeasured document
        return kb_document_context_budget_unavailable()
    if context_window is None:
        return kb_document_context_budget_unavailable()
    response_reserve = max(
        int(context_window * KB_DOCUMENT_RESPONSE_RESERVE_FRACTION),
        response_reserve_tokens or 0,
    )
    available_tokens = context_window - occupied_context_tokens - response_reserve - KB_DOCUMENT_MESSAGE_OVERHEAD_TOKENS
    token_budget = min(int(context_window * KB_DOCUMENT_CONTEXT_WINDOW_FRACTION), available_tokens)
    if token_budget <= 0:
        return _ContextBoundToolResult(
            "The document could not be loaded into the model context because this conversation "
            "leaves no safe room for it. Start a new conversation or use a model with a larger context window.",
            error_type="ContextBudgetExceeded",
        )

    def _tokens(value: str) -> int:
        return _litellm_token_counter(model=model, text=json.dumps(value, ensure_ascii=False))

    try:
        result_tokens = _tokens(result)
    except Exception:  # noqa: BLE001 - never inject an unmeasured document
        return kb_document_context_budget_unavailable()
    if result_tokens <= token_budget:
        return _ContextBoundToolResult(result)

    page_header = _KB_DOCUMENT_PAGE_HEADER.search(result)
    if page_header is None:
        return _ContextBoundToolResult(
            "The document page could not be safely truncated because its pagination metadata was missing. "
            "Try again with a smaller max_lines value.",
            error_type="ContextBudgetUnavailable",
        )

    # Estimate a prefix, align it to a complete extracted line, and publish the
    # exact next start_line in the header and as the last line. Head/tail previews
    # would make the omitted middle unrecoverable because the source tool's
    # original continuation advances past it.
    trailer = _KB_DOCUMENT_PAGE_TRAILER.search(result)
    content_end = trailer.start() if trailer is not None else len(result)
    keep_chars = max(1, int(len(result) * token_budget / result_tokens * 0.95))
    while keep_chars > 0:
        cut = result.rfind("\n", page_header.end(), min(keep_chars, content_end))
        if cut <= page_header.end():
            keep_chars //= 2
            continue
        retained_line_count = result[page_header.end() : cut].count("\n") + 1
        next_start_line = int(page_header.group("start")) + retained_line_count
        adjusted_header = (
            f"**Next:** start_line={next_start_line}\n"
            f"**Lines:** {page_header.group('start')}-{next_start_line - 1} of {page_header.group('total')}\n\n"
            "**Content:**\n"
        )
        next_line = f"\n\n**Next:** start_line={next_start_line}"
        candidate = result[: page_header.start()] + adjusted_header + result[page_header.end() : cut] + next_line
        try:
            if _tokens(candidate) <= token_budget:
                return _ContextBoundToolResult(candidate)
        except Exception:  # noqa: BLE001 - never inject an unmeasured document
            return kb_document_context_budget_unavailable()
        keep_chars //= 2
    return _ContextBoundToolResult(
        "The document could not be loaded into the model context because the remaining safe token budget is too small. "
        "Start a new conversation or use a model with a larger context window.",
        error_type="ContextBudgetExceeded",
    )


def sub_agent_result_for_parent(result: Any) -> Any:
    """Move server-validated child artifact selections onto the parent result."""
    if not isinstance(result, str):
        return result
    from framework.artifacts.markers import split_artifact_markers

    prose, selected_artifact_ids = split_artifact_markers(result)
    if not selected_artifact_ids:
        return result
    parent_result: dict[str, Any] = {"artifact_ids": selected_artifact_ids}
    if prose.strip():
        parent_result["result"] = prose
    return parent_result


def _dumps_history_payload(payload: Any) -> str:
    """Render a bounded tool-result payload for conversation history.

    Keys are sorted so the live tool message and its later rebuild from the
    persisted JSONB ``output_data`` are the same bytes; otherwise the replayed
    result stops the provider prompt-cache read at that tool message.
    """
    return json.dumps(payload, ensure_ascii=False, sort_keys=True)


def tool_result_to_json_string(
    result: Any,
    *,
    tool_name: str | None = None,
    tool_call_id: str | None = None,
    include_retrieval_hint: bool = False,
    retrieval_source: str | None = None,
    error_result: bool = False,
) -> str:
    """
    Serialize tool results/errors consistently into a JSON string suitable for
    conversation history.

    ``error_result`` is an explicit executor/rebuilder signal. Without it, dict
    keys named ``error_message`` or ``error_type`` are treated as ordinary tool
    output fields.
    """
    if retrieval_source is not None and not include_retrieval_hint:
        raise ValueError(_RETRIEVAL_SOURCE_WITHOUT_HINT_ERROR)

    try:
        content_to_serialize: Any | None = None
        error_info: dict[str, Any] | None = None

        if isinstance(result, ToolResponse):
            if result.error:
                error_info = {
                    "error_message": redact_text(_truncate_head_tail(str(result.error.error_message))),
                    "error_type": result.error.error_type or "ToolError",
                }
                if result.error.retryable is not None:
                    error_info["retryable"] = result.error.retryable
            else:
                content_to_serialize = result.result
        elif isinstance(result, Exception):
            error_info = {
                "error_message": redact_text(_truncate_head_tail(str(result))),
                "error_type": type(result).__name__,
            }
        elif error_result and _is_compact_error_result(result):
            error_info = {
                "error_message": redact_text(_truncate_head_tail(str(result["error_message"]))),
                "error_type": redact_text(str(result.get("error_type", "ToolError")), max_chars=256),
            }
            if result.get("retryable") is not None:
                error_info["retryable"] = result["retryable"]
        else:
            content_to_serialize = result

        if isinstance(content_to_serialize, _ContextBoundToolResult) and content_to_serialize.error_type:
            error_info = {
                "error_message": content_to_serialize.value,
                "error_type": content_to_serialize.error_type,
                "retryable": False,
            }

        if error_info is not None:
            payload = _bound_payload_for_history(
                error_info,
                tool_name=tool_name,
                tool_call_id=tool_call_id,
                include_retrieval_hint=include_retrieval_hint,
                retrieval_source=retrieval_source,
            )
            return _dumps_history_payload(payload)

        if isinstance(content_to_serialize, _ContextBoundToolResult):
            payload = content_to_serialize.value
        else:
            payload = _bound_payload_for_history(
                content_to_serialize
                if error_result
                else model_visible_tool_result(content_to_serialize, tool_name=tool_name),
                tool_name=tool_name,
                tool_call_id=tool_call_id,
                include_retrieval_hint=include_retrieval_hint,
                retrieval_source=retrieval_source,
            )
        return _dumps_history_payload(payload)

    except ToolResultContractError:
        raise
    except Exception as e:
        safe_error = redact_text(str(e))
        logger.error(
            f"Tool result serialization failed for tool '{tool_name or 'unknown'}': {e}",
            exc_info=True,
        )
        return json.dumps(
            {"error_message": f"Serialization failed unexpectedly: {safe_error}", "error_type": "SerializationError"},
            ensure_ascii=False,
        )
