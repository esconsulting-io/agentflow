"""
Vision Types and Constants

Defines vision-specific type aliases and constants.
"""

from typing import Any

# Supported image formats for vision processing
SUPPORTED_IMAGE_FORMATS = {".jpg", ".jpeg", ".png", ".webp", ".gif"}

# File type mappings for vision
IMAGE_MIME_TYPES = {
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".webp": "image/webp",
    ".gif": "image/gif",
}

# Size limits and thresholds
MAX_IMAGE_SIZE = 20 * 1024 * 1024  # 20MB max for vision API
MAX_IMAGE_DIMENSION = 16_384
MAX_IMAGE_PIXELS = 40_000_000
MAX_IMAGE_FRAMES = 64
MAX_IMAGE_TOTAL_PIXELS = 64_000_000
IMAGE_PROCESSING_TIMEOUT_SECONDS = 10.0
AUTO_HIGH_DETAIL_SIZE_THRESHOLD = 1024  # Use high detail for images > 1024px
AUTO_HIGH_DETAIL_FILE_SIZE_THRESHOLD = 500_000  # Use high detail for files < 500KB


# Type aliases for better readability
VisionMessageContent = str | list[dict[str, Any]]
ImageContentPart = dict[str, Any]  # {"type": "image_url", "image_url": {...}}
TextContentPart = dict[str, Any]  # {"type": "text", "text": "..."}

VISION_FILE_TYPES = SUPPORTED_IMAGE_FORMATS
