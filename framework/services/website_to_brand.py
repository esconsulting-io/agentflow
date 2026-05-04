"""Scrape a tenant's website and ask the LLM to extract a brand profile.

Used by:

- The background autofill that fires the first time
  ``tenant_config.website_url`` transitions from NULL → set, so the brand
  skill body comes pre-populated for the tenant.
- The synchronous ``POST /brand-profile/regenerate`` endpoint that re-runs
  the same pipeline on demand (e.g. after the user updates their website).

The fetch path reuses ``framework.knowledge.sources.url_safety`` for SSRF
guards (loopback / link-local / private IPs are blocked), redirect bounds,
and response-size cap. Asset extraction (``favicon_url`` / ``logo_url`` /
``icon_url``) is best-effort HTML parsing with BeautifulSoup. Profile
extraction (company name, overview, colors) is a single structured-output
LLM call against the page's main text and any inline CSS that surfaces
brand colors. Fonts and other visual fields are out of scope — accurately
detecting them needs a headless browser to read computed styles.
"""

from __future__ import annotations

import json
import re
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
# of page text + extracted color hexes is more than enough to identify the
# company and its palette.
_LLM_TEXT_CAP = 20_000

# Cap on extracted color hexes fed to the LLM. The page may carry hundreds
# of inline-style hexes (CSS resets, third-party widgets); 80 is enough to
# represent the brand palette without saturating the prompt.
_COLOR_HEX_CAP = 80

# Single-page fetch timeout. Tenant brand sites are typically static; longer
# than this and the regenerate / background-autofill UX feels broken.
_FETCH_TIMEOUT_SECONDS = 12.0

# Hex regex — accepts ``#RGB`` and ``#RRGGBB``. Normalised to ``#RRGGBB``
# when surfaced.
_HEX_RE = re.compile(r"#([0-9A-Fa-f]{3}|[0-9A-Fa-f]{6})\b")

# Strict 7-char ``#RRGGBB`` matching the wire-format we accept on
# ColorTokenSuggestion.hex. Used to drop malformed LLM responses post-call.
_STRICT_HEX_RE = re.compile(r"^#[0-9A-Fa-f]{6}$")


class ColorTokenSuggestion(BaseModel):
    """Suggested brand color (name + hex) inferred from the site."""

    name: str = Field(min_length=1, max_length=60)
    hex: str = Field(pattern=r"^#[0-9A-Fa-f]{6}$")


class BrandSuggestion(BaseModel):
    """Subset of brand_profile fields the LLM extracts from a website.

    Field names mirror ``framework.services.brand_profile_service._PROFILE_FIELDS``
    so the suggestion can be passed straight into ``update_brand_profile``.
    """

    company_name: str | None = Field(default=None, max_length=255)
    overview: str | None = Field(default=None, max_length=8000)
    primary_colors: list[ColorTokenSuggestion] = Field(default_factory=list, max_length=8)
    accent_colors: list[ColorTokenSuggestion] = Field(default_factory=list, max_length=8)


class BrandAssetSuggestion(BaseModel):
    """Asset URLs scraped from the page's ``<head>`` and obvious fallbacks."""

    favicon_url: str | None = None
    logo_url: str | None = None
    icon_url: str | None = None


class WebsiteSuggestion(BaseModel):
    profile: BrandSuggestion
    assets: BrandAssetSuggestion
    source_url: str


# NOTE: ``pattern`` is intentionally absent on ``hex``. OpenAI's strict
# structured-output mode rejects the JSON-Schema ``pattern`` keyword, so
# leaving it here would 400 the request and break both the regenerate
# endpoint and background autofill. Hex format is still enforced after
# the call by the Pydantic validator on ``ColorTokenSuggestion.hex``;
# malformed colors are dropped from the suggestion in the post-pass
# instead of preventing the entire response.
_COLOR_TOKEN_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "name": {"type": "string", "maxLength": 60},
        "hex": {"type": "string"},
    },
    "required": ["name", "hex"],
    "additionalProperties": False,
}

_BRAND_SUGGESTION_SCHEMA: dict[str, Any] = {
    "company_name": {"type": ["string", "null"], "maxLength": 255},
    "overview": {"type": ["string", "null"], "maxLength": 8000},
    "primary_colors": {"type": "array", "items": _COLOR_TOKEN_SCHEMA, "maxItems": 8},
    "accent_colors": {"type": "array", "items": _COLOR_TOKEN_SCHEMA, "maxItems": 8},
}

