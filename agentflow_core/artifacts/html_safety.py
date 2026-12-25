"""Validation and canonicalization for sandboxed HTML artifacts.

The renderer's iframe sandbox and Content-Security-Policy are the main
isolation boundary; the renderer emits its CSP before any canvas byte. These
checks keep agent-authored HTML inside the subset we intend to support for
general-purpose HTML canvases and timed motion canvases, so content that the
policy would block is rejected instead of silently failing to load.

Validation runs on the tree a browser builds, not on the raw string: the
document is parsed with html5lib (a WHATWG-conformant HTML parser), validated,
and re-serialized by a conservative namespace-aware serializer. The canonical
serialization is what callers must store. It drops comments and escapes every
``<`` outside HTML ``<style>`` raw text, and it must be a fixed point of
parse + serialize, so the stored markup cannot re-tokenize into elements that
were never validated.

Size is bounded before parsing; nesting and per-element attribute counts are
bounded during parsing, before html5lib's depth and duplicate-name work grows.

``HTML_SANDBOX_CONTRACT``, ``HTML_CANVAS_CAPABILITIES`` and
``MOTION_HTML_CONTRACT`` are the model-facing statements of these rules,
rendered from this module's limits and rule sets. Artifact specs, prompts, tool
parameter descriptions, and tool errors use them.
"""

from __future__ import annotations

import base64
import binascii
from collections.abc import Iterator
from dataclasses import dataclass
import math
import re
from typing import Any
from urllib.parse import unquote_to_bytes, urlparse, urlsplit
import xml.etree.ElementTree as ET

import html5lib

from agentflow_core.artifacts.html_charts import validate_html_chart_slots
from agentflow_core.config.settings import settings

MAX_HTML_BYTES = 512 * 1024
MAX_HTML_DEPTH = 128
MAX_HTML_ATTRIBUTES = 256
MAX_MOTION_DURATION_SECONDS = 600
HTML_CANVAS_IMAGE_HOSTS: tuple[str, ...] = settings.HTML_CANVAS_IMAGE_HOSTS

_HTML_NS = "http://www.w3.org/1999/xhtml"
_SVG_NS = "http://www.w3.org/2000/svg"
_MATHML_NS = "http://www.w3.org/1998/Math/MathML"
_ALLOWED_ELEMENT_NAMESPACES = {_HTML_NS, _SVG_NS, _MATHML_NS}
_ATTRIBUTE_NAMESPACE_PREFIXES = {
    "http://www.w3.org/1999/xlink": "xlink",
    "http://www.w3.org/XML/1998/namespace": "xml",
    "http://www.w3.org/2000/xmlns/": "xmlns",
}

_BANNED_TAGS = {
    "applet",
    "base",
    "embed",
    "fencedframe",
    "form",
    "frame",
    "frameset",
    "iframe",
    "noembed",
    "noframes",
    "noscript",
    "object",
    "plaintext",
    "portal",
    "script",
    "textarea",
    "xmp",
}
_VOID_HTML_ELEMENTS = {
    "area",
    "base",
    "basefont",
    "bgsound",
    "br",
    "col",
    "embed",
    "frame",
    "hr",
    "img",
    "input",
    "keygen",
    "link",
    "meta",
    "param",
    "source",
    "track",
    "wbr",
}
_LEADING_NEWLINE_HTML_ELEMENTS = {"listing", "pre", "textarea"}
_SVG_ANIMATION_TAGS = {"animate", "animatecolor", "animatemotion", "animatetransform", "set"}
_SVG_ANIMATION_VALUE_ATTRS = ("from", "to", "by", "values")

