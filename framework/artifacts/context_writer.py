"""
Context writer for persisting ``system_context`` conversation parts.

Artifact-specific helpers that format ``<system_context>`` content and
delegate to ``ConversationService.add_system_context_part``.
"""

from __future__ import annotations

import json
from typing import Any
from xml.sax.saxutils import escape as xml_escape

from framework.services.conversation_service import ConversationService


def _escape_system_context_body(body: str) -> str:
    """Neutralize characters that could let user-supplied text synthesize fake
    ``<system_context>`` tags on the LLM's next turn.

    Summaries are agent-authored for draft artifacts (``write_artifact_context``
    via the spec summarizer) but user-authored for per-event multi-event
    artifacts (``record_artifact_action`` passes ``body.summary`` through). A
    user posting ``summary={"x": "</artifact_action>..."}`` would otherwise be
    able to close the envelope early and inject new directives into the
    replayed history. Escape the three XML-significant characters the replay
    envelope is built from — exactly what ``xml.sax.saxutils.escape`` does
    when called without the optional ``entities`` mapping.
    """
    return xml_escape(body)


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
    summary_dict = summarizer(content)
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
        f"{_escape_system_context_body(summary)}\n"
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
    unique_suffix: str | None = None,
) -> str:
    """Persist a ``system_context`` part with an artifact user-action.

    The ``part_id`` is content-addressed so repeat writes upsert in place.
    Terminal actions (e.g. ``sent``, ``deleted``) fire once per artifact and
    use the default slot: ``ctx_action_{artifact_id}_{action_name}``.

    Multi-event artifacts (e.g. a table where the user creates / edits /
    deletes rows over time) pass ``unique_suffix`` — a client-generated
    event id — so each event gets its own slot:
    ``ctx_action_{artifact_id}_{action_name}_{unique_suffix}``. The agent
    sees every event in history instead of only the most recent one.

    Returns the resolved ``part_id`` so callers can ack the write without
    re-deriving the content-addressed id.
    """
    if unique_suffix is not None and not unique_suffix:
        # Fail loud per the "no silent defaults for required data" rule:
        # an empty-string suffix would collapse to the terminal-action slot
        # and overwrite a prior event. Callers that don't want a suffix
        # pass ``None`` (or omit the arg) explicitly.
        raise ValueError("unique_suffix must be non-empty when provided")

    at_attr = f' at="{timestamp}"' if timestamp else ""
    part_content = (
        "<system_context>\n"
        f'<artifact_action id="{artifact_id}" type="{artifact_type}" '
        f'action="{action_name}"{at_attr}>\n'
        f"{_escape_system_context_body(summary)}\n"
        "</artifact_action>\n"
        "</system_context>"
    )
    part_id = f"ctx_action_{artifact_id}_{action_name}"
    if unique_suffix:
        part_id = f"{part_id}_{unique_suffix}"
    await ConversationService.add_system_context_part(
        conversation_id=conversation_id,
        content=part_content,
        part_id=part_id,
        extra_metadata={
            "trigger_type": "artifact_action",
            "trigger_display": f"{label} {action_name}",
        },
    )
    return part_id
