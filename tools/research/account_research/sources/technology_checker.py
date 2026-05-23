"""TechnologyChecker integration for customer technographics.

Documentation: https://technologychecker.io/docs/api-reference/introduction
Setup: add a tenant TechnologyChecker key or set TECHNOLOGYCHECKER_API_KEY as the platform default.
"""

from __future__ import annotations

from collections import Counter
from datetime import datetime, timezone
from typing import Any, Literal

import httpx

from framework import tool
from framework.logging.enhanced_logger import get_logger
from framework.security.redaction import redact_text
from framework.services.tenant_external_api_key_service import resolve_external_api_key
from tools.research.account_research.sources._utils import redacted_http_error_message
from tools.research.validation import ResearchDomain, require_domain

logger = get_logger()

TECHNOLOGYCHECKER_BASE_URL = "https://api.technologychecker.io"
TechnologyLiveMode = Literal["fetch", "browser"]


@tool(
    agent="ResearchAgent",
    label="Get Company Technology Stack",
    tags=["research", "technologychecker", "technographics", "tech-stack", "company", "enrichment"],
    group="Account Research",
    icon="cpu_chip",
)
async def get_company_technology_stack(
    domain: ResearchDomain,
    include_company_data: bool = True,
    live_fallback: bool = False,
    live_mode: TechnologyLiveMode = "fetch",
    timeout: float = 30.0,
) -> dict[str, Any]:
    """
    Fetch a company's technology stack and optional firmographic data.

    TechnologyChecker credit costs:
    - Domain technology lookup: 1 credit.
    - Company data lookup: 1 additional credit when include_company_data=True.
    - Live fallback: 5 additional credits when live_fallback=True and the
      pre-crawled domain lookup misses.

    Args:
        domain: Company domain such as example.com.
        include_company_data: Also fetch firmographic company data by domain.
        live_fallback: Use live detection when the pre-crawled domain is not found.
        live_mode: Live detection mode, either "fetch" or "browser".
        timeout: Request timeout in seconds.

    Returns:
        Structured technology and company enrichment payload.
    """
    start_time = datetime.now(timezone.utc)
    api_key = await resolve_external_api_key("technologychecker")
    if not api_key:
        return {
            "success": False,
            "error": "TechnologyChecker key is not configured",
            "source": "TechnologyChecker",
        }

    try:
        domain = require_domain(domain)
    except ValueError as exc:
        return {
            "success": False,
            "error": str(exc),
            "source": "TechnologyChecker",
        }

    headers = {
        "Authorization": f"Bearer {api_key}",
        "User-Agent": "Syncly AgentFlow AccountResearch/1.0",
    }

    try:
        logger.info(f"Fetching TechnologyChecker data for domain={domain}")
        async with httpx.AsyncClient(timeout=timeout, headers=headers, base_url=TECHNOLOGYCHECKER_BASE_URL) as client:
            stack_data, stack_error = await _fetch_domain_technologies(client, domain)

            used_live_detection = False
            if stack_data is None and stack_error and stack_error.get("status_code") == 404 and live_fallback:
                stack_data, stack_error = await _fetch_live_technologies(client, domain, live_mode)
                used_live_detection = stack_data is not None

            company_data = None
            company_error = None
            if include_company_data:
                company_data, company_error = await _fetch_company_data(client, domain)

        if stack_data is None:
            return {
                "success": False,
                "error": (stack_error or {}).get("error", "Technology stack not found"),
                "source": "TechnologyChecker",
                "domain": domain,
                "company_data": company_data,
                "company_error": company_error,
                "duration_seconds": (datetime.now(timezone.utc) - start_time).total_seconds(),
            }

        technologies = _extract_technologies(stack_data)
        return {
            "success": True,
            "source": "TechnologyChecker",
            "domain": domain,
            "used_live_detection": used_live_detection,
            "active_technologies": technologies["active"],
            "historical_technologies": technologies["historical"],
            "categories": technologies["categories"],
            "items_count": len(technologies["active"]),
            "historical_items_count": len(technologies["historical"]),
            "company_data": company_data,
            "company_error": company_error,
            "credit_estimate": _credit_estimate(
                include_company_data=include_company_data,
                used_live_detection=used_live_detection,
            ),
            "duration_seconds": (datetime.now(timezone.utc) - start_time).total_seconds(),
        }

    except httpx.HTTPStatusError as exc:
        error_msg = _format_technologychecker_http_error(exc)
        logger.warning(f"TechnologyChecker HTTP error: {error_msg}")
        return {
            "success": False,
            "error": error_msg,
            "source": "TechnologyChecker",
            "domain": domain,
            "status_code": exc.response.status_code,
            "duration_seconds": (datetime.now(timezone.utc) - start_time).total_seconds(),
        }
    except Exception as exc:
        error_msg = redact_text(str(exc), max_chars=500)
        logger.error(f"TechnologyChecker lookup failed: {error_msg}", exc_info=True)
        return {
            "success": False,
            "error": error_msg,
            "source": "TechnologyChecker",
            "domain": domain,
            "duration_seconds": (datetime.now(timezone.utc) - start_time).total_seconds(),
        }


