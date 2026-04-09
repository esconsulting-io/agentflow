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


def _normalize_agents(agent: str | list[str] | None) -> tuple[str, ...]:
    if agent is None:
        return ()
    if isinstance(agent, str):
        return (agent,) if agent.strip() else ()
    return tuple(a.strip() for a in agent if isinstance(a, str) and a.strip())


@dataclass(frozen=True)
class Artifact:
    """Lifecycle spec for a single artifact type."""

    type_name: str
    label: str
    icon: str
    summarizer: Summarizer
    default_status: str
    streaming_status: str
    actions: dict[str, str | None] = field(default_factory=dict)
    supports_streaming: bool = True
    display_mode: str = "panel"
    prompt: str | None = None
    agents: tuple[str, ...] = ()

    @property
    def inline_title(self) -> str:
        """Derive inline card title from label (sentence-case)."""
        label = self.label
        if len(label) > 1:
            return label[0] + label[1:].lower()
        return label

    @property
    def default_prompt(self) -> str:
        """Auto-generated prompt when no custom prompt is provided."""
        return (
            f'**{self.label}:**\n`<{self.type_name}>...</{self.type_name}>`\nTo revise: add `id="art_xxx"` attribute.'
        )


ARTIFACTS: dict[str, Artifact] = {}


def artifact(
    type: str,
    label: str,
    *,
    icon: str,
    summarizer: Summarizer,
    default_status: str = "Draft",
    streaming_status: str = "",
    actions: dict[str, str | None] | None = None,
    supports_streaming: bool = True,
    display_mode: str = "panel",
    prompt: str | None = None,
    agent: str | list[str] | None = None,
) -> None:
    """Register an artifact lifecycle spec.

    ``label`` is the human-readable name shown in context parts, panels,
    and inline card titles (derived automatically via sentence-casing).
    ``icon`` is the material icon name (e.g. "email", "trending_up").
    ``summarizer`` follows the same ``(dict, str) -> dict`` interface as
    ``_REGISTRY`` summarizers in ``result_summarizers.py``.
    ``actions`` maps *action_name* → *timestamp_key* for user-initiated
    state transitions (e.g. ``{"sent": "sent_at"}``).
    ``display_mode`` controls frontend rendering: ``"panel"`` shows a compact
    card that opens the right panel; ``"inline"`` renders the full component
    directly in the chat.

    ``prompt`` is the system-prompt instruction block that teaches the LLM
    how to emit this artifact's XML tag. When omitted, a basic default is
    generated from ``type`` and ``label``. For artifacts with complex
    content schemas, provide a custom prompt following this convention:

    - Start with ``**{Label}:**``
    - Show the XML tag with placeholder child elements
    - List required and optional fields
    - Add behavioral rules specific to this artifact
    - End with: ``To revise: add `id="art_xxx"` attribute.``

    ``agent`` specifies which agents include this artifact's prompt block
    in their system prompt. Accepts a string or list. When omitted, no
    per-agent block is created (the global artifact catalog still makes
    all agents aware of the tag name).
    """
    ARTIFACTS[type] = Artifact(
        type_name=type,
        label=label,
        icon=icon,
        summarizer=summarizer,
        default_status=default_status,
        streaming_status=streaming_status,
        actions=actions or {},
        supports_streaming=supports_streaming,
        display_mode=display_mode,
        prompt=prompt,
        agents=_normalize_agents(agent),
    )


def derive_status(spec: Artifact, state: dict[str, Any]) -> str:
    """Derive human-readable status from artifact state using the spec's actions."""
    for action_name in reversed(list(spec.actions)):
        if state.get(action_name):
            return action_name
    return spec.default_status