_URL_ATTRS = {
    "action",
    "background",
    "data",
    "dynsrc",
    "formaction",
    "href",
    "lowsrc",
    "manifest",
    "ping",
    "poster",
    "src",
    "xlink:href",
}
_URL_ATTR_LOCAL_NAMES = {name.rsplit(":", 1)[-1] for name in _URL_ATTRS}
_REJECTED_ATTRS = {"imagesrcset", "srcdoc", "srcset"}
_SAFE_DATA_PREFIXES = ("data:image/", "data:video/", "data:audio/", "data:font/")
_SVG_DATA_PREFIX = "data:image/svg+xml"
_MAX_EMBEDDED_SVG_DEPTH = 2
_ALLOWED_INPUT_TYPES = ("checkbox", "radio")
_GOOGLE_FONTS_STYLESHEET_HOST = "fonts.googleapis.com"
_GOOGLE_FONTS_PRECONNECT_HOSTS = {"fonts.googleapis.com", "fonts.gstatic.com"}
_UNSTABLE_DOCUMENT = "HTML could not be normalized to a stable document; simplify the markup."

_TAG_NAME_RE = re.compile(r"[A-Za-z][A-Za-z0-9-]*")
_ATTR_NAME_RE = re.compile(r"[A-Za-z_:][-A-Za-z0-9_:.]*")
_CSS_ESCAPE_RE = re.compile(r"\\(?:([0-9a-fA-F]{1,6})(?:\r\n|[ \t\r\n\f])?|(\r\n|[\r\n\f])|(.))", re.DOTALL)
_CSS_URL_FUNCTION_RE = re.compile(r"url\(", re.IGNORECASE)
_CSS_IMPORT_RE = re.compile(r"@import\b", re.IGNORECASE)
_CSS_IMAGE_SET_RE = re.compile(r"image-set", re.IGNORECASE)
_CSS_SRC_FUNCTION_RE = re.compile(r"(?<![\w-])src\(", re.IGNORECASE)
_URL_PARSER_DIFFERENTIAL_RE = re.compile(r"[\\\s\x00-\x1f\x7f]")

_SAFE_DATA_URLS = ", ".join(_SAFE_DATA_PREFIXES)
_INPUT_TYPES = " or ".join(f'type="{input_type}"' for input_type in _ALLOWED_INPUT_TYPES)
_IMAGE_HOST_RULE = (
    "<img> src, SVG <image> href, and CSS url() also accept https:// URLs on these image hosts, exactly as "
    f"written and without a port: {', '.join(HTML_CANVAS_IMAGE_HOSTS)}. "
    if HTML_CANVAS_IMAGE_HOSTS
    else ""
)
HTML_SANDBOX_CONTRACT = (
    f"HTML must be one self-contained document of at most {MAX_HTML_BYTES // 1024}KB, nested at most "
    f"{MAX_HTML_DEPTH} elements deep, with at most {MAX_HTML_ATTRIBUTES} attributes per element, using only HTML, "
    f"SVG, and MathML elements. Forbidden tags: {', '.join(f'<{tag}>' for tag in sorted(_BANNED_TAGS))}. "
    f"<input> elements require {_INPUT_TYPES}. "
    "Forbidden attributes: inline event handlers (on*), meta http-equiv, "
    f"{', '.join(sorted(_REJECTED_ATTRS))}. URL attributes such as href and src accept only #fragment references, "
    f"except that src and poster also accept {_SAFE_DATA_URLS} URLs and SVG <image> href accepts data:image/ URLs; "
    "no navigation links or external resources, including through SVG animation. The only allowed <link> elements "
    f'are rel="stylesheet" to https://{_GOOGLE_FONTS_STYLESHEET_HOST} and rel="preconnect" to '
    f"{' or '.join(f'https://{host}' for host in sorted(_GOOGLE_FONTS_PRECONNECT_HOSTS))}. CSS in style blocks and "
    "attributes may not use @import, image-set(), or src(); its url() values accept only #fragment, blob:, or "
    f"{_SAFE_DATA_URLS} URLs; style blocks may not contain '<'. {_IMAGE_HOST_RULE}"
    "Embedded SVG data URLs follow the same rules."
)
HTML_CANVAS_CAPABILITIES = (
    "Interactive state comes only from native HTML and CSS: <details>, checkbox and radio <input> elements, "
    "<select>, and <label for> combined with :checked and :has() selectors make working tabs, toggles, and "
    "show/hide filters over content already in the document. Scripts, forms, text inputs, and event handlers "
    "are not available, so controls cannot recompute data, submit, or fetch anything."
)
MOTION_HTML_CONTRACT = (
    "Motion HTML must include exactly one element with data-motion-canvas containing one or more .motion-frame "
    "elements, each with a positive data-duration in seconds; frame durations total at most "
    f"{MAX_MOTION_DURATION_SECONDS} seconds."
)


