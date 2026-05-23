"""TheirStack integration for broad company hiring signals.

Documentation: https://theirstack.com/en/docs/api-reference/jobs/search_jobs_v1
Setup: add a tenant TheirStack key or set THEIRSTACK_API_KEY as the platform default.
"""

from __future__ import annotations

from collections import Counter
from datetime import datetime, timezone
import re
from typing import Annotated, Any

import httpx
from pydantic import Field

from framework import tool
from framework.logging.enhanced_logger import get_logger
from framework.security.redaction import redact_text
from framework.services.tenant_external_api_key_service import resolve_external_api_key
from tools.research.account_research.sources._utils import (
    domain_from_url,
    preview_text,
    redacted_http_error_message,
)
from tools.research.validation import ResearchDomain, require_domain, require_int_range

logger = get_logger()

THEIRSTACK_BASE_URL = "https://api.theirstack.com"
MAX_JOB_RESULTS = 100
MAX_POSTED_WITHIN_DAYS = 365
TheirStackPostedWithinDays = Annotated[int, Field(ge=1, le=MAX_POSTED_WITHIN_DAYS)]
TheirStackJobLimit = Annotated[int, Field(ge=1, le=MAX_JOB_RESULTS)]


@tool(
    agent="ResearchAgent",
    label="Search Company Job Postings",
    tags=["research", "theirstack", "jobs", "hiring", "growth", "company", "intent"],
    group="Account Research",
    icon="business_center",
)
async def search_company_job_postings(
    company_name: str | None = None,
    domain: ResearchDomain | None = None,
    job_titles: list[str] | None = None,
    keywords: list[str] | None = None,
    locations: list[str] | None = None,
    posted_within_days: TheirStackPostedWithinDays = 90,
    limit: TheirStackJobLimit = 25,
    include_descriptions: bool = False,
    timeout: float = 30.0,
) -> dict[str, Any]:
    """
    Search broad public job postings for a company using TheirStack.

    TheirStack aggregates job postings across job boards, ATS platforms, and
    public company career pages. The API consumes 1 credit per job returned.

    Args:
        company_name: Company name to search when a domain is not available.
        domain: Company domain such as example.com. Preferred for precision.
        job_titles: Optional title filters such as ["Customer Success", "Support"].
        keywords: Optional job-description keywords or phrases.
        locations: Optional location text filters.
        posted_within_days: Maximum posting age in days.
        limit: Maximum jobs to return; must be between 1 and 100.
        include_descriptions: Include full job descriptions in returned jobs.
        timeout: Request timeout in seconds.

    Returns:
        Structured job postings and hiring-signal aggregates.
    """
    start_time = datetime.now(timezone.utc)
    posted_within_days = _require_posted_within_days(posted_within_days)
    limit = _require_limit(limit)

    api_key = await resolve_external_api_key("theirstack")
    if not api_key:
        return {
            "success": False,
            "error": "TheirStack key is not configured",
            "source": "TheirStack",
        }

    try:
        domain = require_domain(domain) if domain else None
    except ValueError as exc:
        return {
            "success": False,
            "error": str(exc),
            "source": "TheirStack",
        }
    company = company_name.strip() if company_name else None
    if not domain and not company:
        return {
            "success": False,
            "error": "Provide either company_name or domain",
            "source": "TheirStack",
        }

    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
        "User-Agent": "Syncly AgentFlow AccountResearch/1.0",
    }

    attempts = _build_query_attempts(
        company_name=company,
        domain=domain,
        job_titles=job_titles,
        keywords=keywords,
        locations=locations,
        posted_within_days=posted_within_days,
        limit=limit,
    )

    try:
        logger.info(f"Fetching TheirStack job postings for company={company}, domain={domain}")
        async with httpx.AsyncClient(timeout=timeout, headers=headers, base_url=THEIRSTACK_BASE_URL) as client:
            response_payload = None
            used_attempt = None
            for attempt in attempts:
                response = await client.post("/v1/jobs/search", json=attempt["payload"])
                response.raise_for_status()
                response_payload = response.json()
                used_attempt = attempt
                if response_payload.get("data"):
                    break

        jobs = _parse_jobs((response_payload or {}).get("data") or [], include_descriptions=include_descriptions)
        return {
            "success": True,
            "source": "TheirStack",
            "company_name": company,
            "domain": domain,
            "jobs": jobs,
            "items_count": len(jobs),
            "metadata": (response_payload or {}).get("metadata") or {},
            "filters": {
                "job_titles": job_titles or [],
                "keywords": keywords or [],
                "locations": locations or [],
                "posted_within_days": posted_within_days,
                "limit": limit,
                "used_query": (used_attempt or {}).get("label"),
            },
            "hiring_signals": _summarize_hiring_signals(jobs),
            "credit_estimate": len(jobs),
            "duration_seconds": (datetime.now(timezone.utc) - start_time).total_seconds(),
        }

    except httpx.HTTPStatusError as exc:
        error_msg = _format_theirstack_http_error(exc)
        logger.warning(f"TheirStack API HTTP error: {error_msg}")
        return {
            "success": False,
            "error": error_msg,
            "source": "TheirStack",
            "company_name": company,
            "domain": domain,
            "status_code": exc.response.status_code,
            "duration_seconds": (datetime.now(timezone.utc) - start_time).total_seconds(),
        }
    except Exception as exc:
        error_msg = redact_text(str(exc), max_chars=500)
        logger.error(f"TheirStack job lookup failed: {error_msg}", exc_info=True)
        return {
            "success": False,
            "error": error_msg,
            "source": "TheirStack",
            "company_name": company,
            "domain": domain,
            "duration_seconds": (datetime.now(timezone.utc) - start_time).total_seconds(),
        }


