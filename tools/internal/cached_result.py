"""
Tool for retrieving full data by cache_id, artifact_id, or tool_call_id.

Accepts any ID that resolves to stored data: ``cr_`` prefixed IDs look
up the ResultCache (tool results), ``art_`` prefixed IDs look up the
artifact content store, and any other value is treated as a
``tool_call_id`` and resolved via ``conversation_parts.tool_response``
within the current conversation.
"""

import re
from typing import Annotated, Any

from pydantic import Field

from framework.decorators import tool
from framework.exceptions import ToolError
from framework.services.conversation_service import ConversationService
from framework.tools.result_cache import get_result_cache

MAX_CACHE_LOOKUP_ID_CHARS = 256
CACHE_LOOKUP_ID_PATTERN = r"^\S+$"
RESULT_CACHE_ID_PATTERN = r"^cr_[a-f0-9]{12}$"
ARTIFACT_ID_PATTERN = r"^art_[A-Za-z0-9_-]{1,128}$"
_RESULT_CACHE_ID_RE = re.compile(RESULT_CACHE_ID_PATTERN)
_ARTIFACT_ID_RE = re.compile(ARTIFACT_ID_PATTERN)
CacheLookupId = Annotated[
    str,
    Field(min_length=1, max_length=MAX_CACHE_LOOKUP_ID_CHARS, pattern=CACHE_LOOKUP_ID_PATTERN),
]


@tool(
    agent=None,
    name="get_cached_result",
    label="Get Cached Result",
    description=(
        "Retrieve the full data behind a cache_id (cr_...), artifact_id (art_...), "
        "or a tool_call_id from a prior tool_response (e.g. 'call_xxx'). "
        "Use this when the summary preview is insufficient and you need the "
        "complete dataset for analysis, or to re-hydrate an evicted tool result."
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
            ID, or a ``tool_call_id`` from a prior tool_response message.
    """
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

    part = await ConversationService.get_tool_response_by_call_id(conversation_id, cache_id)
    if part is None or part.output_data is None:
        raise ToolError(
            f"No tool_response found for call_id '{cache_id}' in this conversation. "
            "Re-run the original tool to refresh the result.",
            tool_name="get_cached_result",
        )
    return part.output_data
