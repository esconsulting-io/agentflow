"""
Tool for retrieving full data by cache_id, artifact_id, or tool_call_id.

Accepts any ID that resolves to stored data: ``cr_`` prefixed IDs look
up the ResultCache (tool results), ``art_`` prefixed IDs look up the
artifact content store, and any other value is treated as a
``tool_call_id`` and resolved via the ``tool_response`` or
``sub_agent_response`` execution response row within the current conversation.
"""

from __future__ import annotations

import asyncio
import re
from types import MappingProxyType
from typing import Annotated, Any, Literal

from pydantic import Field

from framework import ToolRuntimeContext
from framework.agents.hydration_retention import is_active_eviction_stub
from framework.decorators import tool
from framework.exceptions import ToolError
from framework.logging.enhanced_logger import get_logger
from framework.observability.metrics import safe_increment
from framework.services.conversation_service import ConversationService
from framework.tools.result_cache import get_result_cache
from framework.tools.result_serialization import model_visible_tool_result, tool_result_fits_history
from framework.utils.conversation_stream_notifications import (
    capture_conversation_stream_wake_cursor,
    wait_for_conversation_stream_change,
)

logger = get_logger()

MAX_CACHE_LOOKUP_ID_CHARS = 256
CACHE_LOOKUP_ID_PATTERN = r"^\S+$"
RESULT_CACHE_ID_PATTERN = r"^cr_[a-f0-9]{12}$"
ARTIFACT_ID_PATTERN = r"^art_[A-Za-z0-9_-]{1,128}$"
_RESULT_CACHE_ID_RE = re.compile(RESULT_CACHE_ID_PATTERN)
_ARTIFACT_ID_RE = re.compile(ARTIFACT_ID_PATTERN)
_RESPONSE_SOURCE_BY_REQUEST_TYPE = {
    "tool_request": "tool_response",
    "sub_agent_request": "sub_agent_response",
}
_RESPONSE_SOURCE_BY_RESPONSE_TYPE = {
    "tool_response": "tool_response",
    "sub_agent_response": "sub_agent_response",
}
# Outbox apply race only — do not wait out a still-running sibling tool.
# Read these inside helpers (not as default args) so tests can monkeypatch them.
_OUTBOX_READY_WAIT_SECONDS = 1.5
_IN_FLIGHT_REQUEST_STATUSES = frozenset({"queued", "running"})
_TERMINAL_REQUEST_STATUSES = frozenset({"completed", "failed", "cancelled"})
CacheSourceClass = Literal["cr_", "art_", "call_"]
_RECOVERY_BY_SOURCE_CLASS = MappingProxyType(
    {
        "cr_": (
            "Request a smaller result with narrower filters or a more focused delegated analysis. "
            "Retrying this cache ID cannot make the stored result smaller."
        ),
        "art_": (
            "Use the artifact viewer or materialization flow, or request a narrower derived artifact. "
            "Retrying this artifact ID through get_cached_result cannot make its content smaller."
        ),
        "call_": (
            "Use the durable timeline or persisted result state, or request a narrower derived result. "
            "Do not replay the original operation unless it is separately known to be read-only or idempotent."
        ),
    }
)
CacheLookupId = Annotated[
    str,
    Field(min_length=1, max_length=MAX_CACHE_LOOKUP_ID_CHARS, pattern=CACHE_LOOKUP_ID_PATTERN),
]


def _complete_result_or_raise(result: dict[str, Any], *, source_class: CacheSourceClass) -> dict[str, Any]:
    if tool_result_fits_history(result):
        return result

    logger.info(
        "Resolved cached result cannot fit in one tool-history result",
        event="cached_result.too_large",
        data={"source_class": source_class},
    )
    raise ToolError(
        f"The resolved {source_class} result is too large to hydrate completely. "
        f"{_RECOVERY_BY_SOURCE_CLASS[source_class]}",
        tool_name="get_cached_result",
        is_retryable=False,
        error_type="CachedResultTooLarge",
    )


def _tool_result_not_ready_error(
    *,
    tool_call_id: str,
    retrieval_source: str,
) -> ToolError:
    return ToolError(
        f"Result for tool_call_id '{tool_call_id}' is not ready. Retry this get_cached_result call with that same ID.",
        tool_name="get_cached_result",
        details={
            "source": retrieval_source,
            "tool_call_id": tool_call_id,
        },
        is_retryable=True,
        error_type="ToolResultNotReady",
    )


