"""
Tool for retrieving full data by cache_id, artifact_id, or tool_call_id.

Accepts any ID that resolves to stored data: ``cr_`` prefixed IDs resolve
their durable execution source, ``art_`` prefixed IDs look up the
artifact content store, and any other value is treated as a
``tool_call_id`` and resolved via the ``tool_response`` or
``sub_agent_response`` execution response row within the current conversation.
"""

from __future__ import annotations

import asyncio
import re
from typing import Annotated, Any, Literal, NamedTuple

from pydantic import Field
import sqlalchemy as sa

from framework import ToolRuntimeContext
from framework.agents.hydration_retention import is_active_eviction_stub
from framework.artifacts.child_drafts import ARTIFACT_PRIVATE_RESULT_METADATA_KEY, withhold_artifact_drafts
from framework.citations.authority import CitationSourceResult, search_source_hint
from framework.citations.handles import citation_handle_ordinal
from framework.citations.keys import CITATION_SOURCE_HINT_KEY
from framework.citations.source_slots import cached_page_citation_slots, citation_source_slots
from framework.database.base import ConversationPartData
from framework.decorators import tool
from framework.exceptions import ToolError
from framework.logging.enhanced_logger import get_logger
from framework.models.enums import CACHED_TOOL_RESULT_KEY
from framework.observability.metrics import safe_increment
from framework.services.conversation_service import ConversationService
from framework.tools.result_bounding import (
    STORED_RESULT_MAX_CHARS,
    ResultPathIndex,
    ToolResultBudgetUnavailable,
    count_tool_message_tokens,
    dumps_tool_message,
    result_page,
    result_search,
)
from framework.tools.result_cache import get_result_cache
from framework.tools.result_serialization import (
    model_visible_tool_result,
    sub_agent_result_for_parent,
    tool_result_from_storage,
)
from framework.tools.tool import (
    get_full_tool_result,
    is_client_bounded_preview,
    is_private_artifact_read_result,
    private_artifact_read_result,
)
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
CacheLookupId = Annotated[
    str,
    Field(min_length=1, max_length=MAX_CACHE_LOOKUP_ID_CHARS, pattern=CACHE_LOOKUP_ID_PATTERN),
]
MAX_RESULT_PATH_CHARS = 1024
ResultPath = Annotated[str, Field(min_length=0, max_length=MAX_RESULT_PATH_CHARS)]
PageOffset = Annotated[int, Field(ge=0)]
PageLimit = Annotated[int, Field(ge=1)]
MAX_SEARCH_QUERY_CHARS = 200
SearchQuery = Annotated[str, Field(min_length=1, max_length=MAX_SEARCH_QUERY_CHARS)]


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


def _model_visible_output(part: Any, *, view: str = "result") -> Any:
    """A response row's output as the model reads it; a failed call's output is its error."""
    if view == "summary":
        metadata = getattr(part, "extra_metadata", None)
        summary = metadata.get(CACHED_TOOL_RESULT_KEY) if isinstance(metadata, dict) else None
        if not isinstance(summary, dict) or not summary:
            raise ToolError("This tool response has no saved summary.", tool_name="get_cached_result")
        return summary
    if part.status == "failed" and part.part_type != "sub_agent_response":
        return part.output_data
    result = tool_result_from_storage(part.output_data, metadata=getattr(part, "extra_metadata", None))
    if part.part_type == "sub_agent_response":
        result = sub_agent_result_for_parent(result)
    return model_visible_tool_result(result, tool_name=part.tool_name)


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


def _execution_result_not_found(tool_call_id: str) -> ToolError:
    return ToolError(
        f"No tool or sub-agent response found for call_id '{tool_call_id}' in this agent's scope. "
        "Use durable state or request a narrower derived result. "
        "Do not replay the original operation unless it is separately known to be read-only or idempotent.",
        tool_name="get_cached_result",
        error_type="CachedResultNotFound",
    )


