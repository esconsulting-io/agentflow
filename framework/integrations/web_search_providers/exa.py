"""Exa Search API (``POST /search``) request and response mapping."""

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

EXA_SEARCH_ENDPOINT = "https://api.exa.ai/search"


def _auth_headers(api_key: str) -> dict[str, str]:
    return {"x-api-key": api_key}


def _build_request(query: str, limit: int, published_after: date | None) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "query": query,
        "type": "auto",
        "numResults": limit,
        "contents": {"highlights": {"maxCharacters": EXCERPT_TARGET_CHARS}},
    }
    if published_after is not None:
        payload["startPublishedDate"] = f"{published_after.isoformat()}T00:00:00.000Z"
    return payload


def _parse_response(response_json: Any) -> tuple[WebSearchSource, ...]:
    return tuple(
        WebSearchSource(
            url=url,
            title=field_text(row, "title"),
            description=joined_excerpts(row, "highlights"),
            date=field_text(row, "publishedDate"),
        )
        for row in result_rows(response_json)
        if (url := citable_url(row)) is not None
    )


EXA = WebSearchProvider(
    provider_id="exa",
    display_name="Exa",
    endpoint=EXA_SEARCH_ENDPOINT,
    auth_headers=_auth_headers,
    build_request=_build_request,
    parse_response=_parse_response,
)
