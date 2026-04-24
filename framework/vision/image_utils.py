"""
Image Processing Utilities

Provides utilities for image processing, encoding, and analysis for vision models.
"""

import base64
from functools import lru_cache
import os
from pathlib import Path
from urllib.parse import urlparse

from framework.logging.enhanced_logger import get_logger
from framework.vision.types import (
    AUTO_HIGH_DETAIL_FILE_SIZE_THRESHOLD,
    AUTO_HIGH_DETAIL_SIZE_THRESHOLD,
    IMAGE_MIME_TYPES,
    MAX_IMAGE_SIZE,
)

logger = get_logger()

# Sized to hold every attachment in a realistic multi-image conversation
# without evicting between turns. Worst case: 16 * MAX_IMAGE_SIZE * 1.33 ≈ 425 MB;
# typical images keep this well under 50 MB.
_ENCODE_CACHE_MAXSIZE = 16


class ImageProcessor:
    """Handles image processing operations for vision models."""

    @staticmethod
    def encode_to_base64(file_path: str) -> str | None:
        """
        Encode image file to base64 for vision API.

        Args:
            file_path: Path to image file

        Returns:
            Base64 encoded string or None if error
        """
        return encode_image_to_base64(file_path)

    @staticmethod
    def get_size(file_path: str) -> tuple[int, int]:
        """
        Get image dimensions.

        Args:
            file_path: Path to image file

        Returns:
            Tuple of (width, height)
        """
        return get_image_size(file_path)

    @staticmethod
    def get_mime_type(file_path: str) -> str:
        """
        Get MIME type for image file.

        Args:
            file_path: Path to image file

        Returns:
            MIME type string
        """
        return get_image_mime_type(file_path)

    @staticmethod
    def determine_detail(file_path: str, force_detail: str | None = None) -> str:
        """
        Determine appropriate detail level for image.

        Args:
            file_path: Path to image file
            force_detail: Force specific detail level

        Returns:
            Detail level ("low" or "high")
        """
        return determine_detail_level(file_path, force_detail)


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
        mtime_ns = os.stat(file_path).st_mtime_ns
        return _read_and_encode_base64(file_path, mtime_ns)
    except (ConnectionError, TimeoutError, ValueError, OSError) as e:
        logger.error(f"Error encoding image to base64: {e}")
        return None


def get_image_size(file_path: str) -> tuple[int, int]:
    """
    Get image dimensions using PIL.

    Args:
        file_path: Path to the image file

    Returns:
        Tuple of (width, height). Returns (1024, 1024) as fallback.
    """
    try:
        from PIL import Image
    except ImportError:
        logger.debug("PIL not available for image dimension detection")
        return (1024, 1024)
    try:
        with Image.open(file_path) as img:
            return img.size
    except (OSError, ValueError) as e:
        # Real decode/read failure — surface so it's diagnosable rather than
        # silently pretending the image is 1024x1024.
        logger.warning(f"Could not read image dimensions for {file_path}: {e}")
        return (1024, 1024)


def get_image_mime_type(file_path: str) -> str:
    """
    Get MIME type for image file based on extension.

    Args:
        file_path: Path to the image file

    Returns:
        MIME type string (defaults to 'image/jpeg')
    """
    ext = Path(file_path).suffix.lower()
    return IMAGE_MIME_TYPES.get(ext, "image/jpeg")


def determine_detail_level(file_path: str, force_detail: str | None = None) -> str:
    """
    Determine the appropriate detail level for an image.

    Args:
        file_path: Path to the image file
        force_detail: "low" or "high" to force; "auto" / None / anything
            else triggers size-based auto-detection.

    Returns:
        "low" or "high" detail level for OpenAI vision API
    """
    if force_detail in ("low", "high"):
        return force_detail

    try:
        width, height = get_image_size(file_path)
        file_size = os.path.getsize(file_path)
    except OSError:
        return "low"

    # Use high detail for large images or very small files (which are
    # likely simple graphics that benefit from closer inspection).
    if (
        width > AUTO_HIGH_DETAIL_SIZE_THRESHOLD
        or height > AUTO_HIGH_DETAIL_SIZE_THRESHOLD
        or file_size < AUTO_HIGH_DETAIL_FILE_SIZE_THRESHOLD
    ):
        return "high"
    return "low"


def is_image_url(url: str) -> bool:
    """
    Check if a URL points to an image.

    Args:
        url: URL to check

    Returns:
        True if URL appears to be an image
    """
    try:
        parsed = urlparse(url)
        # Check if it looks like an image URL
        image_extensions = (".jpg", ".jpeg", ".png", ".webp", ".gif")
        return parsed.path.lower().endswith(image_extensions) or "image" in url.lower()
    except (ConnectionError, TimeoutError, ValueError, OSError):
        return False


def validate_image_file(file_path: str) -> bool:
    """
    Validate that an image file is suitable for vision processing.

    Args:
        file_path: Path to the image file

    Returns:
        True if file is valid for vision processing
    """
    try:
        # Check file exists
        if not os.path.exists(file_path):
            return False

        # Check file size
        file_size = os.path.getsize(file_path)
        if file_size > MAX_IMAGE_SIZE:
            logger.warning(f"Image too large for vision API: {file_size:,} bytes")
            return False

        # Check file extension
        ext = Path(file_path).suffix.lower()
        if ext not in IMAGE_MIME_TYPES:
            logger.warning(f"Unsupported image format: {ext}")
            return False

        return True

    except (ConnectionError, TimeoutError, ValueError, OSError) as e:
        logger.error(f"Error validating image file: {e}")
        return False
