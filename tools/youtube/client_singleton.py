from __future__ import annotations

import asyncio
import random
import re
from typing import Any, NoReturn

import httpx

from framework.base_client import BaseClientSingleton, client
from framework.context.tool_context import get_tenant_id
from framework.database.connection import get_current_tenant
from framework.exceptions import ToolError
from framework.integrations.availability import resolve_required_integration_api_key
from framework.logging.enhanced_logger import get_logger
from framework.security.redaction import redact_text
from framework.tools.result_summarizers import TTL_REALTIME
from framework.utils.single_flight_cache import SingleFlightTtlCache

logger = get_logger()

MAX_YOUTUBE_SEARCH_RESULTS = 20
MAX_YOUTUBE_VIDEO_IDS = 10
MAX_YOUTUBE_DESCRIPTION_CHARS = 500
MAX_YOUTUBE_ERROR_CHARS = 300
YOUTUBE_INTEGRATION_ID = "youtube"
YOUTUBE_DISPLAY_NAME = "YouTube Data API"
YOUTUBE_WATCH_URL = "https://www.youtube.com/watch?v="
YOUTUBE_VIDEO_ID_RE = re.compile(r"^[A-Za-z0-9_-]{11}$")
YOUTUBE_STATISTICS_KEYS = ("viewCount", "likeCount", "commentCount")
YOUTUBE_HTTP_TIMEOUT = httpx.Timeout(10.0, connect=3.0)
YOUTUBE_RETRY_STATUS_CODES = frozenset({502, 503, 504})
YOUTUBE_RETRY_BACKOFF_SECONDS = (0.5, 1.0)
SEARCH_CACHE_MAX_ENTRIES = 256
# Google reports why a request failed in ``error.errors[].reason`` and ``error.details[].reason``.
_QUOTA_REASONS = frozenset({"quotaexceeded", "dailylimitexceeded"})
_RATE_LIMIT_REASONS = frozenset({"ratelimitexceeded", "userratelimitexceeded"})
_REJECTED_KEY_REASONS = frozenset(
    {
        "keyinvalid",
        "keyexpired",
        "api_key_invalid",
        "api_key_service_blocked",
        "api_key_http_referrer_blocked",
        "accessnotconfigured",
        "service_disabled",
        "iprefererblocked",
    }
)


SearchCacheKey = tuple[str, str, int, str]
_search_results: SingleFlightTtlCache[SearchCacheKey, list[dict[str, Any]]] = SingleFlightTtlCache(
    name="search_youtube_videos",
    max_entries=SEARCH_CACHE_MAX_ENTRIES,
    ttl_seconds=TTL_REALTIME,
)


