"""
Image Processing Utilities

Provides utilities for image processing, encoding, and analysis for vision models.
"""

from agentflow_core.document_parsing.image_reader import ImageMetadata
from agentflow_core.document_parsing.native_parser import run_native_parser
from agentflow_core.image_formats import IMAGE_PROCESSING_TIMEOUT_SECONDS, MAX_IMAGE_SIZE


async def inspect_image_file_async(file_path: str, *, max_file_size: int = MAX_IMAGE_SIZE) -> ImageMetadata:
    """Inspect an image off the event loop with a bounded request wait."""
    result = await run_native_parser(
        "image_inspect", file_path, max_file_size=max_file_size, wall_seconds=IMAGE_PROCESSING_TIMEOUT_SECONDS
    )
    if (
        not isinstance(result, dict)
        or set(result) != {"width", "height", "format", "frame_count"}
        or any(type(result[key]) is not int or result[key] <= 0 for key in ("width", "height", "frame_count"))
        or not isinstance(result["format"], str)
    ):
        raise ValueError("Image parser returned invalid metadata")
    return ImageMetadata(**result)
