"""Encode tool replies for live and replayed conversation history."""

from __future__ import annotations

from dataclasses import dataclass
import json
from typing import Any

from agentflow_core.citations.model_view import model_visible_tool_result
from agentflow_core.domain_errors import ToolResultContractError
from agentflow_core.execution_contract import CACHED_TOOL_RESULT_KEY
from agentflow_core.models.core_models import ToolResponse
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.security.redaction import redact_text
from agentflow_core.stored_tool_results import tool_result_artifact_ids
from agentflow_core.tool_results.result_bounding import (
    STORED_RESULT_MAX_CHARS,
    bound_result,
    dumps_tool_message,
    fit_tool_message_content,
    truncated_envelope,
)

logger = get_logger()

MAX_ERROR_LENGTH = 10_000
KEEP_CHARS = 5_000
_COMPACT_ERROR_RESULT_KEYS = frozenset({"error_message", "error_type", "retryable"})
VALID_RETRIEVAL_SOURCES = frozenset({"tool_response", "sub_agent_response"})


def cached_tool_result_summary(part: Any) -> dict[str, Any] | None:
    """Return the compact cached-result summary persisted on *part*, if any.

    ``ToolExecutor`` writes the domain summarizer's payload under
    ``extra_metadata[CACHED_TOOL_RESULT_KEY]`` for ``cache=`` tools. Both
    rebuild scopes render that payload in place of the full ``output_data`` and
    re-attach it to the rebuilt message as a sidecar, so
    tool-result eviction leaves the summary — and the ``cr_`` cache
    reference inside it — intact. An empty dict is not a summary and falls
    through to the full-output rendering.
    """
    extra = getattr(part, "extra_metadata", None)
    cached = extra.get(CACHED_TOOL_RESULT_KEY) if isinstance(extra, dict) else None
    return cached if isinstance(cached, dict) and cached else None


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


@dataclass(frozen=True, slots=True, kw_only=True)
class ToolResultSource:
    """Identify the stored reply behind a potentially truncated model message."""

    tool_name: str | None
    tool_call_id: str | None
    retrieval_source: str | None = None
    retrieval_view: str = "result"

    def to_json(self, result: Any, *, error_result: bool = False) -> str:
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
                    tool_name=self.tool_name,
                    tool_call_id=self.tool_call_id,
                    retrieval_source=self.retrieval_source,
                    retrieval_view=self.retrieval_view,
                )
                return dumps_tool_message(payload)

            if isinstance(content_to_serialize, _ContextBoundToolResult):
                payload = content_to_serialize.value
            else:
                payload = _bound_payload_for_history(
                    content_to_serialize
                    if error_result
                    else model_visible_tool_result(content_to_serialize, tool_name=self.tool_name),
                    tool_name=self.tool_name,
                    tool_call_id=self.tool_call_id,
                    retrieval_source=self.retrieval_source,
                    retrieval_view=self.retrieval_view,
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
                data={"tool_name": self.tool_name or "unknown", "error_type": type(e).__name__, "error": safe_error},
            )
            return json.dumps(
                {
                    "error_message": f"Serialization failed unexpectedly: {safe_error}",
                    "error_type": "SerializationError",
                },
                ensure_ascii=False,
            )
