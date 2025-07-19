"""
Vision Message Formatter

Handles creation of OpenAI-compatible vision messages with text and images.
"""

from typing import List, Dict, Any, Optional, Union
from pathlib import Path

from .types import VisionMessageContent, ImageContentPart, TextContentPart, VISION_FILE_TYPES
from .image_utils import (
    encode_image_to_base64, 
    get_image_mime_type,
    determine_detail_level,
    validate_image_file,
    is_image_url
)
from .models import supports_vision_model
from ..models.enums import FileType
from ..logging.enhanced_logger import get_logger

logger = get_logger()


class VisionMessageFormatter:
    """Handles formatting of vision messages for OpenAI API."""
    
    def __init__(self, default_detail: str = "auto"):
        """
        Initialize formatter with default settings.
        
        Args:
            default_detail: Default detail level for images
        """
        self.default_detail = default_detail
    
    def create_message(
        self,
        text: str,
        file_contents: List[Dict[str, Any]],
        has_vision_model: bool,
        image_detail: str = "auto"
    ) -> VisionMessageContent:
        """
        Create message content for vision models when images are present.
        
        Args:
            text: Text message content
            file_contents: List of file attachments with metadata
            has_vision_model: Whether using a vision-capable model
            image_detail: Detail level for images ("low", "high", "auto")
            
        Returns:
            String for text-only or list of content parts for vision
        """
        return create_vision_message(text, file_contents, has_vision_model, image_detail)
    
    def create_image_content(
        self,
        file_content: Dict[str, Any],
        detail_level: str = "auto"
    ) -> Optional[ImageContentPart]:
        """
        Create image content part for OpenAI vision API.
        
        Args:
            file_content: File attachment content with metadata
            detail_level: Detail level for the image
            
        Returns:
            Image content dict or None if error
        """
        return create_image_content(file_content, detail_level)


def create_vision_message(
    text: str, 
    file_contents: List[Dict[str, Any]], 
    has_vision_model: bool,
    image_detail: str = "auto"
) -> VisionMessageContent:
    """
    Create message content for vision models when images are present.
    
    Args:
        text: Text message content
        file_contents: List of file attachments with metadata
        has_vision_model: Whether using a vision-capable model
        image_detail: Detail level for images ("low", "high", "auto")
        
    Returns:
        String for fallback or list of content parts for vision
    """
    # Check if we have images and can use vision
    has_images = any(
        content.get("metadata", {}).get("file_type") in [
            FileType.JPG.value, FileType.JPEG.value, 
            FileType.PNG.value, FileType.WEBP.value
        ]
        for content in file_contents
    )
    
    if not has_vision_model or not has_images:
        # Fallback to text-based formatting for non-vision models or no images
        from ..prompts import format_file_attachments, format_single_file_attachment
        
        if len(file_contents) == 1:
            return format_single_file_attachment(file_contents[0], text)
        else:
            return format_file_attachments(file_contents, text)
    
    # Create vision-compatible message content
    content_parts: List[Union[TextContentPart, ImageContentPart]] = [
        {"type": "text", "text": text}
    ]
    
    # Group attachments by type
    image_attachments = []
    text_attachments = []
    
    for file_content in file_contents:
        metadata = file_content.get("metadata", {})
        file_type = metadata.get("file_type", "")
        
        if file_type in [FileType.JPG.value, FileType.JPEG.value, FileType.PNG.value, FileType.WEBP.value]:
            image_attachments.append(file_content)
        else:
            text_attachments.append(file_content)
    
    # Process all images with the specified detail level
    for file_content in image_attachments:
        image_content = create_image_content(file_content, image_detail)
        if image_content:
            content_parts.append(image_content)
    
    # Add text attachments using existing formatting
    if text_attachments:
        from ..prompts import format_file_attachments, format_single_file_attachment
        
        if len(text_attachments) == 1:
            text_content = format_single_file_attachment(text_attachments[0], "")
        else:
            text_content = format_file_attachments(text_attachments, "")
        
        # Append to the existing text content
        content_parts[0]["text"] += f"\n\n{text_content}"
    
    return content_parts


def create_image_content(
    file_content: Dict[str, Any], 
    detail_level: str = "auto"
) -> Optional[ImageContentPart]:
    """
    Create image content part for OpenAI vision API.
    
    Args:
        file_content: File attachment content with metadata
        detail_level: Detail level ("low", "high", "auto")
    
    Returns:
        Image content dict or None if error
    """
    try:
        metadata = file_content.get("metadata", {})
        
        # Check if this is a URL reference first
        url = metadata.get("url")
        if url and is_image_url(url):
            # URL-based image
            detail = detail_level if detail_level in ["low", "high"] else "low"
            return {
                "type": "image_url",
                "image_url": {
                    "url": url,
                    "detail": detail
                }
            }
        
        # File-based image
        file_path = metadata.get("file_path", "")
        if not file_path or not validate_image_file(file_path):
            logger.warning(f"Invalid image file: {file_path}")
            return None
        
        # Encode image to base64
        base64_image = encode_image_to_base64(file_path)
        if not base64_image:
            return None
        
        # Get MIME type
        mime_type = get_image_mime_type(file_path)
        
        # Determine detail level
        determined_detail = determine_detail_level(file_path, detail_level)
        
        return {
            "type": "image_url",
            "image_url": {
                "url": f"data:{mime_type};base64,{base64_image}",
                "detail": determined_detail
            }
        }
        
    except Exception as e:
        logger.error(f"Error processing image attachment: {e}")
        return None


def supports_image_formats(file_types: List[str]) -> bool:
    """
    Check if all file types are supported for vision.
    
    Args:
        file_types: List of file type strings
        
    Returns:
        True if all file types are supported
    """
    return all(ft.lower() in VISION_FILE_TYPES for ft in file_types)


def get_image_count(file_contents: List[Dict[str, Any]]) -> int:
    """
    Count number of image attachments in file contents.
    
    Args:
        file_contents: List of file attachments
        
    Returns:
        Number of image files
    """
    return len([
        content for content in file_contents
        if content.get("metadata", {}).get("file_type", "").lower() in VISION_FILE_TYPES
    ])


def should_use_vision_model(
    file_contents: List[Dict[str, Any]], 
    current_model: Optional[str] = None
) -> bool:
    """
    Determine if a vision model should be used based on attachments.
    
    Args:
        file_contents: List of file attachments
        current_model: Currently selected model
        
    Returns:
        True if vision model should be used
    """
    has_images = get_image_count(file_contents) > 0
    
    if not has_images:
        return False
    
    if current_model and supports_vision_model(current_model):
        return True
    
    return has_images  # Auto-select vision model if images present 