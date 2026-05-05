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
from typing import Any

import httpx

from framework import tool
from framework.logging.enhanced_logger import get_logger
from framework.services.tenant_external_api_key_service import resolve_external_api_key

logger = get_logger()

REDDIT_OAUTH_URL = "https://oauth.reddit.com"
REDDIT_AUTH_URL = "https://www.reddit.com/api/v1/access_token"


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
    time_filter: str = "month",  # hour, day, week, month, year, all
    limit: int = 25,
    sort: str = "relevance",  # relevance, hot, top, new, comments
    timeout: float = 30.0,
) -> dict[str, Any]:
    """
    Search Reddit for company-related discussions and sentiment.

    Args:
        company_name: Company name to search for
        subreddits: Specific subreddits to search (e.g., ['investing', 'stocks'])
        time_filter: Time period ('hour', 'day', 'week', 'month', 'year', 'all')
        limit: Maximum number of posts (max 100)
        sort: Sort method ('relevance', 'hot', 'top', 'new', 'comments')
        timeout: Request timeout in seconds

    Returns:
        dict with Reddit posts and metadata
    """
    start_time = datetime.now(timezone.utc)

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
            "limit": min(limit, 100),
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
            post_data = child.get("data", {})

            posts.append(
                {
                    "title": post_data.get("title"),
                    "selftext": post_data.get("selftext"),
                    "subreddit": post_data.get("subreddit"),
                    "author": post_data.get("author"),
                    "score": post_data.get("score"),
                    "upvote_ratio": post_data.get("upvote_ratio"),
                    "num_comments": post_data.get("num_comments"),
                    "created_utc": datetime.fromtimestamp(post_data.get("created_utc", 0)).isoformat(),
                    "permalink": f"https://reddit.com{post_data.get('permalink')}",
                    "url": post_data.get("url"),
                    "is_self": post_data.get("is_self"),
                }
            )

        # Calculate sentiment indicators
        total_score = sum(p["score"] for p in posts)
        avg_upvote_ratio = sum(p["upvote_ratio"] for p in posts if p["upvote_ratio"]) / len(posts) if posts else 0

        return {
            "success": True,
            "source": "Reddit",
            "query": company_name,
            "posts": posts,
            "items_count": len(posts),
            "sentiment_indicators": {
                "total_score": total_score,
                "avg_upvote_ratio": round(avg_upvote_ratio, 2),
                "total_comments": sum(p["num_comments"] for p in posts),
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
        logger.error(f"Reddit search failed: {str(e)}", exc_info=True)
        return {
            "success": False,
            "error": str(e),
            "source": "Reddit",
            "duration_seconds": (datetime.now(timezone.utc) - start_time).total_seconds(),
        }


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