@dataclass(slots=True, frozen=True)
class HtmlValidationResult:
    """Canonical HTML to persist plus the motion contract measurements."""

    html: str
    frame_count: int = 0
    duration_seconds: float | None = None


class HtmlValidationError(ValueError):
    """Raised when a generated HTML canvas violates the supported contract."""


_ETREE_BUILDER = html5lib.getTreeBuilder("etree")


class _DepthLimitedTreeBuilder(_ETREE_BUILDER):
    """Bound parser stack work before html5lib builds an excessively deep tree."""

    def _check_depth(self) -> None:
        if len(self.openElements) >= MAX_HTML_DEPTH:
            raise HtmlValidationError(f"HTML nesting exceeds the {MAX_HTML_DEPTH}-element limit.")

    def insertElementNormal(self, token: dict[str, Any]) -> Any:
        self._check_depth()
        return super().insertElementNormal(token)

    def insertElementTable(self, token: dict[str, Any]) -> Any:
        self._check_depth()
        return super().insertElementTable(token)


class _BoundedHtmlParser(html5lib.HTMLParser):
    def mainLoop(self) -> None:
        # html5lib checks every new attribute against earlier names before it
        # emits a token. Bound that list before its quadratic duplicate scan;
        # a tree-builder hook alone runs too late for a single huge tag.
        tokenizer = self.tokenizer
        attribute_name_state = tokenizer.attributeNameState

        def bounded_attribute_name_state() -> bool:
            token = tokenizer.currentToken
            if token is None or "data" not in token:
                raise HtmlValidationError("HTML attribute parsing encountered an invalid token.")
            if len(token["data"]) > MAX_HTML_ATTRIBUTES:
                raise HtmlValidationError(f"HTML elements may not exceed {MAX_HTML_ATTRIBUTES} attributes.")
            return attribute_name_state()

        tokenizer.attributeNameState = bounded_attribute_name_state
        super().mainLoop()


def validate_html_canvas_document(
    html: object, *, require_motion: bool = False, max_bytes: int = MAX_HTML_BYTES
) -> HtmlValidationResult:
    """Validate a self-contained HTML artifact document and return its canonical form.

    ``require_motion`` adds the stricter frame-deck contract used by
    ``motion_html_canvas``: a root ``data-motion-canvas`` element and one or
    more ``.motion-frame`` children with positive ``data-duration`` values.
    Callers must persist ``HtmlValidationResult.html``, never the input.
    """
    if not isinstance(html, str) or not html.strip():
        raise HtmlValidationError("HTML content is required.")

    if len(html.encode("utf-8")) > max_bytes:
        raise HtmlValidationError(f"HTML exceeds the {max_bytes // 1024}KB limit.")

    root = _parse_document(html)
    _validate_tree(root, svg_depth=0)
    canonical = _serialize_document(root)
    if len(canonical.encode("utf-8")) > max_bytes:
        raise HtmlValidationError(f"HTML exceeds the {max_bytes // 1024}KB limit.")

    # The browser parses the canonical string, so validate that parse too and
    # require the serialization to be a fixed point of parse + serialize.
    reparsed = _parse_document(canonical)
    _validate_tree(reparsed, svg_depth=0)
    if _serialize_document(reparsed) != canonical:
        raise HtmlValidationError(_UNSTABLE_DOCUMENT)

    if not require_motion:
        try:
            validate_html_chart_slots(canonical)
        except ValueError as exc:
            raise HtmlValidationError(str(exc)) from exc
        return HtmlValidationResult(html=canonical)
    return _validate_motion_contract(reparsed, canonical)


