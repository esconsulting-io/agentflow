"""
Image Processing Utilities

Provides utilities for image processing, encoding, and analysis for vision models.
"""

from framework.document_parsing.image_reader import (
    ImageMetadata as ImageMetadata,
    detail_for_image as detail_for_image,
    get_image_mime_type as get_image_mime_type,
    inspect_image_file as inspect_image_file,
    normalized_image as normalized_image,
)
from framework.document_parsing.native_parser import run_native_parser
from framework.vision.types import (
    AUTO_HIGH_DETAIL_FILE_SIZE_THRESHOLD as AUTO_HIGH_DETAIL_FILE_SIZE_THRESHOLD,
    AUTO_HIGH_DETAIL_SIZE_THRESHOLD as AUTO_HIGH_DETAIL_SIZE_THRESHOLD,
    IMAGE_FORMATS as IMAGE_FORMATS,
    IMAGE_PROCESSING_TIMEOUT_SECONDS,
    MAX_IMAGE_DIMENSION as MAX_IMAGE_DIMENSION,
    MAX_IMAGE_FRAMES as MAX_IMAGE_FRAMES,
    MAX_IMAGE_PIXELS as MAX_IMAGE_PIXELS,
    MAX_IMAGE_SIZE,
    MAX_IMAGE_TOTAL_PIXELS as MAX_IMAGE_TOTAL_PIXELS,
    NORMALIZED_IMAGE_MAX_EDGE as NORMALIZED_IMAGE_MAX_EDGE,
    NORMALIZED_IMAGE_MAX_ENCODED_BYTES as NORMALIZED_IMAGE_MAX_ENCODED_BYTES,
)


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
