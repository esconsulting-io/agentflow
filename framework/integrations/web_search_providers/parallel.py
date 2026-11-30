"""Parallel Search API (``POST /v1/search``) request and response mapping."""

from datetime import date
from typing import Any

from framework.integrations.web_search_providers.contract import (
    EXCERPT_TARGET_CHARS,
    WebSearchProvider,
    WebSearchSource,
    citable_url,
    field_text,
    joined_excerpts,
    result_rows,
)

PARALLEL_SEARCH_ENDPOINT = "https://api.parallel.ai/v1/search"


def _auth_headers(api_key: str) -> dict[str, str]:
    return {"x-api-key": api_key}


def _build_request(query: str, limit: int, published_after: date | None) -> dict[str, Any]:
    advanced_settings: dict[str, Any] = {"max_results": limit}
    if published_after is not None:
        advanced_settings["source_policy"] = {"after_date": published_after.isoformat()}
    return {
        "objective": query,
        "search_queries": [query],
        "mode": "advanced",
        "max_chars_total": EXCERPT_TARGET_CHARS * limit,
        "advanced_settings": advanced_settings,
    }


def _parse_response(response_json: Any) -> tuple[WebSearchSource, ...]:
    return tuple(
        WebSearchSource(
            url=url,
            title=field_text(row, "title"),
            description=joined_excerpts(row, "excerpts"),
            date=field_text(row, "publish_date"),
        )
        for row in result_rows(response_json)
        if (url := citable_url(row)) is not None
    )


PARALLEL = WebSearchProvider(
    provider_id="parallel",
    display_name="Parallel",
    endpoint=PARALLEL_SEARCH_ENDPOINT,
    auth_headers=_auth_headers,
    build_request=_build_request,
    parse_response=_parse_response,
)
