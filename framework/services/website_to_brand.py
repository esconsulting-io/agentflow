"""Scrape a tenant's website and ask the LLM to extract a brand profile.

Used by:

- The manual ``POST /brand-profile/auto-fill {url}`` endpoint that returns
  suggestions without saving (so the UI can show a diff before applying).
- The background autofill that fires the first time
  ``tenant_config.website_url`` transitions from NULL → set, so the brand
  skill body comes pre-populated for the tenant.

The fetch path reuses ``framework.knowledge.sources.url_safety`` for SSRF
guards (loopback / link-local / private IPs are blocked), redirect bounds,
and response-size cap. Asset extraction (``favicon_url`` / ``logo_url`` /
``icon_url``) is best-effort HTML parsing with BeautifulSoup. Profile
extraction (company name, tagline, mission, etc.) is a single structured-
output LLM call against the page's main text content.

Visual fields like exact brand colors and fonts are NOT extracted in v1
because that requires a headless browser to read computed styles. The user
fills those in manually via the Brand profile form.
"""

from __future__ import annotations

from typing import Any
from urllib.parse import urljoin, urlparse

import aiohttp
from bs4 import BeautifulSoup
from pydantic import BaseModel, Field
import trafilatura

from framework.knowledge.sources.url_safety import (
    URL_MAX_REDIRECTS,
    URL_MAX_RESPONSE_BYTES,
    UnsafeUrlError,
    assert_url_fetch_allowed,
    fetch_text_with_safe_redirects,
)
from framework.llm.litellm_service import LiteLLMService, get_tenant_id
from framework.llm.response_formats import strict_json_schema
from framework.logging.enhanced_logger import get_logger

logger = get_logger()

# Cap the LLM input — no need to feed a 200KB blog index when 20K characters
# of page text is more than enough to identify company, tagline, mission, etc.
_LLM_TEXT_CAP = 20_000

# Single-page fetch timeout. Tenant brand sites are typically static; longer
# than this and the auto-fill UX feels broken.
_FETCH_TIMEOUT_SECONDS = 12.0


class BrandSuggestion(BaseModel):
    """Subset of brand_profile fields the LLM can reasonably extract from a website.

    Field names mirror ``framework.services.brand_profile_service._PROFILE_FIELDS``
    so the suggestion can be passed directly to ``update_brand_profile`` without
    a translation layer. Visual fields (colors, fonts) are intentionally out of
    scope — they live on ``BrandProfile`` but the user supplies them manually.
    """

    company_name: str | None = Field(default=None, max_length=255)
    tagline: str | None = Field(default=None, max_length=500)
    mission: str | None = Field(default=None, max_length=2000)
    industry: str | None = Field(default=None, max_length=120)
    voice_descriptors: list[str] = Field(default_factory=list, max_length=12)
    boilerplate: str | None = Field(default=None, max_length=4000)
    critical_donts: list[str] = Field(default_factory=list, max_length=12)


class BrandAssetSuggestion(BaseModel):
    """Asset URLs scraped from the page's ``<head>`` and obvious fallbacks."""

    favicon_url: str | None = None
    logo_url: str | None = None
    icon_url: str | None = None


class WebsiteSuggestion(BaseModel):
    profile: BrandSuggestion
    assets: BrandAssetSuggestion
    source_url: str


_BRAND_SUGGESTION_SCHEMA: dict[str, Any] = {
    "company_name": {"type": ["string", "null"], "maxLength": 255},
    "tagline": {"type": ["string", "null"], "maxLength": 500},
    "mission": {"type": ["string", "null"], "maxLength": 2000},
    "industry": {"type": ["string", "null"], "maxLength": 120},
    "voice_descriptors": {
        "type": "array",
        "items": {"type": "string"},
        "maxItems": 12,
    },
    "boilerplate": {"type": ["string", "null"], "maxLength": 4000},
    "critical_donts": {"type": "array", "items": {"type": "string"}, "maxItems": 12},
}

_BRAND_SUGGESTION_REQUIRED = list(_BRAND_SUGGESTION_SCHEMA.keys())

_SYSTEM_PROMPT = """You extract structured brand information from a company's
public website. Read the supplied page text and return ONLY the fields you can
infer with confidence from what you read. Use null for fields you can't
determine — never invent a value.

- company_name: the company's name as displayed on the site.
- tagline: the short marketing tagline or one-liner shown on the homepage hero.
- mission: a 1-3 sentence summary of what the company does and who they serve.
- industry: the industry/category the company operates in (e.g. "B2B SaaS",
  "Healthcare", "Financial services").
- voice_descriptors: 3-6 single-word descriptors of the brand's writing voice
  inferred from the copy (e.g. "confident", "playful", "concise"). Lowercase.
- boilerplate: a 1-2 sentence "About the company" paragraph suitable for a
  press release or report footer.
- critical_donts: 3-6 short don'ts the brand seems to avoid (e.g. "Don't use
  jargon", "Never use intensifiers like 'very'").
"""


async def suggest_brand_profile_from_url(url: str) -> WebsiteSuggestion:
    """Fetch ``url``, extract assets + main text, and return a brand suggestion.

    Raises :class:`UnsafeUrlError` for disallowed targets (loopback, private
    networks, oversize responses, redirect loops). Other fetch errors raise
    ``aiohttp.ClientError`` and the caller should treat them as 502/504.
    """
    safe_url = await assert_url_fetch_allowed(url)
    timeout = aiohttp.ClientTimeout(total=_FETCH_TIMEOUT_SECONDS)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        result = await fetch_text_with_safe_redirects(
            session,
            safe_url,
            max_redirects=URL_MAX_REDIRECTS,
            max_response_bytes=URL_MAX_RESPONSE_BYTES,
        )

    final_url = result.url
    html = result.text
    assets = _extract_assets(html, final_url)
    text = _extract_main_text(html)
    profile = await _extract_profile_with_llm(text)

    suggestion = WebsiteSuggestion(profile=profile, assets=assets, source_url=final_url)
    logger.info(
        f"Brand suggestion built for {final_url}",
        event="website_to_brand.suggested",
        data={
            "url": final_url,
            "has_company_name": profile.company_name is not None,
            "has_logo": assets.logo_url is not None,
            "has_favicon": assets.favicon_url is not None,
        },
    )
    return suggestion