async def _require_execution_result_access(part: Any, runtime: ToolRuntimeContext) -> None:
    """Revalidate this exact active result under the same parent/source authority as task lookup.

    Blocking executions have no batch job. Their saved parent/root identity is
    still mandatory; an asynchronous source additionally retains its exact
    creator, agent, tenant and job provenance. One query per explicit retrieval.
    """
    from framework.batch.job_store import (
        SUB_AGENT_ASYNC_JOB_ID_PREFIX,
        TOOL_ASYNC_JOB_ID_PREFIX,
        async_job_id,
    )
    from framework.database._grants_mixin import _GrantsMixin
    from framework.database.connection import get_async_session, resolved_tenant_name
    from framework.database.migration_models import BatchJob, Conversation, ConversationPart
    from framework.execution.runtime_partition import current_runtime_scope_partition
    from framework.services.sub_agent_messaging_service import owned_background_jobs, require_runtime_scope

    scope = require_runtime_scope(runtime, "get_cached_result")
    if scope.tenant_id != resolved_tenant_name() or any(
        not isinstance(value, str) or not value or value != value.strip()
        for value in (runtime.execution.parent_call_id, runtime.execution.root_call_id)
    ):
        raise _execution_result_not_found(part.call_id)
    config = BatchJob.job_metadata["config"]
    source_id = async_job_id(
        SUB_AGENT_ASYNC_JOB_ID_PREFIX
        if part.part_type in {"sub_agent_request", "sub_agent_response"}
        else TOOL_ASYNC_JOB_ID_PREFIX,
        scope.conversation_id,
        part.call_id,
    )
    any_source = sa.exists(sa.select(1).where(BatchJob.id == source_id))
    owned_source = sa.exists(
        owned_background_jobs(scope, runtime, operations=("sub_agent_async", "tool_async")).where(
            BatchJob.id == source_id,
            config["tool_call_id"].astext == ConversationPart.call_id,
            config["tool_name"].astext == ConversationPart.tool_name,
            config["parent_call_id"].astext == ConversationPart.parent_call_id,
            config["root_call_id"].astext == ConversationPart.root_call_id,
        )
    )
    caller_is_root = runtime.execution.parent_call_id == runtime.execution.root_call_id
    parent_scope = (
        sa.and_(
            ConversationPart.parent_call_id == ConversationPart.root_call_id, Conversation.agent_id == scope.agent_id
        )
        if caller_is_root
        else sa.and_(
            ConversationPart.parent_call_id == runtime.execution.parent_call_id,
            ConversationPart.root_call_id == runtime.execution.root_call_id,
        )
    )
    statement = (
        sa.select(ConversationPart.id)
        .join(Conversation, Conversation.id == ConversationPart.conversation_id)
        .where(
            ConversationPart.id == part.id,
            ConversationPart.conversation_id == scope.conversation_id,
            ConversationPart.replaced_at.is_(None),
            ConversationPart.parent_call_id.is_not(None),
            ConversationPart.root_call_id.is_not(None),
            *(
                sa.and_(sa.func.btrim(column) != "", sa.func.btrim(column) == column)
                for column in (ConversationPart.parent_call_id, ConversationPart.root_call_id)
            ),
            Conversation.scope_partition_key.is_not_distinct_from(current_runtime_scope_partition()),
            sa.or_(
                Conversation.owner_user_id == scope.user_id,
                _GrantsMixin._conversation_grant_exists(user_id=scope.user_id, required_access_level="editor"),
            ),
            parent_scope,
            sa.or_(~any_source, owned_source),
        )
    )
    async with get_async_session() as session:
        allowed = await session.scalar(statement)
    if allowed is None:
        raise _execution_result_not_found(part.call_id)


def _owned_search_result(
    value: Any,
    *,
    natural: Any,
    tool_name: str,
    runtime: ToolRuntimeContext,
    slot_layout: Literal["natural", "model"] = "model",
) -> Any:
    if not isinstance(value, dict) or runtime.conversation.conversation_id is None:
        return value
    hint = search_source_hint(
        natural,
        tool_name=tool_name,
        conversation_id=runtime.conversation.conversation_id,
        source_call_id=runtime.execution.call_id,
        slot_layout=slot_layout,
    )
    return CitationSourceResult(value, hint) if hint is not None else value


