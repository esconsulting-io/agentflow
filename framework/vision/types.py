"""Vision constants: supported image formats and image resource limits."""

# The only image extensions forwarded to vision models, with their MIME types.
IMAGE_MIME_TYPES = {
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".webp": "image/webp",
    ".gif": "image/gif",
}
VISION_FILE_TYPES = frozenset(IMAGE_MIME_TYPES)

DEFAULT_VISION_MODEL = "openai/gpt-5.4"

# Size limits and thresholds
MAX_IMAGE_SIZE = 20 * 1024 * 1024  # 20MB max for vision API
MAX_IMAGE_DIMENSION = 16_384
MAX_IMAGE_PIXELS = 40_000_000
MAX_IMAGE_FRAMES = 64
MAX_IMAGE_TOTAL_PIXELS = 64_000_000
IMAGE_PROCESSING_TIMEOUT_SECONDS = 10.0
AUTO_HIGH_DETAIL_SIZE_THRESHOLD = 1024  # Use high detail for images > 1024px
AUTO_HIGH_DETAIL_FILE_SIZE_THRESHOLD = 500_000  # Use high detail for files < 500KB
