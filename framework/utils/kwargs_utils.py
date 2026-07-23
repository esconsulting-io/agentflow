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


def _validate_required_id(value: Any, field_name: str) -> str:
    """Validate required client-provided ID fields without repairing them."""
    if not isinstance(value, str):
        raise ValueError(f"{field_name} must be a string provided by client")

    if not value:
        raise ValueError(f"{field_name} is required but was not provided by client")
    if value != value.strip():
        raise ValueError(f"{field_name} cannot include leading or trailing whitespace")

    return value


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

    message_id = _validate_required_id(message_id, "message_id")
    if conversation_id is not None:
        if not isinstance(conversation_id, str) or not conversation_id:
            raise ValueError("conversation_id must be a non-empty string when provided")
        if conversation_id != conversation_id.strip():
            raise ValueError("conversation_id cannot include leading or trailing whitespace")

    return conversation_id, message_id


_CAPABILITY_FIELDS = ("enable_reflection",)
_LLM_OVERRIDE_FIELDS = (
    "model",
    "temperature",
    "max_tokens",
    "top_p",
    "frequency_penalty",
    "presence_penalty",
    "response_format",
)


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
    return {
        field_name: value
        for field_name in _LLM_OVERRIDE_FIELDS
        if (value := getattr(request, field_name, None)) is not None
    }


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

    if getattr(request, "mcp_use_user_credential", False) is True:
        kwargs["mcp_use_user_credential"] = True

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
