"""Bounded SVG/PNG input to transparent PNG pixels; source markup is never served."""

from io import BytesIO
import math
import xml.etree.ElementTree as ET

from PIL import Image, UnidentifiedImageError
import resvg_py

from agentflow_core.icons.contracts import MAX_ICON_PNG_BYTES, MAX_ICON_UPLOAD_BYTES

_SVG_TAGS = {"svg", "g", "path", "rect", "circle", "ellipse", "line", "polyline", "polygon", "title", "desc"}
_SVG_ATTRIBUTES = {
    "viewBox",
    "width",
    "height",
    "x",
    "y",
    "x1",
    "x2",
    "y1",
    "y2",
    "cx",
    "cy",
    "r",
    "rx",
    "ry",
    "d",
    "points",
    "fill",
    "fill-rule",
    "fill-opacity",
    "stroke",
    "stroke-width",
    "stroke-linecap",
    "stroke-linejoin",
    "stroke-miterlimit",
    "stroke-opacity",
    "opacity",
    "transform",
    "role",
    "aria-label",
}


def _svg_pixels(content: bytes) -> bytes:
    try:
        source = content.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ValueError("Choose a readable UTF-8 SVG or PNG icon.") from exc
    if "\x00" in source:
        raise ValueError("SVG icons must use UTF-8 text without null bytes.")
    if len(content) > 128 * 1024 or "<!" in source:
        raise ValueError("SVG icons must be under 128 KiB and contain no document declarations.")
    try:
        root = ET.fromstring(source)
    except ET.ParseError as exc:
        raise ValueError("Choose a readable SVG or PNG icon.") from exc
    if root.tag != "{http://www.w3.org/2000/svg}svg":
        raise ValueError("Choose an SVG document with an SVG namespace.")
    elements = list(root.iter())
    if len(elements) > 2048:
        raise ValueError("SVG icons must contain at most 2048 shapes.")
    pending = [(root, 0)]
    while pending:
        element, depth = pending.pop()
        if depth > 32:
            raise ValueError("SVG icons cannot nest shapes more than 32 levels deep.")
        pending.extend((child, depth + 1) for child in element)
    for element in elements:
        if element.tag not in {f"{{http://www.w3.org/2000/svg}}{tag}" for tag in _SVG_TAGS}:
            raise ValueError("Use SVG shapes without scripts, styles, filters, text, or linked resources.")
        for key, value in element.attrib.items():
            if key not in _SVG_ATTRIBUTES or len(value) > 16384 or any(c in value for c in ("&", "\\")):
                raise ValueError("The SVG contains unsupported attributes.")
            if "url" in value.lower() or "data:" in value.lower():
                raise ValueError("SVG icons cannot reference other resources.")
    viewbox = root.get("viewBox")
    try:
        dimensions = [float(v) for v in viewbox.replace(",", " ").split()] if viewbox else []
    except ValueError as exc:
        raise ValueError("SVG icons require a valid viewBox.") from exc
    if (
        len(dimensions) != 4
        or not all(math.isfinite(v) for v in dimensions)
        or not all(0 < v <= 16384 for v in dimensions[2:])
    ):
        raise ValueError("SVG icons require a finite viewBox no larger than 16384 units.")
    return resvg_py.svg_to_bytes(svg_string=ET.tostring(root, encoding="unicode"), width=512, height=512)


def prepare_icon(content: bytes) -> bytes:
    """Decode safe inputs, bound raster work, remove metadata and preserve aspect ratio."""
    if not content or len(content) > MAX_ICON_UPLOAD_BYTES:
        raise ValueError("Choose an SVG or PNG no larger than 1 MiB.")
    payload = content if content.startswith(b"\x89PNG\r\n\x1a\n") else _svg_pixels(content)
    try:
        with Image.open(BytesIO(payload)) as image:
            if image.format != "PNG" or getattr(image, "n_frames", 1) != 1:
                raise ValueError("Choose a static SVG or PNG icon.")
            if not 1 <= image.width <= 2048 or not 1 <= image.height <= 2048:
                raise ValueError("PNG dimensions must be between 1 and 2048 pixels.")
            image.load()
            pixels = image.convert("RGBA")
            pixels.thumbnail((512, 512), Image.Resampling.LANCZOS)
            output = BytesIO()
            pixels.save(output, format="PNG")
    except (UnidentifiedImageError, OSError, Image.DecompressionBombError) as exc:
        raise ValueError("Choose a readable SVG or PNG icon.") from exc
    if output.tell() > MAX_ICON_PNG_BYTES:
        raise ValueError("The processed icon is too detailed. Choose simpler artwork.")
    return output.getvalue()
