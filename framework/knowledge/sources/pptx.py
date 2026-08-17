"""PowerPoint text extraction for knowledge ingestion (.pptx)."""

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

        presentation = Presentation(file_path)

        content_parts = []
        metadata = {"slide_count": len(presentation.slides), "slides": []}

        for slide_idx, slide in enumerate(presentation.slides):
            slide_content = []
            slide_metadata = {
                "slide_number": slide_idx + 1,
                "layout_name": (slide.slide_layout.name if slide.slide_layout else "Unknown"),
            }

            # Extract text from shapes
            for shape in slide.shapes:
                if hasattr(shape, "text") and shape.text.strip():
                    slide_content.append(shape.text.strip())

            # Extract notes if available
            if slide.has_notes_slide and slide.notes_slide.notes_text_frame:
                notes_text = slide.notes_slide.notes_text_frame.text.strip()
                if notes_text:
                    slide_content.append(f"[Speaker Notes: {notes_text}]")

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