def _parse_document(html: str) -> ET.Element:
    parser = _BoundedHtmlParser(tree=_DepthLimitedTreeBuilder, namespaceHTMLElements=True)
    return parser.parse(html)


def _split_tag(tag: str) -> tuple[str, str]:
    if tag.startswith("{"):
        namespace, _, local = tag[1:].partition("}")
        return namespace, local
    return "", tag


def _attribute_name(key: str) -> str:
    namespace, local = _split_tag(key)
    if not namespace:
        return local
    prefix = _ATTRIBUTE_NAMESPACE_PREFIXES.get(namespace)
    if prefix is None:
        raise HtmlValidationError(f"Unsupported attribute namespace on {local}.")
    if prefix == "xmlns" and local == "xmlns":
        return "xmlns"
    return f"{prefix}:{local}"


def _elements_with_parents(root: ET.Element) -> Iterator[tuple[ET.Element, ET.Element | None]]:
    pending: list[tuple[ET.Element, ET.Element | None, int]] = [(root, None, 1)]
    while pending:
        element, parent, depth = pending.pop()
        if depth > MAX_HTML_DEPTH:
            raise HtmlValidationError(f"HTML nesting exceeds the {MAX_HTML_DEPTH}-element limit.")
        yield element, parent
        pending.extend((child, element, depth + 1) for child in reversed(element))


def _validate_tree(root: ET.Element, *, svg_depth: int) -> None:
    for element, parent in _elements_with_parents(root):
        if not isinstance(element.tag, str):
            continue  # comments and processing instructions are dropped by the serializer
        namespace, local = _split_tag(element.tag)
        tag_name = local.lower()
        if tag_name in _BANNED_TAGS:
            raise HtmlValidationError(f"Unsupported HTML tag <{tag_name}>.")
        if namespace not in _ALLOWED_ELEMENT_NAMESPACES or not _TAG_NAME_RE.fullmatch(local):
            raise HtmlValidationError("Unsupported HTML tag name.")
        if tag_name == "meta":
            _validate_meta_tag(element)
        if tag_name == "link":
            _validate_link_tag(element)
        if namespace == _HTML_NS and tag_name == "input":
            _validate_input_tag(element)

        for key, raw_value in element.attrib.items():
            attr_name = _attribute_name(key)
            if not _ATTR_NAME_RE.fullmatch(attr_name):
                raise HtmlValidationError(f"Unsupported attribute name on <{tag_name}>.")
            lowered_name = attr_name.lower()

            if lowered_name.startswith("on"):
                raise HtmlValidationError("Inline event handlers are not supported.")
            if lowered_name in _REJECTED_ATTRS:
                raise HtmlValidationError(f"{lowered_name} is not supported in HTML canvas artifacts.")
            if lowered_name in _URL_ATTRS and not (tag_name == "link" and lowered_name == "href"):
                _validate_url_attr(tag_name, lowered_name, raw_value.strip(), svg_depth=svg_depth)
            # Style and SVG presentation attributes are CSS: any attribute that
            # carries a CSS resource reference is held to the CSS rules.
            _validate_css(raw_value, svg_depth=svg_depth)

        if namespace == _SVG_NS and tag_name in _SVG_ANIMATION_TAGS:
            target_tag = _split_tag(parent.tag)[1].lower() if parent is not None else ""
            _validate_svg_animation(element, target_tag, svg_depth=svg_depth)

        if tag_name == "style":
            css = "".join(element.itertext())
            if "<" in css:
                raise HtmlValidationError("Style blocks may not contain '<'.")
            _validate_css(css, svg_depth=svg_depth)


def _validate_url_attr(tag_name: str, attr_name: str, value: str, *, svg_depth: int) -> None:
    if not value:
        return

    lowered = value.lower()
    if lowered.startswith("#"):
        return

    if attr_name in {"poster", "src"} and lowered.startswith(_SAFE_DATA_PREFIXES):
        _validate_embedded_svg(value, svg_depth=svg_depth)
        return

    if tag_name == "image" and attr_name in {"href", "xlink:href"} and lowered.startswith("data:image/"):
        _validate_embedded_svg(value, svg_depth=svg_depth)
        return

    if (tag_name, attr_name) in {("img", "src"), ("image", "href"), ("image", "xlink:href")} and _is_image_host_url(
        value
    ):
        return

    raise HtmlValidationError(f"External or active URL is not supported in {attr_name}.")