async def _fetch_domain_technologies(
    client: httpx.AsyncClient,
    domain: str,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    try:
        response = await client.get(f"/v1/domain/{domain}")
        response.raise_for_status()
        payload = response.json()
        return payload.get("data") if isinstance(payload, dict) else None, None
    except httpx.HTTPStatusError as exc:
        return None, {"status_code": exc.response.status_code, "error": _format_technologychecker_http_error(exc)}


async def _fetch_company_data(
    client: httpx.AsyncClient,
    domain: str,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    try:
        response = await client.get(f"/v1/company/{domain}")
        response.raise_for_status()
        payload = response.json()
        return payload.get("data") if isinstance(payload, dict) else None, None
    except httpx.HTTPStatusError as exc:
        # Company data can legitimately miss for smaller/newer companies; keep
        # stack lookup successful and surface this as a sidecar warning.
        return None, {"status_code": exc.response.status_code, "error": _format_technologychecker_http_error(exc)}


async def _fetch_live_technologies(
    client: httpx.AsyncClient,
    domain: str,
    live_mode: str,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    mode = live_mode if live_mode in {"fetch", "browser"} else "fetch"
    try:
        response = await client.get(
            "/v1/technology-lookup-live",
            params={"url": f"https://{domain}", "mode": mode},
        )
        response.raise_for_status()
        payload = response.json()
        return payload.get("data") if isinstance(payload, dict) else None, None
    except httpx.HTTPStatusError as exc:
        return None, {"status_code": exc.response.status_code, "error": _format_technologychecker_http_error(exc)}


def _extract_technologies(data: dict[str, Any]) -> dict[str, Any]:
    """Normalize cached and live TechnologyChecker responses."""
    if "technologies" in data:
        active = [_normalize_live_technology(item) for item in data.get("technologies") or [] if isinstance(item, dict)]
        historical: list[dict[str, Any]] = []
    else:
        active = [
            _normalize_cached_technology(item)
            for item in data.get("active_technologies") or []
            if isinstance(item, dict)
        ]
        historical = [
            _normalize_cached_technology(item)
            for item in data.get("historical_technologies") or []
            if isinstance(item, dict)
        ]

    category_counts = Counter(item.get("category") or "Uncategorized" for item in active)
    return {
        "active": active,
        "historical": historical,
        "categories": [{"name": name, "count": count} for name, count in category_counts.most_common()],
    }


def _normalize_cached_technology(item: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": item.get("id"),
        "name": item.get("name"),
        "category": item.get("category"),
        "first_seen": item.get("first_seen"),
        "last_seen": item.get("last_seen"),
        "subdomain": item.get("subdomain"),
    }


def _normalize_live_technology(item: dict[str, Any]) -> dict[str, Any]:
    categories = item.get("categories") if isinstance(item.get("categories"), list) else []
    category = None
    if categories and isinstance(categories[0], dict):
        category = categories[0].get("name")

    return {
        "id": item.get("id"),
        "slug": item.get("slug"),
        "name": item.get("name"),
        "category": category,
        "description": item.get("description"),
        "confidence": item.get("confidence"),
        "version": item.get("version"),
        "website": item.get("website"),
        "cpe": item.get("cpe"),
    }


def _credit_estimate(*, include_company_data: bool, used_live_detection: bool) -> int:
    credits = 5 if used_live_detection else 1
    if include_company_data:
        credits += 1
    return credits


def _format_technologychecker_http_error(exc: httpx.HTTPStatusError) -> str:
    status_code = exc.response.status_code
    default = f"HTTP {status_code}: {exc.response.reason_phrase}"
    if status_code == 401:
        default = "TechnologyChecker authentication failed - check TECHNOLOGYCHECKER_API_KEY"
    elif status_code == 404:
        default = "TechnologyChecker record not found"
    elif status_code == 429:
        default = "TechnologyChecker rate limit or credit limit exceeded"

    return redacted_http_error_message(exc.response, default=default, message_keys=("message", "error", "detail"))
