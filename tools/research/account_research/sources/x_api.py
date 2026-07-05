"""X API integration for company mentions and public profile signals.

Official X API documentation: https://docs.x.com/x-api
Pricing: pay-per-use credits; reads are charged per returned resource.

Setup: add a tenant X bearer token or set X_BEARER_TOKEN as the platform default.
"""

from __future__ import annotations

from datetime import datetime, timezone
import re
from typing import Annotated, Any
from urllib.parse import urlparse

import httpx
from pydantic import Field

from framework import tool
from framework.logging.enhanced_logger import get_logger
from framework.security.redaction import redact_text
from tools.research.account_research.sources._utils import (
    duration_seconds,
    format_source_http_error,
    redact_transport_error,
    resolve_required_source_key,
    source_failure,
)
from tools.research.validation import require_int_range

logger = get_logger()

X_API_BASE_URL = "https://api.x.com/2"
X_MAX_RESULTS = 100
X_REQUEST_TIMEOUT_SECONDS = 30.0
_X_STATUS_MESSAGES = {
    401: "X API authentication failed - check X_BEARER_TOKEN",
    403: "X API access denied - check project access and endpoint permissions",
    429: "X API rate limit or credit limit exceeded",
}
XResultLimit = Annotated[int, Field(ge=1, le=X_MAX_RESULTS)]


@tool(
    agent="ResearchAgent",
    label="Search X Mentions",
    description=(
        "Provide at least one of company_name, username, or query. For query, use X recent-search syntax such as "
        '\'"Acme Corp" -is:retweet lang:en\'. On failure returns {"success": false, "error": <reason>}; '
        "do not retry configuration or quota errors."
    ),
    tags=["research", "x", "twitter", "social", "mentions", "company"],
    group="Account Research",
    icon="chat_bubble_left_right",
    integration_dependencies=({"provider_id": "x_bearer_token", "capability": "social_mentions"},),
)
async def search_company_x_mentions(
    company_name: str | None = None,
    username: str | None = None,
    query: str | None = None,
    max_results: XResultLimit = 10,
) -> dict[str, Any]:
    """
    Provide at least one of company_name, username, or query to search X for
    recent company mentions and optionally fetch a public profile. For query,
    use X recent-search syntax such as '"Acme Corp" -is:retweet lang:en'. On
    failure returns {"success": false, "error": <reason>}; do not retry
    configuration or quota errors.

    Args:
        company_name: Optional company name to search for.
        username: Optional X username/handle or profile URL.
        query: Optional raw X recent-search query such as
            '"Acme Corp" -is:retweet lang:en'. Overrides the default query.
        max_results: Maximum posts to return. X recent search accepts 10-100
            per request; smaller values are fetched at 10 and sliced locally.

    Returns:
        Structured X profile and recent post data. On failure returns
        {"success": false, "error": <reason>}; do not retry configuration or quota errors.
    """
    start_time = datetime.now(timezone.utc)
    bearer_token, failure = await resolve_required_source_key(
        "x_bearer_token",
        "X",
        start_time,
        missing_message="X bearer token is not configured",
    )
    if failure is not None:
        return failure
    if bearer_token is None:
        raise RuntimeError("resolve_required_source_key returned no X bearer token without a failure payload")

    company = company_name.strip() if company_name else ""
    x_username = _x_username_from_handle_or_url(username)
    if not company and not x_username and not (query and query.strip()):
        return source_failure("X", "Provide company_name, username, or query", start_time)

    search_query = _build_recent_search_query(company_name=company, username=x_username, query=query)
    if not search_query:
        return source_failure("X", "Provide a searchable company_name, username, or query", start_time)
    result_limit = require_int_range(max_results, minimum=1, maximum=X_MAX_RESULTS, field_name="max_results")
    request_limit = max(result_limit, 10)

    headers = {
        "Authorization": f"Bearer {bearer_token}",
        "User-Agent": "Syncly AgentFlow AccountResearch/1.0",
    }

    logger.info(f"Searching X for company={company}, username={x_username}")
    try:
        async with httpx.AsyncClient(timeout=X_REQUEST_TIMEOUT_SECONDS, headers=headers) as client:
            profile = None
            profile_error = None
            if x_username:
                profile, profile_error = await _fetch_x_profile(client, x_username)

            response = await client.get(
                f"{X_API_BASE_URL}/tweets/search/recent",
                params={
                    "query": search_query,
                    "max_results": request_limit,
                    "tweet.fields": "created_at,author_id,conversation_id,lang,public_metrics,source,entities",
                    "expansions": "author_id",
                    "user.fields": "name,username,verified,verified_type,public_metrics,profile_image_url,url",
                },
            )
            response.raise_for_status()
            data = response.json()
    except httpx.HTTPStatusError as exc:
        error_msg = format_source_http_error(exc, status_messages=_X_STATUS_MESSAGES)
        logger.warning(f"X API HTTP error: {error_msg}")
        return source_failure("X", error_msg, start_time, status_code=exc.response.status_code)
    except httpx.RequestError as exc:
        error_msg = redact_transport_error(exc, _redact_x_diagnostic)
        logger.warning(f"X transport error: {error_msg}")
        return source_failure("X", error_msg, start_time)
    except ValueError as exc:
        error_msg = redact_transport_error(exc, _redact_x_diagnostic)
        logger.warning(f"X decode error: {error_msg}")
        return source_failure("X", error_msg, start_time)

    posts = _parse_x_posts(data)[:result_limit]
    return {
        "success": True,
        "source": "X",
        "query": search_query,
        "company_name": company,
        "username": x_username,
        "profile": profile,
        "profile_error": profile_error,
        "posts": posts,
        "items_count": len(posts),
        "result_count": data.get("meta", {}).get("result_count", len(posts)),
        "newest_id": data.get("meta", {}).get("newest_id"),
        "oldest_id": data.get("meta", {}).get("oldest_id"),
        "duration_seconds": duration_seconds(start_time),
    }


