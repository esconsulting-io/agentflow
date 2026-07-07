"""
Fetch and extract main textual content from URLs.

Single SSRF-safe fetch + Trafilatura-extract path. Two public surfaces
share it:

- :func:`fetch_url_text` — coroutine returning the extracted text (or
  ``""`` on any failure). Used by non-tool callers that want graceful
  degradation, e.g. brand autofill grounding on URLs surfaced by a
  Perplexity search response.
- :func:`get_url_context` — ``@tool`` wrapper exposing the same fetch as
  a parallel-list API for agents. On per-URL failure it surfaces a
  descriptive ``"Error: ..."`` string in the dict value so the LLM can
  decide whether to retry or pick a different source.

Both go through ``fetch_text_with_safe_redirects`` — agent-supplied URLs
get the same SSRF guard as service-supplied URLs because an agent's
context can be poisoned by untrusted document content (skill/KB/web).
``PublicNetworkResolver`` is layered on the connector so DNS resolution
at TCP-connect time gets the same public-IP filter; without it a DNS
rebinding race between ``assert_url_fetch_allowed`` and the actual
connect could slip through.
"""

import asyncio
from typing import Any

import aiohttp
import trafilatura

from framework.artifacts import ProgressPhrase
from framework.decorators import tool
from framework.exceptions import ToolError
from framework.knowledge.sources.url_safety import (
    PublicNetworkResolver,
    UnsafeUrlError,
    fetch_text_with_safe_redirects,
)
from framework.logging.enhanced_logger import get_logger

logger = get_logger()

DEFAULT_TIMEOUT = 10
MAX_CONTENT_LENGTH = 15000
MAX_URLS = 10
MAX_CONCURRENT_FETCHES = 4
TRUNCATION_MARKER_TEMPLATE = "\n[TRUNCATED at {max_chars} chars — page continues]"
GET_URL_CONTEXT_DESCRIPTION = (
    f"Fetches up to {MAX_URLS} URLs; returns up to {MAX_CONTENT_LENGTH:,} chars of extracted text per URL plus "
    "a truncation marker when cut. JS-rendered or paywalled pages often yield no extractable content — don't retry "
    "those. Useful for gathering context from online articles, documentation, or other web resources."
)
_URL_CONTEXT_ARTIFACT_TYPE = "url_context"
# The framework Tool wrapper consumes the full sequence through
# DeclarativeProgressEmitter; the URL fetch body stays focused on SSRF-safe I/O.
# URL context is tool-only today. Tests compare this tuple with any future
# artifact default for _URL_CONTEXT_ARTIFACT_TYPE so the two contracts cannot
# drift if URL context becomes artifact-backed later.
_URL_CONTEXT_PROGRESS_UPDATES = (
    ProgressPhrase(phase="fetching_urls", status="Fetching URL content..."),
    ProgressPhrase(phase="reading_pages", status="Reading page text..."),
    ProgressPhrase(phase="extracting_context", status="Extracting useful context..."),
    ProgressPhrase(phase="preparing_context", status="Preparing URL context..."),
)

# Many CDNs / origin servers block or rate-limit aiohttp's default
# ``Python/aiohttp`` User-Agent. The legacy ``get_url_context`` set a
# Mozilla-compatible UA on its httpx client; preserve that intent here so
# the SSRF-safe collapse doesn't quietly degrade fetch success rates.
_DEFAULT_HEADERS: dict[str, str] = {
    "User-Agent": "Mozilla/5.0 (compatible; Agent/1.0)",
}


def _make_safe_session(*, limit: int | None = None) -> aiohttp.ClientSession:
    """ClientSession with a connector that refuses non-public IPs at resolve time.

    Pair with ``fetch_text_with_safe_redirects`` so URL- and DNS-level
    SSRF checks both run on every request — the URL check guards the
    literal target, the resolver guards what the kernel actually
    connects to. ``limit`` caps the connection pool when set.
    """
    connector_kwargs: dict[str, Any] = {"resolver": PublicNetworkResolver()}
    if limit is not None:
        connector_kwargs["limit"] = limit
    return aiohttp.ClientSession(connector=aiohttp.TCPConnector(**connector_kwargs))


def _validate_urls(urls: list[str]) -> list[str]:
    if not isinstance(urls, list) or not urls:
        raise ToolError(
            message="The 'urls' parameter cannot be empty.",
            tool_name="get_url_context",
        )
    if len(urls) > MAX_URLS:
        raise ToolError(
            message=f"The 'urls' parameter cannot contain more than {MAX_URLS} entries.",
            tool_name="get_url_context",
        )

    seen: set[str] = set()
    validated: list[str] = []
    for index, url in enumerate(urls):
        if not isinstance(url, str) or not url:
            raise ToolError(
                message=f"The 'urls[{index}]' entry must be a non-empty URL string.",
                tool_name="get_url_context",
            )
        if url != url.strip():
            raise ToolError(
                message=f"The 'urls[{index}]' entry cannot contain surrounding whitespace.",
                tool_name="get_url_context",
            )
        if not url.startswith(("http://", "https://")):
            raise ToolError(
                message=f"The 'urls[{index}]' entry must start with http:// or https://.",
                tool_name="get_url_context",
            )
        if url in seen:
            raise ToolError(
                message=f"The 'urls[{index}]' entry duplicates a previous URL.",
                tool_name="get_url_context",
            )
        seen.add(url)
        validated.append(url)
    return validated


