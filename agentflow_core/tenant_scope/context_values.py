"""String validation for context variables shared across requests and agent turns."""

from agentflow_core.utils.validation import is_unpadded_str


def validate_required_context_value(value: object, field_name: str) -> str:
    """Validate a required context string without repairing it."""
    if value is None:
        raise ValueError(f"{field_name} is required")
    if not isinstance(value, str):
        raise ValueError(f"{field_name} must be a string when provided")
    if not value:
        raise ValueError(f"{field_name} cannot be empty when provided")
    if not is_unpadded_str(value):
        raise ValueError(f"{field_name} cannot include leading or trailing whitespace")
    return value


def validate_optional_context_value(value: object, field_name: str) -> str | None:
    """Validate an optional context string; ``None`` means unset."""
    return None if value is None else validate_required_context_value(value, field_name)