def _owned_response_output(part: Any, *, view: str, runtime: ToolRuntimeContext) -> Any:
    value = _model_visible_output(part, view=view)
    if part.status != "completed":
        return value
    if part.tool_name == "get_cached_result" and isinstance(value, dict):
        hint = part.extra_metadata.get(CITATION_SOURCE_HINT_KEY)
        if hint is not None:
            if (
                hint["conversation_id"] != runtime.conversation.conversation_id
                or hint["source_call_id"] != part.call_id
            ):
                raise ValueError("Stored cached citation evidence belongs to another source")
            return CitationSourceResult(value, {**hint, "source_call_id": runtime.execution.call_id})
    return _owned_search_result(
        value,
        natural=tool_result_from_storage(part.output_data, metadata=part.extra_metadata),
        tool_name=part.tool_name,
        runtime=runtime,
    )


def _historical_artifact_read(value: Any, part: Any) -> Any:
    """Carry the authorized source's privacy through paging without changing the model's value."""
    metadata = part.extra_metadata
    if ARTIFACT_PRIVATE_RESULT_METADATA_KEY in metadata:
        if type(metadata[ARTIFACT_PRIVATE_RESULT_METADATA_KEY]) is not bool:
            raise ValueError("Stored artifact-result privacy provenance must be a boolean")
        if metadata[ARTIFACT_PRIVATE_RESULT_METADATA_KEY] is True:
            return private_artifact_read_result(value)
    if part.part_type == "sub_agent_response":
        if withhold_artifact_drafts(value, frozenset(), historical_snapshots=True) != value:
            return private_artifact_read_result(value)
    elif (
        part.part_type == "sub_agent_request"
        and withhold_artifact_drafts(value, frozenset(), historical_snapshots=True) != value
    ):
        # The cache can precede its response outbox row. A request cannot establish output provenance.
        raise _tool_result_not_ready_error(tool_call_id=part.call_id, retrieval_source="sub_agent_response")
    return value


class CachedToolResult(NamedTuple):
    part: ConversationPartData
    value: Any
    tool_name: str


def _unavailable_cached_result(cache_id: str, reason: str) -> ToolError:
    return ToolError(
        f"Cached result '{cache_id}' {reason}. Use durable state or request a narrower derived result. "
        "Do not replay the original operation unless it is separately known to be read-only or idempotent.",
        tool_name="get_cached_result",
        error_type="CachedResultNotFound",
    )


def _stored_cached_result(part: ConversationPartData, cache_id: str) -> CachedToolResult:
    if (
        part.replaced_at is not None
        or part.status != "completed"
        or part.output_data is None
        or not isinstance(part.call_id, str)
        or not part.call_id
        or not isinstance(part.tool_name, str)
        or not part.tool_name
    ):
        raise _unavailable_cached_result(cache_id, "has no active complete source")
    value = tool_result_from_storage(part.output_data, metadata=part.extra_metadata)
    if is_client_bounded_preview(value):
        raise _unavailable_cached_result(cache_id, "was stored truncated; its complete data is unavailable")
    return CachedToolResult(part, value, part.tool_name)


