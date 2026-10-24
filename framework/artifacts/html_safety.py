"""Validation helpers for sandboxed HTML artifacts.

The frontend iframe sandbox is the main isolation boundary. These checks keep
agent-authored HTML inside the subset we intend to support for general-purpose
HTML canvases and timed motion canvases.
"""

from __future__ import annotations

from dataclasses import dataclass
import math
import re
from typing import Any
from urllib.parse import urlparse

from bs4 import BeautifulSoup

from framework.artifacts.html_charts import validate_html_chart_slots

MAX_HTML_BYTES = 512 * 1024
MAX_MOTION_DURATION_SECONDS = 600

_BANNED_TAGS = {
    "applet",
    "base",
    "embed",
    "form",
    "frame",
    "frameset",
    "iframe",
    "input",
    "object",
    "script",
    "select",
    "textarea",
}
_URL_ATTRS = {"action", "href", "poster", "src", "srcset", "xlink:href"}
_SAFE_DATA_PREFIXES = ("data:image/", "data:video/", "data:audio/", "data:font/")
_GOOGLE_FONTS_STYLESHEET_HOST = "fonts.googleapis.com"
_GOOGLE_FONTS_PRECONNECT_HOSTS = {"fonts.googleapis.com", "fonts.gstatic.com"}
_CSS_URL_RE = re.compile(r"url\(\s*(['\"]?)(.*?)\1\s*\)", re.IGNORECASE | re.DOTALL)
_CSS_IMPORT_RE = re.compile(r"@import\b", re.IGNORECASE)


@dataclass(slots=True)
class HtmlValidationResult:
    html_bytes: int
    frame_count: int = 0
    duration_seconds: float | None = None


class HtmlValidationError(ValueError):
    """Raised when a generated HTML canvas violates the supported contract."""


def validate_html_canvas_document(
    html: str, *, require_motion: bool = False, max_bytes: int = MAX_HTML_BYTES
) -> HtmlValidationResult:
    """Validate a self-contained HTML artifact document.

    ``require_motion`` adds the stricter frame-deck contract used by
    ``motion_html_canvas``: a root ``data-motion-canvas`` element and one or
    more ``.motion-frame`` children with positive ``data-duration`` values.
    """
    if not isinstance(html, str) or not html.strip():
        raise HtmlValidationError("HTML content is required.")

    byte_count = len(html.encode("utf-8"))
    if byte_count > max_bytes:
        raise HtmlValidationError(f"HTML exceeds the {max_bytes // 1024}KB limit.")

    soup = BeautifulSoup(html, "html.parser")
    _validate_tags_and_attrs(soup)

    if not require_motion:
        try:
            validate_html_chart_slots(html)
        except ValueError as exc:
            raise HtmlValidationError(str(exc)) from exc
        return HtmlValidationResult(html_bytes=byte_count)

    return _validate_motion_contract(soup, byte_count)


def _validate_tags_and_attrs(soup: BeautifulSoup) -> None:
    for tag in soup.find_all(True):
        tag_name = tag.name.lower()
        if tag_name in _BANNED_TAGS:
            raise HtmlValidationError(f"Unsupported HTML tag <{tag_name}>.")
        if tag_name == "meta":
            _validate_meta_tag(tag.attrs)
        if tag_name == "link":
            _validate_link_tag(tag.attrs)

        for raw_name, raw_value in list(tag.attrs.items()):
            attr_name = str(raw_name).lower()
            values = raw_value if isinstance(raw_value, list) else [raw_value]
            attr_value = " ".join(str(v) for v in values)
            attr_value_stripped = attr_value.strip()

            if attr_name.startswith("on"):
                raise HtmlValidationError("Inline event handlers are not supported.")

            if attr_name in _URL_ATTRS and not (tag_name == "link" and attr_name == "href"):
                _validate_url_attr(tag_name, attr_name, attr_value_stripped)

            if attr_name == "style":
                _validate_css(attr_value_stripped)

    for style_tag in soup.find_all("style"):
        _validate_css(style_tag.get_text() or "")


