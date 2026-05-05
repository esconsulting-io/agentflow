"""X API integration for company mentions and public profile signals.

Official X API documentation: https://docs.x.com/x-api
Pricing: pay-per-use credits; reads are charged per returned resource.

Setup: add a tenant X bearer token or set X_BEARER_TOKEN as the platform default.
"""

from __future__ import annotations

from datetime import datetime, timezone
import re
from typing import Any
from urllib.parse import urlparse

import httpx

from framework import tool
from framework.logging.enhanced_logger import get_logger
from framework.services.tenant_external_api_key_service import resolve_external_api_key

logger = get_logger()

X_API_BASE_URL = "https://api.x.com/2"


@tool(
    agent="ResearchAgent",
    label="Search X Mentions",
    tags=["research", "x", "twitter", "social", "mentions", "company"],
    group="Account Research",
    icon="chat_bubble_left_right",
)
async def search_company_x_mentions(
    company_name: str,
    username: str | None = None,
    query: str | None = None,
    max_results: int = 10,
    timeout: float = 30.0,
) -> dict[str, Any]:
    """
    Search X for recent company mentions and optionally fetch a public profile.

    Args:
        company_name: Company name to search for.
        username: Optional X username/handle or profile URL.
        query: Optional raw X recent-search query. Overrides the default query.
        max_results: Maximum posts to return. X recent search accepts 10-100
            per request; smaller values are fetched at 10 and sliced locally.
        timeout: Request timeout in seconds.

    Returns:
        Structured X profile and recent post data.
    """
    start_time = datetime.now(timezone.utc)
    bearer_token = await resolve_external_api_key("x_bearer_token")
    if not bearer_token:
        return {
            "success": False,
            "error": "X bearer token is not configured",
            "source": "X",
        }

    company = company_name.strip() if company_name else ""
    normalized_username = _normalize_x_username(username)
    if not company and not normalized_username and not (query and query.strip()):
        return {
            "success": False,
            "error": "Provide company_name, username, or query",
            "source": "X",
        }

    search_query = _build_recent_search_query(company_name=company, username=normalized_username, query=query)
    if not search_query:
        return {
            "success": False,
            "error": "Provide a searchable company_name, username, or query",
            "source": "X",
        }
    result_limit = min(max(max_results, 1), 100)
    request_limit = max(result_limit, 10)

    headers = {
        "Authorization": f"Bearer {bearer_token}",
        "User-Agent": "Syncly AgentFlow AccountResearch/1.0",
    }

    try:
        logger.info(f"Searching X for company={company}, username={normalized_username}")

        async with httpx.AsyncClient(timeout=timeout, headers=headers) as client:
            profile = None
            profile_error = None
            if normalized_username:
                profile, profile_error = await _fetch_x_profile(client, normalized_username)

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

        posts = _parse_x_posts(data)[:result_limit]
        return {
            "success": True,
            "source": "X",
            "query": search_query,
            "company_name": company,
            "username": normalized_username,
            "profile": profile,
            "profile_error": profile_error,
            "posts": posts,
            "items_count": len(posts),
            "result_count": data.get("meta", {}).get("result_count", len(posts)),
            "newest_id": data.get("meta", {}).get("newest_id"),
            "oldest_id": data.get("meta", {}).get("oldest_id"),
            "duration_seconds": (datetime.now(timezone.utc) - start_time).total_seconds(),
        }

    except httpx.HTTPStatusError as exc:
        error_msg = _format_x_http_error(exc)
        logger.warning(f"X API HTTP error: {error_msg}")
        return {
            "success": False,
            "error": error_msg,
            "source": "X",
            "status_code": exc.response.status_code,
            "duration_seconds": (datetime.now(timezone.utc) - start_time).total_seconds(),
        }
    except Exception as exc:
        logger.error(f"X search failed: {exc}", exc_info=True)
        return {
            "success": False,
            "error": str(exc),
            "source": "X",
            "duration_seconds": (datetime.now(timezone.utc) - start_time).total_seconds(),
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
        return None, _format_x_http_error(exc)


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


def _normalize_x_username(username: str | None) -> str | None:
    """Normalize @handles and x.com/twitter.com profile URLs to a username."""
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


def _format_x_http_error(exc: httpx.HTTPStatusError) -> str:
    status_code = exc.response.status_code
    default = f"HTTP {status_code}: {exc.response.reason_phrase}"
    if status_code == 401:
        default = "X API authentication failed - check X_BEARER_TOKEN"
    elif status_code == 403:
        default = "X API access denied - check project access and endpoint permissions"
    elif status_code == 429:
        default = "X API rate limit or credit limit exceeded"

    try:
        payload = exc.response.json()
    except ValueError:
        return default

    detail = payload.get("detail") if isinstance(payload, dict) else None
    errors = payload.get("errors") if isinstance(payload, dict) else None
    if detail:
        return f"{default}: {detail}"
    if isinstance(errors, list) and errors:
        first_error = errors[0]
        if isinstance(first_error, dict):
            message = first_error.get("message") or first_error.get("detail")
            if message:
                return f"{default}: {message}"
    return default