def _truncate_extracted_text(extracted: str, *, max_chars: int) -> str:
    if len(extracted) <= max_chars:
        return extracted
    return f"{extracted[:max_chars]}{TRUNCATION_MARKER_TEMPLATE.format(max_chars=max_chars)}"


async def _fetch_url_text_internal(
    url: str,
    *,
    max_chars: int,
    session: aiohttp.ClientSession | None = None,
) -> tuple[str, str | None]:
    """SSRF-safe fetch + Trafilatura extract.

    Returns ``(text, None)`` on success or ``("", reason)`` on any
    failure mode — including malformed HTML that crashes Trafilatura.
    Callers either drop the reason for graceful degradation
    (``fetch_url_text``) or surface it as a descriptive error string in
    the tool response (``get_url_context``).

    ``session`` is optional — a parent caller fetching N URLs in
    parallel passes a shared session so the connection pool, DNS cache,
    and TLS handshake state amortise across the batch instead of paying
    the setup cost N times. ``fetch_url_text`` (single URL) opens its
    own throwaway session.
    """
    if not url:
        return "", "blank url"

    owns_session = session is None
    if owns_session:
        session = _make_safe_session()
    assert session is not None  # narrow for type-checkers
    try:
        try:
            response = await fetch_text_with_safe_redirects(
                session, url, timeout=DEFAULT_TIMEOUT, headers=_DEFAULT_HEADERS
            )
        except UnsafeUrlError as exc:
            return "", f"URL refused: {exc}"
        except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
            return "", f"fetch failed ({type(exc).__name__})"

        if response.status != 200:
            return "", f"HTTP {response.status}"
        if not response.text:
            return "", "empty body"

        try:
            extracted = await asyncio.to_thread(
                trafilatura.extract, response.text, include_tables=True, include_links=True
            )
        except (ValueError, TypeError, RuntimeError) as exc:
            # Mirrors the old ``_fetch_and_parse`` error boundary —
            # malformed HTML can crash Trafilatura's parser internals,
            # and a graceful "" beats taking down the autofill pipeline.
            return "", f"extract failed ({type(exc).__name__})"
        if not extracted:
            return "", "no extractable content"
        return _truncate_extracted_text(extracted, max_chars=max_chars), None
    finally:
        if owns_session:
            await session.close()


async def fetch_url_text(
    url: str,
    *,
    max_chars: int = MAX_CONTENT_LENGTH,
    session: aiohttp.ClientSession | None = None,
) -> str:
    """SSRF-safe fetch + extract for non-tool callers.

    Returns ``""`` on any failure — callers treat web grounding as
    best-effort and shouldn't crash on a bad URL. The failure reason is
    logged at warning level for debuggability. ``session`` is optional;
    pass a shared one when fanning out concurrent fetches to amortise
    connection setup.
    """
    text, reason = await _fetch_url_text_internal(url, max_chars=max_chars, session=session)
    if reason:
        logger.warning(
            f"fetch_url_text skipped {url}: {reason}",
            event="url_context.fetch_url_text.skipped",
            data={"url": url, "reason": reason},
        )
    return text


@tool(
    agent=["MainAgent", "ResearchAgent", "ModelCouncilAgent"],
    label="Get URL Context",
    description=GET_URL_CONTEXT_DESCRIPTION,
    tags=["web", "search", "url"],
    group="Web & Search",
    icon="globe_alt",
    progress_updates=_URL_CONTEXT_PROGRESS_UPDATES,
    evictable=True,
)
async def get_url_context(urls: list[str]) -> dict[str, str]:
    """
    Fetches up to 10 URLs; returns up to 15,000 chars of extracted text per URL plus a truncation marker when cut.
    JS-rendered or paywalled pages often yield no extractable content — don't retry those.
    This tool is useful for gathering context from online articles, documentation, or other web resources.

    Args:
        urls: One to 10 full URLs to retrieve text from. Must not be empty.
    """
    validated_urls = _validate_urls(urls)

    async with _make_safe_session(limit=MAX_CONCURRENT_FETCHES) as session:

        async def fetch_one(url: str) -> tuple[str, str]:
            text, reason = await _fetch_url_text_internal(url, max_chars=MAX_CONTENT_LENGTH, session=session)
            # Surface the failure reason in the dict value so the LLM can
            # decide whether to retry / pick a different source. ``""`` would
            # collapse "no content" and "URL refused" to the same signal.
            return url, text if text else f"Error: {reason}"

        results = await asyncio.gather(*(fetch_one(url) for url in validated_urls))

    return dict(results)
