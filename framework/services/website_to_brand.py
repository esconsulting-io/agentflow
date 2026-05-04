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
extraction (company name, overview, role-classified colors, color blends,
color usage rules, typography roles, presentation hierarchy) is a single
structured-output LLM call against the page's main text and the inline /
linked-stylesheet CSS hexes that surface brand colors.
"""

from __future__ import annotations

import asyncio
from itertools import chain
import json
import re
from typing import Any, Literal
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

# ``rgb(...)`` / ``rgba(...)`` matcher. Modern sites overwhelmingly write
# colors as ``rgb(81 251 165)`` / ``rgba(81, 251, 165, 0.4)`` instead of
# hex; without parsing these we'd see a near-empty palette on most real
# pages. Captures the three RGB integers; alpha (if present) is dropped
# since the brand-color contract is opaque hex.
_RGB_RE = re.compile(
    r"rgba?\(\s*([0-9]{1,3})\s*[,\s]\s*([0-9]{1,3})\s*[,\s]\s*([0-9]{1,3})"
    r"(?:\s*[,/]\s*[0-9.]+)?\s*\)"
)

# Strict 7-char ``#RRGGBB`` matching the wire-format Pydantic enforces on
# every ``hex`` field. Used to drop malformed LLM responses post-call.
_STRICT_HEX_RE = re.compile(r"^#[0-9A-Fa-f]{6}$")

# Cap on linked stylesheets fetched per page. Most sites bundle into 1-3
# CSS files; allow a few more for sites that ship per-route splits.
_STYLESHEET_FETCH_CAP = 5

# Per-stylesheet response cap. CSS files can be large (Tailwind output is
# routinely >300KB) but we only want to scan for color literals; the LLM
# pipeline doesn't need the full payload.
_STYLESHEET_MAX_BYTES = 1_500_000


_COLOR_ROLES: tuple[str, ...] = ("key", "base", "accent")
_TYPOGRAPHY_ROLES: tuple[str, ...] = ("primary", "label")
_HIERARCHY_LEVELS: tuple[str, ...] = ("h1", "h2", "h3", "body", "caption")
_TYPOGRAPHY_CASINGS: tuple[str, ...] = ("normal", "uppercase", "lowercase", "title")
_HIERARCHY_CASINGS: tuple[str, ...] = ("normal", "uppercase", "lowercase")


class ColorRoleSuggestion(BaseModel):
    """Role-classified brand color (key / base / accent)."""

    role: Literal["key", "base", "accent"]
    name: str = Field(min_length=1, max_length=60)
    hex: str = Field(pattern=r"^#[0-9A-Fa-f]{6}$")
    description: str | None = Field(default=None, max_length=500)


class ColorBlendStopSuggestion(BaseModel):
    name: str = Field(min_length=1, max_length=60)
    hex: str = Field(pattern=r"^#[0-9A-Fa-f]{6}$")


class ColorBlendSuggestion(BaseModel):
    name: str = Field(min_length=1, max_length=60)
    stops: list[ColorBlendStopSuggestion] = Field(min_length=2, max_length=6)


class TypographyStyleSuggestion(BaseModel):
    role: Literal["primary", "label"]
    family: str = Field(min_length=1, max_length=120)
    weights: list[str] = Field(min_length=1, max_length=12)
    casing: Literal["normal", "uppercase", "lowercase", "title"] | None = None


class HierarchyLevelSuggestion(BaseModel):
    level: Literal["h1", "h2", "h3", "body", "caption"]
    family: str = Field(min_length=1, max_length=120)
    weight: str = Field(min_length=1, max_length=20)
    size_px: int | None = Field(default=None, ge=1, le=400)
    casing: Literal["normal", "uppercase", "lowercase"] | None = None


class BrandSuggestion(BaseModel):
    """Subset of brand_profile fields the LLM extracts from a website.

    Field names mirror ``framework.services.brand_profile_service._PROFILE_FIELDS``
    so the suggestion can be passed straight into ``update_brand_profile``.
    """

    company_name: str | None = Field(default=None, max_length=255)
    overview: str | None = Field(default=None, max_length=8000)
    colors: list[ColorRoleSuggestion] = Field(default_factory=list, max_length=16)
    color_blends: list[ColorBlendSuggestion] = Field(default_factory=list, max_length=4)
    color_usage_rules: list[str] = Field(default_factory=list, max_length=8)
    typography: list[TypographyStyleSuggestion] = Field(default_factory=list, max_length=4)
    hierarchy: list[HierarchyLevelSuggestion] = Field(default_factory=list, max_length=8)


class BrandAssetSuggestion(BaseModel):
    """Asset URLs scraped from the page's ``<head>`` and obvious fallbacks."""

    favicon_url: str | None = None
    logo_url: str | None = None
    icon_url: str | None = None