_BRAND_SUGGESTION_REQUIRED = list(_BRAND_SUGGESTION_SCHEMA.keys())

_SYSTEM_PROMPT = """You extract structured brand information from a company's
public website. You receive the page text plus a sample of color hex codes
that appear in the site's inline CSS. Use them to populate ONLY the fields
you can infer with confidence — never invent.

- company_name: the company's name as displayed on the site.
- overview: 2-3 paragraphs (~150-300 words) describing what the company
  does, who they serve, what makes them distinctive, and the value they
  deliver. Write it as a third-person profile suitable for use as agent
  context — comprehensive enough that a downstream agent can answer
  basic "what does this company do" questions without re-fetching the
  site. Do NOT include marketing fluff or rhetorical questions.
- primary_colors: 1-3 dominant brand colors that anchor the visual
  identity, drawn from the supplied hex sample. Each entry MUST include a
  short human-readable name (e.g. "Brand Blue") and a 6-digit hex
  starting with ``#``. Only include colors you're confident represent
  the brand — skip if the sample is dominated by greys / generic
  bootstrap defaults.
- accent_colors: 1-5 supporting colors used for highlights, callouts,
  and chart series. Same name + hex shape. Skip if not clear.

Return null / empty array for any field you can't determine.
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
    color_hexes = _extract_color_hexes(html)
    profile = await _extract_profile_with_llm(text, color_hexes)

    suggestion = WebsiteSuggestion(profile=profile, assets=assets, source_url=final_url)
    logger.info(
        f"Brand suggestion built for {final_url}",
        event="website_to_brand.suggested",
        data={
            "url": final_url,
            "has_company_name": profile.company_name is not None,
            "has_overview": profile.overview is not None,
            "primary_color_count": len(profile.primary_colors),
            "accent_color_count": len(profile.accent_colors),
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


def _extract_color_hexes(html: str) -> list[str]:
    """Pull every distinct ``#RRGGBB`` / ``#RGB`` from the raw HTML.

    Inline ``style="..."`` and ``<style>`` blocks both surface here. Returns
    a deduplicated list of normalised 6-digit hexes preserving first-seen
    order so the LLM can use frequency / position cues.
    """
    seen: dict[str, None] = {}
    for match in _HEX_RE.findall(html):
        normalised = f"#{match[0] * 2}{match[1] * 2}{match[2] * 2}".lower() if len(match) == 3 else f"#{match}".lower()
        if normalised not in seen:
            seen[normalised] = None
        if len(seen) >= _COLOR_HEX_CAP:
            break
    return list(seen.keys())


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


async def _extract_profile_with_llm(text: str, color_hexes: list[str]) -> BrandSuggestion:
    """Single structured-output LLM call to fill BrandSuggestion fields."""
    if not text.strip() and not color_hexes:
        return BrandSuggestion()

    from config.settings import DEFAULT_TITLE_LLM_MODEL

    user_content = text or "(page text unavailable)"
    if color_hexes:
        user_content += "\n\nCSS color hex sample (first-seen order):\n" + ", ".join(color_hexes)

    llm = LiteLLMService(default_model=DEFAULT_TITLE_LLM_MODEL)
    response = await llm.create_chat_completion(
        messages=[
            {"role": "system", "content": _SYSTEM_PROMPT},
            {"role": "user", "content": user_content},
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
        payload = json.loads(raw)
    except ValueError as exc:
        logger.warning(
            "LLM returned non-JSON BrandSuggestion; returning empty suggestion",
            event="website_to_brand.parse_failed",
            data={"error": str(exc)},
        )
        return BrandSuggestion()

    # Drop color entries whose hex doesn't satisfy the Pydantic
    # ``hex: str = Field(pattern=r"^#[0-9A-Fa-f]{6}$")`` constraint before
    # validation. The LLM schema can't enforce ``pattern`` (OpenAI strict
    # mode rejects it — bugbot Medium), so we filter post-hoc here. Keeps
    # the well-formed colors instead of failing the whole suggestion when
    # one row is malformed.
    if isinstance(payload, dict):
        for key in ("primary_colors", "accent_colors"):
            colors = payload.get(key)
            if isinstance(colors, list):
                payload[key] = [
                    c
                    for c in colors
                    if isinstance(c, dict) and isinstance(c.get("hex"), str) and _STRICT_HEX_RE.match(c["hex"])
                ]

    try:
        return BrandSuggestion.model_validate(payload)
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
    "ColorTokenSuggestion",
    "UnsafeUrlError",
    "WebsiteSuggestion",
    "suggest_brand_profile_from_url",
]
