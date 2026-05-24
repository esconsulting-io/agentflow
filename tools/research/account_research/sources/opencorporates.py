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
import re
from typing import Annotated, Any

import httpx
from pydantic import Field

from framework import tool
from framework.logging.enhanced_logger import get_logger
from framework.security.redaction import redact_text
from framework.services.tenant_external_api_key_service import resolve_external_api_key
from tools.research.account_research.sources._utils import redacted_http_error
from tools.research.validation import require_float_range, require_int_range

logger = get_logger()

OPENCORPORATES_BASE_URL = "https://api.opencorporates.com/v0.4"
OPENCORPORATES_MAX_RESULTS = 100
OPENCORPORATES_MAX_COMPANY_NAME_CHARS = 200
OPENCORPORATES_MAX_JURISDICTION_CHARS = 32
OPENCORPORATES_MIN_TIMEOUT_SECONDS = 1.0
OPENCORPORATES_MAX_TIMEOUT_SECONDS = 60.0
OPENCORPORATES_JURISDICTION_PATTERN = r"^[a-z]{2}(?:_[a-z0-9]+)*$"
_OPENCORPORATES_TOKEN_RE = re.compile(r"(api[_-]?token=)[^&\s'\"}]+", re.IGNORECASE)
_OPENCORPORATES_JURISDICTION_RE = re.compile(OPENCORPORATES_JURISDICTION_PATTERN)

OpenCorporatesCompanyName = Annotated[
    str,
    Field(min_length=1, max_length=OPENCORPORATES_MAX_COMPANY_NAME_CHARS),
]
OpenCorporatesJurisdiction = Annotated[
    str,
    Field(
        min_length=1,
        max_length=OPENCORPORATES_MAX_JURISDICTION_CHARS,
        pattern=OPENCORPORATES_JURISDICTION_PATTERN,
    ),
]
OpenCorporatesMaxResults = Annotated[int, Field(ge=1, le=OPENCORPORATES_MAX_RESULTS)]
OpenCorporatesTimeout = Annotated[
    float,
    Field(ge=OPENCORPORATES_MIN_TIMEOUT_SECONDS, le=OPENCORPORATES_MAX_TIMEOUT_SECONDS),
]


def _redact_opencorporates_text(value: str) -> str:
    return redact_text(_OPENCORPORATES_TOKEN_RE.sub(r"\1[REDACTED]", value), max_chars=500)


def _duration_seconds(start_time: datetime) -> float:
    return (datetime.now(timezone.utc) - start_time).total_seconds()


def _failure(start_time: datetime, error: str) -> dict[str, Any]:
    return {
        "success": False,
        "error": error,
        "source": "OpenCorporates",
        "duration_seconds": _duration_seconds(start_time),
    }


@tool(
    agent="ResearchAgent",
    label="Search OpenCorporates",
    tags=["research", "opencorporates", "company", "registry", "incorporation"],
    group="Account Research",
    icon="building_office",
)
async def search_company_opencorporates(
    company_name: OpenCorporatesCompanyName,
    jurisdiction: OpenCorporatesJurisdiction | None = None,
    max_results: OpenCorporatesMaxResults = 10,
    timeout: OpenCorporatesTimeout = 30.0,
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
        if not isinstance(company_name, str):
            return _failure(start_time, "company_name must be a string")
        query = company_name.strip()
        if not query:
            return _failure(start_time, "company_name is required")
        if len(query) > OPENCORPORATES_MAX_COMPANY_NAME_CHARS:
            return _failure(
                start_time,
                f"company_name cannot exceed {OPENCORPORATES_MAX_COMPANY_NAME_CHARS} characters",
            )

        if jurisdiction is not None:
            if not isinstance(jurisdiction, str):
                return _failure(start_time, "jurisdiction must be a string")
            jurisdiction_too_long = len(jurisdiction) > OPENCORPORATES_MAX_JURISDICTION_CHARS
            jurisdiction_invalid = not _OPENCORPORATES_JURISDICTION_RE.fullmatch(jurisdiction)
            if jurisdiction_too_long or jurisdiction_invalid:
                return _failure(start_time, "jurisdiction must be an OpenCorporates code like us_de or gb")

        try:
            result_limit = require_int_range(
                max_results,
                minimum=1,
                maximum=OPENCORPORATES_MAX_RESULTS,
                field_name="max_results",
            )
            request_timeout = require_float_range(
                timeout,
                minimum=OPENCORPORATES_MIN_TIMEOUT_SECONDS,
                maximum=OPENCORPORATES_MAX_TIMEOUT_SECONDS,
                field_name="timeout",
            )
        except ValueError as e:
            return _failure(start_time, str(e))

        api_key = await resolve_external_api_key("opencorporates")  # Optional

        logger.info(f"Searching OpenCorporates for: {query}")

        params: dict[str, Any] = {
            "q": query,
            "per_page": result_limit,
        }

        if jurisdiction:
            params["jurisdiction_code"] = jurisdiction

        if api_key:
            params["api_token"] = api_key

        headers = {"User-Agent": "AccountResearch/1.0"}

        async with httpx.AsyncClient(
            timeout=httpx.Timeout(request_timeout, connect=min(request_timeout, 10.0))
        ) as client:
            url = f"{OPENCORPORATES_BASE_URL}/companies/search"
            response = await client.get(url, params=params, headers=headers)
            response.raise_for_status()
            data = response.json()
        if not isinstance(data, dict):
            return _failure(start_time, "OpenCorporates returned an invalid response")

        # Parse results
        companies = []
        results = data.get("results") if isinstance(data.get("results"), dict) else {}
        for item in results.get("companies", []):
            if not isinstance(item, dict):
                continue
            company = item.get("company") if isinstance(item.get("company"), dict) else {}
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
            raw_rate_limit_remaining = response.headers.get("X-RateLimit-Remaining")
            try:
                rate_limit_remaining = int(raw_rate_limit_remaining) if raw_rate_limit_remaining else None
            except (TypeError, ValueError):
                rate_limit_remaining = None

        return {
            "success": True,
            "source": "OpenCorporates",
            "query": query,
            "jurisdiction": jurisdiction,
            "total_results": results.get("total_count", 0),
            "companies": companies,
            "items_count": len(companies),
            "rate_limit_remaining": rate_limit_remaining,
            "duration_seconds": _duration_seconds(start_time),
        }

    except httpx.HTTPStatusError as e:
        error_msg = redacted_http_error(e.response, _redact_opencorporates_text)
        if e.response.status_code == 403:
            error_msg = "OpenCorporates rate limit exceeded (500/month free tier)"
        elif e.response.status_code == 401:
            error_msg = "OpenCorporates API key invalid"

        logger.warning(f"OpenCorporates HTTP error: {error_msg}")
        return _failure(start_time, error_msg)

    except Exception as e:
        error_msg = _redact_opencorporates_text(str(e))
        logger.error(f"OpenCorporates search failed: {error_msg}", exc_info=True)
        return _failure(start_time, error_msg)
