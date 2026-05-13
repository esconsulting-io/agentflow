# pyright: reportOptionalMemberAccess=false
"""
Kwargs Building Utilities

This module provides centralized utilities for building kwargs and generating IDs
across the framework. These utilities eliminate code duplication and provide
consistent patterns for handling overrides and ID generation.
"""

from typing import Any
import uuid

from pydantic import BaseModel


def _normalize_required_id(value: Any, field_name: str) -> str:
    """Validate and normalize required client-provided ID fields."""
    if not isinstance(value, str):
        raise ValueError(f"{field_name} must be a string provided by client")

    normalized = value.strip()
    if not normalized:
        raise ValueError(f"{field_name} is required but was not provided by client")

    return normalized


def extract_client_continuation_ids(request: BaseModel) -> tuple[str | None, str]:
    """Extract the client's continuation token plus the required message_id.

    ``conversation_id`` is an optional continuation handle from a prior turn.
    Clients omit it when starting a new thread — the server picks the id and
    returns it in the response. ``message_id`` is always required: it's the
    client's per-turn dedup key and only the client knows when it's making the
    same request twice (e.g. an SSE reconnect retry).
    """
    conversation_id = getattr(request, "conversation_id", None)
    message_id = getattr(request, "message_id", None)

    message_id = _normalize_required_id(message_id, "message_id")
    if conversation_id is not None:
        if not isinstance(conversation_id, str) or not conversation_id.strip():
            raise ValueError("conversation_id must be a non-empty string when provided")
        conversation_id = conversation_id.strip()

    return conversation_id, message_id


_CAPABILITY_FIELDS = ("enable_planning", "enable_reflection")


def build_capability_overrides(request: BaseModel) -> dict[str, Any]:
    """Collect non-None capability flags from a request for pass-through."""
    overrides = {}
    for capability in _CAPABILITY_FIELDS:
        value = getattr(request, capability, None)
        if value is not None:
            overrides[capability] = value
    return overrides


def build_llm_overrides(request: BaseModel) -> dict[str, Any]:
    """
    Build LLM-specific overrides from a request model.

    Args:
        request: Pydantic model with LLM override fields

    Returns:
        Dictionary of LLM overrides with _override suffix preserved
    """
    # Build overrides with full parameter names (keeping _override suffix)
    overrides = {}

    # Handle model
    if hasattr(request, "model") and request.model is not None:
        overrides["model"] = request.model

    # Handle temperature
    if hasattr(request, "temperature") and request.temperature is not None:
        overrides["temperature"] = request.temperature

    # Optional generation controls
    if hasattr(request, "max_tokens") and request.max_tokens is not None:
        overrides["max_tokens"] = request.max_tokens
    if hasattr(request, "top_p") and request.top_p is not None:
        overrides["top_p"] = request.top_p
    if hasattr(request, "frequency_penalty") and request.frequency_penalty is not None:
        overrides["frequency_penalty"] = request.frequency_penalty
    if hasattr(request, "presence_penalty") and request.presence_penalty is not None:
        overrides["presence_penalty"] = request.presence_penalty

    return overrides


def build_execution_kwargs(
    request: BaseModel,
    include_llm_overrides: bool = True,
    include_capabilities: bool = True,
) -> dict[str, Any]:
    """Build execution kwargs from a request model.

    Conversation and message IDs are not included — endpoints resolve them
    explicitly before calling this helper because the resolved conversation_id
    may differ from the request's continuation token (e.g. when the server
    creates a new thread).
    """
    kwargs: dict[str, Any] = {}

    if include_llm_overrides:
        kwargs.update(build_llm_overrides(request))

    if include_capabilities:
        kwargs.update(build_capability_overrides(request))

    for field in ("max_turns", "selected_tools"):
        value = getattr(request, field, None)
        if value is not None:
            kwargs[field] = value

    return kwargs


def build_call_id(prefix: str = "call") -> str:
    """
    Generate a unique call ID.

    Args:
        prefix: Prefix for the call ID

    Returns:
        Unique call ID string
    """
    return f"{prefix}_{uuid.uuid4().hex[:8]}"


def build_llm_overrides_simple(
    model: str | None = None,
    temperature: float | None = None,
    max_tokens: int | None = None,
    top_p: float | None = None,
    frequency_penalty: float | None = None,
    presence_penalty: float | None = None,
    reasoning_effort: str | None = None,
) -> dict[str, Any]:
    """Collect non-None LLM overrides from individual kwargs (for call sites
    that don't have a BaseModel request object handy)."""
    candidates = {
        "model": model,
        "temperature": temperature,
        "max_tokens": max_tokens,
        "top_p": top_p,
        "frequency_penalty": frequency_penalty,
        "presence_penalty": presence_penalty,
        "reasoning_effort": reasoning_effort,
    }
    return {k: v for k, v in candidates.items() if v is not None}