def _extract_main_text(html: str) -> str:
    """Reduce ``html`` to the LLM-relevant readable content.

    Trafilatura is the primary path (drops nav, footer, scripts, etc.); on
    a page where it returns nothing we fall back to BeautifulSoup
    ``get_text``.
    """
    extracted = trafilatura.extract(html, include_comments=False, include_tables=False)
    if not extracted:
        soup = BeautifulSoup(html, "html.parser")
        extracted = soup.get_text(separator=" ", strip=True)
    return (extracted or "")[:_LLM_TEXT_CAP]


def _extract_assets(html: str, base_url: str) -> BrandAssetSuggestion:
    """Best-effort scrape of favicon / logo / icon URLs from ``<head>``."""
    soup = BeautifulSoup(html, "html.parser")

    favicon_url = _resolve_link_href(
        soup,
        base_url,
        rel_values={"icon", "shortcut icon"},
    ) or _default_favicon_url(base_url)

    icon_url = _resolve_link_href(
        soup,
        base_url,
        rel_values={"apple-touch-icon", "apple-touch-icon-precomposed"},
    )

    logo_url = _resolve_logo_url(soup, base_url)

    return BrandAssetSuggestion(
        favicon_url=favicon_url,
        logo_url=logo_url,
        icon_url=icon_url,
    )


def _resolve_link_href(
    soup: BeautifulSoup,
    base_url: str,
    *,
    rel_values: set[str],
) -> str | None:
    for link in soup.find_all("link"):
        rel = link.get("rel") or []
        if isinstance(rel, str):
            rel = [rel]
        if any(r.lower() in rel_values for r in rel):
            href = link.get("href")
            if href:
                return _absolute_url(base_url, str(href))
    return None


def _resolve_logo_url(soup: BeautifulSoup, base_url: str) -> str | None:
    """Heuristic logo discovery — schema.org, og:logo, og:image, alt='logo'."""
    schema_link = soup.find("link", attrs={"rel": "schema.org", "itemprop": "logo"})
    if schema_link:
        href = schema_link.get("href")
        if href:
            return _absolute_url(base_url, str(href))

    og_logo = soup.find("meta", attrs={"property": "og:logo"})
    if og_logo and og_logo.get("content"):
        return _absolute_url(base_url, str(og_logo["content"]))

    for img in soup.find_all("img"):
        alt = str(img.get("alt") or "").lower()
        cls_attr = img.get("class") or []
        cls = " ".join(str(c) for c in cls_attr).lower()
        if "logo" in alt or "logo" in cls:
            src = img.get("src")
            if src:
                return _absolute_url(base_url, str(src))

    og_image = soup.find("meta", attrs={"property": "og:image"})
    if og_image and og_image.get("content"):
        return _absolute_url(base_url, str(og_image["content"]))

    return None


def _absolute_url(base_url: str, href: str) -> str:
    href = href.strip()
    if not href:
        return ""
    return urljoin(base_url, href)


def _default_favicon_url(base_url: str) -> str:
    """Fall back to ``<origin>/favicon.ico`` when no ``<link rel="icon">``."""
    parsed = urlparse(base_url)
    if not parsed.scheme or not parsed.netloc:
        return ""
    return f"{parsed.scheme}://{parsed.netloc}/favicon.ico"


async def _extract_profile_with_llm(text: str) -> BrandSuggestion:
    """Single structured-output LLM call to fill BrandSuggestion fields."""
    if not text.strip():
        return BrandSuggestion()

    from config.settings import DEFAULT_TITLE_LLM_MODEL

    llm = LiteLLMService(default_model=DEFAULT_TITLE_LLM_MODEL)
    response = await llm.create_chat_completion(
        messages=[
            {"role": "system", "content": _SYSTEM_PROMPT},
            {"role": "user", "content": text},
        ],
        model=DEFAULT_TITLE_LLM_MODEL,
        temperature=0.3,
        stream=False,
        response_format=strict_json_schema(
            "BrandSuggestion",
            _BRAND_SUGGESTION_SCHEMA,
            _BRAND_SUGGESTION_REQUIRED,
        ),
        tenant_id=get_tenant_id(),
        model_use_case="brand_autofill",
    )

    raw = _extract_response_text(response)
    if not raw:
        return BrandSuggestion()

    try:
        return BrandSuggestion.model_validate_json(raw)
    except ValueError as exc:
        logger.warning(
            "LLM returned malformed BrandSuggestion JSON; returning empty suggestion",
            event="website_to_brand.parse_failed",
            data={"error": str(exc)},
        )
        return BrandSuggestion()


def _extract_response_text(response: Any) -> str:
    """Pull the assistant message content out of a LiteLLM response object."""
    choices = getattr(response, "choices", None)
    if not choices:
        return ""
    message = getattr(choices[0], "message", None)
    if message is None:
        return ""
    content = getattr(message, "content", None)
    return content or ""


__all__ = [
    "BrandAssetSuggestion",
    "BrandSuggestion",
    "UnsafeUrlError",
    "WebsiteSuggestion",
    "suggest_brand_profile_from_url",
]
