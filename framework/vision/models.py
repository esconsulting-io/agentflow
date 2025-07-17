"""
Vision Model Utilities

Provides utilities for detecting and managing vision-capable OpenAI models.
"""

from typing import List, Set
from ..models.enums import SupportedModel


def supports_vision_model(model: str) -> bool:
    """
    Check if a model supports vision/image input.
    
    Args:
        model: Model name string
        
    Returns:
        True if model supports vision, False otherwise
    """
    return SupportedModel.supports_vision(model)


def get_vision_models() -> List[str]:
    """
    Get list of all models that support vision.
    
    Returns:
        List of vision-capable model names
    """
    return SupportedModel.get_vision_models()


def get_default_vision_model() -> str:
    """
    Get the default vision model to use.
    
    Returns:
        Default vision model name (gpt-4o)
    """
    return SupportedModel.get_default_vision_model()


def is_text_only_model(model: str) -> bool:
    """
    Check if a model only supports text input.
    
    Args:
        model: Model name string
        
    Returns:
        True if model is text-only, False if supports vision
    """
    return SupportedModel.is_text_only(model)


def get_all_models() -> List[str]:
    """
    Get list of all supported models.
    
    Returns:
        List of all supported model names
    """
    return SupportedModel.get_supported_models()


def is_valid_model(model: str) -> bool:
    """
    Check if a model string is supported.
    
    Args:
        model: Model name string
        
    Returns:
        True if model is supported, False otherwise
    """
    return SupportedModel.is_valid(model)


# Vision-capable model set for fast lookups
_VISION_MODELS: Set[str] = {
    "gpt-4o",
    "gpt-4o-mini", 
    "gpt-4-turbo",
    "gpt-4-turbo-preview",
    "gpt-4-vision-preview",
    "o3",
    "gpt-4.1",
    "gpt-4.1-mini",
    "gpt-4.5-preview"
}


def get_vision_model_set() -> Set[str]:
    """
    Get the set of vision-capable models for fast lookups.
    
    Returns:
        Set of vision model names
    """
    return _VISION_MODELS.copy() 