"""
In-memory prompt configuration store.

This is intentionally simple: it provides a framework-level source of truth for
prompt configurations without coupling the framework layer to FastAPI endpoint modules.
"""

from __future__ import annotations

from typing import Any


_PROMPT_CONFIGS: dict[str, dict[str, Any]] = {}


def get_prompt_config(config_key: str) -> dict[str, Any] | None:
    """Get a saved prompt config by key (or None if not set)."""
    return _PROMPT_CONFIGS.get(config_key)


def set_prompt_config(config_key: str, config: dict[str, Any]) -> None:
    """Set a saved prompt config by key."""
    _PROMPT_CONFIGS[config_key] = config


def delete_prompt_config(config_key: str) -> bool:
    """Delete a saved prompt config by key. Returns True if deleted."""
    return _PROMPT_CONFIGS.pop(config_key, None) is not None


def list_prompt_config_keys() -> list[str]:
    """List all config keys (primarily for debugging/tests)."""
    return list(_PROMPT_CONFIGS.keys())