class YouTubeClient:
    """YouTube Data API v3 wrapper using API key authentication.

    Every failure raises a ``ToolError`` named for the calling tool; a response that breaks the documented
    contract is a ``PROVIDER_ERROR``, never an empty success.
    """

    BASE_URL = "https://www.googleapis.com/youtube/v3"

    def __init__(self) -> None:
        self._client = httpx.AsyncClient(base_url=self.BASE_URL, timeout=YOUTUBE_HTTP_TIMEOUT)

    async def close(self) -> None:
        await self._client.aclose()

    async def search_videos(self, *, tool_name: str, query: str, limit: int, order: str) -> list[dict[str, Any]]:
        """Serve a tenant's repeated or concurrent identical search once per TTL_REALTIME (each costs 101 units)."""
        # A cached public result still requires the workspace's current integration configuration.
        api_key = await _resolve_api_key(tool_name)
        tenant_id = get_tenant_id() or get_current_tenant()
        if tenant_id is None:
            return await self._search_videos(
                tool_name=tool_name, query=query, limit=limit, order=order, api_key=api_key
            )
        cache_key: SearchCacheKey = (tenant_id, " ".join(query.split()).casefold(), limit, order)
        rows = await _search_results.get_or_load(
            cache_key,
            lambda: self._search_videos(tool_name=tool_name, query=query, limit=limit, order=order, api_key=api_key),
        )
        return [dict(row) for row in rows]

    async def _search_videos(
        self, *, tool_name: str, query: str, limit: int, order: str, api_key: str
    ) -> list[dict[str, Any]]:
        params = {
            "part": "snippet",
            "q": query,
            "type": "video",
            "maxResults": limit,
            "order": order,
            "key": api_key,
        }
        items = await self._get_items("/search", params=params, tool_name=tool_name)
        rows: list[dict[str, Any]] = []
        for index, item in enumerate(items):
            item_id = item.get("id")
            if not isinstance(item_id, dict):
                _raise_unexpected_shape(tool_name, f"items[{index}].id is not an object")
            video_id = _required_video_id(item_id.get("videoId"), tool_name=tool_name, index=index)
            snippet = _required_dict(item, "snippet", tool_name=tool_name, index=index)
            rows.append(_video_row(video_id, snippet, tool_name=tool_name, index=index))
        if not rows:
            return rows
        return await self._with_duration_and_views(rows, api_key=api_key, tool_name=tool_name)

    async def _with_duration_and_views(
        self,
        rows: list[dict[str, Any]],
        *,
        api_key: str,
        tool_name: str,
    ) -> list[dict[str, Any]]:
        """Add duration and viewCount to search rows with one batched videos.list call (1 quota unit).

        A search hit that videos.list no longer returns (made private or deleted since indexing) cannot be shown,
        so it is left out and logged.
        """
        params = {"part": "contentDetails,statistics", "id": ",".join(row["videoId"] for row in rows), "key": api_key}
        items = await self._get_items("/videos", params=params, tool_name=tool_name)
        details_by_id: dict[str, tuple[str, dict[str, int]]] = {}
        for index, item in enumerate(items):
            video_id = _required_video_id(item.get("id"), tool_name=tool_name, index=index)
            details = _required_dict(item, "contentDetails", tool_name=tool_name, index=index)
            statistics = _required_dict(item, "statistics", tool_name=tool_name, index=index)
            details_by_id[video_id] = (
                _required_str(details, "duration", tool_name=tool_name, index=index),
                _int_statistics(statistics, tool_name=tool_name, index=index),
            )
        enriched: list[dict[str, Any]] = []
        for row in rows:
            if row["videoId"] not in details_by_id:
                logger.info(
                    "Dropped a YouTube search hit that has no video details",
                    event="youtube.search_hit_without_details",
                    data={"tool_name": tool_name, "video_id": row["videoId"]},
                )
                continue
            duration, statistics = details_by_id[row["videoId"]]
            row["duration"] = duration
            if "viewCount" in statistics:
                row["viewCount"] = statistics["viewCount"]
            enriched.append(row)
        return enriched

    async def list_videos(self, *, tool_name: str, video_ids: list[str]) -> dict[str, Any]:
        api_key = await _resolve_api_key(tool_name)
        params = {
            "part": "snippet,contentDetails,statistics",
            "id": ",".join(video_ids),
            "key": api_key,
        }
        items = await self._get_items("/videos", params=params, tool_name=tool_name)
        videos: list[dict[str, Any]] = []
        for index, item in enumerate(items):
            video_id = _required_video_id(item.get("id"), tool_name=tool_name, index=index)
            snippet = _required_dict(item, "snippet", tool_name=tool_name, index=index)
            details = _required_dict(item, "contentDetails", tool_name=tool_name, index=index)
            statistics = _required_dict(item, "statistics", tool_name=tool_name, index=index)
            row = _video_row(video_id, snippet, tool_name=tool_name, index=index)
            row["duration"] = _required_str(details, "duration", tool_name=tool_name, index=index)
            row["statistics"] = _int_statistics(statistics, tool_name=tool_name, index=index)
            videos.append(row)
        found = {video["videoId"] for video in videos}
        return {"videos": videos, "missing_video_ids": [video_id for video_id in video_ids if video_id not in found]}

    async def _get_items(self, path: str, *, params: dict[str, Any], tool_name: str) -> list[dict[str, Any]]:
        response = await self._get(path, params=params, tool_name=tool_name)
        try:
            body = response.json()
        except ValueError:
            _raise_unexpected_shape(tool_name, "body is not JSON")
        if not isinstance(body, dict) or not isinstance(body.get("items"), list):
            _raise_unexpected_shape(tool_name, "items is not a list")
        items = body["items"]
        for index, item in enumerate(items):
            if not isinstance(item, dict):
                _raise_unexpected_shape(tool_name, f"items[{index}] is not an object")
        return items

    async def _get(self, path: str, *, params: dict[str, Any], tool_name: str) -> httpx.Response:
        """GET once, retrying a single time after a connect/protocol failure or HTTP 502/503/504."""
        try:
            response = await self._get_once(path, params=params, tool_name=tool_name, retry_on_transient=True)
        except _TransientYouTubeFailure as failure:
            backoff_seconds = random.uniform(*YOUTUBE_RETRY_BACKOFF_SECONDS)
            logger.warning(
                f"Retrying YouTube request after transient failure: {failure.reason}",
                event="youtube.provider_retry",
                data={"tool_name": tool_name, "reason": failure.reason, "backoff_s": round(backoff_seconds, 3)},
            )
            await asyncio.sleep(backoff_seconds)
            response = await self._get_once(path, params=params, tool_name=tool_name, retry_on_transient=False)
        if response.status_code != 200:
            _raise_status_error(response, tool_name=tool_name)
        return response

    async def _get_once(
        self,
        path: str,
        *,
        params: dict[str, Any],
        tool_name: str,
        retry_on_transient: bool,
    ) -> httpx.Response:
        try:
            response = await self._client.get(path, params=params)
        except (httpx.ConnectError, httpx.RemoteProtocolError) as exc:
            if retry_on_transient:
                raise _TransientYouTubeFailure(type(exc).__name__) from exc
            _raise_transport_error(exc, tool_name=tool_name)
        except httpx.HTTPError as exc:
            _raise_transport_error(exc, tool_name=tool_name)
        if retry_on_transient and response.status_code in YOUTUBE_RETRY_STATUS_CODES:
            raise _TransientYouTubeFailure(f"HTTP {response.status_code}")
        return response


