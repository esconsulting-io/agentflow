from __future__ import annotations

import asyncio
import re
from typing import Annotated, Any, Literal
from urllib.parse import parse_qs, urlparse

from pydantic import Field
from requests import Session
from requests.exceptions import Timeout as RequestsTimeout
from youtube_transcript_api import (
    InvalidVideoId,
    IpBlocked,
    NoTranscriptFound,
    RequestBlocked,
    TranscriptsDisabled,
    VideoUnavailable,
    YouTubeTranscriptApi,
    YouTubeTranscriptApiException,
)

from framework.base_client import depends_on_client
from framework.decorators.tool import tool
from framework.exceptions import ToolError
from framework.security.redaction import redact_text
from framework.tools.content_trust import UNTRUSTED_WEB
from framework.utils.validation import validate_integer_range
from tools.youtube.client_singleton import (
    MAX_YOUTUBE_RESULTS,
    MAX_YOUTUBE_VIDEO_IDS,
    get_youtube_client,
)

MAX_YOUTUBE_QUERY_CHARS = 200
MAX_YOUTUBE_VIDEO_REF_CHARS = 500
MAX_YOUTUBE_TRANSCRIPT_CHARS = 50000
DEFAULT_YOUTUBE_TRANSCRIPT_CHARS = 20000
MAX_YOUTUBE_LANGUAGE_CODES = 5
YOUTUBE_TRANSCRIPT_TIMEOUT_SECONDS = 20
YOUTUBE_TRANSCRIPT_HTTP_TIMEOUT_SECONDS = 5
YOUTUBE_VIDEO_ID_RE = re.compile(r"^[A-Za-z0-9_-]{11}$")
YOUTUBE_LANGUAGE_RE = re.compile(r"^[a-zA-Z]{2,3}(?:-[a-zA-Z0-9]{2,8})?$")
ALLOWED_YOUTUBE_ORDERS: tuple[Literal["relevance", "date", "viewCount", "rating", "title"], ...] = (
    "relevance",
    "date",
    "viewCount",
    "rating",
    "title",
)

YouTubeQuery = Annotated[str, Field(min_length=1, max_length=MAX_YOUTUBE_QUERY_CHARS)]
YouTubeMaxResults = Annotated[int, Field(ge=1, le=MAX_YOUTUBE_RESULTS)]
YouTubeVideoId = Annotated[str, Field(pattern=YOUTUBE_VIDEO_ID_RE.pattern)]
YouTubeVideoIds = Annotated[list[YouTubeVideoId], Field(min_length=1, max_length=MAX_YOUTUBE_VIDEO_IDS)]
YouTubeVideoRef = Annotated[str, Field(min_length=1, max_length=MAX_YOUTUBE_VIDEO_REF_CHARS)]
YouTubeTranscriptMaxChars = Annotated[int, Field(ge=1000, le=MAX_YOUTUBE_TRANSCRIPT_CHARS)]
YouTubeLanguage = Annotated[str, Field(pattern=YOUTUBE_LANGUAGE_RE.pattern, max_length=12)]
YouTubeLanguages = Annotated[list[YouTubeLanguage], Field(min_length=1, max_length=MAX_YOUTUBE_LANGUAGE_CODES)]


