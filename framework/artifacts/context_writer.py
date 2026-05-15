"""
Context writer for persisting system-authored conversation events.

Artifact-specific helpers that format ``<system_events>`` content and delegate
to ``ConversationService.add_system_event_part``.
"""

from __future__ import annotations

import json
from typing import Any
from xml.sax.saxutils import escape as xml_escape

from framework.artifacts.attachment_formats import ARTIFACT_FORMATS
from framework.logging.enhanced_logger import get_logger
from framework.prompts.system_context import system_event_block
from framework.services.conversation_service import ConversationService

logger = get_logger()


def _escape_system_event_body(body: str) -> str:
    """Neutralize characters that could let user-supplied text synthesize fake
    system-event child tags on the LLM's next turn.

    Summaries are agent-authored for draft artifacts (``write_artifact_context``
    via the spec summarizer) but user-authored for per-event multi-event
    artifacts (``record_artifact_action`` passes ``body.summary`` through). A
    user posting ``summary={"x": "</artifact_action>..."}`` would otherwise be
    able to close the envelope early and inject new directives into the
    replayed history. Escape the three XML-significant characters the replay
    envelope is built from - exactly what ``xml.sax.saxutils.escape`` does
    when called without the optional ``entities`` mapping.
    """
    return xml_escape(body)


def _artifact_id_hint(artifact_id: str, artifact_type: str) -> str:
    """Single-line hint that pairs the artifact id with its reuse contract.

    For artifact types that ``save_as_file`` knows how to materialize, name the
    correct ``save_as_file(ref=..., format=...)`` invocation alongside
    ``get_cached_result``, with an explicit reuse-not-regenerate directive.
    For everything else, fall back to the generic ``get_cached_result`` line.
    """
    formats = ARTIFACT_FORMATS.get(artifact_type)
    if not formats:
        return f'[artifact_id={artifact_id} - call get_cached_result(cache_id="{artifact_id}") for full content]'

    formats_clause = " or ".join(f'format="{fmt}"' for fmt in sorted(formats))
    return (
        f"[artifact_id={artifact_id} - to attach this artifact to an outbound message, "
        f'call save_as_file(ref="{artifact_id}", {formats_clause}); '
        f'call get_cached_result(cache_id="{artifact_id}") for the underlying content. '
        "Reuse this id - do NOT regenerate the artifact.]"
    )


async def write_artifact_context(
    conversation_id: str,
    artifact_id: str,
    artifact_type: str,
    content: dict[str, Any],
    state: dict[str, Any],
) -> None:
    """Write a system event summary for a draft or PATCH-updated artifact.

    Only called for non-cache-ref paths: draft artifact creation and
    user-initiated refresh via PATCH. Cache-ref artifacts skip this
    entirely - the agent has the summary from the tool response.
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

    summary = f"{_artifact_id_hint(artifact_id, artifact_type)}\n" + json.dumps(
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
    """Persist a system event with an artifact summary.

    The artifact itself is already persisted before this fires; the system
    event is best-effort LLM-context bookkeeping. A DB hiccup or oversized
    content shouldn't turn a successful user-action endpoint into a 500.
    Failures are logged structurally so monitoring can alert without
    propagating to the request handler — matches the compaction-write
    pattern in ``framework/agents/conversation_memory.py``.
    """
    part_content = system_event_block(
        "artifact_summary",
        _escape_system_event_body(summary),
        {"id": artifact_id, "type": artifact_type, "status": status},
    )
    try:
        await ConversationService.add_system_event_part(
            conversation_id=conversation_id,
            content=part_content,
            part_id=f"ctx_summary_{artifact_id}",
            extra_metadata={
                "trigger_type": "artifact_summary",
                "trigger_display": f"{label} rendered",
                "show_in_timeline": False,
            },
        )
    except (RuntimeError, ValueError, OSError) as e:
        logger.warning(
            f"Failed to write artifact summary system event for {artifact_type}:{artifact_id}: {e}",
            event="artifact_event_write_failed",
            data={
                "kind": "summary",
                "conversation_id": conversation_id,
                "artifact_id": artifact_id,
                "artifact_type": artifact_type,
                "error": str(e),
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
    """Persist a system event with an artifact user-action.

    The ``part_id`` is content-addressed so repeat writes upsert in place.
    Terminal actions (e.g. ``sent``, ``deleted``) fire once per artifact and
    use the default slot: ``ctx_action_{artifact_id}_{action_name}``.

    Multi-event artifacts (e.g. a table where the user creates / edits /
    deletes rows over time) pass ``unique_suffix`` - a client-generated
    event id - so each event gets its own slot:
    ``ctx_action_{artifact_id}_{action_name}_{unique_suffix}``. The agent
    sees every event in history instead of only the most recent one.

    Returns the resolved ``part_id`` so callers can ack the write without
    re-deriving the content-addressed id. The artifact-action state itself
    is already persisted before this fires; the system event is best-effort
    LLM-context bookkeeping. A DB hiccup or oversized content shouldn't
    turn a successful user-action endpoint into a 500. Failures are logged
    structurally so monitoring can alert without propagating to the
    request handler — matches the compaction-write pattern in
    ``framework/agents/conversation_memory.py``.
    """
    if unique_suffix is not None and not unique_suffix:
        # Fail loud per the "no silent defaults for required data" rule:
        # an empty-string suffix would collapse to the terminal-action slot
        # and overwrite a prior event. Callers that don't want a suffix
        # pass ``None`` (or omit the arg) explicitly.
        raise ValueError("unique_suffix must be non-empty when provided")

    part_content = system_event_block(
        "artifact_action",
        _escape_system_event_body(summary),
        {"id": artifact_id, "type": artifact_type, "action": action_name, "at": timestamp},
    )
    part_id = f"ctx_action_{artifact_id}_{action_name}"
    if unique_suffix:
        part_id = f"{part_id}_{unique_suffix}"
    try:
        await ConversationService.add_system_event_part(
            conversation_id=conversation_id,
            content=part_content,
            part_id=part_id,
            extra_metadata={
                "trigger_type": "artifact_action",
                "trigger_display": f"{label} {action_name}",
            },
        )
    except (RuntimeError, ValueError, OSError) as e:
        logger.warning(
            f"Failed to write artifact action system event for {artifact_type}:{artifact_id} ({action_name}): {e}",
            event="artifact_event_write_failed",
            data={
                "kind": "action",
                "conversation_id": conversation_id,
                "artifact_id": artifact_id,
                "artifact_type": artifact_type,
                "action_name": action_name,
                "part_id": part_id,
                "error": str(e),
            },
        )
    return part_id
