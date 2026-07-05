"""Reddit API integration for company discussions and sentiment.

Reddit API documentation: https://www.reddit.com/dev/api
Free tier: 100 requests/minute (OAuth authenticated), 10/min (unauthenticated)

Setup:
1. Register app at: https://www.reddit.com/prefs/apps
2. Add tenant Reddit credentials or set platform defaults:
   - REDDIT_CLIENT_ID
   - REDDIT_CLIENT_SECRET
   - REDDIT_USER_AGENT (e.g., "AccountResearch/1.0 by YourUsername")
"""

import base64
from datetime import datetime, timezone
from typing import Annotated, Any, Literal

import httpx
from pydantic import Field

from framework import tool
from framework.logging.enhanced_logger import get_logger
from framework.security.redaction import redact_text
from framework.services.tenant_external_api_key_service import resolve_external_api_key
from tools.research.account_research.sources._utils import (
    finite_json_number,
    format_source_http_error,
    json_int,
    redact_transport_error,
    source_failure,
)
from tools.research.validation import require_int_range

logger = get_logger()

REDDIT_OAUTH_URL = "https://oauth.reddit.com"
REDDIT_AUTH_URL = "https://www.reddit.com/api/v1/access_token"
REDDIT_MAX_RESULTS = 100
REDDIT_REQUEST_TIMEOUT_SECONDS = 30.0
_REDDIT_STATUS_MESSAGES = {
    401: "Reddit API authentication failed - check credentials",
    429: "Reddit rate limit exceeded (100/min with OAuth, 10/min without)",
}
RedditTimeFilter = Literal["hour", "day", "week", "month", "year", "all"]
RedditSort = Literal["relevance", "hot", "top", "new", "comments"]
RedditResultLimit = Annotated[int, Field(ge=1, le=REDDIT_MAX_RESULTS)]


@tool(
    agent="ResearchAgent",
    label="Search Reddit Mentions",
    description=(
        'Search Reddit for company-related discussions and sentiment. On failure returns {"success": false, '
        '"error": <reason>}; do not retry configuration or quota errors.'
    ),
    tags=["research", "reddit", "social", "sentiment", "discussion"],
    group="Account Research",
    icon="chat_bubble_left_right",
    integration_dependencies=({"provider_id": "reddit", "capability": "social_discussions"},),
)
async def search_company_reddit(
    company_name: str,
    subreddits: list[str] | None = None,
    time_filter: RedditTimeFilter = "month",
    limit: RedditResultLimit = 25,
    sort: RedditSort = "relevance",
) -> dict[str, Any]:
    """
    Search Reddit for company-related discussions and sentiment. On failure
    returns {"success": false, "error": <reason>}; do not retry configuration
    or quota errors.

    Args:
        company_name: Company name to search for
        subreddits: Specific subreddits to search (e.g., ['investing', 'stocks'])
        time_filter: Time window for the search; use "hour" or "day" for breaking chatter.
        limit: Maximum number of posts (max 100)
        sort: Sort method; use "new" for breaking chatter and "top" for strongest historical posts.

    Returns:
        dict with Reddit posts and metadata. On failure returns
        {"success": false, "error": <reason>}; do not retry configuration or quota errors.
    """
    result_limit = require_int_range(limit, minimum=1, maximum=REDDIT_MAX_RESULTS, field_name="limit")

    access_token = await _get_reddit_access_token()
    if not access_token:
        return source_failure("Reddit", "Reddit API credentials are not configured")

    logger.info(f"Searching Reddit for: {company_name}")

    query = f'"{company_name}"'
    if subreddits:
        query += f" subreddit:{'+'.join(subreddits)}"

    user_agent = await resolve_external_api_key("reddit_user_agent") or "AccountResearch/1.0"
    headers = {
        "Authorization": f"Bearer {access_token}",
        "User-Agent": user_agent,
    }

    params = {
        "q": query,
        "limit": result_limit,
        "sort": sort,
        "t": time_filter,
    }

    try:
        async with httpx.AsyncClient(timeout=REDDIT_REQUEST_TIMEOUT_SECONDS) as client:
            response = await client.get(
                f"{REDDIT_OAUTH_URL}/search",
                headers=headers,
                params=params,
            )
            response.raise_for_status()
            data = response.json()
    except httpx.HTTPStatusError as e:
        error_msg = format_source_http_error(e, status_messages=_REDDIT_STATUS_MESSAGES)
        logger.warning(f"Reddit API HTTP error: {error_msg}")
        return source_failure("Reddit", error_msg)
    except httpx.RequestError as e:
        error_msg = redact_transport_error(e, _redact_reddit_diagnostic)
        logger.warning(f"Reddit transport error: {error_msg}")
        return source_failure("Reddit", error_msg)
    except ValueError as e:
        error_msg = redact_transport_error(e, _redact_reddit_diagnostic)
        logger.warning(f"Reddit decode error: {error_msg}")
        return source_failure("Reddit", error_msg)

    posts = []
    for child in data.get("data", {}).get("children", []):
        if not isinstance(child, dict):
            continue
        post_data = child.get("data", {})
        if not isinstance(post_data, dict):
            continue
        score = json_int(post_data.get("score"))
        upvote_ratio = finite_json_number(post_data.get("upvote_ratio"))
        num_comments = json_int(post_data.get("num_comments"))

        posts.append(
            {
                "title": post_data.get("title"),
                "selftext": post_data.get("selftext"),
                "subreddit": post_data.get("subreddit"),
                "author": post_data.get("author"),
                "score": score,
                "upvote_ratio": upvote_ratio,
                "num_comments": num_comments,
                "created_utc": _format_created_utc(post_data.get("created_utc")),
                "permalink": _format_permalink(post_data.get("permalink")),
                "url": post_data.get("url"),
                "is_self": post_data.get("is_self"),
            }
        )

    # Calculate sentiment indicators
    total_score = sum(post["score"] for post in posts)
    upvote_ratios = [post["upvote_ratio"] for post in posts if post["upvote_ratio"] is not None]
    avg_upvote_ratio = sum(upvote_ratios) / len(upvote_ratios) if upvote_ratios else 0

    return {
        "success": True,
        "source": "Reddit",
        "query": company_name,
        "posts": posts,
        "items_count": len(posts),
        "sentiment_indicators": {
            "total_score": total_score,
            "avg_upvote_ratio": round(avg_upvote_ratio, 2),
            "total_comments": sum(post["num_comments"] for post in posts),
        },
        "subreddits_searched": subreddits or ["all"],
        "time_filter": time_filter,
    }


