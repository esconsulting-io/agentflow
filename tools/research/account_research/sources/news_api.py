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
from tools.research.account_research.sources._utils import (
    format_source_http_error,
    redact_transport_error,
    resolve_required_source_key,
    source_failure,
)
from tools.research.validation import require_int_range

logger = get_logger()

NEWSAPI_BASE_URL = "https://newsapi.org/v2"
NEWSAPI_MAX_LOOKBACK_DAYS = 30
NEWSAPI_MAX_RESULTS = 100
NEWSAPI_REQUEST_TIMEOUT_SECONDS = 30.0
_NEWSAPI_KEY_RE = re.compile(r"(apiKey=)[^&\s'\"}]+", re.IGNORECASE)
_NEWSAPI_STATUS_MESSAGES = {
    401: "Invalid NewsAPI key or unauthorized",
    429: "NewsAPI rate limit exceeded (100 requests/day on free tier)",
}
NewsAPISortBy = Literal["relevancy", "popularity", "publishedAt"]
NewsAPILookbackDays = Annotated[int, Field(ge=1, le=NEWSAPI_MAX_LOOKBACK_DAYS)]
NewsAPIResultLimit = Annotated[int, Field(ge=1, le=NEWSAPI_MAX_RESULTS)]


def _redact_newsapi_text(value: str) -> str:
    return redact_text(_NEWSAPI_KEY_RE.sub(r"\1[REDACTED]", value), max_chars=500)


@tool(
    agent="ResearchAgent",
    label="Get Company News",
    description=(
        'Fetch company news and announcements from NewsAPI. On failure returns {"success": false, '
        '"error": <reason>}; do not retry configuration or quota errors.'
    ),
    tags=["research", "news", "newsapi", "company", "articles"],
    group="Account Research",
    icon="newspaper",
    integration_dependencies=({"provider_id": "newsapi", "capability": "company_news"},),
)
async def get_company_news_newsapi(
    company_name: str,
    lookback_days: NewsAPILookbackDays = 30,
    max_results: NewsAPIResultLimit = 10,
    language: str = "en",
    sort_by: NewsAPISortBy = "publishedAt",
) -> dict[str, Any]:
    """
    Fetch company news and announcements from NewsAPI. On failure returns
    {"success": false, "error": <reason>}; do not retry configuration or quota errors.

    Args:
        company_name: Company name to search for
        lookback_days: How many days back to search (max 30 for free tier)
        max_results: Maximum number of articles to return
        language: Language code (e.g., 'en', 'es')
        sort_by: How to sort results.

    Returns:
        dict with news articles and metadata. On failure returns
        {"success": false, "error": <reason>}; do not retry configuration or quota errors.
    """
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

    api_key, failure = await resolve_required_source_key("newsapi", "NewsAPI")
    if failure is not None:
        return failure
    if api_key is None:
        raise RuntimeError("resolve_required_source_key returned no NewsAPI key without a failure payload")

    logger.info(f"Fetching news for company: {company_name} (lookback: {lookback_days} days)")

    to_date = datetime.now(timezone.utc)
    from_date = to_date - timedelta(days=lookback_days)

    params = {
        "q": f'"{company_name}"',  # Exact phrase match
        "from": from_date.strftime("%Y-%m-%d"),
        "to": to_date.strftime("%Y-%m-%d"),
        "language": language,
        "sortBy": sort_by,
        "pageSize": max_results,  # NewsAPI max is 100
        "apiKey": api_key,
    }

    try:
        async with httpx.AsyncClient(timeout=NEWSAPI_REQUEST_TIMEOUT_SECONDS) as client:
            response = await client.get(f"{NEWSAPI_BASE_URL}/everything", params=params)
            response.raise_for_status()
            data = response.json()
    except httpx.HTTPStatusError as e:
        error_msg = format_source_http_error(e, status_messages=_NEWSAPI_STATUS_MESSAGES)

        logger.warning(f"NewsAPI HTTP error: {error_msg}")
        return source_failure("NewsAPI", error_msg)
    except httpx.RequestError as e:
        error_msg = redact_transport_error(e, _redact_newsapi_text)
        logger.warning(f"NewsAPI transport error: {error_msg}")
        return source_failure("NewsAPI", error_msg)
    except ValueError as e:
        error_msg = redact_transport_error(e, _redact_newsapi_text)
        logger.warning(f"NewsAPI decode error: {error_msg}")
        return source_failure("NewsAPI", error_msg)

    if not isinstance(data, dict):
        return source_failure("NewsAPI", "NewsAPI returned an invalid response")

    if data.get("status") != "ok":
        return source_failure("NewsAPI", data.get("message", "Unknown NewsAPI error"))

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
    }
