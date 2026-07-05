"""TechnologyChecker integration for customer technographics.

Documentation: https://technologychecker.io/docs/api-reference/introduction
Setup: add a tenant TechnologyChecker key or set TECHNOLOGYCHECKER_API_KEY as the platform default.
"""

from __future__ import annotations

from collections import Counter
from typing import Any, Literal

import httpx

from framework import tool
from framework.logging.enhanced_logger import get_logger
from framework.security.redaction import redact_text
from tools.research.account_research.sources._utils import (
    format_source_http_error,
    redact_transport_error,
    resolve_required_source_key,
    source_failure,
)
from tools.research.validation import ResearchDomain, require_domain

logger = get_logger()

TECHNOLOGYCHECKER_BASE_URL = "https://api.technologychecker.io"
TECHNOLOGYCHECKER_REQUEST_TIMEOUT_SECONDS = 30.0
_TECHNOLOGYCHECKER_STATUS_MESSAGES = {
    401: "TechnologyChecker authentication failed - check TECHNOLOGYCHECKER_API_KEY",
    404: "TechnologyChecker record not found",
    429: "TechnologyChecker rate limit or credit limit exceeded",
}
TechnologyLiveMode = Literal["fetch", "browser"]


@tool(
    agent="ResearchAgent",
    label="Get Company Technology Stack",
    description=(
        'Fetch a company technology stack and optional firmographic data. On failure returns {"success": false, '
        '"error": <reason>}; do not retry configuration or quota errors.'
    ),
    tags=["research", "technologychecker", "technographics", "tech-stack", "company", "enrichment"],
    group="Account Research",
    icon="cpu_chip",
    integration_dependencies=({"provider_id": "technologychecker", "capability": "technology_stack"},),
)
async def get_company_technology_stack(
    domain: ResearchDomain,
    include_company_data: bool = True,
    live_fallback: bool = False,
    live_mode: TechnologyLiveMode = "fetch",
) -> dict[str, Any]:
    """
    Fetch a company's technology stack and optional firmographic data. On
    failure returns {"success": false, "error": <reason>}; do not retry
    configuration or quota errors.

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

    Returns:
        Structured technology and company enrichment payload. On failure returns
        {"success": false, "error": <reason>}; do not retry configuration or quota errors.
    """
    api_key, failure = await resolve_required_source_key("technologychecker", "TechnologyChecker")
    if failure is not None:
        return failure
    if api_key is None:
        raise RuntimeError("resolve_required_source_key returned no TechnologyChecker key without a failure payload")

    try:
        domain = require_domain(domain)
    except ValueError as exc:
        return source_failure("TechnologyChecker", str(exc))

    headers = {
        "Authorization": f"Bearer {api_key}",
        "User-Agent": "Syncly AgentFlow AccountResearch/1.0",
    }

    logger.info(f"Fetching TechnologyChecker data for domain={domain}")
    try:
        async with httpx.AsyncClient(
            timeout=TECHNOLOGYCHECKER_REQUEST_TIMEOUT_SECONDS,
            headers=headers,
            base_url=TECHNOLOGYCHECKER_BASE_URL,
        ) as client:
            stack_data, stack_error = await _fetch_domain_technologies(client, domain)

            used_live_detection = False
            if stack_data is None and stack_error and stack_error.get("status_code") == 404 and live_fallback:
                stack_data, stack_error = await _fetch_live_technologies(client, domain, live_mode)
                used_live_detection = stack_data is not None

            company_data = None
            company_error = None
            if include_company_data:
                company_data, company_error = await _fetch_company_data(client, domain)
    except httpx.RequestError as exc:
        error_msg = redact_transport_error(exc, _redact_technologychecker_diagnostic)
        logger.warning(f"TechnologyChecker transport error: {error_msg}")
        return source_failure("TechnologyChecker", error_msg, domain=domain)
    except ValueError as exc:
        error_msg = redact_transport_error(exc, _redact_technologychecker_diagnostic)
        logger.warning(f"TechnologyChecker decode error: {error_msg}")
        return source_failure("TechnologyChecker", error_msg, domain=domain)

    if stack_data is None:
        return source_failure(
            "TechnologyChecker",
            (stack_error or {}).get("error", "Technology stack not found"),
            domain=domain,
            company_data=company_data,
            company_error=company_error,
        )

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
        return None, {
            "status_code": exc.response.status_code,
            "error": format_source_http_error(
                exc,
                status_messages=_TECHNOLOGYCHECKER_STATUS_MESSAGES,
                message_keys=("message", "error", "detail"),
            ),
        }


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
        return None, {
            "status_code": exc.response.status_code,
            "error": format_source_http_error(
                exc,
                status_messages=_TECHNOLOGYCHECKER_STATUS_MESSAGES,
                message_keys=("message", "error", "detail"),
            ),
        }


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
        return None, {
            "status_code": exc.response.status_code,
            "error": format_source_http_error(
                exc,
                status_messages=_TECHNOLOGYCHECKER_STATUS_MESSAGES,
                message_keys=("message", "error", "detail"),
            ),
        }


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


def _redact_technologychecker_diagnostic(value: str) -> str:
    return redact_text(value, max_chars=500)
