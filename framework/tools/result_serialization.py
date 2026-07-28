"""
Tool result serialization helpers.

This module centralizes JSON-safe serialization for tool outputs so the same
logic is used across event streaming and REST responses (via safe_json_serialize),
and for tool messages persisted into conversation history (via JSON strings).
"""

from __future__ import annotations

import json
import os
from typing import Any

from framework.artifacts.markers import ARTIFACT_ID_PATTERN
from framework.logging.enhanced_logger import get_logger
from framework.models.core_models import ToolResponse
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
        items = list(value.items())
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
    # get_cached_result resolves tool_call_id from persisted execution response output_data;
    # live callers that expose the hint before the async outbox applies must
    # ensure missing rows produce a retryable response instead of a hard failure.
    return {
        "tool": "get_cached_result",
        "source": validate_retrieval_source(retrieval_source),
        "tool_call_id": tool_call_id,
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
                    "error_message": _truncate_head_tail(str(result.error.error_message)),
                    "error_type": result.error.error_type or "ToolError",
                }
                if result.error.retryable is not None:
                    error_info["retryable"] = result.error.retryable
            else:
                content_to_serialize = result.result
        elif isinstance(result, Exception):
            error_info = {"error_message": _truncate_head_tail(str(result)), "error_type": type(result).__name__}
        elif error_result and _is_compact_error_result(result):
            error_info = {
                "error_message": _truncate_head_tail(str(result["error_message"])),
                "error_type": result.get("error_type", "ToolError"),
            }
            if result.get("retryable") is not None:
                error_info["retryable"] = result["retryable"]
        else:
            content_to_serialize = result

        if error_info is not None:
            payload = _bound_payload_for_history(
                error_info,
                tool_name=tool_name,
                tool_call_id=tool_call_id,
                include_retrieval_hint=include_retrieval_hint,
                retrieval_source=retrieval_source,
            )
            return json.dumps(payload, ensure_ascii=False)

        payload = _bound_payload_for_history(
            content_to_serialize,
            tool_name=tool_name,
            tool_call_id=tool_call_id,
            include_retrieval_hint=include_retrieval_hint,
            retrieval_source=retrieval_source,
        )
        return json.dumps(payload, ensure_ascii=False)

    except ToolResultContractError:
        raise
    except Exception as e:
        logger.error(
            f"Tool result serialization failed for tool '{tool_name or 'unknown'}': {e}",
            exc_info=True,
        )
        return json.dumps(
            {"error_message": f"Serialization failed unexpectedly: {str(e)}", "error_type": "SerializationError"},
            ensure_ascii=False,
        )
