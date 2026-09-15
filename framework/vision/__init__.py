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
        get_default_vision_model,
    )

    # Check if model supports vision
    if supports_vision_model("gpt-4o"):
        # Create vision message
        message = create_vision_message(text, file_contents, detail_level="auto")
"""

from framework.vision.content_parts import (
    content_has_media,
    content_text_length,
    extract_text_from_content,
)
from framework.vision.image_utils import (
    determine_detail_level,
    encode_image_to_base64,
    get_image_mime_type,
    is_image_url,
)
from framework.vision.message_formatter import create_vision_message, is_ready_vision_file, is_vision_file
from framework.vision.models import get_default_vision_model, supports_vision_model

__all__ = [
    # Model utilities
    "supports_vision_model",
    "get_default_vision_model",
    # Message formatting
    "create_vision_message",
    "is_vision_file",
    "is_ready_vision_file",
    # Image processing
    "determine_detail_level",
    "encode_image_to_base64",
    "get_image_mime_type",
    "is_image_url",
    # Content-part inspection
    "content_has_media",
    "extract_text_from_content",
    "content_text_length",
]