def _redact_reddit_diagnostic(value: Any) -> str:
    return redact_text(str(value), max_chars=500)


def _format_created_utc(value: Any) -> str | None:
    timestamp = finite_json_number(value)
    if timestamp is None:
        return None
    try:
        return datetime.fromtimestamp(timestamp, tz=timezone.utc).isoformat()
    except (OverflowError, OSError, ValueError):
        return None


def _format_permalink(value: Any) -> str | None:
    if not isinstance(value, str) or not value.strip():
        return None

    permalink = value.strip()
    if permalink.startswith(("http://", "https://")):
        return permalink
    if not permalink.startswith("/"):
        permalink = f"/{permalink}"
    return f"https://reddit.com{permalink}"


async def _get_reddit_access_token() -> str | None:
    """Get OAuth access token for Reddit API."""
    try:
        client_id = await resolve_external_api_key("reddit_client_id")
        client_secret = await resolve_external_api_key("reddit_client_secret")
        user_agent = await resolve_external_api_key("reddit_user_agent") or "AccountResearch/1.0"

        if not client_id or not client_secret:
            logger.warning("Reddit API credentials not configured")
            return None

        # Create basic auth header
        auth_string = f"{client_id}:{client_secret}"
        auth_bytes = auth_string.encode("utf-8")
        auth_b64 = base64.b64encode(auth_bytes).decode("utf-8")

        headers = {
            "Authorization": f"Basic {auth_b64}",
            "User-Agent": user_agent,
        }

        data = {
            "grant_type": "client_credentials",
        }

        async with httpx.AsyncClient(timeout=REDDIT_REQUEST_TIMEOUT_SECONDS) as client:
            response = await client.post(REDDIT_AUTH_URL, headers=headers, data=data)
            response.raise_for_status()
            token_data = response.json()

        return token_data.get("access_token")

    except (httpx.HTTPError, KeyError, ValueError) as e:
        logger.error(f"Failed to get Reddit access token: {str(e)}")
        return None
