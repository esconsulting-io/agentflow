from __future__ import annotations

from typing import Any, Literal

from config.settings import MASTER_AGENT_NAME
from framework.base_client import depends_on_client
from framework.decorators.tool import tool
from tools.youtube.client_singleton import get_youtube_client


@tool(
    name="search_youtube_videos",
    label="Search YouTube",
    agent=MASTER_AGENT_NAME,
    description="Search YouTube videos and return videoId/title/description/thumbnail metadata.",
    icon="youtube",
    icon_color="red",
    tags=["youtube", "search", "videos"],
    group="YouTube",
)
@depends_on_client("youtube")
async def search_youtube_videos(
    query: str,
    max_results: int = 10,
    order: Literal["relevance", "date", "viewCount", "rating", "title"] = "relevance",
) -> dict[str, Any]:
    """Search YouTube for videos.

    Args:
        query: Search query string.
        max_results: Max number of results (1-50).
        order: Result ordering. Valid values: relevance, date, viewCount, rating, title.

    Returns:
        JSON with a "results" array of compact video items.
    """
    client = await get_youtube_client()
    if client is None:
        raise RuntimeError("YouTube client is not available")
    return await client.search_videos(query=query, max_results=max_results, order=order)


@tool(
    name="list_youtube_videos",
    label="Get Video Details",
    agent=MASTER_AGENT_NAME,
    description="Fetch detailed info for given video IDs (snippet, contentDetails, statistics).",
    icon="youtube",
    icon_color="red",
    tags=["youtube", "videos", "details"],
    group="YouTube",
)
@depends_on_client("youtube")
async def list_youtube_videos(video_ids: list[str]) -> dict[str, Any]:
    """Get details for specific YouTube video IDs.

    Args:
        video_ids: List of YouTube video IDs.

    Returns:
        JSON with a "videos" array containing title, thumbnails, duration, and statistics.
    """
    client = await get_youtube_client()
    if client is None:
        raise RuntimeError("YouTube client is not available")
    return await client.list_videos(video_ids=video_ids)