def _response_source(part: Any, *, tool_call_id: str) -> str:
    part_type = getattr(part, "part_type", None)
    retrieval_source = _RESPONSE_SOURCE_BY_RESPONSE_TYPE.get(part_type)
    if retrieval_source is None:
        raise ToolError(
            f"Unsupported execution response part_type for call_id '{tool_call_id}': {part_type!r}.",
            tool_name="get_cached_result",
        )
    return retrieval_source


def _model_visible_output(part: Any) -> Any:
    """A response row's output as the model reads it; a failed call's output is its error."""
    if part.status == "failed":
        return part.output_data
    return model_visible_tool_result(part.output_data, tool_name=part.tool_name)


async def _wait_for_execution_response(conversation_id: str, tool_call_id: str) -> Any | None:
    """Wait briefly for a response row with output after a terminal request; return that row.

    Covers the async outbox race documented in tool_executor: response is
    durably queued but may not be readable yet. Does not wait out in-flight tools.
    Does not poll when a response row already exists with null output.
    """
    wait_seconds = _OUTBOX_READY_WAIT_SECONDS
    deadline = asyncio.get_running_loop().time() + max(0.0, wait_seconds)
    cursor = await capture_conversation_stream_wake_cursor(conversation_id)
    while True:
        part = await ConversationService.get_execution_response_by_call_id(conversation_id, tool_call_id)
        if part is not None:
            _response_source(part, tool_call_id=tool_call_id)
            if part.output_data is not None:
                return part
            # Response row exists but output is null — not an outbox race; fail fast.
            return None
        remaining = deadline - asyncio.get_running_loop().time()
        if remaining <= 0:
            return None
        try:
            await wait_for_conversation_stream_change(cursor, timeout_seconds=remaining)
        except asyncio.TimeoutError:
            # Cross-worker wake delivery is an optimization. Verify durable state
            # once at the deadline so notification loss cannot hide the response.
            part = await ConversationService.get_execution_response_by_call_id(conversation_id, tool_call_id)
            if part is None:
                return None
            _response_source(part, tool_call_id=tool_call_id)
            return part if part.output_data is not None else None
        cursor = await capture_conversation_stream_wake_cursor(conversation_id)


async def _resolve_cached_result(
    cache_id: CacheLookupId,
    *,
    runtime: ToolRuntimeContext,
) -> dict[str, Any]:
    """Retrieve full data by ID.

    Args:
        cache_id: A ``cr_`` cache ID from a tool result, an ``art_`` artifact
            ID, or a ``tool_call_id`` from a prior tool/sub-agent response
            message. An unavailable execution response raises retryable
            ``ToolResultNotReady``.
    """
    conversation_id = runtime.conversation.conversation_id
    if not conversation_id:
        raise ToolError(
            "get_cached_result requires a conversation context.",
            tool_name="get_cached_result",
        )

    if cache_id.startswith("art_"):
        if not _ARTIFACT_ID_RE.fullmatch(cache_id):
            raise ToolError(
                "cache_id with art_ prefix must match art_<1-128 URL-safe characters>.",
                tool_name="get_cached_result",
            )
        from framework.services.artifact_service import ArtifactService

        artifact = await ArtifactService.get_artifact(cache_id)
        if not artifact:
            raise ToolError(
                f"Artifact '{cache_id}' not found.",
                tool_name="get_cached_result",
                error_type="CachedResultNotFound",
            )
        if artifact.conversation_id != conversation_id:
            raise ToolError(
                f"Artifact '{cache_id}' not found in this conversation.",
                tool_name="get_cached_result",
                error_type="CachedResultNotFound",
            )
        if not isinstance(artifact.content, dict):
            raise ToolError(
                f"Artifact '{cache_id}' has invalid content.",
                tool_name="get_cached_result",
            )
        return _complete_result_or_raise(artifact.content, source_class="art_")

    if cache_id.startswith("cr_"):
        if not _RESULT_CACHE_ID_RE.fullmatch(cache_id):
            raise ToolError(
                "cache_id with cr_ prefix must match cr_<12 lowercase hex characters>.",
                tool_name="get_cached_result",
            )
        cache = get_result_cache()
        data = await cache.get(conversation_id, cache_id)
        if data is None:
            raise ToolError(
                f"Cache entry '{cache_id}' not found or expired. "
                "If an artifact_id (art_...) was shown alongside this cache_id, "
                "retry with that artifact_id. Otherwise use durable state or request a narrower derived result. "
                "Do not replay the original operation unless it is separately known to be read-only or idempotent.",
                tool_name="get_cached_result",
                error_type="CachedResultNotFound",
            )
        return _complete_result_or_raise(data, source_class="cr_")

    # Intentionally use the bounded execution-response lookup here: it is the
    # previous tool_response path plus sub_agent_response, which lets live
    # retrieval hints hydrate both classes of oversized result.
    tool_call_id = cache_id
    part = await ConversationService.get_execution_response_by_call_id(conversation_id, tool_call_id)
    if part is not None:
        retrieval_source = _response_source(part, tool_call_id=tool_call_id)
        if part.output_data is not None:
            return _complete_result_or_raise(_model_visible_output(part), source_class="call_")
        # Response exists with null output — not an outbox race.
        raise _tool_result_not_ready_error(
            tool_call_id=tool_call_id,
            retrieval_source=retrieval_source,
        )

    request_part = await ConversationService.get_execution_request_by_call_id(conversation_id, tool_call_id)
    if request_part is None:
        raise ToolError(
            f"No tool or sub-agent response found for call_id '{tool_call_id}' in this conversation. "
            "Use durable state or request a narrower derived result. "
            "Do not replay the original operation unless it is separately known to be read-only or idempotent.",
            tool_name="get_cached_result",
            error_type="CachedResultNotFound",
        )
    request_part_type = getattr(request_part, "part_type", None)
    retrieval_source = _RESPONSE_SOURCE_BY_REQUEST_TYPE.get(request_part_type)
    if retrieval_source is None:
        raise ToolError(
            f"Unsupported execution request part_type for call_id '{tool_call_id}': {request_part_type!r}.",
            tool_name="get_cached_result",
        )

    request_status = getattr(request_part, "status", None)
    if request_status in _IN_FLIGHT_REQUEST_STATUSES:
        raise _tool_result_not_ready_error(
            tool_call_id=tool_call_id,
            retrieval_source=retrieval_source,
        )

    # Terminal request without a readable response yet — short outbox poll.
    # Unknown/missing status returns not-ready immediately (do not poll).
    if request_status in _TERMINAL_REQUEST_STATUSES:
        waited = await _wait_for_execution_response(conversation_id, tool_call_id)
        if waited is not None:
            return _complete_result_or_raise(_model_visible_output(waited), source_class="call_")

    raise _tool_result_not_ready_error(
        tool_call_id=tool_call_id,
        retrieval_source=retrieval_source,
    )


