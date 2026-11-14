"""Real PDF fixtures drawn with ReportLab, positioned in top-left page coordinates.

Page geometry matches what the PDF readers report: ``(x0, y0, x1, y1)`` boxes in
points with the origin at the top-left corner of the unrotated page.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from io import BytesIO

from pypdf import PdfWriter
from reportlab.lib.utils import ImageReader
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfgen import canvas

Box = tuple[float, float, float, float]

A4 = (595.0, 842.0)
FONT = "Helvetica"


@dataclass(frozen=True)
class Text:
    """Text whose baseline starts at ``origin``."""

    origin: tuple[float, float]
    text: str
    size: float = 11


@dataclass(frozen=True)
class Picture:
    """A PNG placed in ``box``; proportional placement centers it like a letterboxed fit."""

    box: Box
    png: bytes
    keep_proportion: bool = True


@dataclass(frozen=True)
class Fill:
    box: Box
    rgb: tuple[float, float, float]


@dataclass(frozen=True)
class Page:
    items: list[Text | Picture | Fill] = field(default_factory=list)
    size: tuple[float, float] = A4
    rotation: int = 0


def build_pdf(pages: list[Page]) -> bytes:
    output = BytesIO()
    document = canvas.Canvas(output)
    for page in pages:
        width, height = page.size
        document.setPageSize((width, height))
        for item in page.items:
            if isinstance(item, Text):
                document.setFont(FONT, item.size)
                document.setFillColorRGB(0, 0, 0)
                document.drawString(item.origin[0], height - item.origin[1], item.text)
            elif isinstance(item, Picture):
                x0, y0, x1, y1 = item.box
                document.drawImage(
                    ImageReader(BytesIO(item.png)),
                    x0,
                    height - y1,
                    width=x1 - x0,
                    height=y1 - y0,
                    preserveAspectRatio=item.keep_proportion,
                    anchor="c",
                )
            else:
                x0, y0, x1, y1 = item.box
                document.setFillColorRGB(*item.rgb)
                document.rect(x0, height - y1, x1 - x0, y1 - y0, stroke=0, fill=1)
        document.showPage()
    document.save()
    if not any(page.rotation for page in pages):
        return output.getvalue()
    # /Rotate is applied afterwards so the MediaBox keeps the unrotated page size.
    writer = PdfWriter(clone_from=BytesIO(output.getvalue()))
    for written, page in zip(writer.pages, pages, strict=True):
        if page.rotation:
            written.rotate(page.rotation)
    rotated = BytesIO()
    writer.write(rotated)
    return rotated.getvalue()


def word_boxes(item: Text) -> list[Box]:
    """Glyph extents of each space-separated word, from the font's ascent and descent."""
    face = pdfmetrics.getFont(FONT).face
    top = item.origin[1] - face.ascent * item.size / 1000
    bottom = item.origin[1] - face.descent * item.size / 1000
    boxes = []
    left = item.origin[0]
    for word in item.text.split(" "):
        right = left + pdfmetrics.stringWidth(word, FONT, item.size)
        boxes.append((left, top, right, bottom))
        left = right + pdfmetrics.stringWidth(" ", FONT, item.size)
    return boxes
