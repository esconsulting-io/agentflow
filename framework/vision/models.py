"""
Vision Model Utilities

Thin wrappers around the model registry for vision support checks.
"""

from framework.llm.model_registry import supports_vision


def supports_vision_model(model: str) -> bool:
    """
    Check if a model supports vision/image input.

    Args:
        model: Model name string

    Returns:
        True if model supports vision, False otherwise
    """
    return supports_vision(model)


def get_default_vision_model() -> str:
    """
    Get the default vision model to use.

    Returns:
        Default vision model name
    """
    return "openai/gpt-5.4"
