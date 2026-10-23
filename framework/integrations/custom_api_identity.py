"""Dependency-free recognition of tenant-defined API references."""

import re
import uuid


def is_custom_api_integration_id(value: str) -> bool:
    """Custom integrations use exact canonical UUIDs, never provider aliases."""
    try:
        return str(uuid.UUID(value)) == value
    except (ValueError, AttributeError):
        return False


def is_custom_api_reference(value: str) -> bool:
    return is_custom_api_integration_id(value) or bool(re.fullmatch(r"[a-z][a-z0-9_]{0,62}", value))
