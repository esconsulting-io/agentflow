"""Shared PowerPoint extraction for knowledge bases and chat attachments."""

import asyncio
from collections.abc import Iterable
import zipfile

from framework.knowledge.sources import slide_package
from framework.logging.enhanced_logger import get_logger
from framework.utils.async_tasks import await_cancellation_safe
from framework.utils.timeout_utils import run_with_timeout

logger = get_logger()


async def read_powerpoint(file_path: str) -> tuple[str, dict]:
    """
    Reads a PowerPoint file and returns its text content with metadata.

    Requires python-pptx - will fail if not installed.
    """

    def read_sync() -> tuple[str, dict]:
        from pptx import Presentation
        from pptx.chart.series import XySeries
        from pptx.enum.shapes import MSO_SHAPE_TYPE
        from pptx.shapes.autoshape import Shape
        from pptx.shapes.base import BaseShape
        from pptx.shapes.graphfrm import GraphicFrame
        from pptx.shapes.group import GroupShape

        with zipfile.ZipFile(file_path) as package:
            slide_package.validate_package_directory(package, max_bytes=slide_package.MAX_PACKAGE_BYTES)
        presentation = Presentation(file_path)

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

            slide_text = f"\n=== SLIDE {slide_idx + 1}: {slide_metadata['layout_name']} ===\n" + "\n".join(
                slide_content
            )
            content_parts.append(slide_text)
            metadata["slide_spans"].append((slide_idx + 1, offset, offset + len(slide_text)))
            offset += len(slide_text) + 2
            metadata["slides"].append(slide_metadata)

        content = "\n\n".join(content_parts)
        logger.debug(f"Extracted content from PowerPoint: {len(content)} chars, {len(presentation.slides)} slides")

        return content, metadata

    async def read_owned() -> tuple[str, dict]:
        # Timeout/cancellation cannot stop a thread. Retain its file and CPU
        # capacity ownership until parsing exits, as the render stages do.
        return await await_cancellation_safe(asyncio.to_thread(read_sync))

    return await await_cancellation_safe(run_with_timeout(read_owned, timeout_type="general", wrap_errors=False))
