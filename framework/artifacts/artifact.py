"""
Artifact lifecycle registry.

Each artifact type is registered at import time via ``artifact()``.
The registry is consumed by the context writer, streaming middleware,
and the ``/artifact-types`` API endpoint.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

Summarizer = Callable[[dict[str, Any], str], dict[str, Any]]


@dataclass(frozen=True)
class Artifact:
    """Lifecycle spec for a single artifact type."""

    type_name: str
    label: str
    inline_title: str
    icon: str
    summarizer: Summarizer
    default_status: str
    streaming_status: str
    actions: dict[str, str | None] = field(default_factory=dict)
    supports_streaming: bool = True
    display_mode: str = "panel"


ARTIFACTS: dict[str, Artifact] = {}


def artifact(
    type: str,
    label: str,
    *,
    inline_title: str,
    icon: str,
    summarizer: Summarizer,
    default_status: str = "Draft",
    streaming_status: str = "",
    actions: dict[str, str | None] | None = None,
    supports_streaming: bool = True,
    display_mode: str = "panel",
) -> None:
    """Register an artifact lifecycle spec.

    ``label`` is the human-readable name shown in context parts and panels.
    ``inline_title`` is the chat-stream inline card title (e.g. "Email draft").
    ``icon`` is the material icon name (e.g. "email", "trending_up").
    ``summarizer`` follows the same ``(dict, str) -> dict`` interface as
    ``_REGISTRY`` summarizers in ``result_summarizers.py``.
    ``actions`` maps *action_name* → *timestamp_key* for user-initiated
    state transitions (e.g. ``{"sent": "sent_at"}``).
    ``display_mode`` controls frontend rendering: ``"panel"`` shows a compact
    card that opens the right panel; ``"inline"`` renders the full component
    directly in the chat.
    """
    ARTIFACTS[type] = Artifact(
        type_name=type,
        label=label,
        inline_title=inline_title,
        icon=icon,
        summarizer=summarizer,
        default_status=default_status,
        streaming_status=streaming_status,
        actions=actions or {},
        supports_streaming=supports_streaming,
        display_mode=display_mode,
    )


def derive_status(spec: Artifact, state: dict[str, Any]) -> str:
    """Derive human-readable status from artifact state using the spec's actions."""
    for action_name in reversed(list(spec.actions)):
        if state.get(action_name):
            return action_name
    return spec.default_status
