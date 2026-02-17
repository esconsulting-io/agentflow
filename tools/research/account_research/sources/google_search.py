"""Google Custom Search API integration for company web research.

Google Custom Search JSON API documentation: https://developers.google.com/custom-search/v1/overview
Free tier: 100 queries per day
Cost: $5 per 1000 additional queries

Setup:
1. Get API key: https://console.cloud.google.com/apis/credentials
2. Create Custom Search Engine: https://programmablesearchengine.google.com/
3. Set environment variables: GOOGLE_API_KEY and GOOGLE_CSE_ID
"""

import os
from datetime import datetime, timezone
from typing import Any

import httpx

from config.settings import MASTER_AGENT_NAME
from framework import tool
from framework.logging.enhanced_logger import get_logger

logger = get_logger()

GOOGLE_SEARCH_BASE_URL = "https://www.googleapis.com/customsearch/v1"


@tool(
    agent=MASTER_AGENT_NAME,
    label="Search Company Web Results",
    tags=["research", "google", "search", "web", "company"],
    group="Account Research",
    icon="google",
)
async def fetch_company_web_results_google(
    company_name: str,
    additional_keywords: list[str] | None = None,
    max_results: int = 10,
    date_restrict: str | None = None,
    timeout: float = 30.0,
) -> dict[str, Any]:
    """
    Fetch web search results for a company using Google Custom Search API.

    Args:
        company_name: Company name to search for
        additional_keywords: Additional search terms (e.g., ['news', 'announcement'])
        max_results: Maximum number of results (max 10 per request)
        date_restrict: Date restriction (e.g., 'd7' = last 7 days, 'm3' = last 3 months)
        timeout: Request timeout in seconds

    Returns:
        dict with web search results
    """
    start_time = datetime.now(timezone.utc)

    try:
        api_key = os.getenv("GOOGLE_API_KEY")
        cse_id = os.getenv("GOOGLE_CSE_ID")

        if not api_key or not cse_id:
            return {
                "success": False,
                "error": "GOOGLE_API_KEY or GOOGLE_CSE_ID not configured in environment",
                "source": "Google Custom Search",
            }

        logger.info(f"Fetching Google search results for: {company_name}")

        # Build search query
        query = f'"{company_name}"'
        if additional_keywords:
            query += " " + " ".join(additional_keywords)

        # Build parameters
        params: dict[str, Any] = {
            "key": api_key,
            "cx": cse_id,
            "q": query,
            "num": min(max_results, 10),
        }

        if date_restrict:
            params["dateRestrict"] = date_restrict

        async with httpx.AsyncClient(timeout=timeout) as client:
            response = await client.get(GOOGLE_SEARCH_BASE_URL, params=params)
            response.raise_for_status()
            data = response.json()

        # Parse results
        results = []
        for item in data.get("items", []):
            result = {
                "title": item.get("title"),
                "link": item.get("link"),
                "snippet": item.get("snippet"),
                "display_link": item.get("displayLink"),
            }

            # Add metadata if available
            if "pagemap" in item and "metatags" in item["pagemap"] and item["pagemap"]["metatags"]:
                metatags = item["pagemap"]["metatags"][0]
                result["meta"] = {
                    "description": metatags.get("og:description") or metatags.get("description"),
                    "published_time": metatags.get("article:published_time"),
                }

            results.append(result)

        return {
            "success": True,
            "source": "Google Custom Search",
            "query": query,
            "total_results": data.get("searchInformation", {}).get("totalResults", "0"),
            "search_time": data.get("searchInformation", {}).get("searchTime", 0),
            "results": results,
            "items_count": len(results),
            "duration_seconds": (datetime.now(timezone.utc) - start_time).total_seconds(),
        }

    except httpx.HTTPStatusError as e:
        error_msg = f"HTTP {e.response.status_code}: {str(e)}"
        if e.response.status_code == 403:
            error_msg = "Google API quota exceeded or invalid API key"
        elif e.response.status_code == 400:
            error_msg = "Invalid search parameters"

        logger.warning(f"Google Custom Search HTTP error: {error_msg}")
        return {
            "success": False,
            "error": error_msg,
            "source": "Google Custom Search",
            "duration_seconds": (datetime.now(timezone.utc) - start_time).total_seconds(),
        }

    except Exception as e:
        logger.error(f"Google Custom Search fetch failed: {str(e)}", exc_info=True)
        return {
            "success": False,
            "error": str(e),
            "source": "Google Custom Search",
            "duration_seconds": (datetime.now(timezone.utc) - start_time).total_seconds(),
        }
