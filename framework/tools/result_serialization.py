"""
Tool result serialization helpers.

This module centralizes JSON-safe serialization for tool outputs so the same
logic is used across event streaming and REST responses (via safe_json_serialize),
and for tool messages persisted into conversation history (via JSON strings).
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
import json
import re
from typing import TYPE_CHECKING, Any

from framework.artifacts.child_drafts import ARTIFACT_PRIVATE_RESULT_METADATA_KEY, withhold_artifact_drafts
from framework.artifacts.markers import ARTIFACT_ID_PATTERN, split_artifact_markers
from framework.citations.authority import CitationSourceResult, CitationSourceText
from framework.citations.handles import CitationHandleContractError
from framework.citations.keys import CITATION_SOURCE_HINT_KEY
from framework.citations.web_model_view import build_web_search_model_view
from framework.knowledge.kb_search_model_view import (
    KB_SEARCH_TOOL_NAME,
    build_kb_search_model_view,
    is_kb_search_result,
)
from framework.llm.model_registry import get_model_context_window
from framework.llm.usage_helpers import count_local_tokens
from framework.logging.enhanced_logger import get_logger
from framework.mcp.result_view import model_facing_mcp_result, model_facing_resource_result
from framework.models.core_models import ToolResponse
from framework.security.redaction import exception_log_data, redact_text
from framework.tools.result_bounding import (
    STORED_RESULT_MAX_CHARS,
    bound_result,
    dumps_tool_message,
    fit_tool_message_content,
    truncated_envelope,
)
from framework.tools.result_preview import is_client_bounded_preview
from framework.utils.serialization import safe_json_serialize

if TYPE_CHECKING:
    from framework.database.base import ConversationPartData

logger = get_logger()

MAX_ERROR_LENGTH = 10_000
KEEP_CHARS = 5_000
_COMPACT_ERROR_RESULT_KEYS = frozenset({"error_message", "error_type", "retryable"})
VALID_RETRIEVAL_SOURCES = frozenset({"tool_response", "sub_agent_response"})
KB_DOCUMENT_CONTEXT_WINDOW_FRACTION = 0.25
KB_DOCUMENT_RESPONSE_RESERVE_FRACTION = 0.10
KB_DOCUMENT_MESSAGE_OVERHEAD_TOKENS = 256
_KB_DOCUMENT_PAGE_HEADER = re.compile(
    r"(?:\*\*Next:\*\* start_line=\d+\n)?"
    r"\*\*Lines:\*\* (?P<start>\d+)-(?P<end>\d+) of (?P<total>\d+)\n\n\*\*Content:\*\*\n"
)
_KB_DOCUMENT_PAGE_TRAILER = re.compile(r"\n\n\*\*Next:\*\* start_line=\d+\Z")


def unique_active_result_source(parts: Sequence[ConversationPartData]) -> ConversationPartData:
    """Recorded replacement/ambiguity is unavailable, never an absent cache alias."""
    active = [part for part in parts if part.replaced_at is None]
    if len(active) != 1:
        raise ValueError("has no unique active source")
    return active[0]


def complete_cached_result_value(part: ConversationPartData) -> tuple[Any, str, str]:
    """Read the natural value only from an active, completed execution response."""
    if (
        part.replaced_at is not None
        or part.status != "completed"
        or part.output_data is None
        or not isinstance(part.call_id, str)
        or not part.call_id
        or not isinstance(part.tool_name, str)
        or not part.tool_name
    ):
        raise ValueError("has no active complete source")
    value = tool_result_from_storage(part.output_data, metadata=part.extra_metadata)
    if is_client_bounded_preview(value):
        raise ValueError("was stored truncated; its complete data is unavailable")
    return value, part.tool_name, part.call_id


def historical_artifact_result_is_private(value: Any, part: ConversationPartData) -> bool:
    """Public readers must retain completed output's server-owned privacy provenance."""

    metadata = part.extra_metadata
    if ARTIFACT_PRIVATE_RESULT_METADATA_KEY in metadata:
        if type(metadata[ARTIFACT_PRIVATE_RESULT_METADATA_KEY]) is not bool:
            raise ValueError("Stored artifact-result privacy provenance must be a boolean")
        if metadata[ARTIFACT_PRIVATE_RESULT_METADATA_KEY] is True:
            return True
    return part.part_type in {"sub_agent_request", "sub_agent_response"} and (
        withhold_artifact_drafts(value, frozenset(), historical_snapshots=True) != value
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


def tool_result_to_storage(result: Any) -> dict[str, Any] | None:
    """Encode a natural result in the execution row's object-valued output column."""
    if isinstance(result, dict):
        return dict(result)
    if isinstance(result, str):
        return {"result": result, "type": "string"}
    if result is not None:
        return {"result": safe_json_serialize(result), "type": "other"}
    return None


def tool_result_storage_metadata(result: Any) -> dict[str, Any]:
    """Mark JSON values and envelope-shaped business objects without changing their data."""
    metadata: dict[str, Any] = (
        {CITATION_SOURCE_HINT_KEY: result.source_hint}
        if isinstance(result, (CitationSourceResult, CitationSourceText))
        else {}
    )
    if isinstance(result, dict):
        if set(result) == {"result", "type"} and result.get("type") in ("string", "other"):
            metadata["tool_result_encoding"] = "object"
    elif result is not None and not isinstance(result, str):
        metadata["tool_result_encoding"] = "json"
    return metadata


def tool_result_from_storage(output_data: Any, *, metadata: dict[str, Any] | None = None) -> Any:
    """Decode persisted results using framework metadata, preserving unmarked historical rows."""
    encoding = metadata.get("tool_result_encoding") if metadata is not None else None
    if encoding == "object":
        if not isinstance(output_data, dict):
            raise ToolResultContractError("A stored object tool result must contain an object")
        return output_data
    is_envelope = isinstance(output_data, dict) and set(output_data) == {"result", "type"}
    if encoding == "json":
        if not is_envelope or output_data["type"] != "other":
            raise ToolResultContractError("A stored JSON tool result must contain its value envelope")
        return output_data["result"]
    if encoding is not None:
        raise ToolResultContractError(f"Unsupported tool-result encoding: {encoding!r}")
    if is_envelope and output_data.get("type") in ("string", "other") and isinstance(output_data.get("result"), str):
        return output_data["result"]
    return output_data


def model_visible_tool_result(result: Any, *, tool_name: str | None) -> Any:
    """Return the part of a successful tool result the model reads.

    The streamed and persisted tool output stays the full result for the UI.
    Knowledge-base search, web search and MCP results project onto a model view;
    other tool results are already what the model reads. A retrieval outcome that is not a
    search result -- the completed-without-output marker, a cancellation, a
    denial, a size-capped preview -- passes through unchanged, as does a search
    result the view cannot project, so the model reads the raw bounded result
    rather than a serialization failure. Both
    decisions depend only on the result, so a live turn and its replay render
    the same bytes. Callers pass only successful results: a failed call's error
    payload reaches the model as the error it is.
    """
    if tool_name == "read_mcp_resource" and isinstance(result, dict) and "contents" in result:
        return model_facing_resource_result(result)
    if isinstance(result, dict) and result.get("type") == "mcp_tool_result":
        payload = result["result"]
        if not isinstance(payload, dict):
            raise ToolResultContractError("mcp_tool_result.result must be an object")
        return model_facing_mcp_result(result)
    if tool_name not in (KB_SEARCH_TOOL_NAME, "search_web"):
        return result
    # The JSON form is what persists and replays; rendering from it keeps the
    # live message and the rebuilt one on the same path.
    jsonable = safe_json_serialize(result)
    if tool_name == "search_web":
        if not (
            isinstance(jsonable, dict)
            and jsonable.get("type") == "search_web_result"
            and isinstance(jsonable.get("sources"), list)
        ):
            return jsonable
        return build_web_search_model_view(jsonable)
    if not is_kb_search_result(jsonable):
        return jsonable
    try:
        return build_kb_search_model_view(jsonable)
    except CitationHandleContractError:
        raise
    except Exception as exc:  # noqa: BLE001 - the raw result is always a valid rendering
        logger.warning(
            "KB search model view failed; rendering the raw result",
            event="tool_result.kb_model_view_failed",
            data={"tool_name": tool_name, **exception_log_data(exc)},
            exc_info=True,
        )
        return jsonable


def _bound_payload_for_history(
    payload: Any,
    *,
    tool_name: str | None,
    tool_call_id: str | None,
    retrieval_source: str | None,
    retrieval_view: str,
) -> Any:
    """Bound a payload to the stored ceiling; requests later fit it to their model's budget."""
    if retrieval_source is not None:
        validate_retrieval_source(retrieval_source)
    artifact_ids = tool_result_artifact_ids(payload)
    payload_to_bound = (
        {key: value for key, value in payload.items() if key != "artifact_ids"} if artifact_ids is not None else payload
    )
    # Adding a field to a nonempty object costs its single-field JSON size,
    # including the comma; reserve that exact space before fitting the preview.
    artifact_chars = len(dumps_tool_message({"artifact_ids": artifact_ids})) if artifact_ids is not None else 0
    budget_chars = STORED_RESULT_MAX_CHARS - artifact_chars
    if budget_chars < 4:
        raise ToolResultContractError("artifact_ids exceed the stored tool-result ceiling")
    bounded, truncations = bound_result(
        payload_to_bound,
        budget_chars=budget_chars,
        # Reserved IDs are carried separately in the preview, but ordinal paths
        # must address the original stored object, including those IDs.
        root_keys=sorted(payload) if artifact_ids is not None else None,
    )
    if not truncations:
        if artifact_ids is not None:
            bounded["artifact_ids"] = artifact_ids
        return bounded

    logger.info(
        f"Tool result for '{tool_name or 'unknown'}' exceeded the stored tool-result ceiling; serialized a preview",
        event="tool_result.history_truncated",
        data={
            "tool_name": tool_name,
            "tool_call_id": tool_call_id,
            "budget_chars": STORED_RESULT_MAX_CHARS,
            "truncation_count": len(truncations),
        },
    )
    envelope = truncated_envelope(
        preview=bounded,
        truncations=truncations,
        budget_chars=STORED_RESULT_MAX_CHARS,
        tool_name=tool_name,
        tool_call_id=tool_call_id,
        retrieval_source=retrieval_source,
        retrieval_view=retrieval_view,
    )
    encoded = dumps_tool_message(envelope)
    if len(encoded) > budget_chars:
        envelope = json.loads(
            fit_tool_message_content(encoded, budget_chars=budget_chars, tool_name=tool_name, tool_call_id=tool_call_id)
        )
    if artifact_ids is not None:
        envelope["artifact_ids"] = artifact_ids
    return envelope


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
        logger.warning("Model context window lookup failed", event="tools.kb_budget_unavailable", exc_info=True)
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
        return count_local_tokens(model=model, text=json.dumps(value, ensure_ascii=False))

    try:
        result_tokens = _tokens(result)
    except Exception:  # noqa: BLE001 - never inject an unmeasured document
        logger.warning("Counting KB result tokens failed", event="tools.kb_budget_unavailable", exc_info=True)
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
            logger.warning("Counting KB result tokens failed", event="tools.kb_budget_unavailable", exc_info=True)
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

    prose, selected_artifact_ids = split_artifact_markers(result)
    if not selected_artifact_ids:
        return result
    parent_result: dict[str, Any] = {"artifact_ids": selected_artifact_ids}
    if prose.strip():
        parent_result["result"] = prose
    return parent_result


def tool_result_to_json_string(
    result: Any,
    *,
    tool_name: str | None = None,
    tool_call_id: str | None = None,
    retrieval_source: str | None = None,
    error_result: bool = False,
    retrieval_view: str = "result",
) -> str:
    """
    Serialize tool results/errors consistently into a JSON string suitable for
    conversation history.

    ``error_result`` is an explicit executor/rebuilder signal. Without it, dict
    keys named ``error_message`` or ``error_type`` are treated as ordinary tool
    output fields.
    """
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
                retrieval_source=retrieval_source,
                retrieval_view=retrieval_view,
            )
            return dumps_tool_message(payload)

        if isinstance(content_to_serialize, _ContextBoundToolResult):
            payload = content_to_serialize.value
        else:
            payload = _bound_payload_for_history(
                content_to_serialize
                if error_result
                else model_visible_tool_result(content_to_serialize, tool_name=tool_name),
                tool_name=tool_name,
                tool_call_id=tool_call_id,
                retrieval_source=retrieval_source,
                retrieval_view=retrieval_view,
            )
        return dumps_tool_message(payload)

    except ToolResultContractError:
        raise
    except Exception as e:
        safe_error = redact_text(str(e))
        logger.error(
            "Tool result serialization failed",
            event="tool.result.serialization_failed",
            exc_info=True,
            data={"tool_name": tool_name or "unknown", "error_type": type(e).__name__, "error": safe_error},
        )
        return json.dumps(
            {"error_message": f"Serialization failed unexpectedly: {safe_error}", "error_type": "SerializationError"},
            ensure_ascii=False,
        )
