"""Durable chat-configuration timeline events.

These events use the canonical conversation ``system_event`` pipeline. They
remain visible after reload while ``show_in_history=False`` keeps selector
provenance out of the model's reconstructed conversation context.
"""

from __future__ import annotations

from typing import Literal

from framework.prompts.system_context import system_event_block
from framework.services.conversation_service import ConversationService

ChatConfigurationChangeKind = Literal["model", "root_agent"]


async def write_chat_configuration_change_event(
    *,
    conversation_id: str,
    message_id: str,
    kind: ChatConfigurationChangeKind,
    from_id: str,
    to_id: str,
    from_display: str,
    to_display: str,
    icon: str | None = None,
    icon_color: str | None = None,
    model_provider: str | None = None,
) -> None:
    """Persist one applied selector change as a timeline-only system event."""
    subject = "Model" if kind == "model" else "Root agent"
    trigger_display = f"{subject} changed from {from_display} to {to_display}."
    extra_metadata = {
        "trigger_type": "chat_configuration_changed",
        "trigger_display": trigger_display,
        "show_in_timeline": True,
        "show_in_history": False,
        "chat_change_kind": kind,
        "chat_change_from_id": from_id,
        "chat_change_to_id": to_id,
        "chat_change_from": from_display,
        "chat_change_to": to_display,
    }
    if kind == "model":
        extra_metadata["chat_change_model_id"] = to_id
        if model_provider:
            extra_metadata["chat_change_model_provider"] = model_provider
    else:
        if icon:
            extra_metadata["icon"] = icon
        if icon_color:
            extra_metadata["icon_color"] = icon_color

    await ConversationService.add_system_event_part(
        conversation_id=conversation_id,
        content=system_event_block(
            "chat_configuration_changed",
            trigger_display,
            {"kind": kind, "from_id": from_id, "to_id": to_id},
        ),
        part_id=f"ctx_chat_configuration_{message_id}_{kind}",
        extra_metadata=extra_metadata,
    )
