"""
Context writer for persisting ``system_context`` conversation parts.

Artifact-specific helpers that format ``<system_context>`` content and
delegate to ``ConversationService.add_system_context_part``.
"""

from __future__ import annotations

from framework.services.conversation_service import ConversationService


async def write_artifact_summary_part(
    conversation_id: str,
    artifact_id: str,
    artifact_type: str,
    status: str,
    summary: str,
) -> None:
    """Persist a ``system_context`` part with an artifact summary."""
    content = (
        "<system_context>\n"
        f"The following is a summary of the {artifact_type} artifact "
        "that was rendered for the user:\n\n"
        f'<artifact_summary id="{artifact_id}" type="{artifact_type}" '
        f'status="{status}">\n'
        f"{summary}\n"
        "</artifact_summary>\n"
        "</system_context>"
    )
    await ConversationService.add_system_context_part(
        conversation_id=conversation_id,
        content=content,
        part_id=f"ctx_summary_{artifact_id}",
        extra_metadata={
            "trigger_type": "artifact_summary",
            "trigger_display": f"{artifact_type} rendered",
        },
    )


async def write_artifact_action_part(
    conversation_id: str,
    artifact_id: str,
    artifact_type: str,
    action_name: str,
    timestamp: str | None,
    summary: str,
) -> None:
    """Persist a ``system_context`` part with an artifact user-action."""
    at_attr = f' at="{timestamp}"' if timestamp else ""
    content = (
        "<system_context>\n"
        f"The user {action_name} the {artifact_type} artifact:\n\n"
        f'<artifact_action id="{artifact_id}" type="{artifact_type}" '
        f'action="{action_name}"{at_attr}>\n'
        f"User {action_name} the {artifact_type}. "
        f"Current state: {summary}\n"
        "</artifact_action>\n"
        "</system_context>"
    )
    await ConversationService.add_system_context_part(
        conversation_id=conversation_id,
        content=content,
        part_id=f"ctx_action_{artifact_id}_{action_name}",
        extra_metadata={
            "trigger_type": "artifact_action",
            "trigger_display": f"{artifact_type} {action_name}",
        },
    )
