from __future__ import annotations

import contextlib
from typing import Any

from dotenv import load_dotenv
import httpx

from framework.base_client import BaseClientSingleton, client
from framework.services.tenant_external_api_key_service import resolve_external_api_key


class YouTubeClient:
    """Minimal YouTube Data API v3 wrapper using API key authentication.

    Provides thin async helpers for search and video details.
    """

    BASE_URL = "https://www.googleapis.com/youtube/v3"

    def __init__(self) -> None:
        # Load .env to ensure GOOGLE_API_KEY is available
        with contextlib.suppress(Exception):
            load_dotenv(override=True)

        # Single shared AsyncClient; no retries or backoff to keep minimal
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
            "maxResults": max(1, min(int(max_results or 10), 50)),
            "order": order or "relevance",
            "key": api_key,
        }
        r = await self._client.get("/search", params=params)
        r.raise_for_status()
        data = r.json()

        # Normalize to a compact list the tools can return directly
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
                        "description": snip.get("description"),
                        "publishedAt": snip.get("publishedAt"),
                        "channelId": snip.get("channelId"),
                        "channelTitle": snip.get("channelTitle"),
                        "thumbnails": snip.get("thumbnails"),
                    }
                )
        return {"results": results}

    async def list_videos(self, video_ids: list[str]) -> dict[str, Any]:
        if not video_ids:
            return {"videos": []}
        api_key = await self._resolve_api_key()
        ids_csv = ",".join([v for v in video_ids if v])
        params = {
            "part": "snippet,contentDetails,statistics",
            "id": ids_csv,
            "key": api_key,
        }
        r = await self._client.get("/videos", params=params)
        r.raise_for_status()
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
                        "description": snip.get("description"),
                        "publishedAt": snip.get("publishedAt"),
                        "channelId": snip.get("channelId"),
                        "channelTitle": snip.get("channelTitle"),
                        "thumbnails": snip.get("thumbnails"),
                        "duration": details.get("duration"),
                        "statistics": stats,
                    }
                )
        return {"videos": videos}

    async def _resolve_api_key(self) -> str:
        api_key = await resolve_external_api_key("youtube")
        if not api_key:
            raise ValueError("Missing GOOGLE_API_KEY for YouTube Data API")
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
