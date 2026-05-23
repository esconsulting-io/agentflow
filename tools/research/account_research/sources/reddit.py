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
from tools.research.account_research.sources._utils import finite_json_number, json_int
from tools.research.validation import require_int_range

logger = get_logger()

REDDIT_OAUTH_URL = "https://oauth.reddit.com"
REDDIT_AUTH_URL = "https://www.reddit.com/api/v1/access_token"
REDDIT_MAX_RESULTS = 100
RedditTimeFilter = Literal["hour", "day", "week", "month", "year", "all"]
RedditSort = Literal["relevance", "hot", "top", "new", "comments"]
RedditResultLimit = Annotated[int, Field(ge=1, le=REDDIT_MAX_RESULTS)]


@tool(
    agent="ResearchAgent",
    label="Search Reddit Mentions",
    tags=["research", "reddit", "social", "sentiment", "discussion"],
    group="Account Research",
    icon="chat_bubble_left_right",
)
async def search_company_reddit(
    company_name: str,
    subreddits: list[str] | None = None,
    time_filter: RedditTimeFilter = "month",
    limit: RedditResultLimit = 25,
    sort: RedditSort = "relevance",
    timeout: float = 30.0,
) -> dict[str, Any]:
    """
    Search Reddit for company-related discussions and sentiment.

    Args:
        company_name: Company name to search for
        subreddits: Specific subreddits to search (e.g., ['investing', 'stocks'])
        time_filter: Time period.
        limit: Maximum number of posts (max 100)
        sort: Sort method.
        timeout: Request timeout in seconds

    Returns:
        dict with Reddit posts and metadata
    """
    start_time = datetime.now(timezone.utc)
    result_limit = require_int_range(limit, minimum=1, maximum=REDDIT_MAX_RESULTS, field_name="limit")

    try:
        # Get OAuth token
        access_token = await _get_reddit_access_token(timeout)
        if not access_token:
            return {
                "success": False,
                "error": "Reddit API credentials are not configured",
                "source": "Reddit",
            }

        logger.info(f"Searching Reddit for: {company_name}")

        # Build search query
        query = f'"{company_name}"'
        if subreddits:
            query += f" subreddit:{'+'.join(subreddits)}"

        # Make API request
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

        async with httpx.AsyncClient(timeout=timeout) as client:
            response = await client.get(
                f"{REDDIT_OAUTH_URL}/search",
                headers=headers,
                params=params,
            )
            response.raise_for_status()
            data = response.json()

        # Parse posts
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
            "duration_seconds": (datetime.now(timezone.utc) - start_time).total_seconds(),
        }

    except httpx.HTTPStatusError as e:
        error_msg = f"HTTP {e.response.status_code}: {str(e)}"
        if e.response.status_code == 401:
            error_msg = "Reddit API authentication failed - check credentials"
        elif e.response.status_code == 429:
            error_msg = "Reddit rate limit exceeded (100/min with OAuth, 10/min without)"

        logger.warning(f"Reddit API HTTP error: {error_msg}")
        return {
            "success": False,
            "error": error_msg,
            "source": "Reddit",
            "duration_seconds": (datetime.now(timezone.utc) - start_time).total_seconds(),
        }

    except Exception as e:
        error_msg = redact_text(str(e), max_chars=500)
        logger.error(f"Reddit search failed: {error_msg}", exc_info=True)
        return {
            "success": False,
            "error": error_msg,
            "source": "Reddit",
            "duration_seconds": (datetime.now(timezone.utc) - start_time).total_seconds(),
        }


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


async def _get_reddit_access_token(timeout: float) -> str | None:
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

        async with httpx.AsyncClient(timeout=timeout) as client:
            response = await client.post(REDDIT_AUTH_URL, headers=headers, data=data)
            response.raise_for_status()
            token_data = response.json()

        return token_data.get("access_token")

    except (httpx.HTTPError, KeyError, ValueError) as e:
        logger.error(f"Failed to get Reddit access token: {str(e)}")
        return None
