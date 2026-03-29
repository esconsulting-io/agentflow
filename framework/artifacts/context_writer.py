"""
Context writer for persisting ``system_context`` conversation parts.

Artifact-specific helpers that format ``<system_context>`` content and
delegate to ``ConversationService.add_system_context_part``.
"""

from __future__ import annotations

import json
from typing import Any

from framework.services.conversation_service import ConversationService


async def write_artifact_context(
    conversation_id: str,
    artifact_id: str,
    artifact_type: str,
    content: dict[str, Any],
    state: dict[str, Any],
    cache_id: str | None = None,
) -> None:
    """Shared entry point for writing artifact system_context.

    For cache-ref artifacts (``cache_id`` provided), writes a pointer —
    the agent already has the detailed summary from the tool response.
    For draft/direct artifacts, calls ``spec.summarizer`` to produce
    a compact JSON summary.
    """
    from framework.artifacts.artifact import ARTIFACTS, derive_status

    spec = ARTIFACTS.get(artifact_type)
    if not spec:
        return

    if cache_id:
        summary = (
            f"[cache_id={cache_id}, artifact_id={artifact_id}"
            f" — call get_cached_result(cache_id=...) for full content]"
        )
    else:
        summary_dict = spec.summarizer(content, artifact_type)
        if not summary_dict:
            return
        summary = (
            f"[artifact_id={artifact_id}"
            f" — call get_cached_result(cache_id=...) for full content]\n"
            + json.dumps(summary_dict, ensure_ascii=False, default=str)
        )

    status = derive_status(spec, state)
    await write_artifact_summary_part(
        conversation_id=conversation_id,
        artifact_id=artifact_id,
        artifact_type=artifact_type,
        label=spec.label,
        status=status,
        summary=summary,
    )


async def write_artifact_summary_part(
    conversation_id: str,
    artifact_id: str,
    artifact_type: str,
    label: str,
    status: str,
    summary: str,
) -> None:
    """Persist a ``system_context`` part with an artifact summary."""
    part_content = (
        "<system_context>\n"
        f"The following {label} artifact was rendered for the user:\n\n"
        f'<artifact_summary id="{artifact_id}" type="{artifact_type}" '
        f'status="{status}">\n'
        f"{summary}\n"
        "</artifact_summary>\n"
        "</system_context>"
    )
    await ConversationService.add_system_context_part(
        conversation_id=conversation_id,
        content=part_content,
        part_id=f"ctx_summary_{artifact_id}",
        extra_metadata={
            "trigger_type": "artifact_summary",
            "trigger_display": f"{label} rendered",
        },
    )


async def write_artifact_action_part(
    conversation_id: str,
    artifact_id: str,
    artifact_type: str,
    label: str,
    action_name: str,
    timestamp: str | None,
    summary: str,
) -> None:
    """Persist a ``system_context`` part with an artifact user-action."""
    at_attr = f' at="{timestamp}"' if timestamp else ""
    content = (
        "<system_context>\n"
        f"The user {action_name} the {label} artifact:\n\n"
        f'<artifact_action id="{artifact_id}" type="{artifact_type}" '
        f'action="{action_name}"{at_attr}>\n'
        f"User {action_name} the {label}. "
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
            "trigger_display": f"{label} {action_name}",
        },
    )
