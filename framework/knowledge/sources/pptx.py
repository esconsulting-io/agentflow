"""PowerPoint text extraction for knowledge ingestion (.pptx)."""

from collections.abc import Iterable

from framework.logging.enhanced_logger import get_logger
from framework.utils.timeout_utils import run_with_timeout

logger = get_logger()


async def read_powerpoint(file_path: str) -> tuple[str, dict]:
    """
    Reads a PowerPoint file and returns its text content with metadata.

    Requires python-pptx - will fail if not installed.
    """

    def read_sync() -> tuple[str, dict]:
        from pptx import Presentation
        from pptx.shapes.autoshape import Shape
        from pptx.shapes.base import BaseShape
        from pptx.shapes.graphfrm import GraphicFrame
        from pptx.shapes.group import GroupShape

        presentation = Presentation(file_path)

        content_parts = []
        metadata = {"slide_count": len(presentation.slides), "slides": []}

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
                elif isinstance(shape, Shape) and shape.text.strip():
                    parts.append(shape.text.strip())
            return parts

        for slide_idx, slide in enumerate(presentation.slides):
            slide_content = shape_text(slide.shapes)
            slide_metadata = {
                "slide_number": slide_idx + 1,
                "layout_name": (slide.slide_layout.name if slide.slide_layout else "Unknown"),
            }

            if slide_content:
                slide_text = f"\n=== SLIDE {slide_idx + 1}: {slide_metadata['layout_name']} ===\n" + "\n".join(
                    slide_content
                )
                content_parts.append(slide_text)
                metadata["slides"].append(slide_metadata)

        content = "\n\n".join(content_parts)
        logger.debug(f"Extracted content from PowerPoint: {len(content)} chars, {len(presentation.slides)} slides")

        return content, metadata

    return await run_with_timeout(
        read_sync,
        timeout_type="general",
        wrap_errors=False,
    )
