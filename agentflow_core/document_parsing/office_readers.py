"""Synchronous local Office readers. Loaded only after worker resource limits are installed."""

from collections import Counter
from collections.abc import Iterable, Iterator
from pathlib import Path
from typing import Any
import zipfile

import docx
from docx.document import Document as DocxDocument
from docx.oxml.ns import qn
from docx.oxml.table import CT_Tbl
from docx.oxml.text.paragraph import CT_P
from docx.oxml.xmlchemy import BaseOxmlElement
from docx.table import Table, _Cell
from docx.text.paragraph import Paragraph
import pptx
from pptx.chart.series import XySeries
from pptx.enum.shapes import MSO_SHAPE_TYPE
from pptx.shapes.autoshape import Shape
from pptx.shapes.base import BaseShape
from pptx.shapes.graphfrm import GraphicFrame
from pptx.shapes.group import GroupShape

from agentflow_core.document_parsing.office_package import (
    OfficePackageError,
    validate_office_file,
    validate_package_directory,
)
from agentflow_core.document_parsing.preview import (
    MAX_PREVIEW_COLUMNS,
    MAX_PREVIEW_ROWS,
    MAX_TEXT_LENGTH,
    _mark_preview_truncated,
    _preview_display_frame,
    truncate_context_text,
)
from agentflow_core.document_parsing.slide_errors import SlidePreparationError


def _document_blocks(container: BaseOxmlElement, parent: DocxDocument | _Cell) -> Iterator[Paragraph | Table]:
    """Unwrap selected block content, excluding control properties and unused choices."""
    for element in container:
        if isinstance(element, CT_P):
            yield Paragraph(element, parent)
        elif isinstance(element, CT_Tbl):
            yield Table(element, parent)
        elif element.tag == qn("w:sdt"):
            selected = element.find(qn("w:sdtContent"))
            if selected is not None:
                yield from _document_blocks(selected, parent)


def _read_docx_sync(file_path: str, *, package_max_bytes: int) -> tuple[str, dict]:
    validate_office_file(file_path, max_bytes=package_max_bytes)
    doc = docx.Document(file_path)
    table_number = 0

    def block_text(container: BaseOxmlElement, parent: DocxDocument | _Cell) -> str:
        nonlocal table_number
        text_parts = []
        for block in _document_blocks(container, parent):
            if isinstance(block, Paragraph):
                text = block.text.strip()
                if not text:
                    continue
                style = block.style
                style_name = style.name if style is not None else None
                if style_name is not None and style_name.startswith("Heading"):
                    text_parts.append(f"\n\n## {text}\n\n")
                else:
                    text_parts.append(text)
            else:
                table_number += 1
                text_parts.append(f"\n\n--- Table {table_number} ---\n")
                for row_number, row in enumerate(block.rows, 1):
                    if any(cell.xpath("./w:tbl|./w:sdt") for cell in row._tr.tc_lst):
                        # Multiline cell blocks need coordinates; flattening them into
                        # pipe-separated columns loses their order and ownership.
                        column = row.grid_cols_before + 1
                        for element in row._tr.tc_lst:
                            cell = _Cell(element, block)
                            text = block_text(element, cell)
                            span = cell.grid_span
                            if text:
                                label = f"column {column}" if span == 1 else f"columns {column}-{column + span - 1}"
                                text_parts.append(f"Row {row_number}, {label}:\n{text}")
                            column += span
                    else:
                        row_cells = [cell.text.strip() for cell in row.cells]
                        if any(row_cells):
                            text_parts.append(" | ".join(row_cells))
                text_parts.append("\n")
        return "\n".join(text_parts)

    return block_text(doc.element.body, doc), {}


def _read_excel_sync(file_path: str, max_rows: int | None = 1000, *, package_max_bytes: int) -> tuple[str, dict]:
    import pandas as pd  # noqa: PLC0415  # LAYER-1[parser-worker]: only workbooks need pandas; Word and PowerPoint readers share this module

    validate_office_file(file_path, max_bytes=package_max_bytes)
    # Read all sheets
    all_sheets = pd.read_excel(file_path, sheet_name=None, nrows=max_rows)

    return _format_excel_sheets(all_sheets)


