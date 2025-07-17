"""
Vision Types and Constants

Defines all vision-specific types, enums, and configuration constants.
"""

from enum import Enum
from typing import Dict, List, Optional, Any, Union, Literal
from pydantic import BaseModel, Field


class VisionDetailLevel(str, Enum):
    """OpenAI vision API detail levels."""
    LOW = "low"
    HIGH = "high"
    AUTO = "auto"


# Supported image formats for vision processing
SUPPORTED_IMAGE_FORMATS = {
    ".jpg", ".jpeg", ".png", ".webp", ".gif"
}

# File type mappings for vision
IMAGE_MIME_TYPES = {
    '.jpg': 'image/jpeg',
    '.jpeg': 'image/jpeg', 
    '.png': 'image/png',
    '.webp': 'image/webp',
    '.gif': 'image/gif'
}

# Size limits and thresholds
MAX_IMAGE_SIZE = 20 * 1024 * 1024  # 20MB max for vision API
AUTO_HIGH_DETAIL_SIZE_THRESHOLD = 1024  # Use high detail for images > 1024px
AUTO_HIGH_DETAIL_FILE_SIZE_THRESHOLD = 500_000  # Use high detail for files < 500KB


class VisionConfig(BaseModel):
    """Configuration for vision processing."""
    default_detail_level: VisionDetailLevel = VisionDetailLevel.AUTO
    auto_high_detail_size: int = AUTO_HIGH_DETAIL_SIZE_THRESHOLD
    auto_high_detail_file_size: int = AUTO_HIGH_DETAIL_FILE_SIZE_THRESHOLD
    max_image_size: int = MAX_IMAGE_SIZE
    supported_formats: set = Field(default_factory=lambda: SUPPORTED_IMAGE_FORMATS.copy())
    
    class Config:
        arbitrary_types_allowed = True


# Type aliases for better readability
VisionMessageContent = Union[str, List[Dict[str, Any]]]
ImageContentPart = Dict[str, Any]  # {"type": "image_url", "image_url": {...}}
TextContentPart = Dict[str, Any]   # {"type": "text", "text": "..."}

# Vision-specific file types from framework.models.enums
VISION_FILE_TYPES = {"jpg", "jpeg", "png", "webp", "gif"} 