class WebsiteSuggestion(BaseModel):
    profile: BrandSuggestion
    assets: BrandAssetSuggestion
    source_url: str


# NOTE: ``pattern`` / ``format`` / ``default`` are intentionally absent across
# every schema below. OpenAI's strict structured-output mode rejects all three
# keywords; embedding any of them 400s the request and breaks both the
# regenerate endpoint and the background autofill. Hex format and other
# string-shape constraints are enforced after the call by the Pydantic
# validators above; malformed entries are dropped from the suggestion in the
# post-pass instead of failing the whole response.
#
# Strict mode also requires every key declared in ``properties`` to appear in
# ``required`` and ``additionalProperties: false`` on every object. Optional
# fields are expressed as nullable union types (``["string", "null"]``).
_COLOR_ROLE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "role": {"type": "string", "enum": list(_COLOR_ROLES)},
        "name": {"type": "string", "maxLength": 60},
        "hex": {"type": "string"},
        "description": {"type": ["string", "null"], "maxLength": 500},
    },
    "required": ["role", "name", "hex", "description"],
    "additionalProperties": False,
}

_COLOR_BLEND_STOP_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "name": {"type": "string", "maxLength": 60},
        "hex": {"type": "string"},
    },
    "required": ["name", "hex"],
    "additionalProperties": False,
}

_COLOR_BLEND_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "name": {"type": "string", "maxLength": 60},
        "stops": {
            "type": "array",
            "items": _COLOR_BLEND_STOP_SCHEMA,
            "minItems": 2,
            "maxItems": 6,
        },
    },
    "required": ["name", "stops"],
    "additionalProperties": False,
}

_TYPOGRAPHY_STYLE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "role": {"type": "string", "enum": list(_TYPOGRAPHY_ROLES)},
        "family": {"type": "string", "maxLength": 120},
        "weights": {
            "type": "array",
            "items": {"type": "string", "maxLength": 20},
            "minItems": 1,
            "maxItems": 12,
        },
        # Casing is optional. ``null`` is allowed by the union type; the
        # ``enum`` only lists the string values the LLM may emit when it
        # decides to set one. The post-pass filter drops malformed entries.
        "casing": {
            "type": ["string", "null"],
            "enum": [*_TYPOGRAPHY_CASINGS, None],
        },
    },
    "required": ["role", "family", "weights", "casing"],
    "additionalProperties": False,
}

_HIERARCHY_LEVEL_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "level": {"type": "string", "enum": list(_HIERARCHY_LEVELS)},
        "family": {"type": "string", "maxLength": 120},
        "weight": {"type": "string", "maxLength": 20},
        "size_px": {"type": ["integer", "null"], "minimum": 1, "maximum": 400},
        "casing": {
            "type": ["string", "null"],
            "enum": [*_HIERARCHY_CASINGS, None],
        },
    },
    "required": ["level", "family", "weight", "size_px", "casing"],
    "additionalProperties": False,
}

_BRAND_SUGGESTION_SCHEMA: dict[str, Any] = {
    "company_name": {"type": ["string", "null"], "maxLength": 255},
    "overview": {"type": ["string", "null"], "maxLength": 8000},
    "colors": {
        "type": "array",
        "items": _COLOR_ROLE_SCHEMA,
        "maxItems": 16,
    },
    "color_blends": {
        "type": "array",
        "items": _COLOR_BLEND_SCHEMA,
        "maxItems": 4,
    },
    "color_usage_rules": {
        "type": "array",
        "items": {"type": "string", "maxLength": 240},
        "maxItems": 8,
    },
    "typography": {
        "type": "array",
        "items": _TYPOGRAPHY_STYLE_SCHEMA,
        "maxItems": 4,
    },
    "hierarchy": {
        "type": "array",
        "items": _HIERARCHY_LEVEL_SCHEMA,
        "maxItems": 8,
    },
}

