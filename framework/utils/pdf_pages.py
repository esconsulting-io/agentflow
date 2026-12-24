"""PDF reading and page rendering through PDFium (pypdfium2).

PDFium is not thread-safe: no two threads may call into it at the same time, even
for different documents. ``open_pdf`` therefore holds one process-wide lock from
opening a document until it is closed, and every helper here must run inside it.

Geometry follows two coordinate spaces, both in PDF points with a top-left origin:

* unrotated page space: the visible page box (CropBox within MediaBox) as stored,
  ignoring ``/Rotate`` (image and word boxes are reported here);
* rendered page space: the page as displayed, after ``/Rotate`` (render clips
  are given here).
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
import io
import math
import threading

import pypdfium2 as pdfium
import pypdfium2.raw as pdfium_c

Box = tuple[float, float, float, float]

_PDFIUM_LOCK = threading.Lock()
# Device pixel bounds round outward, ignoring float noise below this many pixels.
_PIXEL_EPSILON = 0.001


@contextmanager
def open_pdf(source: str | bytes) -> Iterator[pdfium.PdfDocument]:
    """Open a PDF from a path or bytes; encrypted documents raise ``ValueError``."""
    with _PDFIUM_LOCK:
        try:
            document = pdfium.PdfDocument(source)
        except pdfium.PdfiumError as exc:
            if exc.err_code == pdfium_c.FPDF_ERR_PASSWORD:
                raise ValueError("PDF is encrypted and cannot be read without a password") from exc
            raise
        try:
            yield document
        finally:
            document.close()


def page_text(page: pdfium.PdfPage) -> str:
    """Return the page text with one newline after every line."""
    textpage = page.get_textpage()
    try:
        text = textpage.get_text_bounded()
    finally:
        textpage.close()
    return text.replace("\r\n", "\n") + "\n" if text else ""


def unrotated_size(page: pdfium.PdfPage) -> tuple[float, float]:
    left, bottom, right, top = page.get_bbox()
    return right - left, top - bottom


def _to_unrotated(page: pdfium.PdfPage, box: Box) -> Box:
    """Convert a PDF user-space box (bottom-left origin) into unrotated page space."""
    page_left, _page_bottom, _page_right, page_top = page.get_bbox()
    left, bottom, right, top = box
    return left - page_left, page_top - top, right - page_left, page_top - bottom


def has_images(page: pdfium.PdfPage) -> bool:
    """Detect raster content without rendering it or computing region geometry."""
    return next(page.get_objects(filter=[pdfium_c.FPDF_PAGEOBJ_IMAGE]), None) is not None


def image_boxes(page: pdfium.PdfPage) -> list[Box]:
    """Return the displayed box of every image occurrence, in content-stream order.

    Objects inside Form XObjects are reported in form space, so each form's matrix
    is applied (innermost first) to bring the image corners into page space.
    """
    boxes: list[Box] = []

    def visit(form: pdfium.PdfObject | None, transforms: list[pdfium.PdfMatrix]) -> None:
        for item in page.get_objects(form=form, max_depth=1):
            if isinstance(item, pdfium.PdfImage):
                corners = [(x, y) for x, y in item.get_quad_points()]
                for matrix in transforms:
                    corners = [matrix.on_point(x, y) for x, y in corners]
                xs = [x for x, _ in corners]
                ys = [y for _, y in corners]
                boxes.append(_to_unrotated(page, (min(xs), min(ys), max(xs), max(ys))))
            elif pdfium_c.FPDFPageObj_GetType(item) == pdfium_c.FPDF_PAGEOBJ_FORM:
                visit(item, [item.get_matrix(), *transforms])

    visit(None, [])
    return boxes


def word_boxes(page: pdfium.PdfPage) -> list[Box]:
    """Return one box per whitespace-delimited word, using each glyph's font-height box."""
    textpage = page.get_textpage()
    try:
        words: list[Box] = []
        current: list[float] | None = None
        for index in range(textpage.count_chars()):
            if chr(pdfium_c.FPDFText_GetUnicode(textpage, index)).isspace():
                if current is not None:
                    words.append((current[0], current[1], current[2], current[3]))
                current = None
                continue
            left, top, right, bottom = _to_unrotated(page, textpage.get_charbox(index, loose=True))
            if current is None:
                current = [left, top, right, bottom]
            else:
                current = [min(current[0], left), min(current[1], top), max(current[2], right), max(current[3], bottom)]
        if current is not None:
            words.append((current[0], current[1], current[2], current[3]))
        return words
    finally:
        textpage.close()


def to_rendered(page: pdfium.PdfPage, box: Box) -> Box:
    """Map an unrotated page-space box into rendered page space."""
    width, height = unrotated_size(page)
    rotation = page.get_rotation()
    left, top, right, bottom = box
    corners = [(left, top), (right, bottom)]
    if rotation == 90:
        corners = [(height - y, x) for x, y in corners]
    elif rotation == 180:
        corners = [(width - x, height - y) for x, y in corners]
    elif rotation == 270:
        corners = [(y, width - x) for x, y in corners]
    (x0, y0), (x1, y1) = corners
    return min(x0, x1), min(y0, y1), max(x0, x1), max(y0, y1)


def render_png(page: pdfium.PdfPage, scale: float, *, clip: Box | None = None) -> bytes:
    """Render an opaque RGB PNG of the page, or of ``clip`` in rendered page space.

    The bitmap covers every device pixel the scaled region touches, so its size is
    ``ceil(right * scale) - floor(left * scale)`` by the equivalent height.
    """
    width, height = page.get_size()
    left, top, right, bottom = clip if clip is not None else (0.0, 0.0, width, height)
    pixel_left = math.floor(left * scale + _PIXEL_EPSILON)
    pixel_top = math.floor(top * scale + _PIXEL_EPSILON)
    pixel_width = math.ceil(right * scale - _PIXEL_EPSILON) - pixel_left
    pixel_height = math.ceil(bottom * scale - _PIXEL_EPSILON) - pixel_top
    if pixel_width < 1 or pixel_height < 1:
        raise ValueError("PDF render region is empty")
    bitmap = pdfium.PdfBitmap.new_native(pixel_width, pixel_height, pdfium_c.FPDFBitmap_BGR)
    try:
        bitmap.fill_rect((255, 255, 255, 255), 0, 0, pixel_width, pixel_height)
        pdfium_c.FPDF_RenderPageBitmap(
            bitmap,
            page,
            -pixel_left,
            -pixel_top,
            round(width * scale),
            round(height * scale),
            0,
            pdfium_c.FPDF_ANNOT,
        )
        output = io.BytesIO()
        bitmap.to_pil().save(output, format="PNG")
        return output.getvalue()
    finally:
        bitmap.close()
