from __future__ import annotations

import contextlib
from typing import Any

import httpx

from framework.base_client import BaseClientSingleton, client
from framework.exceptions import ToolError
from framework.security.redaction import redact_text
from framework.services.tenant_external_api_key_service import resolve_external_api_key

MAX_YOUTUBE_RESULTS = 50
MAX_YOUTUBE_VIDEO_IDS = 50
MAX_YOUTUBE_DESCRIPTION_CHARS = 500


class YouTubeClient:
    """Minimal YouTube Data API v3 wrapper using API key authentication.

    Provides thin async helpers for search and video details.
    """

    BASE_URL = "https://www.googleapis.com/youtube/v3"

    def __init__(self) -> None:
        # Single shared AsyncClient; no retries or backoff to keep minimal.
        self._client = httpx.AsyncClient(base_url=self.BASE_URL, timeout=30.0)

    async def close(self) -> None:
        with contextlib.suppress(Exception):
            await self._client.aclose()

    async def search_videos(self, query: str, max_results: int = 10, order: str = "relevance") -> dict[str, Any]:
        api_key = await self._resolve_api_key()
        params = {
            "part": "snippet",
            "q": query,
            "type": "video",
            "maxResults": max_results,
            "order": order,
            "key": api_key,
        }
        r = await self._get("/search", params=params)
        data = r.json()

        # Map the provider response into the compact shape returned by the tool.
        items = data.get("items", [])
        results: list[dict[str, Any]] = []
        for it in items:
            vid = ((it or {}).get("id") or {}).get("videoId")
            snip = (it or {}).get("snippet") or {}
            if vid:
                results.append(
                    {
                        "videoId": vid,
                        "title": snip.get("title"),
                        "description": _description_preview(snip.get("description")),
                        "publishedAt": snip.get("publishedAt"),
                        "channelId": snip.get("channelId"),
                        "channelTitle": snip.get("channelTitle"),
                        "thumbnail": _thumbnail_url(snip.get("thumbnails")),
                    }
                )
        return {"results": results}

    async def list_videos(self, video_ids: list[str]) -> dict[str, Any]:
        if not video_ids:
            return {"videos": []}
        api_key = await self._resolve_api_key()
        ids_csv = ",".join(video_ids)
        params = {
            "part": "snippet,contentDetails,statistics",
            "id": ids_csv,
            "key": api_key,
        }
        r = await self._get("/videos", params=params)
        data = r.json()

        items = data.get("items", [])
        videos: list[dict[str, Any]] = []
        for it in items:
            vid = it.get("id")
            snip = it.get("snippet", {})
            stats = it.get("statistics", {})
            details = it.get("contentDetails", {})
            if vid:
                videos.append(
                    {
                        "videoId": vid,
                        "title": snip.get("title"),
                        "description": _description_preview(snip.get("description")),
                        "publishedAt": snip.get("publishedAt"),
                        "channelId": snip.get("channelId"),
                        "channelTitle": snip.get("channelTitle"),
                        "thumbnail": _thumbnail_url(snip.get("thumbnails")),
                        "duration": details.get("duration"),
                        "statistics": stats,
                    }
                )
        return {"videos": videos}

    async def _get(self, path: str, *, params: dict[str, Any]) -> httpx.Response:
        try:
            response = await self._client.get(path, params=params)
            response.raise_for_status()
            return response
        except httpx.HTTPStatusError as exc:
            status_code = exc.response.status_code
            body = redact_text(exc.response.text, max_chars=500)
            raise ToolError(
                f"YouTube API request failed with status {status_code}",
                tool_name="youtube",
                details={"status": status_code, "response": body},
                is_retryable=500 <= status_code < 600,
                error_type="YOUTUBE_API_ERROR",
            ) from exc
        except httpx.HTTPError as exc:
            raise ToolError(
                "YouTube API request failed",
                tool_name="youtube",
                details={"error": redact_text(str(exc), max_chars=500)},
                is_retryable=True,
                error_type="YOUTUBE_API_ERROR",
            ) from exc

    async def _resolve_api_key(self) -> str:
        api_key = await resolve_external_api_key("youtube")
        if not api_key:
            raise ToolError(
                "Missing YouTube API key",
                tool_name="youtube",
                is_retryable=False,
                error_type="YOUTUBE_API_KEY_MISSING",
            )
        return api_key


@client(name="youtube")
class YouTubeClientSingleton(BaseClientSingleton[YouTubeClient]):
    def __init__(self):
        super().__init__(YouTubeClient, name="youtube")

    async def _initialize(self) -> None:
        self._instance = YouTubeClient()
        self._is_initialized = True


async def get_youtube_client() -> YouTubeClient:
    from framework.base_client import get_client

    client = await get_client("youtube")
    if client is None:
        raise RuntimeError("YouTube client is not available")
    return client


__all__ = ["get_youtube_client", "YouTubeClient"]


def _description_preview(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    if len(value) <= MAX_YOUTUBE_DESCRIPTION_CHARS:
        return value
    return value[:MAX_YOUTUBE_DESCRIPTION_CHARS] + "... [truncated]"


def _thumbnail_url(thumbnails: Any) -> str | None:
    if not isinstance(thumbnails, dict):
        return None
    for key in ("medium", "default", "high"):
        item = thumbnails.get(key)
        if isinstance(item, dict) and isinstance(item.get("url"), str):
            return item["url"]
    return None
