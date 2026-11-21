"""Vision constants: the image format table and image resource limits."""

from typing import NamedTuple


class ImageFormat(NamedTuple):
    """One image format AgentFlow accepts as an attachment and forwards to vision models."""

    mime_type: str
    pillow_format: str


# The one image format table: extension -> MIME type and the only Pillow decoder allowed for it.
IMAGE_FORMATS: dict[str, ImageFormat] = {
    ".jpg": ImageFormat("image/jpeg", "JPEG"),
    ".jpeg": ImageFormat("image/jpeg", "JPEG"),
    ".png": ImageFormat("image/png", "PNG"),
    ".webp": ImageFormat("image/webp", "WEBP"),
}
VISION_FILE_TYPES = frozenset(IMAGE_FORMATS)

# Size limits and thresholds
MAX_IMAGE_SIZE = 20 * 1024 * 1024  # 20MB max for vision API
MAX_IMAGE_DIMENSION = 16_384
MAX_IMAGE_PIXELS = 40_000_000
MAX_IMAGE_FRAMES = 64
MAX_IMAGE_TOTAL_PIXELS = 64_000_000
IMAGE_PROCESSING_TIMEOUT_SECONDS = 10.0
AUTO_HIGH_DETAIL_SIZE_THRESHOLD = 1024  # Use high detail for images > 1024px
AUTO_HIGH_DETAIL_FILE_SIZE_THRESHOLD = 500_000  # Use high detail for files < 500KB

# One encoding of an attachment image for every provider, so a replayed image has the same bytes whichever model
# reads it. The long edge stays within Anthropic's recommended 1,568 px (and below its 2,000 px cap for requests that
# carry more than 20 images); the base64 size stays within Bedrock's 3.75 MB per-image limit, the strictest one.
NORMALIZED_IMAGE_MAX_EDGE = 1_568
NORMALIZED_IMAGE_MAX_ENCODED_BYTES = 3_700_000


class ProviderImageBudget(NamedTuple):
    """Attachment images one model request may carry, newest first; older ones are named, not sent."""

    max_images: int
    max_encoded_bytes: int


# The one table of provider image limits. Each budget leaves room inside the provider's request limits for
# view_file's per-step images (``framework.vision.file_views.MAX_TURN_IMAGES``) and the rest of the request.
PROVIDER_IMAGE_BUDGETS: dict[str, ProviderImageBudget] = {
    "anthropic": ProviderImageBudget(60, 20_000_000),  # 100 images, 32 MB per request
    "bedrock": ProviderImageBudget(4, 10_000_000),  # 20 images per request
    "openai": ProviderImageBudget(100, 30_000_000),  # 500 images, 50 MB per request
    "google": ProviderImageBudget(30, 8_000_000),  # 20 MB inline request
    "xai": ProviderImageBudget(20, 15_000_000),
    "openrouter": ProviderImageBudget(20, 15_000_000),  # routes to several upstreams; held to a common bound
}