def _format_excel_sheets(all_sheets: dict[str, Any]) -> tuple[str, dict]:
    content_parts = []
    metadata = {"sheet_count": len(all_sheets), "sheet_names": list(all_sheets), "sheets": []}

    for sheet_name, df in all_sheets.items():
        # Skip empty sheets
        if df.empty:
            continue

        sheet_metadata = {
            "sheet_name": sheet_name,
            "rows": len(df),
            "columns": len(df.columns),
            "column_names": list(df.columns),
        }

        # One compact CSV line per row (header included): unlike ``to_string``,
        # rows are not padded to the widest cell, so chunk windows hold whole rows.
        sheet_content = [f"\n=== SHEET: {sheet_name} ==="]
        sheet_content.append(f"Dimensions: {len(df)} rows × {len(df.columns)} columns")
        sheet_content.append("\nData:")
        sheet_content.append(df.to_csv(index=False).rstrip("\n"))

        content_parts.append("\n".join(sheet_content))
        metadata["sheets"].append(sheet_metadata)

    content = "\n\n".join(content_parts)

    return content, metadata


def presentation_style(file_path: str) -> dict:
    """Collect explicit native styling from visible slides of a preflighted PowerPoint."""
    deck = pptx.Presentation(file_path)
    width, height = deck.slide_width, deck.slide_height
    if not width or not height:
        raise ValueError("Missing presentation dimensions")
    slides = [s for s in deck.slides if s.element.get("show") not in ("0", "false")]
    if not 1 <= len(slides) <= 60:
        raise SlidePreparationError("Use a reference with 1–60 visible slides")
    colors: Counter[str] = Counter()
    fonts: Counter[str] = Counter()
    layouts = []
    for slide in slides:
        frames = []
        for shape in slide.shapes:
            if shape.element.xpath(".//p:cNvPr[@hidden='1' or @hidden='true']"):
                continue
            frame = [shape.left, shape.top, shape.width, shape.height]
            if None in frame:
                continue
            presets = shape.element.xpath(".//a:prstGeom/@prst")
            sizes = shape.element.xpath(".//a:rPr/@sz")
            frames.append(
                {
                    "kind": str(presets[0]) if presets else str(shape.shape_type).split()[0],
                    "box": [round(v / dim, 4) for v, dim in zip(frame, (width, height) * 2, strict=True)],
                    "pt": sorted({int(size) / 100 for size in sizes}),
                }
            )
        layouts.append(frames)
        for color in slide.element.xpath(".//a:srgbClr/@val"):
            colors[str(color)] += 1
        for run in slide.element.xpath(".//a:r[a:t]"):
            if run.findtext("{http://schemas.openxmlformats.org/drawingml/2006/main}t", "").strip():
                fonts.update(map(str, run.xpath("./a:rPr/a:latin/@typeface")))
    return {
        "total": len(slides),
        "layouts": layouts,
        "colors": [c for c, _ in colors.most_common(12)],
        "fonts": [f for f, _ in fonts.most_common(6)],
    }


def _read_powerpoint_sync(file_path: str, *, package_max_bytes: int) -> tuple[str, dict]:

    with zipfile.ZipFile(file_path) as package:
        try:
            validate_package_directory(package, max_bytes=package_max_bytes, format_name="PowerPoint")
        except OfficePackageError as exc:
            raise SlidePreparationError(str(exc)) from exc
    presentation = pptx.Presentation(file_path)

    content_parts = []
    metadata = {"slide_count": len(presentation.slides), "slides": [], "slide_spans": []}
    offset = 0

    def shape_text(shapes: Iterable[BaseShape]) -> list[str]:
        parts = []
        for shape in shapes:
            if isinstance(shape, GroupShape):
                parts.extend(shape_text(shape.shapes))
            elif isinstance(shape, GraphicFrame) and shape.has_table:
                for row in shape.table.rows:
                    cells = [cell.text.strip() for cell in row.cells]
                    if any(cells):
                        parts.append(" | ".join(cells))
            elif isinstance(shape, GraphicFrame) and shape.has_chart:
                chart = shape.chart
                parts.append("[Chart data: raw stored values, before display formatting]")
                if chart.has_title:
                    parts.append(chart.chart_title.text_frame.text)
                for plot in chart.plots:
                    labels = [" / ".join(levels) for levels in plot.categories.flattened_labels]
                    for series in plot.series:
                        parts.append(f"Series: {series.name}")
                        if isinstance(series, XySeries):
                            parts.append("[XY/bubble chart: X coordinates and bubble sizes are not extracted]")
                        for index, value in enumerate(series.values):
                            label = labels[index] if index < len(labels) else f"Point {index + 1}"
                            parts.append(f"{label}: {value if value is not None else '[missing]'}")
            elif shape.shape_type == MSO_SHAPE_TYPE.PICTURE:
                parts.append("[Image: visual contents have not been extracted]")
            elif isinstance(shape, GraphicFrame):
                parts.append("[Diagram: visual contents have not been extracted]")
            elif isinstance(shape, Shape) and shape.text.strip():
                parts.append(shape.text.strip())
        return parts

    for slide_idx, slide in enumerate(presentation.slides):
        slide_content = shape_text(slide.shapes)
        if slide.has_notes_slide and slide.notes_slide.notes_text_frame:
            notes = slide.notes_slide.notes_text_frame.text.strip()
            if notes:
                slide_content.append(f"[Speaker Notes: {notes}]")
        slide_metadata = {
            "slide_number": slide_idx + 1,
            "layout_name": (slide.slide_layout.name if slide.slide_layout else "Unknown"),
        }

        slide_text = f"\n=== SLIDE {slide_idx + 1}: {slide_metadata['layout_name']} ===\n" + "\n".join(slide_content)
        content_parts.append(slide_text)
        metadata["slide_spans"].append((slide_idx + 1, offset, offset + len(slide_text)))
        offset += len(slide_text) + 2
        metadata["slides"].append(slide_metadata)

    content = "\n\n".join(content_parts)

    return content, metadata


