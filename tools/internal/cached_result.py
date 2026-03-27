"""
Tool for retrieving full cached tool results by cache_id.

When tool results exceed the cache threshold, the LLM receives a compact
summary with a cache_id. This tool lets any agent retrieve the full
original data for analysis without re-running the original tool.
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
        "Retrieve the full data behind a cache_id from a previous tool result. "
        "Use this when the summary preview is insufficient and you need the "
        "complete dataset for analysis. Much faster than re-running the original tool."
    ),
    tags=["cache", "retrieval"],
    group="Agent Capabilities",
    icon="circle_stack",
)
async def get_cached_result(
    cache_id: str,
    **kwargs: Any,
) -> dict[str, Any]:
    """Retrieve full cached tool result by cache_id.

    Args:
        cache_id: The cache identifier (cr_...) from a previous tool result summary.
    """
    conversation_id = kwargs.get("conversation_id")
    if not conversation_id:
        raise ToolError(
            "get_cached_result requires a conversation context.",
            tool_name="get_cached_result",
        )

    cache = get_result_cache()
    data = await cache.get(conversation_id, cache_id)
    if data is None:
        raise ToolError(
            f"Cache entry '{cache_id}' not found or expired. Re-run the original tool to get fresh data.",
            tool_name="get_cached_result",
        )

    return data