class _TransientYouTubeFailure(Exception):
    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


async def _resolve_api_key(tool_name: str) -> str:
    try:
        return await resolve_required_integration_api_key(
            "youtube",
            integration_id=YOUTUBE_INTEGRATION_ID,
            tool_name=tool_name,
            display_name=YOUTUBE_DISPLAY_NAME,
            tenant_id=get_tenant_id() or get_current_tenant(),
        )
    except ToolError as exc:
        if exc.error_type == "INTEGRATION_NOT_CONFIGURED":
            raise ToolError(
                "No YouTube API key is configured for this workspace; tell the user an admin can add one in "
                "Integrations settings. Do not retry.",
                tool_name=tool_name,
                error_type="CONFIGURATION_ERROR",
                is_retryable=False,
                details={"integration_id": YOUTUBE_INTEGRATION_ID},
            ) from exc
        raise


def _google_error(response: httpx.Response) -> dict[str, Any] | None:
    try:
        body = response.json()
    except ValueError:
        return None
    error = body.get("error") if isinstance(body, dict) else None
    return error if isinstance(error, dict) else None


def _error_reasons(error: dict[str, Any] | None) -> set[str]:
    """Lowercased ``errors[].reason`` and ``details[].reason`` values of a Google error object."""
    if error is None:
        return set()
    reasons: set[str] = set()
    for key in ("errors", "details"):
        entries = error.get(key)
        if not isinstance(entries, list):
            continue
        for entry in entries:
            if isinstance(entry, dict) and isinstance(entry.get("reason"), str):
                reasons.add(entry["reason"].lower())
    return reasons


