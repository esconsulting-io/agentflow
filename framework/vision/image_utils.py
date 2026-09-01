"""
Image Processing Utilities

Provides utilities for image processing, encoding, and analysis for vision models.
"""

import base64
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from urllib.parse import urlparse
import warnings

from PIL import Image

from framework.logging.enhanced_logger import get_logger
from framework.utils.timeout_utils import run_with_timeout
from framework.vision.types import (
    AUTO_HIGH_DETAIL_FILE_SIZE_THRESHOLD,
    AUTO_HIGH_DETAIL_SIZE_THRESHOLD,
    IMAGE_MIME_TYPES,
    IMAGE_PROCESSING_TIMEOUT_SECONDS,
    MAX_IMAGE_DIMENSION,
    MAX_IMAGE_FRAMES,
    MAX_IMAGE_PIXELS,
    MAX_IMAGE_SIZE,
    MAX_IMAGE_TOTAL_PIXELS,
)

logger = get_logger()

# Sized to hold every attachment in a realistic multi-image conversation
# without evicting between turns. Worst case: 16 * MAX_IMAGE_SIZE * 1.33 ≈ 425 MB;
# typical images keep this well under 50 MB.
_ENCODE_CACHE_MAXSIZE = 16

_PIL_FORMAT_BY_EXTENSION = {
    ".jpg": "JPEG",
    ".jpeg": "JPEG",
    ".png": "PNG",
    ".webp": "WEBP",
    ".gif": "GIF",
}


@dataclass(frozen=True, slots=True)
class ImageMetadata:
    """Validated metadata for an image that is safe to forward to vision."""

    width: int
    height: int
    format: str
    frame_count: int


def inspect_image_file(file_path: str, *, max_file_size: int = MAX_IMAGE_SIZE) -> ImageMetadata:
    """Decode and validate an image within AgentFlow's resource ceilings.

    The extension selects the only Pillow decoder allowed for the file. Header
    checks run before pixel allocation, then ``verify`` and ``load`` reject
    malformed or truncated content before it can be forwarded to a provider.
    """
    path = Path(file_path)
    if not path.exists():
        raise ValueError("Image file does not exist")

    file_size = path.stat().st_size
    if file_size <= 0:
        raise ValueError("Image file is empty")
    if file_size > max_file_size:
        raise ValueError(f"Image exceeds the {max_file_size:,}-byte limit")

    expected_format = _PIL_FORMAT_BY_EXTENSION.get(path.suffix.lower())
    if expected_format is None:
        raise ValueError("Unsupported image format")

    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(path, formats=[expected_format]) as image:
                width, height = image.size
                format_name = image.format or "unknown"
                frame_count = int(getattr(image, "n_frames", 1))

                if format_name != expected_format:
                    raise ValueError("Image content does not match its file extension")
                if width <= 0 or height <= 0:
                    raise ValueError("Image dimensions must be positive")
                if width > MAX_IMAGE_DIMENSION or height > MAX_IMAGE_DIMENSION:
                    raise ValueError(f"Image dimensions exceed {MAX_IMAGE_DIMENSION:,} pixels")

                pixels_per_frame = width * height
                if pixels_per_frame > MAX_IMAGE_PIXELS:
                    raise ValueError(f"Image exceeds the {MAX_IMAGE_PIXELS:,}-pixel limit")
                if frame_count <= 0 or frame_count > MAX_IMAGE_FRAMES:
                    raise ValueError(f"Image exceeds the {MAX_IMAGE_FRAMES}-frame limit")
                if pixels_per_frame * frame_count > MAX_IMAGE_TOTAL_PIXELS:
                    raise ValueError(f"Image exceeds the {MAX_IMAGE_TOTAL_PIXELS:,}-total-pixel limit")

                image.verify()

            # ``verify`` intentionally invalidates its image object. Reopen and
            # decode every accepted frame so truncated pixel data cannot pass a
            # header-only check and reach the vision provider.
            with Image.open(path, formats=[expected_format]) as image:
                for frame_index in range(frame_count):
                    image.seek(frame_index)
                    image.load()

    except Exception as exc:  # noqa: BLE001 - the untrusted decoder boundary must fail closed
        raise ValueError("Invalid or unsafe image file") from exc

    return ImageMetadata(width=width, height=height, format=format_name, frame_count=frame_count)


async def inspect_image_file_async(file_path: str, *, max_file_size: int = MAX_IMAGE_SIZE) -> ImageMetadata:
    """Inspect an image off the event loop with a bounded request wait."""
    return await run_with_timeout(
        inspect_image_file,
        file_path,
        max_file_size=max_file_size,
        timeout=IMAGE_PROCESSING_TIMEOUT_SECONDS,
        timeout_type="file_operations",
        wrap_errors=False,
    )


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
        metadata = inspect_image_file(file_path)
        return (metadata.width, metadata.height)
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
        file_size = Path(file_path).stat().st_size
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
        inspect_image_file(file_path)
        return True
    except (ConnectionError, TimeoutError, ValueError, OSError):
        logger.warning(f"Image file failed validation: {file_path}")
        return False


async def validate_image_file_async(file_path: str) -> bool:
    """Validate image contents without blocking the request event loop."""
    try:
        await inspect_image_file_async(file_path)
        return True
    except (ConnectionError, TimeoutError, ValueError, OSError):
        logger.warning(f"Image file failed validation: {file_path}")
        return False
