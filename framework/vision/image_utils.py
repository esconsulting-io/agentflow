"""
Image Processing Utilities

Provides utilities for image processing, encoding, and analysis for vision models.
"""

import base64
from functools import lru_cache
from pathlib import Path

from framework.document_parsing.image_reader import (
    ImageMetadata as ImageMetadata,
    detail_for_image as detail_for_image,
    get_image_mime_type as get_image_mime_type,
    inspect_image_file as inspect_image_file,
    normalized_image as normalized_image,
)
from framework.document_parsing.native_parser import run_native_parser
from framework.logging.enhanced_logger import get_logger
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

logger = get_logger()

# Sized to hold every attachment in a realistic multi-image conversation
# without evicting between turns. Worst case: 16 * MAX_IMAGE_SIZE * 1.33 ≈ 425 MB;
# typical images keep this well under 50 MB.
_ENCODE_CACHE_MAXSIZE = 16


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


@lru_cache(maxsize=_ENCODE_CACHE_MAXSIZE)
def _read_and_encode_base64(file_path: str, mtime_ns: int) -> str:
    """Read and base64-encode the file. Cached on (path, mtime_ns) so the same
    attachment re-used across turns re-uses the encoded bytes. ``mtime_ns`` is a
    cache-busting key, not an input to the encoding — if the file is overwritten
    its mtime changes and the next call misses the cache and re-reads."""
    del mtime_ns  # cache-key only
    with open(file_path, "rb") as image_file:
        return base64.b64encode(image_file.read()).decode("utf-8")


def encode_image_to_base64(file_path: str) -> str | None:
    """
    Encode image file to base64 string for OpenAI vision API.

    Args:
        file_path: Path to the image file

    Returns:
        Base64 encoded string or None if error
    """
    try:
        mtime_ns = Path(file_path).stat().st_mtime_ns
        return _read_and_encode_base64(file_path, mtime_ns)
    except (ValueError, OSError) as e:
        logger.error(f"Error encoding image to base64: {e}")
        return None


def validate_image_file(file_path: str) -> bool:
    """
    Validate that an image file is suitable for vision processing.

    Args:
        file_path: Path to the image file

    Returns:
        True if file is valid for vision processing
    """
    try:
        inspect_image_file(file_path)
        return True
    except (ValueError, OSError):
        logger.warning(f"Image file failed validation: {file_path}")
        return False