_BRAND_SUGGESTION_REQUIRED = list(_BRAND_SUGGESTION_SCHEMA.keys())

_SYSTEM_PROMPT = """You extract a structured brand style guide from a company's
public website. You receive the page text plus a sample of color hex codes
collected from the site's inline CSS and linked stylesheets. Populate ONLY
the fields you can infer with confidence from the supplied content — never
invent colors, fonts, or sizes that aren't supported by the input.

- company_name: the company's name as displayed on the site.
- overview: 2-3 paragraphs (~150-300 words) describing what the company
  does, who they serve, what makes them distinctive, and the value they
  deliver. Third-person profile suitable for use as agent context — no
  marketing fluff, no rhetorical questions.
- colors: 3-8 brand colors drawn from the supplied hex sample (which
  now includes hexes parsed from inline styles AND linked stylesheets'
  ``rgb(...)`` / ``rgba(...)`` declarations — modern sites overwhelmingly
  use those, so don't assume the sample is hex-only). Each entry tagged
  with a role:
    * "key" — the single dominant brand color (1 entry).
    * "base" — neutrals used for backgrounds and body text (typically
      black, dark grey, white). 1-3 entries.
    * "accent" — supporting colors for callouts, illustrations, and chart
      series. 1-5 entries.
  Each entry needs a short human-readable name ("Brand Green", "Off-White")
  and a 6-digit hex starting with "#". Use ``description`` for an optional
  one-sentence usage note ("Use sparingly for callouts") or null when the
  name is enough. Lean toward returning at least one ``key`` color when
  the sample contains any clearly non-neutral hue — the user can refine
  the selection. Only return an empty array when the sample is genuinely
  dominated by greys / generic defaults with no brand signal.
- color_blends: 0-2 named gradients the brand uses (e.g. "Brand Gradient",
  "Sunset Fade"). Each blend has 2+ ordered stops (start → end), each stop
  giving the stop's hex and a short name. Empty array when the site shows
  no gradient treatments.
- color_usage_rules: 2-4 short proportion / surface guidance bullets, e.g.
  "Use brand key as the dominant accent (60%).", "Reserve accents for
  callouts and chart series — never as page backgrounds.". Plain text,
  one rule per entry, under 200 characters each.
- typography: detect fonts from <link href="https://fonts.googleapis.com/...">
  tags, ``font-family`` declarations, or `<meta name="font-family">` hints.
  Up to 2 entries:
    * role="primary" — body / headline font (e.g. "DM Sans").
    * role="label" — monospace / label / caption font when distinct
      (e.g. "Fragment Mono"). Omit if the site only uses one family.
  ``weights`` is a list of weight strings ("400", "500", "700",
  "300italic"); use whatever weights the page actually loads. ``casing``
  is one of "normal", "uppercase", "lowercase", "title" or null.
- hierarchy: 3-5 entries describing how text scales for h1, h2, h3, body,
  and caption. Each entry pairs a level with a font ``family``, ``weight``
  string, optional ``size_px`` (integer pixels, null when the site uses
  fluid sizing), and optional ``casing``. Use the typography entries as
  the source of fonts; pick reasonable sizes from the CSS if visible
  (h1 ≈ 40-64px, body ≈ 16px, caption ≈ 12-14px) or set size_px to null
  when uncertain.

For every nullable field, return null when you cannot determine it. For
every list, return an empty array when no high-confidence entries exist.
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

    # Real-world pages rarely inline brand colors in HTML — they're
    # bundled into linked stylesheets. Fetch a few of those and merge
    # their colors into the sample so the LLM has actual brand palette
    # signal to pick from.
    if len(color_hexes) < _COLOR_HEX_CAP:
        stylesheet_hexes = await _extract_stylesheet_hexes(
            html=html,
            base_url=final_url,
            existing=set(color_hexes),
            remaining=_COLOR_HEX_CAP - len(color_hexes),
        )
        color_hexes.extend(stylesheet_hexes)

    profile = await _extract_profile_with_llm(text, color_hexes)

    suggestion = WebsiteSuggestion(profile=profile, assets=assets, source_url=final_url)
    logger.info(
        f"Brand suggestion built for {final_url}",
        event="website_to_brand.suggested",
        data={
            "url": final_url,
            "has_company_name": profile.company_name is not None,
            "has_overview": profile.overview is not None,
            "color_count": len(profile.colors),
            "color_blend_count": len(profile.color_blends),
            "color_usage_rule_count": len(profile.color_usage_rules),
            "typography_count": len(profile.typography),
            "hierarchy_count": len(profile.hierarchy),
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
    """Pull every distinct color from the raw HTML / CSS text.

    Picks up both ``#RRGGBB`` / ``#RGB`` literals and ``rgb()`` /
    ``rgba()`` functional notation. Inline ``style="..."`` and ``<style>``
    blocks both surface here. Returns a deduplicated list of normalised
    6-digit hexes preserving first-seen source order so the LLM can use
    position cues. Running each regex to completion separately would put
    every hex before every rgb() regardless of source position — a modern
    ``rgb()`` brand color preceding a stray hex reset would be reordered
    behind the reset, breaking the prompt's "first-seen order" contract.
    """
    seen: dict[str, None] = {}
    matches = sorted(
        chain(_HEX_RE.finditer(html), _RGB_RE.finditer(html)),
        key=lambda m: m.start(),
    )
    for match in matches:
        if match.re is _HEX_RE:
            value = match.group(1)
            if len(value) == 3:
                normalised = f"#{value[0] * 2}{value[1] * 2}{value[2] * 2}".lower()
            else:
                normalised = f"#{value}".lower()
        else:
            try:
                ri, gi, bi = int(match.group(1)), int(match.group(2)), int(match.group(3))
            except ValueError:
                continue
            if not (0 <= ri <= 255 and 0 <= gi <= 255 and 0 <= bi <= 255):
                continue
            normalised = f"#{ri:02x}{gi:02x}{bi:02x}"
        if normalised in seen:
            continue
        seen[normalised] = None
        if len(seen) >= _COLOR_HEX_CAP:
            break
    return list(seen.keys())


async def _extract_stylesheet_hexes(
    *,
    html: str,
    base_url: str,
    existing: set[str],
    remaining: int,
) -> list[str]:
    """Fetch linked stylesheets and pull color literals out of them.

    Caps both the number of stylesheets fetched and the bytes consumed
    per stylesheet so a CSS-heavy site can't blow the LLM context window
    or stretch the autofill latency budget. Stylesheets are fetched
    through the SSRF-safe path; failures (404, redirect-loop, transport)
    log + skip rather than aborting the brand-suggestion build.
    """
    if remaining <= 0:
        return []

    soup = BeautifulSoup(html, "html.parser")
    stylesheet_urls: list[str] = []
    for link in soup.find_all("link"):
        rel = link.get("rel") or []
        if isinstance(rel, str):
            rel = [rel]
        if not any(value.lower() == "stylesheet" for value in rel):
            continue
        href = link.get("href")
        if not isinstance(href, str) or not href.strip():
            continue
        absolute = urljoin(base_url, href.strip())
        if absolute not in stylesheet_urls:
            stylesheet_urls.append(absolute)
        if len(stylesheet_urls) >= _STYLESHEET_FETCH_CAP:
            break

    if not stylesheet_urls:
        return []

    # Concurrent fetch via ``asyncio.gather``: sequential per-url awaits
    # multiplied the worst-case latency by ``_STYLESHEET_FETCH_CAP``
    # (5 × 12s = 60s when CDNs hang to the timeout), blowing the
    # autofill UX budget. Concurrent fetches keep the wall-clock cost
    # close to the single-request timeout regardless of how many
    # stylesheets the page links. Per-fetch ``asyncio.TimeoutError`` and
    # ``UnsafeUrlError`` / ``aiohttp.ClientError`` are caught locally so
    # one slow / blocked stylesheet doesn't strand the rest.
    timeout = aiohttp.ClientTimeout(total=_FETCH_TIMEOUT_SECONDS)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        results = await asyncio.gather(
            *(_fetch_stylesheet_text(session, url) for url in stylesheet_urls),
            return_exceptions=False,
        )

    # Hex de-dup runs against the already-collected hexes (preserved
    # first-seen order across stylesheets matches the deterministic
    # palette ordering the LLM prompt expects).
    collected: list[str] = []
    for fetched_text in results:
        if not fetched_text:
            continue
        for hex_value in _extract_color_hexes(fetched_text):
            if hex_value in existing or hex_value in collected:
                continue
            collected.append(hex_value)
            if len(collected) >= remaining:
                return collected
    return collected


async def _fetch_stylesheet_text(
    session: aiohttp.ClientSession,
    url: str,
) -> str | None:
    """SSRF-safe stylesheet fetch returning ``None`` on any failure.

    Returns ``None`` (not an exception) for the four expected failure
    shapes — disallowed target, transport error, response timeout,
    upstream-redirect-bound exhaustion — so ``asyncio.gather`` can
    aggregate without ``return_exceptions=True`` (which would mask real
    bugs). Anything else still propagates.
    """
    try:
        response = await fetch_text_with_safe_redirects(
            session,
            url,
            max_redirects=URL_MAX_REDIRECTS,
            max_response_bytes=_STYLESHEET_MAX_BYTES,
        )
    except (UnsafeUrlError, aiohttp.ClientError, asyncio.TimeoutError) as exc:
        logger.info(
            f"Stylesheet skipped during brand autofill: {exc}",
            event="website_to_brand.stylesheet_skipped",
            data={"url": url, "error_type": type(exc).__name__},
        )
        return None
    return response.text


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

    if isinstance(payload, dict):
        _sanitize_brand_payload(payload)

    try:
        return BrandSuggestion.model_validate(payload)
    except ValueError as exc:
        logger.warning(
            "LLM returned malformed BrandSuggestion JSON; returning empty suggestion",
            event="website_to_brand.parse_failed",
            data={"error": str(exc)},
        )
        return BrandSuggestion()


def _is_well_formed_hex(value: Any) -> bool:
    return isinstance(value, str) and bool(_STRICT_HEX_RE.match(value))


def _sanitize_brand_payload(payload: dict[str, Any]) -> None:
    """Drop malformed entries before Pydantic validation.

    OpenAI strict mode rejects the JSON-Schema keywords (``pattern``,
    ``format``, etc.) that would let us enforce hex format / role enums at
    the LLM boundary, so we recover here. The Pydantic models still
    validate roles and hex shape — but a single bad row shouldn't nuke an
    otherwise-good suggestion.
    """
    colors = payload.get("colors")
    if isinstance(colors, list):
        payload["colors"] = [
            c
            for c in colors
            if isinstance(c, dict)
            and c.get("role") in _COLOR_ROLES
            and isinstance(c.get("name"), str)
            and _is_well_formed_hex(c.get("hex"))
        ]

    blends = payload.get("color_blends")
    if isinstance(blends, list):
        cleaned_blends: list[dict[str, Any]] = []
        for blend in blends:
            if not isinstance(blend, dict):
                continue
            stops = blend.get("stops")
            if not isinstance(stops, list):
                continue
            cleaned_stops = [
                s
                for s in stops
                if isinstance(s, dict) and isinstance(s.get("name"), str) and _is_well_formed_hex(s.get("hex"))
            ]
            if len(cleaned_stops) >= 2 and isinstance(blend.get("name"), str):
                cleaned_blends.append({"name": blend["name"], "stops": cleaned_stops})
        payload["color_blends"] = cleaned_blends

    rules = payload.get("color_usage_rules")
    if isinstance(rules, list):
        payload["color_usage_rules"] = [r for r in rules if isinstance(r, str) and r.strip()]

    typography = payload.get("typography")
    if isinstance(typography, list):
        payload["typography"] = [
            t
            for t in typography
            if isinstance(t, dict)
            and t.get("role") in _TYPOGRAPHY_ROLES
            and isinstance(t.get("family"), str)
            and isinstance(t.get("weights"), list)
            and t["weights"]
        ]

    hierarchy = payload.get("hierarchy")
    if isinstance(hierarchy, list):
        payload["hierarchy"] = [
            h
            for h in hierarchy
            if isinstance(h, dict)
            and h.get("level") in _HIERARCHY_LEVELS
            and isinstance(h.get("family"), str)
            and isinstance(h.get("weight"), str)
        ]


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
    "ColorBlendStopSuggestion",
    "ColorBlendSuggestion",
    "ColorRoleSuggestion",
    "HierarchyLevelSuggestion",
    "TypographyStyleSuggestion",
    "UnsafeUrlError",
    "WebsiteSuggestion",
    "suggest_brand_profile_from_url",
]