def _read_excel_preview_sync(file_path: str, *, package_max_bytes: int) -> dict:
    import pandas as pd  # noqa: PLC0415  # LAYER-1[parser-worker]: only workbooks need pandas; Word and PowerPoint readers share this module

    validate_office_file(file_path, max_bytes=package_max_bytes)
    excel_file = pd.ExcelFile(file_path)
    try:
        return _format_excel_preview(excel_file, file_path)
    finally:
        excel_file.close()


def _read_excel_snapshot_sync(file_path: str, *, package_max_bytes: int) -> tuple[str, dict]:
    import pandas as pd  # noqa: PLC0415  # LAYER-1[parser-worker]: only workbooks need pandas; Word and PowerPoint readers share this module

    validate_office_file(file_path, max_bytes=package_max_bytes)
    with pd.ExcelFile(file_path) as excel_file:
        full_text, _ = _format_excel_sheets(pd.read_excel(excel_file, sheet_name=None, nrows=None))
        # Keep the bounded preview's independent type inference, sharing the already opened workbook.
        preview = _format_excel_preview(excel_file, file_path)
    return full_text, {"preview": preview}


def _format_excel_preview(excel_file: Any, file_path: str) -> dict:
    import pandas as pd  # noqa: PLC0415  # LAYER-1[parser-worker]: only workbooks need pandas; Word and PowerPoint readers share this module

    text_parts = [f"Excel File: {Path(file_path).name}"]

    sheet_names = excel_file.sheet_names[:3]
    preview_truncated = len(excel_file.sheet_names) > 3
    for sheet_name in sheet_names:
        # Read the header alone first so the column budget is known
        # before any cell values are materialized. ``usecols``
        # rejects out-of-bounds indices, so it is only narrowed to
        # what the sheet actually has.
        header = pd.read_excel(excel_file, sheet_name=sheet_name, nrows=0)
        column_budget = min(len(header.columns), MAX_PREVIEW_COLUMNS)
        df = pd.read_excel(
            excel_file,
            sheet_name=sheet_name,
            nrows=MAX_PREVIEW_ROWS + 1,
            usecols=range(column_budget) if column_budget else None,
        )
        preview_truncated = preview_truncated or len(df) > MAX_PREVIEW_ROWS or len(header.columns) > MAX_PREVIEW_COLUMNS
        text_parts.append(f"\n--- Sheet: {sheet_name} ---")
        text_parts.append(_preview_display_frame(df.head(MAX_PREVIEW_ROWS)).to_string(index=False))
        if len(header.columns) > MAX_PREVIEW_COLUMNS:
            text_parts.append(f"[... {len(header.columns) - MAX_PREVIEW_COLUMNS} more columns ...]")

    if len(excel_file.sheet_names) > 3:
        text_parts.append(f"\n[... {len(excel_file.sheet_names) - 3} more sheets ...]")

    raw_text = "\n".join(text_parts)
    text = truncate_context_text(raw_text)

    return _mark_preview_truncated(
        {
            "text": text,
            "structured": {"sheets": excel_file.sheet_names},
            "summary": f"Excel file with {len(excel_file.sheet_names)} sheets",
        },
        preview_truncated or len(raw_text) > MAX_TEXT_LENGTH,
    )
