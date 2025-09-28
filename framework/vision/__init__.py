"""
Vision Module for AgentFlow

This module provides clean, organized vision processing capabilities including:
- Vision model detection and utilities
- Image processing and encoding
- Vision message formatting for OpenAI API
- Auto detail level detection

Usage:
    from framework.vision import (
        supports_vision_model,
        create_vision_message,
        get_default_vision_model
    )

    # Check if model supports vision
    if supports_vision_model("gpt-4o"):
        # Create vision message
        message = create_vision_message(text, file_contents, detail_level="auto")
"""

from framework.vision.image_utils import (
    ImageProcessor,
    determine_detail_level,
    encode_image_to_base64,
    get_image_mime_type,
    get_image_size,
    is_image_url,
)
from framework.vision.message_formatter import VisionMessageFormatter, create_vision_message
from framework.vision.models import (
    get_default_vision_model,
    get_vision_models,
    is_text_only_model,
    supports_vision_model,
)
from framework.vision.types import MAX_IMAGE_SIZE, SUPPORTED_IMAGE_FORMATS, VisionConfig, VisionDetailLevel

__all__ = [
    # Model utilities
    "supports_vision_model",
    "get_vision_models",
    "get_default_vision_model",
    "is_text_only_model",
    # Message formatting
    "create_vision_message",
    "VisionMessageFormatter",
    # Image processing
    "ImageProcessor",
    "get_image_size",
    "determine_detail_level",
    "encode_image_to_base64",
    "get_image_mime_type",
    "is_image_url",
    # Types and constants
    "VisionDetailLevel",
    "SUPPORTED_IMAGE_FORMATS",
    "MAX_IMAGE_SIZE",
    "VisionConfig",
]
