"""OpenCorporates API integration for company registry data.

OpenCorporates provides access to company registration information from 140+ jurisdictions worldwide.

API documentation: https://api.opencorporates.com/documentation/API-Reference
Free tier: 500 requests/month with 200 requests/day limit (no API key required)
Premium: Starting at $99/month for higher limits

Jurisdiction Codes:
- us_ca: California, USA
- us_de: Delaware, USA
- us_ny: New York, USA
- gb: United Kingdom
"""

from datetime import datetime, timezone
from typing import Any

import httpx

from framework import tool
from framework.logging.enhanced_logger import get_logger
from framework.services.tenant_external_api_key_service import resolve_external_api_key

logger = get_logger()

OPENCORPORATES_BASE_URL = "https://api.opencorporates.com/v0.4"


@tool(
    agent="ResearchAgent",
    label="Search OpenCorporates",
    tags=["research", "opencorporates", "company", "registry", "incorporation"],
    group="Account Research",
    icon="building_office",
)
async def search_company_opencorporates(
    company_name: str,
    jurisdiction: str | None = None,
    max_results: int = 10,
    timeout: float = 30.0,
) -> dict[str, Any]:
    """
    Search for companies in OpenCorporates registry (140+ jurisdictions).

    Args:
        company_name: Company name to search for
        jurisdiction: Optional jurisdiction code (e.g., 'us_de' for Delaware, 'gb' for UK)
        max_results: Maximum number of results
        timeout: Request timeout in seconds

    Returns:
        dict with company search results (no API key required for free tier!)
    """
    start_time = datetime.now(timezone.utc)

    try:
        api_key = await resolve_external_api_key("opencorporates")  # Optional

        logger.info(f"Searching OpenCorporates for: {company_name}")

        params: dict[str, Any] = {
            "q": company_name,
            "per_page": max_results,
        }

        if jurisdiction:
            params["jurisdiction_code"] = jurisdiction

        if api_key:
            params["api_token"] = api_key

        headers = {"User-Agent": "AccountResearch/1.0"}

        async with httpx.AsyncClient(timeout=timeout) as client:
            url = f"{OPENCORPORATES_BASE_URL}/companies/search"
            response = await client.get(url, params=params, headers=headers)
            response.raise_for_status()
            data = response.json()

        # Parse results
        companies = []
        for item in data.get("results", {}).get("companies", []):
            company = item.get("company", {})
            companies.append(
                {
                    "name": company.get("name"),
                    "company_number": company.get("company_number"),
                    "jurisdiction": company.get("jurisdiction_code"),
                    "incorporation_date": company.get("incorporation_date"),
                    "company_type": company.get("company_type"),
                    "status": company.get("current_status"),
                    "registered_address": company.get("registered_address_in_full"),
                    "opencorporates_url": company.get("opencorporates_url"),
                    "registry_url": company.get("registry_url"),
                }
            )

        # Get rate limit info from headers
        rate_limit_remaining = None
        if hasattr(response, "headers"):
            rate_limit_remaining = response.headers.get("X-RateLimit-Remaining")

        return {
            "success": True,
            "source": "OpenCorporates",
            "query": company_name,
            "jurisdiction": jurisdiction,
            "total_results": data.get("results", {}).get("total_count", 0),
            "companies": companies,
            "items_count": len(companies),
            "rate_limit_remaining": int(rate_limit_remaining) if rate_limit_remaining else None,
            "duration_seconds": (datetime.now(timezone.utc) - start_time).total_seconds(),
        }

    except httpx.HTTPStatusError as e:
        error_msg = f"HTTP {e.response.status_code}: {str(e)}"
        if e.response.status_code == 403:
            error_msg = "OpenCorporates rate limit exceeded (500/month free tier)"
        elif e.response.status_code == 401:
            error_msg = "OpenCorporates API key invalid"

        logger.warning(f"OpenCorporates HTTP error: {error_msg}")
        return {
            "success": False,
            "error": error_msg,
            "source": "OpenCorporates",
            "duration_seconds": (datetime.now(timezone.utc) - start_time).total_seconds(),
        }

    except Exception as e:
        logger.error(f"OpenCorporates search failed: {str(e)}", exc_info=True)
        return {
            "success": False,
            "error": str(e),
            "source": "OpenCorporates",
            "duration_seconds": (datetime.now(timezone.utc) - start_time).total_seconds(),
        }