def _is_image_host_url(value: str) -> bool:
    """Accept only ``https://<allowed host>/...`` written so every URL parser agrees on the host."""
    if not value.startswith("https://") or _URL_PARSER_DIFFERENTIAL_RE.search(value):
        return False
    return urlsplit(value).netloc in HTML_CANVAS_IMAGE_HOSTS


def _validate_svg_animation(element: ET.Element, target_tag: str, *, svg_depth: int) -> None:
    """Hold animated URL attributes (``<set attributeName="href" to=...>``) to the URL attribute rules."""
    target = element.get("attributeName", "").strip().lower()
    if not target:
        return
    if target.startswith("on") or target == "style":
        raise HtmlValidationError(f"SVG animation of {target} is not supported.")
    local_target = target.rsplit(":", 1)[-1]
    if target not in _URL_ATTRS and local_target not in _URL_ATTR_LOCAL_NAMES:
        return
    url_attr = target if target in _URL_ATTRS else local_target
    for value_attr in _SVG_ANIMATION_VALUE_ATTRS:
        raw = element.get(value_attr)
        if raw is None:
            continue
        candidates = raw.split(";") if value_attr == "values" else [raw]
        for candidate in candidates:
            stripped = candidate.strip()
            if not stripped:
                raise HtmlValidationError(f"External or active URL is not supported in {url_attr}.")
            _validate_url_attr(target_tag, url_attr, stripped, svg_depth=svg_depth)


def _validate_embedded_svg(value: str, *, svg_depth: int) -> None:
    """Validate an SVG ``data:`` image under the same document rules."""
    if not value.lower().startswith(_SVG_DATA_PREFIX):
        return
    if svg_depth >= _MAX_EMBEDDED_SVG_DEPTH:
        raise HtmlValidationError("Nested SVG data URLs are not supported.")
    header, separator, payload = value.partition(",")
    if not separator:
        raise HtmlValidationError("SVG data URL is malformed.")
    raw = unquote_to_bytes(payload)
    if header.lower().endswith(";base64"):
        try:
            raw = base64.b64decode(b"".join(raw.split()), validate=True)
        except (binascii.Error, ValueError) as exc:
            raise HtmlValidationError("SVG data URL is not valid base64.") from exc
    try:
        svg_markup = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise HtmlValidationError("SVG data URL is not valid UTF-8.") from exc
    _validate_tree(_parse_document(svg_markup), svg_depth=svg_depth + 1)


def _validate_meta_tag(element: ET.Element) -> None:
    if element.get("http-equiv", "").strip():
        raise HtmlValidationError("meta http-equiv is not supported in HTML canvas artifacts.")


def _validate_input_tag(element: ET.Element) -> None:
    """Allow only stateful toggles; every other input type accepts text, files, or submits."""
    if element.get("type") not in _ALLOWED_INPUT_TYPES:
        raise HtmlValidationError(f"<input> elements require {_INPUT_TYPES}.")


def _validate_link_tag(element: ET.Element) -> None:
    rel = set(element.get("rel", "").lower().split())
    parsed = urlparse(element.get("href", "").strip())
    if parsed.scheme == "https":
        if rel == {"stylesheet"} and parsed.netloc == _GOOGLE_FONTS_STYLESHEET_HOST:
            return
        if rel == {"preconnect"} and parsed.netloc in _GOOGLE_FONTS_PRECONNECT_HOSTS:
            return
    raise HtmlValidationError("Only Google Fonts stylesheet/preconnect links are supported.")


