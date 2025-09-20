from __future__ import annotations

import asyncio
import logging
import os
from typing import Any, Dict, List, Optional

from dotenv import load_dotenv
import httpx

from framework.base_client import BaseClientSingleton, client

logger = logging.getLogger(__name__)


class YouTubeClient:
    """Minimal YouTube Data API v3 wrapper using API key authentication.

    Provides thin async helpers for search and video details.
    """

    BASE_URL = "https://www.googleapis.com/youtube/v3"

    def __init__(self, api_key: Optional[str] = None) -> None:
        # Load .env to ensure GOOGLE_API_KEY is available
        try:
            load_dotenv(override=True)
        except Exception:
            pass

        self._api_key = api_key or os.getenv("GOOGLE_API_KEY")
        if not self._api_key:
            raise ValueError("Missing GOOGLE_API_KEY for YouTube Data API")

        # Single shared AsyncClient; no retries or backoff to keep minimal
        self._client = httpx.AsyncClient(base_url=self.BASE_URL, timeout=30.0)

    async def close(self) -> None:
        try:
            await self._client.aclose()
        except Exception:
            pass

    async def search_videos(self, query: str, max_results: int = 10, order: str = "relevance") -> Dict[str, Any]:
        params = {
            "part": "snippet",
            "q": query,
            "type": "video",
            "maxResults": max(1, min(int(max_results or 10), 50)),
            "order": order or "relevance",
            "key": self._api_key,
        }
        r = await self._client.get("/search", params=params)
        r.raise_for_status()
        data = r.json()

        # Normalize to a compact list the tools can return directly
        items = data.get("items", [])
        results: List[Dict[str, Any]] = []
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

    async def list_videos(self, video_ids: List[str]) -> Dict[str, Any]:
        if not video_ids:
            return {"videos": []}
        ids_csv = ",".join([v for v in video_ids if v])
        params = {
            "part": "snippet,contentDetails,statistics",
            "id": ids_csv,
            "key": self._api_key,
        }
        r = await self._client.get("/videos", params=params)
        r.raise_for_status()
        data = r.json()

        items = data.get("items", [])
        videos: List[Dict[str, Any]] = []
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


@client(name="youtube")
class YouTubeClientSingleton(BaseClientSingleton[YouTubeClient]):
    def __init__(self):
        super().__init__(YouTubeClient, name="youtube")

    async def _initialize(self) -> None:
        try:
            self._instance = YouTubeClient()
            self._is_initialized = True
        except Exception as e:
            logger.error(f"Failed to initialize YouTube client: {e}")
            self._instance = None


async def get_youtube_client() -> Optional[YouTubeClient]:
    from framework.base_client import get_client

    return await get_client("youtube")


__all__ = ["get_youtube_client", "YouTubeClient"]