def _build_query_attempts(
    *,
    company_name: str | None,
    domain: str | None,
    job_titles: list[str] | None,
    keywords: list[str] | None,
    locations: list[str] | None,
    posted_within_days: int,
    limit: int,
) -> list[dict[str, Any]]:
    attempts = []
    if domain:
        attempts.append(
            {
                "label": "company_domain_or",
                "payload": _build_jobs_payload(
                    company_name=None,
                    domain=domain,
                    job_titles=job_titles,
                    keywords=keywords,
                    locations=locations,
                    posted_within_days=posted_within_days,
                    limit=limit,
                ),
            }
        )
    if company_name:
        attempts.append(
            {
                "label": "company_name_case_insensitive_or",
                "payload": _build_jobs_payload(
                    company_name=company_name,
                    domain=None,
                    job_titles=job_titles,
                    keywords=keywords,
                    locations=locations,
                    posted_within_days=posted_within_days,
                    limit=limit,
                ),
            }
        )
    return attempts


def _build_jobs_payload(
    *,
    company_name: str | None,
    domain: str | None,
    job_titles: list[str] | None,
    keywords: list[str] | None,
    locations: list[str] | None,
    posted_within_days: int,
    limit: int,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "limit": _require_limit(limit),
        "posted_at_max_age_days": _require_posted_within_days(posted_within_days),
        "order_by": [
            {"field": "date_posted", "desc": True},
            {"field": "discovered_at", "desc": True},
        ],
    }
    if domain:
        payload["company_domain_or"] = [domain]
    elif company_name:
        payload["company_name_case_insensitive_or"] = [company_name]

    titles = _clean_list(job_titles)
    if titles:
        payload["job_title_or"] = titles

    keyword_patterns = _regex_patterns(keywords)
    if keyword_patterns:
        payload["job_description_pattern_or"] = keyword_patterns

    location_patterns = _regex_patterns(locations, case_insensitive=False)
    if location_patterns:
        payload["job_location_pattern_or"] = location_patterns

    return payload


def _parse_jobs(items: list[dict[str, Any]], *, include_descriptions: bool) -> list[dict[str, Any]]:
    return [_normalize_job(item, include_descriptions=include_descriptions) for item in items if isinstance(item, dict)]


