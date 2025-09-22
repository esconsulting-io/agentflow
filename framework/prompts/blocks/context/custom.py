"""
Custom context block - handles arbitrary additional context injection.
"""

from typing import Any


def get_custom_context(additional_context: dict[str, Any]) -> str:
    """
    Generate a custom context block with additional context information.

    Args:
        additional_context: Dictionary of additional context to include

    Returns:
        Formatted custom context block
    """
    if not additional_context:
        return ""

    context_section = "\n<additional_context>\n"
    for key, value in additional_context.items():
        formatted_value = _format_value_for_context(value, indent_level=1)
        if "\n" in formatted_value:  # Check if it's a multi-line formatted value
            context_section += f"  {key}:{formatted_value}\n"
        else:
            context_section += f"  {key}: {formatted_value}\n"
    context_section += "</additional_context>"

    return context_section


def _format_value_for_context(value: Any, indent_level: int = 0) -> str:
    """Helper to format individual values for the context section."""
    indent = "  " * indent_level
    if isinstance(value, dict):
        # For dictionaries, format each key-value pair on a new line, indented
        return "\n" + "".join(
            f"{indent}  {k}: {_format_value_for_context(v, indent_level + 1).lstrip()}"
            for k, v in value.items()
        )
    elif isinstance(value, list):
        # For lists, format each item on a new line with a bullet, indented
        return "\n" + "".join(
            f"{indent}  - {_format_value_for_context(item, indent_level + 1).lstrip()}"
            for item in value
        )
    else:
        # For simple types, just return the string representation
        return str(value)