async def read_cached_tool_result(conversation_id: str, cache_id: str) -> CachedToolResult | None:
    """Read an issued alias with its source; callers must apply their owning access policy.

    Replacement evidence is not a miss. Only an alias with no durable owner may
    use a live cache row's exact execution provenance during the outbox window.
    """
    if not _RESULT_CACHE_ID_RE.fullmatch(cache_id):
        raise ToolError(
            "cache_id with cr_ prefix must match cr_<12 lowercase hex characters>.", tool_name="get_cached_result"
        )
    from framework.context.tool_context import get_tenant_id
    from framework.database.connection import resolved_tenant_name

    if get_tenant_id() != resolved_tenant_name():
        return None
    matches = await ConversationService.get_execution_responses_by_cache_id(conversation_id, cache_id)
    if matches:
        active = [part for part in matches if part.replaced_at is None]
        if len(active) != 1:
            raise _unavailable_cached_result(cache_id, "has no unique active source")
        return _stored_cached_result(active[0], cache_id)

    source = await get_result_cache().get_source(conversation_id, cache_id)
    if source is None:
        return None
    part = await ConversationService.get_execution_response_including_replaced(conversation_id, source.tool_call_id)
    if part is not None:
        if part.tool_name != source.tool_name:
            raise _unavailable_cached_result(cache_id, "does not match its recorded source")
        if CACHED_TOOL_RESULT_KEY in part.extra_metadata:
            handle = part.extra_metadata[CACHED_TOOL_RESULT_KEY]
            if not isinstance(handle, dict) or handle.get("cache_id") != cache_id:
                raise _unavailable_cached_result(cache_id, "does not match its saved handle")
        # A historical live row may establish an alias for a response predating
        # saved handles. Read the complete response, never a contradictory copy.
        return _stored_cached_result(part, cache_id)

    request = await ConversationService.get_execution_request_by_call_id(conversation_id, source.tool_call_id)
    if request is None or request.tool_name != source.tool_name:
        return None
    if request.status == "completed":
        # Request completion and response UPSERT are atomic. Reuse the existing
        # bounded wake mechanism for a commit racing this read, not a new timer.
        part = await _wait_for_execution_response(conversation_id, source.tool_call_id)
        if part is not None:
            if part.tool_name != source.tool_name:
                raise _unavailable_cached_result(cache_id, "does not match its recorded source")
            handle = part.extra_metadata.get(CACHED_TOOL_RESULT_KEY)
            if not isinstance(handle, dict) or handle.get("cache_id") != cache_id:
                raise _unavailable_cached_result(cache_id, "does not match its saved handle")
            return _stored_cached_result(part, cache_id)
        raise _tool_result_not_ready_error(
            tool_call_id=source.tool_call_id, retrieval_source=_RESPONSE_SOURCE_BY_REQUEST_TYPE[request.part_type]
        )
    if request.status not in _IN_FLIGHT_REQUEST_STATUSES:
        raise _unavailable_cached_result(cache_id, "has no in-flight source")
    return CachedToolResult(request, source.data, source.tool_name)


async def read_visible_cached_tool_result(conversation_id: str, cache_id: str) -> CachedToolResult | None:
    """Apply saved-result privacy after the HTTP caller's conversation access check."""
    result = await read_cached_tool_result(conversation_id, cache_id)
    if result is not None and (
        result.part.part_type in _RESPONSE_SOURCE_BY_REQUEST_TYPE
        or is_private_artifact_read_result(_historical_artifact_read(result.value, result.part))
    ):
        raise _unavailable_cached_result(cache_id, "is not available in this conversation")
    return result


async def read_owned_cached_tool_result(cache_id: str, *, runtime: ToolRuntimeContext) -> CachedToolResult:
    conversation_id = runtime.conversation.conversation_id
    if not conversation_id:
        raise ToolError("get_cached_result requires a conversation context.", tool_name="get_cached_result")
    result = await read_cached_tool_result(conversation_id, cache_id)
    if result is None:
        raise _unavailable_cached_result(cache_id, "was not found")
    await _require_execution_result_access(result.part, runtime)
    return result


