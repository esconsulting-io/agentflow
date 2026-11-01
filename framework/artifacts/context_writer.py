"""
Context writer for persisting system-authored conversation events.

Artifact-specific helpers build registered ``<system_events>`` payloads and
delegate to the canonical system-event persistence seam.
"""

from __future__ import annotations

from typing import Any
from xml.sax.saxutils import escape as xml_escape

from framework.database.base import ArtifactReviewMarkerProjection
from framework.database.connection import get_database
from framework.services.system_events import (
    OpenArtifactSystemEventAction,
    SystemEventKind,
    build_system_event,
)

ArtifactSystemEventPayload = dict[str, Any]


def artifact_action_part_id(artifact_id: str, action_name: str, unique_suffix: str | None = None) -> str:
    """Use None for a terminal slot; an empty event identity is invalid."""
    if unique_suffix == "":
        raise ValueError("unique_suffix must be non-empty when provided")
    identity = f"ctx_action_{artifact_id}_{action_name}"
    return f"{identity}_{unique_suffix}" if unique_suffix is not None else identity


def _escape_system_event_body(body: str) -> str:
    """Neutralize characters that could let user-supplied text synthesize fake
    system-event child tags on the LLM's next turn.

    Summaries are agent-authored for draft artifacts but user-authored for
    per-event multi-event artifacts (``record_artifact_action`` passes
    ``body.summary`` through). A user posting
    ``summary={"x": "</artifact_action>..."}`` would otherwise be able to close
    the envelope early and inject new directives into the replayed history.
    Escape the three XML-significant characters the replay envelope is built
    from - exactly what ``xml.sax.saxutils.escape`` does when called without the
    optional ``entities`` mapping.
    """
    return xml_escape(body)


def _artifact_id_hint(artifact_id: str) -> str:
    """Single-line hint that pairs the artifact id with a reuse pointer.

    The artifact and cached-result prompt blocks own the export/fetch tool
    contracts; this hint only anchors the id so the agent reuses it instead of
    regenerating, without naming tools the agent may not have.
    """
    return f"[artifact_id={artifact_id} - reuse this id; export or fetch content per your artifact instructions]"


def build_artifact_summary_event_payload(
    *,
    artifact_id: str,
    artifact_type: str,
    label: str,
    status: str,
    summary: str,
) -> ArtifactSystemEventPayload:
    event = build_system_event(
        kind=SystemEventKind.ARTIFACT_SUMMARY,
        trigger_display=f"{label} rendered",
        body=_escape_system_event_body(summary),
        attrs={"id": artifact_id, "type": artifact_type, "status": status},
    )
    return {
        "part_id": f"ctx_summary_{artifact_id}",
        "content": event.content,
        "extra_metadata": event.extra_metadata,
    }


def build_artifact_action_event_payload(
    *,
    artifact_id: str,
    artifact_type: str,
    label: str,
    action_name: str,
    timestamp: str | None,
    summary: str,
    unique_suffix: str | None = None,
) -> ArtifactSystemEventPayload:
    event = build_system_event(
        kind=SystemEventKind.ARTIFACT_ACTION,
        trigger_display=f"{label}: {action_name.replace('_', ' ')}",
        body=_escape_system_event_body(summary),
        attrs={"id": artifact_id, "type": artifact_type, "action": action_name, "at": timestamp},
        metadata={
            "artifact_id": artifact_id,
            "artifact_type": artifact_type,
            "artifact_action": action_name,
        },
        internal_action=OpenArtifactSystemEventAction(
            label="Open artifact",
            artifact_id=artifact_id,
            artifact_type=artifact_type,
        ),
    )
    return {
        "part_id": artifact_action_part_id(artifact_id, action_name, unique_suffix),
        "content": event.content,
        "extra_metadata": event.extra_metadata,
    }


async def write_artifact_action_part(
    conversation_id: str,
    artifact_id: str,
    artifact_type: str,
    label: str,
    action_name: str,
    timestamp: str | None,
    summary: str,
    event_limit: int,
    review_marker_projection: ArtifactReviewMarkerProjection,
    unique_suffix: str | None = None,
    expected_updated_at: str | None = None,
    outbox_intent: tuple[str, dict[str, Any]] | None = None,
) -> tuple[str, bool]:
    """Persist a system event with an artifact user-action.

    The ``part_id`` is content-addressed so repeat writes upsert in place.
    Terminal actions (e.g. ``sent``, ``deleted``) fire once per artifact and
    use the default slot: ``ctx_action_{artifact_id}_{action_name}``.

    Multi-event artifacts (e.g. a table where the user creates / edits /
    deletes rows over time) pass ``unique_suffix`` - a client-generated
    event id - so each event gets its own slot:
    ``ctx_action_{artifact_id}_{action_name}_{unique_suffix}``. The agent
    sees every event in history instead of only the most recent one.

    Returns the resolved ``part_id`` and whether this call created the event.
    """
    payload = build_artifact_action_event_payload(
        artifact_id=artifact_id,
        artifact_type=artifact_type,
        label=label,
        action_name=action_name,
        timestamp=timestamp,
        summary=summary,
        unique_suffix=unique_suffix,
    )
    db = await get_database()
    created = await db.upsert_artifact_action_and_project_review_marker(
        conversation_id=conversation_id,
        system_event=payload,
        artifact_id=artifact_id,
        action_name=action_name,
        event_limit=event_limit,
        review_marker_projection=review_marker_projection,
        expected_updated_at=expected_updated_at,
        outbox_intent=outbox_intent,
    )
    return str(payload["part_id"]), created
