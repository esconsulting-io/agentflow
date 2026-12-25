"""Provider-neutral web search contract shared by every ``search_web`` provider module."""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import date
from typing import Any
from urllib.parse import urlparse

# Target excerpt length per result for providers that accept an excerpt-size request parameter.
EXCERPT_TARGET_CHARS = 1500
EXCERPT_SEPARATOR = "\n\n"


class WebSearchResponseShapeError(ValueError):
    """A provider response that breaks that provider's documented response contract."""


@dataclass(frozen=True, slots=True)
class WebSearchSource:
    """One citable ranked web search result; ``description`` is the provider's page excerpt."""

    url: str
    title: str
    description: str
    date: str

    def to_citation(self) -> dict[str, str]:
        citation = {"type": "web", "url": self.url}
        if self.title:
            citation["title"] = self.title
        if self.description:
            citation["description"] = self.description
        return citation


@dataclass(frozen=True, slots=True)
class WebSearchProvider:
    """One search API: its integration id, display name, endpoint, and pure request/response mapping.

    ``build_request(query, limit, published_after)`` returns the JSON body; ``parse_response`` maps the decoded
    JSON body to ranked sources and raises ``WebSearchResponseShapeError`` when the body breaks the contract.
    """

    provider_id: str
    display_name: str
    endpoint: str
    auth_headers: Callable[[str], dict[str, str]]
    build_request: Callable[[str, int, date | None], dict[str, Any]]
    parse_response: Callable[[Any], tuple[WebSearchSource, ...]]


def x_api_key_headers(api_key: str) -> dict[str, str]:
    """Auth headers for providers that take the key in ``x-api-key``."""
    return {"x-api-key": api_key}


def result_rows(response_json: Any) -> list[dict[str, Any]]:
    """The ``results`` objects of a search response body."""
    if not isinstance(response_json, dict):
        raise WebSearchResponseShapeError("response is not an object")
    results = response_json.get("results")
    if not isinstance(results, list):
        raise WebSearchResponseShapeError("results is not a list")
    for position, row in enumerate(results):
        if not isinstance(row, dict):
            raise WebSearchResponseShapeError(f"results[{position}] is not an object")
    return results


def citable_url(row: dict[str, Any]) -> str | None:
    """The row's URL when it is an absolute http(s) URL, else ``None``."""
    url = field_text(row, "url")
    try:
        parsed_url = urlparse(url)
    except ValueError:
        return None
    if parsed_url.scheme not in {"http", "https"} or not parsed_url.netloc:
        return None
    return url


def field_text(row: dict[str, Any], key: str) -> str:
    value = row.get(key)
    return value.strip() if isinstance(value, str) else ""


def joined_excerpts(row: dict[str, Any], key: str) -> str:
    """A row's list of excerpt strings joined into one description; an absent or null list is empty."""
    excerpts = row.get(key)
    if excerpts is None:
        return ""
    if not isinstance(excerpts, list) or not all(isinstance(excerpt, str) for excerpt in excerpts):
        raise WebSearchResponseShapeError(f"{key} is not a list of strings")
    return EXCERPT_SEPARATOR.join(excerpt.strip() for excerpt in excerpts if excerpt.strip())