@tool(
    name="search_youtube_videos",
    label="Search YouTube",
    description="Search YouTube videos and return videoId/title/description/thumbnail metadata.",
    icon="youtube",
    icon_color="red",
    tags=["youtube", "search", "videos"],
    group="YouTube",
    integration_dependencies=({"provider_id": "youtube", "capability": "video_search"},),
)
@depends_on_client("youtube")
async def search_youtube_videos(
    query: YouTubeQuery,
    max_results: YouTubeMaxResults = 10,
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
    query = _validate_query(query)
    max_results = _validate_max_results(max_results)
    order = _validate_order(order)
    client = await get_youtube_client()
    result = await client.search_videos(
        tool_name="search_youtube_videos", query=query, max_results=max_results, order=order
    )
    return {**result, "content_trust": UNTRUSTED_WEB}


@tool(
    name="list_youtube_videos",
    label="Get Video Details",
    description="Fetch detailed info for given video IDs (snippet, contentDetails, statistics).",
    icon="youtube",
    icon_color="red",
    tags=["youtube", "videos", "details"],
    group="YouTube",
    integration_dependencies=({"provider_id": "youtube", "capability": "video_details"},),
)
@depends_on_client("youtube")
async def list_youtube_videos(video_ids: YouTubeVideoIds) -> dict[str, Any]:
    """Get details for specific YouTube video IDs.

    Args:
        video_ids: List of YouTube video IDs.

    Returns:
        JSON with a "videos" array containing title, thumbnails, duration, and statistics.
    """
    video_ids = _validate_video_ids(video_ids)
    client = await get_youtube_client()
    result = await client.list_videos(tool_name="list_youtube_videos", video_ids=video_ids)
    return {**result, "content_trust": UNTRUSTED_WEB}


@tool(
    name="get_youtube_transcript",
    cache="threshold",
    label="Get YouTube Transcript",
    description="Fetch the transcript/captions for one YouTube video URL or video ID.",
    icon="youtube",
    icon_color="red",
    tags=["youtube", "transcript", "captions"],
    group="YouTube",
    evictable=True,
)
async def get_youtube_transcript(
    video_url_or_id: YouTubeVideoRef,
    languages: YouTubeLanguages | None = None,
    max_chars: YouTubeTranscriptMaxChars = DEFAULT_YOUTUBE_TRANSCRIPT_CHARS,
) -> dict[str, Any]:
    """Fetch transcript text for a specific YouTube video.

    Args:
        video_url_or_id: YouTube video URL or 11-character video ID.
        languages: Preferred transcript language codes, in priority order. Defaults to English.
        max_chars: Maximum transcript characters to return (1,000-50,000).

    Returns:
        Transcript metadata plus timestamped transcript text.
    """
    video_id = _extract_video_id(video_url_or_id)
    language_codes = _validate_languages(languages)
    max_chars = _validate_transcript_max_chars(max_chars)

    try:
        fetched = await asyncio.wait_for(
            asyncio.to_thread(_fetch_transcript_sync, video_id, language_codes),
            timeout=YOUTUBE_TRANSCRIPT_TIMEOUT_SECONDS,
        )
    except (TimeoutError, RequestsTimeout) as exc:
        raise ToolError(
            "YouTube transcript request timed out",
            tool_name="get_youtube_transcript",
            details={"video_id": video_id, "timeout_seconds": YOUTUBE_TRANSCRIPT_TIMEOUT_SECONDS},
            is_retryable=True,
            error_type="YOUTUBE_TRANSCRIPT_TIMEOUT",
        ) from exc
    except (InvalidVideoId, NoTranscriptFound, TranscriptsDisabled, VideoUnavailable) as exc:
        raise ToolError(
            "YouTube transcript is unavailable for this video",
            tool_name="get_youtube_transcript",
            details={"video_id": video_id, "error": redact_text(str(exc), max_chars=500)},
            is_retryable=False,
            error_type="YOUTUBE_TRANSCRIPT_UNAVAILABLE",
        ) from exc
    except (RequestBlocked, IpBlocked) as exc:
        raise ToolError(
            "YouTube blocked the transcript request",
            tool_name="get_youtube_transcript",
            details={"video_id": video_id, "error": redact_text(str(exc), max_chars=500)},
            is_retryable=False,
            error_type="YOUTUBE_TRANSCRIPT_BLOCKED",
        ) from exc
    except YouTubeTranscriptApiException as exc:
        raise ToolError(
            "Could not retrieve the YouTube transcript",
            tool_name="get_youtube_transcript",
            details={"video_id": video_id, "error": redact_text(str(exc), max_chars=500)},
            is_retryable=False,
            error_type="YOUTUBE_TRANSCRIPT_ERROR",
        ) from exc

    transcript_text, truncated = _format_transcript(fetched.to_raw_data(), max_chars=max_chars)
    return {
        "videoId": video_id,
        "language": getattr(fetched, "language", None),
        "language_code": getattr(fetched, "language_code", None),
        "is_generated": getattr(fetched, "is_generated", None),
        "requested_languages": language_codes,
        "transcript": transcript_text,
        "truncated": truncated,
        "character_count": len(transcript_text),
        "segment_count": len(fetched),
        "content_trust": UNTRUSTED_WEB,
    }


def _validate_query(query: Any) -> str:
    if not isinstance(query, str):
        raise ToolError("query must be a string", tool_name="search_youtube_videos", error_type="VALIDATION_ERROR")
    if query != query.strip():
        raise ToolError(
            "query must not have surrounding whitespace",
            tool_name="search_youtube_videos",
            error_type="VALIDATION_ERROR",
        )
    if not query:
        raise ToolError("query is required", tool_name="search_youtube_videos", error_type="VALIDATION_ERROR")
    if len(query) > MAX_YOUTUBE_QUERY_CHARS:
        raise ToolError(
            f"query cannot exceed {MAX_YOUTUBE_QUERY_CHARS} characters",
            tool_name="search_youtube_videos",
            error_type="VALIDATION_ERROR",
        )
    return query


def _extract_video_id(value: Any) -> str:
    if not isinstance(value, str):
        raise ToolError(
            "video_url_or_id must be a string",
            tool_name="get_youtube_transcript",
            error_type="VALIDATION_ERROR",
        )
    if value != value.strip():
        raise ToolError(
            "video_url_or_id must not have surrounding whitespace",
            tool_name="get_youtube_transcript",
            error_type="VALIDATION_ERROR",
        )
    if not value:
        raise ToolError(
            "video_url_or_id is required", tool_name="get_youtube_transcript", error_type="VALIDATION_ERROR"
        )
    if len(value) > MAX_YOUTUBE_VIDEO_REF_CHARS:
        raise ToolError(
            f"video_url_or_id cannot exceed {MAX_YOUTUBE_VIDEO_REF_CHARS} characters",
            tool_name="get_youtube_transcript",
            error_type="VALIDATION_ERROR",
        )
    if YOUTUBE_VIDEO_ID_RE.fullmatch(value):
        return value

    parsed = urlparse(value)
    host = parsed.netloc.lower().removeprefix("www.")
    if host == "youtu.be":
        candidate = parsed.path.strip("/").split("/", 1)[0]
    elif host in {"youtube.com", "m.youtube.com", "music.youtube.com"}:
        if parsed.path == "/watch":
            candidate = parse_qs(parsed.query).get("v", [""])[0]
        elif parsed.path.startswith(("/embed/", "/shorts/", "/live/")):
            parts = parsed.path.strip("/").split("/", 1)
            candidate = parts[1] if len(parts) == 2 else ""
        else:
            candidate = ""
    else:
        candidate = ""

    if not YOUTUBE_VIDEO_ID_RE.fullmatch(candidate):
        raise ToolError(
            "video_url_or_id must be a valid YouTube video URL or 11-character video ID",
            tool_name="get_youtube_transcript",
            error_type="VALIDATION_ERROR",
        )
    return candidate


def _validate_max_results(value: Any) -> int:
    return validate_integer_range(
        value,
        field_name="max_results",
        tool_name="search_youtube_videos",
        minimum=1,
        maximum=MAX_YOUTUBE_RESULTS,
    )


def _validate_transcript_max_chars(value: Any) -> int:
    return validate_integer_range(
        value,
        field_name="max_chars",
        tool_name="get_youtube_transcript",
        minimum=1000,
        maximum=MAX_YOUTUBE_TRANSCRIPT_CHARS,
    )


def _validate_languages(value: Any) -> list[str]:
    if value is None:
        return ["en"]
    if not isinstance(value, list):
        raise ToolError("languages must be a list", tool_name="get_youtube_transcript", error_type="VALIDATION_ERROR")
    if not value or len(value) > MAX_YOUTUBE_LANGUAGE_CODES:
        raise ToolError(
            f"languages must include 1-{MAX_YOUTUBE_LANGUAGE_CODES} language codes",
            tool_name="get_youtube_transcript",
            error_type="VALIDATION_ERROR",
        )
    validated: list[str] = []
    seen: set[str] = set()
    for language in value:
        if not isinstance(language, str) or not language:
            raise ToolError(
                "languages must contain language codes",
                tool_name="get_youtube_transcript",
                error_type="VALIDATION_ERROR",
            )
        if not YOUTUBE_LANGUAGE_RE.fullmatch(language):
            raise ToolError(
                "languages must contain valid language codes like en or pt-BR",
                tool_name="get_youtube_transcript",
                error_type="VALIDATION_ERROR",
            )
        if language in seen:
            raise ToolError(
                f"languages contains duplicate language code `{language}`",
                tool_name="get_youtube_transcript",
                error_type="VALIDATION_ERROR",
            )
        seen.add(language)
        validated.append(language)
    return validated


def _validate_order(value: Any) -> Literal["relevance", "date", "viewCount", "rating", "title"]:
    if value not in ALLOWED_YOUTUBE_ORDERS:
        choices = ", ".join(ALLOWED_YOUTUBE_ORDERS)
        raise ToolError(
            f"order must be one of: {choices}",
            tool_name="search_youtube_videos",
            error_type="VALIDATION_ERROR",
        )
    return value


def _validate_video_ids(video_ids: Any) -> list[str]:
    tool_name = "list_youtube_videos"
    if not isinstance(video_ids, list):
        raise ToolError("video_ids must be a list", tool_name=tool_name, error_type="VALIDATION_ERROR")
    if len(video_ids) > MAX_YOUTUBE_VIDEO_IDS:
        raise ToolError(
            f"video_ids cannot include more than {MAX_YOUTUBE_VIDEO_IDS} IDs",
            tool_name=tool_name,
            error_type="VALIDATION_ERROR",
        )
    validated: list[str] = []
    seen: set[str] = set()
    for video_id in video_ids:
        if not isinstance(video_id, str) or not video_id:
            raise ToolError(
                "video_ids must contain non-empty strings",
                tool_name=tool_name,
                error_type="VALIDATION_ERROR",
            )
        if not YOUTUBE_VIDEO_ID_RE.fullmatch(video_id):
            raise ToolError(
                "video_ids must contain valid 11-character YouTube video IDs",
                tool_name=tool_name,
                error_type="VALIDATION_ERROR",
            )
        if video_id in seen:
            raise ToolError(
                f"video_ids contains duplicate video ID `{video_id}`",
                tool_name=tool_name,
                error_type="VALIDATION_ERROR",
            )
        seen.add(video_id)
        validated.append(video_id)
    if not validated:
        raise ToolError("video_ids must include at least one ID", tool_name=tool_name, error_type="VALIDATION_ERROR")
    return validated


class _TranscriptTimeoutSession(Session):
    def request(self, method: str, url: str, **kwargs: Any) -> Any:
        kwargs.setdefault("timeout", YOUTUBE_TRANSCRIPT_HTTP_TIMEOUT_SECONDS)
        return super().request(method, url, **kwargs)


def _fetch_transcript_sync(video_id: str, languages: list[str]):
    with _TranscriptTimeoutSession() as session:
        return YouTubeTranscriptApi(http_client=session).fetch(video_id, languages=languages)


def _format_transcript(raw_segments: list[dict[str, Any]], *, max_chars: int) -> tuple[str, bool]:
    lines: list[str] = []
    chars = 0
    truncated = False
    for segment in raw_segments:
        text = _compact_segment_text(segment.get("text"))
        if not text:
            continue
        line = f"[{_format_seconds(segment.get('start'))}] {text}"
        next_chars = chars + len(line) + (1 if lines else 0)
        if next_chars > max_chars:
            remaining = max_chars - chars - (1 if lines else 0)
            if remaining > 0:
                lines.append(line[:remaining].rstrip())
            truncated = True
            break
        lines.append(line)
        chars = next_chars
    return "\n".join(lines), truncated


def _compact_segment_text(value: Any) -> str:
    if not isinstance(value, str):
        return ""
    return " ".join(value.split())


def _format_seconds(value: Any) -> str:
    try:
        total_seconds = max(0, int(float(value)))
    except (TypeError, ValueError):
        total_seconds = 0
    hours, remainder = divmod(total_seconds, 3600)
    minutes, seconds = divmod(remainder, 60)
    if hours:
        return f"{hours:02d}:{minutes:02d}:{seconds:02d}"
    return f"{minutes:02d}:{seconds:02d}"
