"""Durable chat-configuration timeline events.

These events use the canonical conversation ``system_event`` pipeline. They
remain visible after reload while ``show_in_history=False`` keeps selector
provenance out of the model's reconstructed conversation context.
"""

from __future__ import annotations

from typing import Literal

from agentflow_core.conversations.system_events import write_system_event
from agentflow_core.llm.reasoning import (
    REASONING_BUDGET_LABEL_PREFIX,
    ReasoningConfig,
    reasoning_config_label,
)
from agentflow_core.models.system_events import SystemEventKind

# Keyed by ``reasoning_config_label``: every reasoning intent a chat turn can
# apply, not just the effort selector. Budget-mode labels carry their token
# count and are rendered below instead of listed here.
_REASONING_EFFORT_DISPLAY_NAMES = {
    "default": "Provider Default",
    "none": "None",
    "enabled": "Enabled",
    "minimal": "Minimal",
    "low": "Low",
    "medium": "Medium",
    "high": "High",
    "xhigh": "Extra High",
    "max": "Maximum",
}


def chat_configuration_event_part_id(message_id: str, kind: Literal["model", "root_agent"]) -> str:
    """Identify the durable selector notice belonging to one exact user message."""
    return f"ctx_chat_configuration_{message_id}_{kind}"


def _reasoning_effort_display_name(value: str) -> str:
    if value.startswith(REASONING_BUDGET_LABEL_PREFIX):
        return f"{int(value.removeprefix(REASONING_BUDGET_LABEL_PREFIX)):,} Thinking Tokens"
    return _REASONING_EFFORT_DISPLAY_NAMES[value]


async def write_model_chat_configuration_change_event(
    *,
    conversation_id: str,
    message_id: str,
    from_model_id: str,
    to_model_id: str,
    from_model_display: str,
    to_model_display: str,
    from_reasoning: ReasoningConfig,
    to_reasoning: ReasoningConfig,
    model_provider: str | None = None,
) -> None:
    """Persist one exact model/reasoning transition as a timeline-only event."""
    from_reasoning_effort = reasoning_config_label(from_reasoning)
    to_reasoning_effort = reasoning_config_label(to_reasoning)
    if from_model_id == to_model_id and from_reasoning_effort == to_reasoning_effort:
        raise ValueError("model configuration event must change model or reasoning effort")

    display_parts: list[str] = []
    if from_model_id != to_model_id:
        display_parts.append(f"Model changed from {from_model_display} to {to_model_display}.")
    if from_reasoning_effort != to_reasoning_effort:
        display_parts.append(
            "Reasoning effort changed from "
            f"{_reasoning_effort_display_name(from_reasoning_effort)} "
            f"to {_reasoning_effort_display_name(to_reasoning_effort)}."
        )
    trigger_display = " ".join(display_parts)
    metadata = {
        "chat_change_kind": "model",
        "chat_change_from_id": from_model_id,
        "chat_change_to_id": to_model_id,
        "chat_change_from": from_model_display,
        "chat_change_to": to_model_display,
        "chat_change_model_id": to_model_id,
        "chat_change_reasoning_effort_from": from_reasoning_effort,
        "chat_change_reasoning_effort_to": to_reasoning_effort,
        "chat_change_reasoning_effort_from_display": _reasoning_effort_display_name(from_reasoning_effort),
        "chat_change_reasoning_effort_to_display": _reasoning_effort_display_name(to_reasoning_effort),
        "chat_change_reasoning_config_from": from_reasoning.model_dump(mode="json"),
        "chat_change_reasoning_config_to": to_reasoning.model_dump(mode="json"),
    }
    if model_provider:
        metadata["chat_change_model_provider"] = model_provider

    await write_system_event(
        conversation_id=conversation_id,
        part_id=chat_configuration_event_part_id(message_id, "model"),
        kind=SystemEventKind.CHAT_CONFIGURATION_CHANGED,
        trigger_display=trigger_display,
        body=trigger_display,
        attrs={
            "kind": "model",
            "from_id": from_model_id,
            "to_id": to_model_id,
            "from_reasoning_effort": from_reasoning_effort,
            "to_reasoning_effort": to_reasoning_effort,
        },
        metadata=metadata,
    )


async def write_root_agent_chat_configuration_change_event(
    *,
    conversation_id: str,
    message_id: str,
    from_agent_id: str,
    to_agent_id: str,
    from_agent_display: str,
    to_agent_display: str,
    icon: str | None = None,
    icon_color: str | None = None,
) -> None:
    """Persist one exact root-agent transition as a timeline-only event."""
    trigger_display = f"Switched from {from_agent_display} to {to_agent_display}"
    metadata = {
        "chat_change_kind": "root_agent",
        "chat_change_from_id": from_agent_id,
        "chat_change_to_id": to_agent_id,
        "chat_change_from": from_agent_display,
        "chat_change_to": to_agent_display,
    }
    if icon:
        metadata["icon"] = icon
    if icon_color:
        metadata["icon_color"] = icon_color

    await write_system_event(
        conversation_id=conversation_id,
        part_id=chat_configuration_event_part_id(message_id, "root_agent"),
        kind=SystemEventKind.CHAT_CONFIGURATION_CHANGED,
        trigger_display=trigger_display,
        body=trigger_display,
        attrs={
            "kind": "root_agent",
            "from_id": from_agent_id,
            "to_id": to_agent_id,
        },
        metadata=metadata,
    )