async def cached_tool_result_for_export(cache_id: str, *, runtime: ToolRuntimeContext) -> Any:
    result = await read_owned_cached_tool_result(cache_id, runtime=runtime)
    if result.part.part_type in _RESPONSE_SOURCE_BY_REQUEST_TYPE:
        # A request proves caller authority, not the completed output's privacy.
        # Reuse the existing outbox wait before creating a public attachment.
        call_id = result.part.call_id
        if call_id is None:
            raise _unavailable_cached_result(cache_id, "has no recorded execution")
        if await _wait_for_execution_response(result.part.conversation_id, call_id) is None:
            raise _tool_result_not_ready_error(
                tool_call_id=call_id, retrieval_source=_RESPONSE_SOURCE_BY_REQUEST_TYPE[result.part.part_type]
            )
        result = await read_owned_cached_tool_result(cache_id, runtime=runtime)
        if result.part.part_type in _RESPONSE_SOURCE_BY_REQUEST_TYPE:
            raise _tool_result_not_ready_error(
                tool_call_id=call_id, retrieval_source=_RESPONSE_SOURCE_BY_REQUEST_TYPE[result.part.part_type]
            )
    value = _historical_artifact_read(result.value, result.part)
    if is_private_artifact_read_result(value):
        raise ToolError("Historical private artifact results cannot be exported.", tool_name="save_as_file")
    return value


async def _resolve_cached_result(
    cache_id: CacheLookupId,
    *,
    runtime: ToolRuntimeContext,
    view: str = "result",
) -> Any:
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

    if view == "summary" and cache_id.startswith(("art_", "cr_")):
        raise ToolError("Summary retrieval requires a tool call id.", tool_name="get_cached_result")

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
        return artifact.content

    if cache_id.startswith("cr_"):
        source = await read_owned_cached_tool_result(cache_id, runtime=runtime)
        return _historical_artifact_read(
            _owned_search_result(
                source.value, natural=source.value, tool_name=source.tool_name, runtime=runtime, slot_layout="natural"
            ),
            source.part,
        )

    # Intentionally use the bounded execution-response lookup here: it is the
    # previous tool_response path plus sub_agent_response, which lets live
    # retrieval hints hydrate both classes of oversized result.
    tool_call_id = cache_id
    part = await ConversationService.get_execution_response_by_call_id(conversation_id, tool_call_id)
    if part is not None:
        await _require_execution_result_access(part, runtime)
        retrieval_source = _response_source(part, tool_call_id=tool_call_id)
        if part.output_data is not None:
            return _historical_artifact_read(_owned_response_output(part, view=view, runtime=runtime), part)
        # Response exists with null output — not an outbox race.
        raise _tool_result_not_ready_error(
            tool_call_id=tool_call_id,
            retrieval_source=retrieval_source,
        )

    request_part = await ConversationService.get_execution_request_by_call_id(conversation_id, tool_call_id)
    if request_part is None:
        raise _execution_result_not_found(tool_call_id)
    await _require_execution_result_access(request_part, runtime)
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
            await _require_execution_result_access(waited, runtime)
            return _historical_artifact_read(_owned_response_output(waited, view=view, runtime=runtime), waited)

    raise _tool_result_not_ready_error(
        tool_call_id=tool_call_id,
        retrieval_source=retrieval_source,
    )