def _raise_status_error(response: httpx.Response, *, tool_name: str) -> NoReturn:
    status = response.status_code
    error = _google_error(response)
    reasons = _error_reasons(error)
    logger.warning(
        f"YouTube returned HTTP {status}",
        event="youtube.provider_error",
        data={"tool_name": tool_name, "status": status, "reasons": sorted(reasons)},
    )
    if reasons & _QUOTA_REASONS:
        raise ToolError(
            "The YouTube Data API daily quota is used up. Tell the user it resets at midnight Pacific time or that "
            "an admin can add a workspace YouTube key. Do not retry.",
            tool_name=tool_name,
            error_type="QUOTA_EXCEEDED",
            is_retryable=False,
        )
    if status == 429 or reasons & _RATE_LIMIT_REASONS:
        raise ToolError(
            "YouTube is rate limiting requests; retry once shortly.",
            tool_name=tool_name,
            error_type="RATE_LIMITED",
            is_retryable=True,
        )
    if status in {401, 403} or reasons & _REJECTED_KEY_REASONS:
        raise ToolError(
            "YouTube rejected the configured API key; tell the user an admin can update it in Integrations settings. "
            "Do not retry.",
            tool_name=tool_name,
            error_type="CONFIGURATION_ERROR",
            is_retryable=False,
            details={"integration_id": YOUTUBE_INTEGRATION_ID},
        )
    if status == 400:
        message = error.get("message") if error is not None else None
        detail = message if isinstance(message, str) else response.text
        raise ToolError(
            f"YouTube rejected the request: {redact_text(detail, max_chars=MAX_YOUTUBE_ERROR_CHARS)}",
            tool_name=tool_name,
            error_type="VALIDATION_ERROR",
            is_retryable=False,
        )
    raise ToolError(
        f"YouTube API error: HTTP {status}",
        tool_name=tool_name,
        error_type="PROVIDER_ERROR",
        is_retryable=status >= 500,
    )


def _raise_transport_error(exc: httpx.HTTPError, *, tool_name: str) -> NoReturn:
    logger.warning(
        f"YouTube transport error: {type(exc).__name__}",
        event="youtube.provider_transport_error",
        data={"tool_name": tool_name, "error_class": type(exc).__name__},
    )
    raise ToolError(
        f"YouTube request failed ({type(exc).__name__}).",
        tool_name=tool_name,
        error_type="PROVIDER_ERROR",
        is_retryable=True,
    ) from exc


def _raise_unexpected_shape(tool_name: str, detail: str) -> NoReturn:
    logger.warning(
        "YouTube returned an unexpected response shape",
        event="youtube.provider_shape_error",
        data={"tool_name": tool_name, "detail": detail},
    )
    raise ToolError(
        "YouTube returned an unexpected response shape.",
        tool_name=tool_name,
        error_type="PROVIDER_ERROR",
        is_retryable=True,
    )


def _required_dict(item: dict[str, Any], key: str, *, tool_name: str, index: int) -> dict[str, Any]:
    value = item.get(key)
    if not isinstance(value, dict):
        _raise_unexpected_shape(tool_name, f"items[{index}].{key} is not an object")
    return value


def _required_str(part: dict[str, Any], key: str, *, tool_name: str, index: int) -> str:
    value = part.get(key)
    if not isinstance(value, str):
        _raise_unexpected_shape(tool_name, f"items[{index}] {key} is not a string")
    return value


def _required_video_id(value: Any, *, tool_name: str, index: int) -> str:
    if not isinstance(value, str) or not YOUTUBE_VIDEO_ID_RE.fullmatch(value):
        _raise_unexpected_shape(tool_name, f"items[{index}] has an invalid video ID")
    return value


def _video_row(video_id: str, snippet: dict[str, Any], *, tool_name: str, index: int) -> dict[str, Any]:
    return {
        "videoId": video_id,
        "url": f"{YOUTUBE_WATCH_URL}{video_id}",
        "title": _required_str(snippet, "title", tool_name=tool_name, index=index),
        "description": _description_preview(_required_str(snippet, "description", tool_name=tool_name, index=index)),
        "publishedAt": _required_str(snippet, "publishedAt", tool_name=tool_name, index=index),
        "channelTitle": _required_str(snippet, "channelTitle", tool_name=tool_name, index=index),
        "thumbnail": _thumbnail_url(snippet.get("thumbnails")),
    }


def _int_statistics(statistics: dict[str, Any], *, tool_name: str, index: int) -> dict[str, int]:
    """View, like, and comment counts as integers; owners can hide likes and comments, so those may be absent."""
    counts: dict[str, int] = {}
    for key in YOUTUBE_STATISTICS_KEYS:
        if key not in statistics:
            continue
        value = statistics[key]
        if not isinstance(value, str) or not value.isdigit():
            _raise_unexpected_shape(tool_name, f"items[{index}].statistics.{key} is not a count")
        counts[key] = int(value)
    return counts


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


def _description_preview(value: str) -> str:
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
