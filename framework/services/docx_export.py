# pyright: reportOptionalMemberAccess=false, reportGeneralTypeIssues=false
"""Markdown to DOCX conversion using python-docx + beautifulsoup4 + markdown.

All three are existing or lightweight dependencies — no system binaries needed.
"""

from __future__ import annotations

import io
import re
from typing import TYPE_CHECKING

from bs4 import BeautifulSoup, NavigableString, Tag  # pyright: ignore[reportPrivateImportUsage]
from docx import Document
from docx.shared import Pt
import markdown

if TYPE_CHECKING:
    from docx.text.paragraph import Paragraph

_HEADING_MAP = {"h1": 1, "h2": 2, "h3": 3, "h4": 4, "h5": 5, "h6": 6}

# python-docx built-in list styles by nesting level (0-indexed).
_BULLET_STYLES = ["List Bullet", "List Bullet 2", "List Bullet 3"]
_NUMBER_STYLES = ["List Number", "List Number 2", "List Number 3"]


_CHART_BLOCK_RE = re.compile(r"```chart\s*\n[\s\S]*?```")


def markdown_to_docx(md_text: str, title: str | None = None) -> bytes:
    """Convert a Markdown string to DOCX bytes.

    Args:
        md_text: Markdown content.
        title: Optional document title (added as Heading 0).

    Returns:
        DOCX file contents as bytes.
    """
    cleaned = _CHART_BLOCK_RE.sub("", md_text)
    html = markdown.markdown(cleaned, extensions=["tables", "fenced_code"])
    soup = BeautifulSoup(html, "html.parser")

    doc = Document()

    if title:
        doc.add_heading(title, level=0)

    _walk(soup, doc, None)

    buf = io.BytesIO()
    doc.save(buf)
    return buf.getvalue()


def _walk(node: Tag, doc: Document, paragraph: Paragraph | None) -> None:
    """Recursively walk the HTML tree and build DOCX elements."""
    for child in node.children:
        if isinstance(child, NavigableString):
            text = str(child)
            if not text.strip():
                continue
            if paragraph is None:
                paragraph = doc.add_paragraph()
            paragraph.add_run(text)
            continue

        if not isinstance(child, Tag):
            continue

        tag = child.name

        if tag in _HEADING_MAP:
            doc.add_heading(_get_text(child), level=_HEADING_MAP[tag])
            paragraph = None

        elif tag == "p":
            paragraph = doc.add_paragraph()
            _walk(child, doc, paragraph)
            paragraph = None

        elif tag in ("ul", "ol"):
            _add_list(child, doc, ordered=(tag == "ol"))
            paragraph = None

        elif tag == "table":
            _add_table(child, doc)
            paragraph = None

        elif tag == "pre":
            p = doc.add_paragraph()
            run = p.add_run(_get_text(child))
            run.font.name = "Courier New"
            run.font.size = Pt(9)
            paragraph = None

        elif tag == "blockquote":
            doc.add_paragraph(_get_text(child), style="Quote")
            paragraph = None

        elif tag == "hr":
            doc.add_paragraph("_" * 50)
            paragraph = None

        elif tag in ("strong", "b"):
            if paragraph is None:
                paragraph = doc.add_paragraph()
            run = paragraph.add_run(_get_text(child))
            run.bold = True

        elif tag in ("em", "i"):
            if paragraph is None:
                paragraph = doc.add_paragraph()
            run = paragraph.add_run(_get_text(child))
            run.italic = True

        elif tag == "code" and (not child.parent or child.parent.name != "pre"):
            if paragraph is None:
                paragraph = doc.add_paragraph()
            run = paragraph.add_run(_get_text(child))
            run.font.name = "Courier New"
            run.font.size = Pt(9)

        elif tag == "a":
            if paragraph is None:
                paragraph = doc.add_paragraph()
            paragraph.add_run(_get_text(child))

        elif tag == "br":
            if paragraph is not None:
                paragraph.add_run("\n")

        else:
            _walk(child, doc, paragraph)


def _get_text(tag: Tag) -> str:
    """Get all text content from a tag, stripping excess whitespace."""
    return re.sub(r"\s+", " ", tag.get_text()).strip()


def _add_list(list_tag: Tag, doc: Document, ordered: bool, level: int = 0) -> None:
    """Add an ordered or unordered list using built-in DOCX list styles."""
    styles = _NUMBER_STYLES if ordered else _BULLET_STYLES
    style = styles[min(level, len(styles) - 1)]

    for li in list_tag.find_all("li", recursive=False):
        text = ""
        for child in li.children:
            if isinstance(child, NavigableString):
                text += str(child)
            elif isinstance(child, Tag) and child.name in ("ul", "ol"):
                if text.strip():
                    doc.add_paragraph(text.strip(), style=style)
                    text = ""
                _add_list(child, doc, ordered=(child.name == "ol"), level=level + 1)
            else:
                text += _get_text(child)
        if text.strip():
            doc.add_paragraph(text.strip(), style=style)


def _add_table(table_tag: Tag, doc: Document) -> None:
    """Add an HTML table to the document."""
    rows_data: list[list[str]] = []
    for tr in table_tag.find_all("tr"):
        cells = tr.find_all(["th", "td"])
        rows_data.append([_get_text(c) for c in cells])

    if not rows_data:
        return

    max_cols = max(len(r) for r in rows_data)
    if max_cols == 0:
        return

    table = doc.add_table(rows=len(rows_data), cols=max_cols)
    table.style = "Table Grid"

    for i, row_data in enumerate(rows_data):
        for j, cell_text in enumerate(row_data):
            table.rows[i].cells[j].text = cell_text