def _refetch_outcome(error: ToolError) -> str:
    if error.error_type == "ToolResultNotReady":
        return "not_ready"
    if error.error_type == "CachedResultTooLarge":
        return "too_large"
    if error.error_type == "CachedResultNotFound":
        return "not_found"
    return "error"


def _emit_refetch_outcome(outcome: str) -> None:
    safe_increment(
        "context_ledger.events",
        tags=["decision:refetch", f"outcome:{outcome}"],
        include_tenant=False,
    )


@tool(
    name="get_cached_result",
    label="Get Cached Result",
    description=(
        "Retrieve the full data behind a cache_id (cr_...), artifact_id (art_...), "
        "or a tool call id from a prior response (whatever id shape your tool calls use). "
        "Prefer cr_ or art_ ids from the tool result when present. "
        "Never call get_cached_result in the same parallel batch as the source tool — "
        "wait until that tool returns, then hydrate. "
        "Use this when the summary preview is insufficient and you need the "
        "complete dataset for analysis, or to re-hydrate an evicted tool result. "
        "If the resolved value cannot fit completely in one tool-history result, "
        "this raises non-retryable error_type='CachedResultTooLarge'; do not retry "
        "the same ID. Follow the error's source-specific recovery guidance. "
        "If a tool_call_id result is not ready, this raises retryable "
        "error_type='ToolResultNotReady' with source and tool_call_id; "
        "retry the same get_cached_result call."
    ),
    tags=["cache", "artifact", "retrieval"],
    group="Agent Capabilities",
    icon="circle_stack",
    show_in_timeline=False,
    evictable=True,
)
async def get_cached_result(
    cache_id: CacheLookupId,
    *,
    runtime: ToolRuntimeContext,
) -> dict[str, Any]:
    """Retrieve full data and observe only request-scoped eviction refetches."""
    active_refetch = is_active_eviction_stub(runtime.conversation.history, cache_id)

    try:
        result = await _resolve_cached_result(cache_id, runtime=runtime)
    except ToolError as error:
        if active_refetch:
            _emit_refetch_outcome(_refetch_outcome(error))
        raise
    except Exception:
        if active_refetch:
            _emit_refetch_outcome("error")
        raise
    else:
        if active_refetch:
            _emit_refetch_outcome("success")
        return result