async def _fetch_x_profile(client: httpx.AsyncClient, username: str) -> tuple[dict[str, Any] | None, str | None]:
    """Fetch public profile details for an X username."""
    try:
        response = await client.get(
            f"{X_API_BASE_URL}/users/by/username/{username}",
            params={
                "user.fields": (
                    "created_at,description,location,public_metrics,verified,verified_type,url,profile_image_url"
                )
            },
        )
        response.raise_for_status()
        user = (response.json() or {}).get("data")
        if not isinstance(user, dict):
            return None, "No profile data returned"
        return {
            "id": user.get("id"),
            "name": user.get("name"),
            "username": user.get("username"),
            "description": user.get("description"),
            "location": user.get("location"),
            "url": user.get("url"),
            "profile_url": f"https://x.com/{user.get('username')}",
            "profile_image_url": user.get("profile_image_url"),
            "verified": user.get("verified"),
            "verified_type": user.get("verified_type"),
            "public_metrics": user.get("public_metrics") or {},
            "created_at": user.get("created_at"),
        }, None
    except httpx.HTTPStatusError as exc:
        return None, format_source_http_error(exc, status_messages=_X_STATUS_MESSAGES)


def _parse_x_posts(data: dict[str, Any]) -> list[dict[str, Any]]:
    """Convert X recent-search response data into compact post objects."""
    users_by_id = {
        user.get("id"): user
        for user in data.get("includes", {}).get("users", [])
        if isinstance(user, dict) and user.get("id")
    }

    posts = []
    for post in data.get("data", []) or []:
        if not isinstance(post, dict):
            continue
        author = users_by_id.get(post.get("author_id"), {})
        username = author.get("username")
        post_id = post.get("id")
        posts.append(
            {
                "id": post_id,
                "text": post.get("text"),
                "created_at": post.get("created_at"),
                "lang": post.get("lang"),
                "source": post.get("source"),
                "conversation_id": post.get("conversation_id"),
                "public_metrics": post.get("public_metrics") or {},
                "author": {
                    "id": post.get("author_id"),
                    "name": author.get("name"),
                    "username": username,
                    "verified": author.get("verified"),
                    "verified_type": author.get("verified_type"),
                    "public_metrics": author.get("public_metrics") or {},
                },
                "url": f"https://x.com/{username}/status/{post_id}" if username and post_id else None,
            }
        )
    return posts


def _build_recent_search_query(company_name: str, username: str | None = None, query: str | None = None) -> str:
    """Build a compact X recent-search query."""
    if query and query.strip():
        return _truncate_query(query.strip())

    company_phrase = _quote_phrase(company_name)
    if username and company_phrase:
        return _truncate_query(f"({company_phrase} OR from:{username}) -is:retweet lang:en")
    if username:
        return _truncate_query(f"from:{username} -is:retweet lang:en")
    if not company_phrase:
        return ""
    return _truncate_query(f"{company_phrase} -is:retweet lang:en")


def _quote_phrase(value: str) -> str:
    phrase = re.sub(r"\s+", " ", value.replace('"', " ")).strip()
    return f'"{phrase}"' if phrase else ""


def _truncate_query(query: str) -> str:
    # X query length varies by access/product. Keep defaults comfortably short.
    return query[:512]


def _x_username_from_handle_or_url(username: str | None) -> str | None:
    """Return an X username from an @handle or profile URL."""
    if not username:
        return None

    value = username.strip()
    if not value:
        return None

    if "://" not in value and (value.startswith("x.com/") or value.startswith("twitter.com/")):
        value = f"https://{value}"

    parsed = urlparse(value)
    if parsed.netloc:
        parts = [part for part in parsed.path.split("/") if part]
        value = parts[0] if parts else ""

    value = value.lstrip("@").strip()
    if not value:
        return None

    # X usernames contain up to 15 letters, numbers, and underscores.
    match = re.match(r"^[A-Za-z0-9_]{1,15}$", value)
    return value if match else None


def _redact_x_diagnostic(value: str) -> str:
    return redact_text(value, max_chars=500)
