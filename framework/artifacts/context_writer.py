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
) -> None:
    """Write a system_context summary for a draft or PATCH-updated artifact.

    Only called for non-cache-ref paths: draft artifact creation and
    user-initiated refresh via PATCH. Cache-ref artifacts skip this
    entirely — the agent has the summary from the tool response.
    """
    from framework.artifacts import derive_status, get_artifact
    from framework.artifacts.summarizers import get_summarizer
    from framework.database.connection import get_database

    db = await get_database()
    spec = await get_artifact(db, artifact_type)
    if not spec:
        return

    summarizer = get_summarizer(spec.summarizer_name)
    summary_dict = summarizer(content, artifact_type)
    if not summary_dict:
        return

    summary = f"[artifact_id={artifact_id} — call get_cached_result(cache_id=...) for full content]\n" + json.dumps(
        summary_dict, ensure_ascii=False, default=str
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
            "show_in_timeline": False,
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
    part_content = (
        "<system_context>\n"
        f'<artifact_action id="{artifact_id}" type="{artifact_type}" '
        f'action="{action_name}"{at_attr}>\n'
        f"{summary}\n"
        "</artifact_action>\n"
        "</system_context>"
    )
    await ConversationService.add_system_context_part(
        conversation_id=conversation_id,
        content=part_content,
        part_id=f"ctx_action_{artifact_id}_{action_name}",
        extra_metadata={
            "trigger_type": "artifact_action",
            "trigger_display": f"{label} {action_name}",
        },
    )
