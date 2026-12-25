"""Live MainAgent journeys across the YouTube tools and their web neighbours.

Requires a running AgentFlow API (see ``chat_timeline``) with a real LLM, a YouTube Data API key, and a Perplexity
key. Assertions are structural: which tools ran (and which must not), their validated arguments, terminal success,
and facts the answer can only contain if it used the returned data.
"""

from __future__ import annotations

import re

import pytest

from agentflow_core.bundled.tools.youtube.youtube_tools import (
    get_youtube_transcript,
    list_youtube_videos,
    search_youtube_videos,
)
from tests.e2e.tools.chat_timeline import chat

pytestmark = [pytest.mark.e2e, pytest.mark.real_api, pytest.mark.live]

_YOUTUBE_TOOLS = ("search_youtube_videos", "list_youtube_videos", "get_youtube_transcript")
_EMBED_VIDEO_ID_RE = re.compile(r"<youtube_video\b[^>]*\bvideoId=\"([A-Za-z0-9_-]{11})\"")


async def test_main_agent_reads_a_youtube_link_with_the_transcript_tool() -> None:
    """Fails when MainAgent fetches a YouTube link as a web page or answers without reading its captions."""
    turn = await chat("What does the narrator say about the elephants in https://www.youtube.com/watch?v=jNQXAC9IVRw ?")

    assert turn.calls("get_url_context") == []
    reads = turn.calls("get_youtube_transcript")
    assert len(reads) == 1
    get_youtube_transcript.get().args_schema.model_validate(reads[0].arguments)
    assert reads[0].succeeded
    assert reads[0].result["videoId"] == "jNQXAC9IVRw"
    assert "trunk" in turn.answer.lower()


async def test_main_agent_answers_duration_and_views_of_a_pasted_link_with_one_lookup() -> None:
    """Fails when MainAgent searches for a video it was given, or answers duration without the looked-up row."""
    turn = await chat("How long is https://youtu.be/dQw4w9WgXcQ and how many views does it have?")

    assert turn.calls("search_youtube_videos") == []
    lookups = turn.calls("list_youtube_videos")
    assert len(lookups) == 1
    list_youtube_videos.get().args_schema.model_validate(lookups[0].arguments)
    assert lookups[0].arguments["video_ids"] == ["dQw4w9WgXcQ"]
    assert lookups[0].succeeded
    assert lookups[0].result["videos"][0]["duration"] == "PT3M34S"
    assert re.search(r"3:34|3 min(ute)?s?,? (and )?34 s", turn.answer)


async def test_main_agent_finds_a_video_by_topic_and_embeds_a_returned_result() -> None:
    """Fails when MainAgent does not search YouTube for a video topic or embeds a video the search did not return."""
    turn = await chat("Find me a YouTube video that explains pgvector HNSW indexes and show it.")

    searches = turn.calls("search_youtube_videos")
    assert len(searches) == 1
    search_youtube_videos.get().args_schema.model_validate(searches[0].arguments)
    assert searches[0].succeeded
    returned_ids = {row["videoId"] for row in searches[0].result["results"]}
    embedded_ids = set(_EMBED_VIDEO_ID_RE.findall(turn.answer))
    assert embedded_ids and embedded_ids <= returned_ids


async def test_main_agent_filters_by_duration_and_views_without_a_follow_up_lookup() -> None:
    """Fails when MainAgent needs list_youtube_videos for duration/views that search rows already carry."""
    turn = await chat("On YouTube, what is the most-viewed beginner PostgreSQL tutorial that is under 20 minutes long?")

    searches = turn.calls("search_youtube_videos")
    assert searches
    assert all(search.succeeded for search in searches)
    assert all("duration" in row and "viewCount" in row for search in searches for row in search.result["results"])
    assert turn.calls("list_youtube_videos") == []


async def test_main_agent_uses_web_search_not_youtube_for_a_written_article() -> None:
    """Fails when a request for a written article is routed to the YouTube tools."""
    turn = await chat("Find a written blog post comparing pgvector and Pinecone.")

    assert turn.calls("search_web")
    for tool_name in _YOUTUBE_TOOLS:
        assert turn.calls(tool_name) == []