def _normalize_job(item: dict[str, Any], *, include_descriptions: bool) -> dict[str, Any]:
    company = item.get("company_object") if isinstance(item.get("company_object"), dict) else {}
    description = item.get("description") if isinstance(item.get("description"), str) else None
    job = {
        "id": item.get("id"),
        "title": item.get("job_title"),
        "normalized_title": item.get("normalized_title"),
        "url": item.get("final_url") or item.get("url") or item.get("source_url"),
        "final_url": item.get("final_url"),
        "source_url": item.get("source_url"),
        "source_domain": domain_from_url(item.get("source_url") or item.get("url")),
        "date_posted": item.get("date_posted"),
        "discovered_at": item.get("discovered_at"),
        "reposted": item.get("reposted"),
        "date_reposted": item.get("date_reposted"),
        "company_name": company.get("name") or item.get("company"),
        "company_domain": item.get("company_domain") or company.get("domain"),
        "company_industry": company.get("industry"),
        "company_employee_count": company.get("employee_count"),
        "location": item.get("long_location") or item.get("short_location") or item.get("location"),
        "locations": _normalize_locations(item.get("locations")),
        "country_codes": item.get("country_codes") or [],
        "remote": item.get("remote"),
        "hybrid": item.get("hybrid"),
        "seniority": item.get("seniority"),
        "employment_statuses": item.get("employment_statuses") or [],
        "salary": {
            "raw": item.get("salary_string"),
            "min_annual_usd": item.get("min_annual_salary_usd"),
            "max_annual_usd": item.get("max_annual_salary_usd"),
            "avg_annual_usd": item.get("avg_annual_salary_usd"),
            "currency": item.get("salary_currency"),
        },
        "technology_slugs": item.get("technology_slugs") or [],
        "keyword_slugs": item.get("keyword_slugs") or [],
        "hiring_team": item.get("hiring_team") or [],
        "matching_phrases": item.get("matching_phrases") or [],
        "description_preview": preview_text(description),
    }
    if include_descriptions and description:
        job["description"] = description
    return job


def _summarize_hiring_signals(jobs: list[dict[str, Any]]) -> dict[str, Any]:
    title_counts = Counter(job.get("normalized_title") or job.get("title") for job in jobs if job.get("title"))
    location_counts = Counter(job.get("location") for job in jobs if job.get("location"))
    seniority_counts = Counter(job.get("seniority") for job in jobs if job.get("seniority"))
    source_counts = Counter(job.get("source_domain") for job in jobs if job.get("source_domain"))
    technology_counts: Counter[str] = Counter()
    employment_counts: Counter[str] = Counter()
    workplace_counts: Counter[str] = Counter()

    for job in jobs:
        technology_counts.update(job.get("technology_slugs") or [])
        employment_counts.update(job.get("employment_statuses") or [])
        if job.get("remote"):
            workplace_counts["remote"] += 1
        elif job.get("hybrid"):
            workplace_counts["hybrid"] += 1
        else:
            workplace_counts["on_site_or_unspecified"] += 1

    return {
        "job_count": len(jobs),
        "top_titles": _counter_items(title_counts),
        "top_locations": _counter_items(location_counts),
        "top_seniority": _counter_items(seniority_counts),
        "top_sources": _counter_items(source_counts),
        "top_technologies": _counter_items(technology_counts),
        "employment_statuses": _counter_items(employment_counts),
        "workplace_mix": dict(workplace_counts),
    }


def _normalize_locations(value: Any) -> list[dict[str, Any]]:
    if not isinstance(value, list):
        return []
    locations = []
    for item in value:
        if not isinstance(item, dict):
            continue
        locations.append(
            {
                "city": item.get("city"),
                "state": item.get("state"),
                "country": item.get("country"),
                "country_code": item.get("country_code"),
            }
        )
    return locations


def _clean_list(values: list[str] | None) -> list[str]:
    return [value.strip() for value in values or [] if value and value.strip()]


def _regex_patterns(values: list[str] | None, *, case_insensitive: bool = True) -> list[str]:
    prefix = "(?i)" if case_insensitive else ""
    return [f"{prefix}{re.escape(value)}" for value in _clean_list(values)]


def _counter_items(counter: Counter[str], limit: int = 10) -> list[dict[str, Any]]:
    return [{"name": name, "count": count} for name, count in counter.most_common(limit)]


def _require_limit(limit: int) -> int:
    return require_int_range(limit, minimum=1, maximum=MAX_JOB_RESULTS, field_name="limit")


def _require_posted_within_days(value: Any) -> int:
    return require_int_range(value, minimum=1, maximum=MAX_POSTED_WITHIN_DAYS, field_name="posted_within_days")


def _format_theirstack_http_error(exc: httpx.HTTPStatusError) -> str:
    status_code = exc.response.status_code
    default = f"HTTP {status_code}: {exc.response.reason_phrase}"
    if status_code == 401:
        default = "TheirStack authentication failed - check THEIRSTACK_API_KEY"
    elif status_code == 402:
        default = "TheirStack payment or credit limit issue"
    elif status_code == 429:
        default = "TheirStack rate limit exceeded"

    return redacted_http_error_message(exc.response, default=default)
