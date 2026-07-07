"""
Tool for retrieving full data by cache_id, artifact_id, or tool_call_id.

Accepts any ID that resolves to stored data: ``cr_`` prefixed IDs look
up the ResultCache (tool results), ``art_`` prefixed IDs look up the
artifact content store, and any other value is treated as a
``tool_call_id`` and resolved via the ``tool_response`` or
``sub_agent_response`` execution response row within the current conversation.
"""

import re
from typing import Annotated, Any

from pydantic import Field

from framework.decorators import tool
from framework.exceptions import ToolError
from framework.services.conversation_service import ConversationService
from framework.tools.result_cache import get_result_cache
from framework.tools.tool import RESERVED_TOOL_CONTEXT_PARAM_NAMES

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
_ALLOWED_RUNTIME_KWARGS = RESERVED_TOOL_CONTEXT_PARAM_NAMES
CacheLookupId = Annotated[
    str,
    Field(min_length=1, max_length=MAX_CACHE_LOOKUP_ID_CHARS, pattern=CACHE_LOOKUP_ID_PATTERN),
]


def _tool_result_not_ready_payload(*, tool_call_id: str, retrieval_source: str) -> dict[str, Any]:
    return {
        "error_message": (
            f"Result for tool_call_id '{tool_call_id}' has not been persisted yet. "
            "Retry this get_cached_result call with that same ID."
        ),
        "error_type": "ToolResultNotReady",
        "retryable": True,
        "source": retrieval_source,
        "tool_call_id": tool_call_id,
    }


@tool(
    agent=[],
    name="get_cached_result",
    label="Get Cached Result",
    description=(
        "Retrieve the full data behind a cache_id (cr_...), artifact_id (art_...), "
        "or a tool_call_id from a prior tool/sub-agent response (e.g. 'call_xxx'). "
        "Use this when the summary preview is insufficient and you need the "
        "complete dataset for analysis, or to re-hydrate an evicted tool result. "
        "If a just-completed tool_call_id has not been persisted yet, this returns "
        "error_type='ToolResultNotReady' with retryable=true, source, and tool_call_id; "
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
    **kwargs: Any,
) -> dict[str, Any]:
    """Retrieve full data by ID.

    Args:
        cache_id: A ``cr_`` cache ID from a tool result, an ``art_`` artifact
            ID, or a ``tool_call_id`` from a prior tool/sub-agent response
            message. A not-yet-persisted execution response returns a structured
            ``ToolResultNotReady`` payload with ``retryable=True``.
    """
    unexpected_kwargs = sorted(set(kwargs) - _ALLOWED_RUNTIME_KWARGS)
    if unexpected_kwargs:
        raise ToolError(
            f"Unknown parameter(s) for get_cached_result: {', '.join(unexpected_kwargs)}. "
            "Valid model parameters: ['cache_id']; runtime context is framework-injected.",
            tool_name="get_cached_result",
        )

    if (
        not isinstance(cache_id, str)
        or not cache_id
        or len(cache_id) > MAX_CACHE_LOOKUP_ID_CHARS
        or any(char.isspace() for char in cache_id)
    ):
        raise ToolError(
            "cache_id must be a non-empty ID without whitespace "
            f"and no longer than {MAX_CACHE_LOOKUP_ID_CHARS} characters.",
            tool_name="get_cached_result",
        )

    conversation_id = kwargs.get("conversation_id")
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
            )
        if artifact.conversation_id != conversation_id:
            raise ToolError(
                f"Artifact '{cache_id}' not found in this conversation.",
                tool_name="get_cached_result",
            )
        if not isinstance(artifact.content, dict):
            raise ToolError(
                f"Artifact '{cache_id}' has invalid content.",
                tool_name="get_cached_result",
            )
        return artifact.content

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
                "retry with that artifact_id. Otherwise re-run the original tool.",
                tool_name="get_cached_result",
            )
        return data

    # Intentionally use the bounded execution-response lookup here: it is the
    # previous tool_response path plus sub_agent_response, which lets live
    # retrieval hints hydrate both classes of oversized result.
    tool_call_id = cache_id
    part = await ConversationService.get_execution_response_by_call_id(conversation_id, tool_call_id)
    if part is None:
        request_part = await ConversationService.get_execution_request_by_call_id(conversation_id, tool_call_id)
        if request_part is None:
            raise ToolError(
                f"No tool or sub-agent response found for call_id '{tool_call_id}' in this conversation. "
                "Re-run the original tool to refresh the result.",
                tool_name="get_cached_result",
            )
        request_part_type = getattr(request_part, "part_type", None)
        retrieval_source = _RESPONSE_SOURCE_BY_REQUEST_TYPE.get(request_part_type)
        if retrieval_source is None:
            raise ToolError(
                f"Unsupported execution request part_type for call_id '{tool_call_id}': {request_part_type!r}.",
                tool_name="get_cached_result",
            )
        return _tool_result_not_ready_payload(tool_call_id=tool_call_id, retrieval_source=retrieval_source)
    response_part_type = getattr(part, "part_type", None)
    retrieval_source = _RESPONSE_SOURCE_BY_RESPONSE_TYPE.get(response_part_type)
    if retrieval_source is None:
        raise ToolError(
            f"Unsupported execution response part_type for call_id '{tool_call_id}': {response_part_type!r}.",
            tool_name="get_cached_result",
        )
    if part.output_data is None:
        return _tool_result_not_ready_payload(tool_call_id=tool_call_id, retrieval_source=retrieval_source)
    return part.output_data
