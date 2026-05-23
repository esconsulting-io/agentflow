"""NewsAPI integration for company news and announcements.

NewsAPI documentation: https://newsapi.org/docs
Free tier: 100 requests/day
Business tier: $449/month for production use

Setup: add a tenant NewsAPI key or set NEWSAPI_API_KEY as the platform default.
Get API key at: https://newsapi.org/register
"""

from datetime import datetime, timedelta, timezone
import re
from typing import Annotated, Any, Literal

import httpx
from pydantic import Field

from framework import tool
from framework.logging.enhanced_logger import get_logger
from framework.security.redaction import redact_text
from framework.services.tenant_external_api_key_service import resolve_external_api_key
from tools.research.account_research.sources._utils import redacted_http_error
from tools.research.validation import require_int_range

logger = get_logger()

NEWSAPI_BASE_URL = "https://newsapi.org/v2"
NEWSAPI_MAX_LOOKBACK_DAYS = 30
NEWSAPI_MAX_RESULTS = 100
_NEWSAPI_KEY_RE = re.compile(r"(apiKey=)[^&\s'\"}]+", re.IGNORECASE)
NewsAPISortBy = Literal["relevancy", "popularity", "publishedAt"]
NewsAPILookbackDays = Annotated[int, Field(ge=1, le=NEWSAPI_MAX_LOOKBACK_DAYS)]
NewsAPIResultLimit = Annotated[int, Field(ge=1, le=NEWSAPI_MAX_RESULTS)]


def _redact_newsapi_text(value: str) -> str:
    return redact_text(_NEWSAPI_KEY_RE.sub(r"\1[REDACTED]", value), max_chars=500)


@tool(
    agent="ResearchAgent",
    label="Fetch Company News",
    tags=["research", "news", "newsapi", "company", "articles"],
    group="Account Research",
    icon="newspaper",
)
async def fetch_company_news_newsapi(
    company_name: str,
    lookback_days: NewsAPILookbackDays = 30,
    max_results: NewsAPIResultLimit = 10,
    language: str = "en",
    sort_by: NewsAPISortBy = "publishedAt",
    timeout: float = 30.0,
) -> dict[str, Any]:
    """
    Fetch company news and announcements from NewsAPI.

    Args:
        company_name: Company name to search for
        lookback_days: How many days back to search (max 30 for free tier)
        max_results: Maximum number of articles to return
        language: Language code (e.g., 'en', 'es')
        sort_by: How to sort results.
        timeout: Request timeout in seconds

    Returns:
        dict with news articles and metadata
    """
    start_time = datetime.now(timezone.utc)
    lookback_days = require_int_range(
        lookback_days,
        minimum=1,
        maximum=NEWSAPI_MAX_LOOKBACK_DAYS,
        field_name="lookback_days",
    )
    max_results = require_int_range(
        max_results,
        minimum=1,
        maximum=NEWSAPI_MAX_RESULTS,
        field_name="max_results",
    )

    try:
        api_key = await resolve_external_api_key("newsapi")
        if not api_key:
            return {
                "success": False,
                "error": "NewsAPI key is not configured",
                "source": "NewsAPI",
            }

        logger.info(f"Fetching news for company: {company_name} (lookback: {lookback_days} days)")

        # Calculate date range
        to_date = datetime.now(timezone.utc)
        from_date = to_date - timedelta(days=lookback_days)

        # Build query
        params = {
            "q": f'"{company_name}"',  # Exact phrase match
            "from": from_date.strftime("%Y-%m-%d"),
            "to": to_date.strftime("%Y-%m-%d"),
            "language": language,
            "sortBy": sort_by,
            "pageSize": max_results,  # NewsAPI max is 100
            "apiKey": api_key,
        }

        async with httpx.AsyncClient(timeout=timeout) as client:
            response = await client.get(f"{NEWSAPI_BASE_URL}/everything", params=params)
            response.raise_for_status()
            data = response.json()
        if not isinstance(data, dict):
            return {
                "success": False,
                "error": "NewsAPI returned an invalid response",
                "source": "NewsAPI",
                "duration_seconds": (datetime.now(timezone.utc) - start_time).total_seconds(),
            }

        # Check API response status
        if data.get("status") != "ok":
            return {
                "success": False,
                "error": data.get("message", "Unknown NewsAPI error"),
                "source": "NewsAPI",
                "duration_seconds": (datetime.now(timezone.utc) - start_time).total_seconds(),
            }

        # Parse articles
        articles = []
        for article in data.get("articles", []):
            if not isinstance(article, dict):
                continue
            if not article.get("title") and not article.get("description"):
                continue
            source = article.get("source") if isinstance(article.get("source"), dict) else {}

            articles.append(
                {
                    "title": article.get("title"),
                    "description": article.get("description"),
                    "content": article.get("content"),
                    "url": article.get("url"),
                    "image_url": article.get("urlToImage"),
                    "published_at": article.get("publishedAt"),
                    "source": {
                        "id": source.get("id"),
                        "name": source.get("name"),
                    },
                    "author": article.get("author"),
                }
            )

        return {
            "success": True,
            "source": "NewsAPI",
            "total_results": data.get("totalResults", 0),
            "articles": articles[:max_results],
            "query": company_name,
            "date_range": {"from": from_date.isoformat(), "to": to_date.isoformat()},
            "items_count": len(articles),
            "duration_seconds": (datetime.now(timezone.utc) - start_time).total_seconds(),
        }

    except httpx.HTTPStatusError as e:
        error_msg = redacted_http_error(e.response, _redact_newsapi_text)
        if e.response.status_code == 401:
            error_msg = "Invalid NewsAPI key or unauthorized"
        elif e.response.status_code == 429:
            error_msg = "NewsAPI rate limit exceeded (100 requests/day on free tier)"

        logger.warning(f"NewsAPI HTTP error: {error_msg}")
        return {
            "success": False,
            "error": error_msg,
            "source": "NewsAPI",
            "duration_seconds": (datetime.now(timezone.utc) - start_time).total_seconds(),
        }

    except Exception as e:
        error_msg = _redact_newsapi_text(str(e))
        logger.error(f"NewsAPI fetch failed: {error_msg}", exc_info=True)
        return {
            "success": False,
            "error": error_msg,
            "source": "NewsAPI",
            "duration_seconds": (datetime.now(timezone.utc) - start_time).total_seconds(),
        }