def _validate_url_attr(tag_name: str, attr_name: str, value: str) -> None:
    if not value:
        return

    lowered = value.lower()
    if attr_name == "srcset":
        raise HtmlValidationError("srcset is not supported in HTML canvas artifacts.")

    if lowered.startswith("#"):
        return

    if attr_name in {"poster", "src"} and lowered.startswith(_SAFE_DATA_PREFIXES):
        return

    if tag_name == "image" and attr_name in {"href", "xlink:href"} and lowered.startswith("data:image/"):
        return

    raise HtmlValidationError(f"External or active URL is not supported in {attr_name}.")


def _validate_meta_tag(attrs: dict[str, Any]) -> None:
    http_equiv = str(attrs.get("http-equiv") or attrs.get("http_equiv") or "").strip().lower()
    if http_equiv:
        raise HtmlValidationError("meta http-equiv is not supported in HTML canvas artifacts.")


def _validate_link_tag(attrs: dict[str, Any]) -> None:
    rel = _rel_tokens(attrs.get("rel"))
    href = str(attrs.get("href") or "").strip()
    parsed = urlparse(href)
    if parsed.scheme != "https":
        raise HtmlValidationError("Only Google Fonts stylesheet/preconnect links are supported.")

    if "stylesheet" in rel:
        if parsed.netloc == _GOOGLE_FONTS_STYLESHEET_HOST:
            return
        raise HtmlValidationError("Only Google Fonts stylesheet/preconnect links are supported.")

    if "preconnect" in rel and parsed.netloc in _GOOGLE_FONTS_PRECONNECT_HOSTS:
        return

    raise HtmlValidationError("Only Google Fonts stylesheet/preconnect links are supported.")


def _rel_tokens(value: Any) -> set[str]:
    if isinstance(value, list):
        return {str(item).lower() for item in value}
    return set(str(value or "").lower().split())


def _validate_css(css: str) -> None:
    if not css:
        return
    if _CSS_IMPORT_RE.search(css):
        raise HtmlValidationError("CSS @import is not supported.")
    for match in _CSS_URL_RE.finditer(css):
        url_value = match.group(2).strip().lower()
        if url_value.startswith("#") or url_value.startswith(_SAFE_DATA_PREFIXES):
            continue
        raise HtmlValidationError("Remote, relative, or active CSS url() values are not supported.")


def _validate_motion_contract(soup: BeautifulSoup, byte_count: int) -> HtmlValidationResult:
    roots = soup.find_all(attrs={"data-motion-canvas": True})
    if len(roots) != 1:
        raise HtmlValidationError("Motion HTML must include exactly one element with data-motion-canvas.")

    root = roots[0]
    frames = [tag for tag in root.find_all(True) if "motion-frame" in _class_tokens(tag.get("class"))]
    if not frames:
        raise HtmlValidationError("Motion HTML must include at least one .motion-frame.")

    total_duration = 0.0
    for index, frame in enumerate(frames, start=1):
        raw_duration = frame.get("data-duration")
        try:
            duration = float(str(raw_duration))
        except (TypeError, ValueError) as exc:
            raise HtmlValidationError(f"Frame {index} has invalid data-duration.") from exc
        if not math.isfinite(duration) or duration <= 0:
            raise HtmlValidationError(f"Frame {index} data-duration must be positive.")
        total_duration += duration

    if total_duration > MAX_MOTION_DURATION_SECONDS:
        raise HtmlValidationError(f"Motion duration exceeds the {MAX_MOTION_DURATION_SECONDS // 60}-minute limit.")

    return HtmlValidationResult(
        html_bytes=byte_count,
        frame_count=len(frames),
        duration_seconds=round(total_duration, 3),
    )


def _class_tokens(value: Any) -> set[str]:
    if isinstance(value, list):
        return {str(v) for v in value}
    return set(str(value or "").split())