def _unescape_css(css: str) -> str:
    """Resolve CSS hex escapes (``\\72``) and literal escapes (``\\(``) the way the CSS tokenizer does."""

    def replace(match: re.Match[str]) -> str:
        hex_digits, newline, literal = match.groups()
        if hex_digits is not None:
            code_point = int(hex_digits, 16)
            if code_point == 0 or 0xD800 <= code_point <= 0xDFFF or code_point > 0x10FFFF:
                return "\ufffd"
            return chr(code_point)
        if newline is not None:
            return ""
        return literal

    return _CSS_ESCAPE_RE.sub(replace, css)


def _css_url_arguments(css: str) -> Iterator[str]:
    for match in _CSS_URL_FUNCTION_RE.finditer(css):
        position = match.end()
        while position < len(css) and css[position] in " \t\r\n\f":
            position += 1
        if position < len(css) and css[position] in "\"'":
            end = css.find(css[position], position + 1)
            yield css[position + 1 : end if end != -1 else len(css)].strip()
        else:
            end = css.find(")", position)
            yield css[position : end if end != -1 else len(css)].strip()


def _validate_css(css: str, *, svg_depth: int) -> None:
    if not css:
        return
    unescaped = _unescape_css(css)
    if _CSS_IMPORT_RE.search(unescaped):
        raise HtmlValidationError("CSS @import is not supported.")
    if _CSS_IMAGE_SET_RE.search(unescaped):
        raise HtmlValidationError("CSS image-set() is not supported.")
    if _CSS_SRC_FUNCTION_RE.search(unescaped):
        raise HtmlValidationError("CSS src() is not supported.")
    for url_value in _css_url_arguments(unescaped):
        lowered = url_value.lower()
        if lowered.startswith(("#", "blob:")):
            continue
        if lowered.startswith(_SAFE_DATA_PREFIXES):
            _validate_embedded_svg(url_value, svg_depth=svg_depth)
            continue
        if _is_image_host_url(url_value):
            continue
        raise HtmlValidationError("Remote, relative, or active CSS url() values are not supported.")


def _escape_text(text: str) -> str:
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _escape_attribute(value: str) -> str:
    return value.replace("&", "&amp;").replace('"', "&quot;").replace("<", "&lt;").replace(">", "&gt;")


def _serialize_document(root: ET.Element) -> str:
    parts = ["<!DOCTYPE html>"]
    _serialize_element(root, parts)
    return "".join(parts)


def _serialize_element(element: ET.Element, parts: list[str]) -> None:
    namespace, local = _split_tag(element.tag)
    parts.append(f"<{local}")
    for key, value in element.attrib.items():
        parts.append(f' {_attribute_name(key)}="{_escape_attribute(value)}"')
    text = element.text or ""

    if namespace != _HTML_NS:
        if not text and not any(isinstance(child.tag, str) or child.tail for child in element):
            parts.append(" />")
            return
        parts.append(">")
        parts.append(_escape_text(text))
        _serialize_children(element, parts)
        parts.append(f"</{local}>")
        return

    parts.append(">")
    if local in _VOID_HTML_ELEMENTS:
        return
    if local == "style":
        parts.append(text)  # raw text; validation rejects '<' inside style content
    else:
        if local in _LEADING_NEWLINE_HTML_ELEMENTS and text.startswith("\n"):
            parts.append("\n")
        parts.append(_escape_text(text))
    _serialize_children(element, parts)
    parts.append(f"</{local}>")


def _serialize_children(element: ET.Element, parts: list[str]) -> None:
    for child in element:
        if isinstance(child.tag, str):
            _serialize_element(child, parts)
        parts.append(_escape_text(child.tail or ""))


def _validate_motion_contract(root: ET.Element, canonical: str) -> HtmlValidationResult:
    roots = [
        element for element in root.iter() if isinstance(element.tag, str) and "data-motion-canvas" in element.attrib
    ]
    if len(roots) != 1:
        raise HtmlValidationError("Motion HTML must include exactly one element with data-motion-canvas.")

    frames = [
        element
        for element in roots[0].iter()
        if element is not roots[0]
        and isinstance(element.tag, str)
        and "motion-frame" in element.get("class", "").split()
    ]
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
        html=canonical,
        frame_count=len(frames),
        duration_seconds=round(total_duration, 3),
    )
