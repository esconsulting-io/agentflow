"""Perplexity Search API (``POST /search``) request and response mapping."""

from datetime import date
from typing import Any

from agentflow_core.integrations.web_search_providers.contract import (
    WebSearchProvider,
    WebSearchSource,
    citable_url,
    field_text,
    result_rows,
)

PERPLEXITY_SEARCH_ENDPOINT = "https://api.perplexity.ai/search"
_DATE_FILTER_FORMAT = "%m/%d/%Y"


def _auth_headers(api_key: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {api_key}"}


def _build_request(query: str, limit: int, published_after: date | None) -> dict[str, Any]:
    payload: dict[str, Any] = {"query": query, "max_results": limit, "search_type": "web"}
    if published_after is not None:
        payload["search_after_date_filter"] = published_after.strftime(_DATE_FILTER_FORMAT)
    return payload


def _parse_response(response_json: Any) -> tuple[WebSearchSource, ...]:
    return tuple(
        WebSearchSource(
            url=url,
            title=field_text(row, "title"),
            description=field_text(row, "snippet"),
            date=field_text(row, "date"),
        )
        for row in result_rows(response_json)
        if (url := citable_url(row)) is not None
    )


PERPLEXITY = WebSearchProvider(
    provider_id="perplexity",
    display_name="Perplexity",
    endpoint=PERPLEXITY_SEARCH_ENDPOINT,
    auth_headers=_auth_headers,
    build_request=_build_request,
    parse_response=_parse_response,
)
