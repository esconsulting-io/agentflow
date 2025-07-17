"""
Image Processing Utilities

Provides utilities for image processing, encoding, and analysis for vision models.
"""

import os
import base64
from typing import Optional, Tuple
from pathlib import Path
from urllib.parse import urlparse

from .types import (
    VisionDetailLevel, 
    IMAGE_MIME_TYPES, 
    AUTO_HIGH_DETAIL_SIZE_THRESHOLD,
    AUTO_HIGH_DETAIL_FILE_SIZE_THRESHOLD,
    MAX_IMAGE_SIZE
)
from ..logging.enhanced_logger import get_logger

logger = get_logger()


class ImageProcessor:
    """Handles image processing operations for vision models."""
    
    @staticmethod
    def encode_to_base64(file_path: str) -> Optional[str]:
        """
        Encode image file to base64 for vision API.
        
        Args:
            file_path: Path to image file
            
        Returns:
            Base64 encoded string or None if error
        """
        return encode_image_to_base64(file_path)
    
    @staticmethod
    def get_size(file_path: str) -> Tuple[int, int]:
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
    def determine_detail(file_path: str, force_detail: Optional[str] = None) -> str:
        """
        Determine appropriate detail level for image.
        
        Args:
            file_path: Path to image file
            force_detail: Force specific detail level
            
        Returns:
            Detail level ("low" or "high")
        """
        return determine_detail_level(file_path, force_detail)


def encode_image_to_base64(file_path: str) -> Optional[str]:
    """
    Encode image file to base64 string for OpenAI vision API.
    
    Args:
        file_path: Path to the image file
        
    Returns:
        Base64 encoded string or None if error
    """
    try:
        with open(file_path, "rb") as image_file:
            return base64.b64encode(image_file.read()).decode('utf-8')
    except Exception as e:
        logger.error(f"Error encoding image to base64: {e}")
        return None


def get_image_size(file_path: str) -> Tuple[int, int]:
    """
    Get image dimensions using PIL.
    
    Args:
        file_path: Path to the image file
        
    Returns:
        Tuple of (width, height). Returns (1024, 1024) as fallback.
    """
    try:
        from PIL import Image
        with Image.open(file_path) as img:
            return img.size
    except ImportError:
        logger.debug("PIL not available for image dimension detection")
        return (1024, 1024)
    except Exception as e:
        logger.debug(f"Could not get image dimensions: {e}")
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
    return IMAGE_MIME_TYPES.get(ext, 'image/jpeg')


def determine_detail_level(file_path: str, force_detail: Optional[str] = None) -> str:
    """
    Determine the appropriate detail level for an image.
    
    Args:
        file_path: Path to the image file
        force_detail: Force a specific detail level ("low", "high", "auto")
    
    Returns:
        "low" or "high" detail level for OpenAI vision API
    """
    if force_detail and force_detail in ["low", "high"]:
        return force_detail
    
    if force_detail == "auto" or force_detail is None:
        # Auto-determine based on image size and file size
        try:
            width, height = get_image_size(file_path)
            file_size = os.path.getsize(file_path)
            
            # Use high detail for:
            # - Large images (>1024x1024)
            # - Small file sizes (likely simple images that benefit from high detail)
            # - Images with fine details that might need closer inspection
            if (width > AUTO_HIGH_DETAIL_SIZE_THRESHOLD or 
                height > AUTO_HIGH_DETAIL_SIZE_THRESHOLD or 
                file_size < AUTO_HIGH_DETAIL_FILE_SIZE_THRESHOLD):
                return "high"
            else:
                return "low"
        except Exception:
            # Default to low detail if we can't determine
            return "low"
    
    return "low"  # Default fallback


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
        image_extensions = ('.jpg', '.jpeg', '.png', '.webp', '.gif')
        return (parsed.path.lower().endswith(image_extensions) or 
                'image' in url.lower())
    except Exception:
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
        
    except Exception as e:
        logger.error(f"Error validating image file: {e}")
        return False 