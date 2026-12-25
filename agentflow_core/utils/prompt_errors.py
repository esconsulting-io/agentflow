"""Prompt-block exception types."""

from __future__ import annotations


class PromptBlockContractError(ValueError):
    """Raised when structured prompt-block metadata violates its contract."""
