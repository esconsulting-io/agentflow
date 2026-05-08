"""
Tool for retrieving full data by cache_id or artifact_id.

Accepts any ID that resolves to stored data: ``cr_`` prefixed IDs look
up the ResultCache (tool results), ``art_`` prefixed IDs look up the
artifact content store.
"""

from typing import Any

from framework.decorators import tool
from framework.exceptions import ToolError
from framework.tools.result_cache import get_result_cache


@tool(
    agent=None,
    name="get_cached_result",
    label="Get Cached Result",
    description=(
        "Retrieve the full data behind a cache_id (cr_...) or artifact_id (art_...). "
        "Use this when the summary preview is insufficient and you need the "
        "complete dataset for analysis."
    ),
    tags=["cache", "artifact", "retrieval"],
    group="Agent Capabilities",
    icon="circle_stack",
    show_in_timeline=False,
)
async def get_cached_result(
    cache_id: str,
    **kwargs: Any,
) -> dict[str, Any]:
    """Retrieve full data by ID.

    Args:
        cache_id: A ``cr_`` cache ID from a tool result or an ``art_``
            artifact ID from an artifact marker.
    """
    conversation_id = kwargs.get("conversation_id")
    if not conversation_id:
        raise ToolError(
            "get_cached_result requires a conversation context.",
            tool_name="get_cached_result",
        )

    if cache_id.startswith("art_"):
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
        return artifact.content if isinstance(artifact.content, dict) else {}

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