def _refetch_outcome(error: ToolError) -> str:
    if error.error_type == "ToolResultNotReady":
        return "not_ready"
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
        "Use this when a preview or summary is insufficient, or to re-hydrate an evicted tool result. "
        "A value that fits is returned whole. A larger value comes back one page at a time: pass path "
        "(from a truncation entry, e.g. items or contents[0].text) with offset/limit for a list or object, or "
        "start_char for text, then continue with the page's next_offset or next_start_char until it is null. "
        'To enumerate all object keys, start at offset=0 (path="" for the root) and follow next_offset. '
        "When a truncation supplies path_indices, pass those instead of path: each integer selects a sorted "
        "object key or a list position. Append 'key' to read that object key's name. This addresses long keys "
        "without repeating them. Object pages count entries whose oversized key is omitted and provide a "
        "path_indices truncation for retrieving their value. "
        "To find something instead of reading everything, add query (case-insensitive literal text) with the path "
        "or path_indices of a text or list value: text returns each match's start_char, line, and snippet (read "
        "around it with start_char); a list returns each matching item's index, locator, matched_values, and a "
        "short preview. Search pages report total_matches and continue from next_start_char or next_offset. "
        "Follow view=summary only when the retrieval hint specifies it; the default retrieves original data. "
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
    path: ResultPath | None = None,
    offset: PageOffset | None = None,
    limit: PageLimit | None = None,
    start_char: PageOffset | None = None,
    path_indices: list[ResultPathIndex] | None = None,
    query: SearchQuery | None = None,
    view: Literal["result", "summary"] = "result",
    *,
    runtime: ToolRuntimeContext,
) -> Any:
    """Retrieve full data or one page of it, observing only request-scoped eviction refetches.

    Args:
        cache_id: cr_/art_ id or a prior tool call id.
        path: Path into the stored value, as reported by a truncation entry.
        offset: First list item or sorted object key to return.
        limit: Maximum list items or object keys to return.
        start_char: First character to return (text only).
        path_indices: Sorted object-key/list positions; final 'key' reads an object key's name. Exclusive with path.
        query: Case-insensitive literal text to search for in the addressed text or list.
        path_indices: Sorted object-key/list positions; final key reads an object key name. Exclusive with path.
        view: Use summary only when a shortened-summary retrieval hint requests it.
    """
    active_refetch = is_active_eviction_stub(runtime.conversation.history, cache_id)
    model = runtime.execution.result_model
    budget_tokens = runtime.execution.result_budget_tokens
    if model is None or budget_tokens is None:
        raise ToolError(
            "get_cached_result requires an agent run with a resolved model tool-result budget.",
            tool_name="get_cached_result",
        )

    try:
        if path is not None and path_indices is not None:
            raise ToolError(
                "Pass either path or path_indices, not both",
                tool_name="get_cached_result",
                is_retryable=False,
                error_type="CachedResultPathInvalid",
            )
        resolved = await _resolve_cached_result(cache_id, runtime=runtime, view=view)
        private_artifact_read = is_private_artifact_read_result(resolved)
        stored = get_full_tool_result(resolved)

        def fit_page() -> Any:
            def count_tokens(content: str) -> int:
                return count_tool_message_tokens(
                    {
                        "role": "tool",
                        "name": "get_cached_result",
                        "tool_call_id": runtime.execution.call_id,
                        "content": content,
                    },
                    model=model,
                )

            paging = (
                path is not None
                or path_indices is not None
                or offset is not None
                or limit is not None
                or start_char is not None
            )
            if query is None and not paging:
                encoded = dumps_tool_message(stored)
                if len(encoded) <= STORED_RESULT_MAX_CHARS and count_tokens(encoded) <= budget_tokens:
                    return stored
            cursor: dict[str, Any] = {
                "cache_id": cache_id,
                "path": path or "",
                "budget_chars": STORED_RESULT_MAX_CHARS,
                "budget_tokens": budget_tokens,
                "count_tokens": count_tokens,
                "offset": offset,
                "limit": limit,
                "start_char": start_char,
                "path_indices": path_indices,
            }
            if query is None:
                return result_page(stored, retrieval_view=view, **cursor)
            return result_search(stored, query=query, **cursor)

        try:
            result = await asyncio.to_thread(fit_page)
        except ToolResultBudgetUnavailable as exc:
            raise ToolError(str(exc), tool_name="get_cached_result", error_type="ContextBudgetUnavailable") from exc
        except (LookupError, ValueError) as exc:
            raise ToolError(
                str(exc),
                tool_name="get_cached_result",
                is_retryable=False,
                error_type="CachedResultPathInvalid",
            ) from exc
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
        if private_artifact_read:
            return private_artifact_read_result(result)
        if isinstance(stored, CitationSourceResult) and isinstance(result, dict):
            if result is stored:
                return result
            slots = cached_page_citation_slots(stored, stored.source_hint, result)
            if slots:
                hint = {**stored.source_hint, "slots": slots}
                hint["ordinals"] = sorted(
                    {
                        citation_handle_ordinal(handle)
                        for _path, handle in citation_source_slots(
                            result,
                            source_kind=hint["source_kind"],
                            slot_layout=hint["slot_layout"],
                            expected_slots=slots,
                        )
                    }
                )
                return CitationSourceResult(result, hint)
        return result
