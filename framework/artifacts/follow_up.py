"""Artifact action follow-up execution.

An artifact action always records durable context first. Some actions also ask
the agent to respond immediately; this module owns that wake-up path so the
HTTP endpoint can stay focused on validation and persistence.
"""

from __future__ import annotations

from dataclasses import dataclass
import json
from typing import Any

from framework.logging.enhanced_logger import get_logger
from framework.services.agent_follow_up_service import trigger_agent_follow_up

logger = get_logger()


@dataclass(frozen=True)
class ArtifactActionFollowUp:
    """Result of an artifact action follow-up attempt.

    ``error`` mirrors the follow-up run's terminal failure info (``None`` for a
    clean completion or skip) so a discarded fire-and-forget result still leaves
    an observable failure trail in logs rather than reporting silent success.
    """

    seed_part_id: str
    skipped: bool
    error: dict[str, Any] | None = None


def artifact_action_follow_up_part_id(*, artifact_id: str, action_name: str, event_id: str) -> str:
    """Deterministic hidden user-part id for one artifact action event."""
    return f"msg_art_{artifact_id}_{action_name}_{event_id}"


def artifact_action_follow_up_display(*, label: str, action_name: str) -> str:
    """User-facing timeline label for the hidden follow-up seed event."""
    action_label = action_name.replace("_", " ")
    return f"{label}: {action_label}"


def build_artifact_action_follow_up_prompt(
    *,
    artifact_id: str,
    artifact_type: str,
    label: str,
    action_name: str,
    event_id: str,
    action_part_id: str,
    summary: dict[str, Any],
) -> str:
    """Build the synthetic user prompt that wakes the agent after an action."""
    summary_json = json.dumps(summary, ensure_ascii=False, indent=2, default=str)
    return (
        "The user just interacted with an artifact, and this action is configured "
        "to trigger an immediate follow-up response.\n\n"
        f"Artifact: {label} ({artifact_type})\n"
        f"Artifact ID: {artifact_id}\n"
        f"Action: {action_name}\n"
        f"Event ID: {event_id}\n"
        f"Recorded context part ID: {action_part_id}\n\n"
        "Action summary JSON:\n"
        f"{summary_json}\n\n"
        "Respond naturally to the user's action. If this was a selection, continue "
        "from the selected option. Do not mention internal IDs unless they are useful "
        "to the user."
    )


async def trigger_artifact_action_follow_up(
    *,
    conversation_id: str,
    artifact_id: str,
    artifact_type: str,
    label: str,
    action_name: str,
    event_id: str,
    action_part_id: str,
    summary: dict[str, Any],
    seed_part_id: str,
) -> ArtifactActionFollowUp:
    """Queue a hidden root-agent follow-up for an artifact action.

    The action context is already persisted before this function is queued. The
    prompt is still self-contained because Responses API chaining may send only
    the latest user message rather than replaying every system-event part.
    """
    prompt = build_artifact_action_follow_up_prompt(
        artifact_id=artifact_id,
        artifact_type=artifact_type,
        label=label,
        action_name=action_name,
        event_id=event_id,
        action_part_id=action_part_id,
        summary=summary,
    )
    result = await trigger_agent_follow_up(
        conversation_id=conversation_id,
        prompt=prompt,
        seed_part_id=seed_part_id,
        trigger_type="artifact_action_follow_up",
        trigger_display=artifact_action_follow_up_display(label=label, action_name=action_name),
        call_id_prefix="artifact_followup",
        extra_metadata={
            "artifact_id": artifact_id,
            "artifact_type": artifact_type,
            "action_name": action_name,
            "event_id": event_id,
            "action_part_id": action_part_id,
        },
    )
    if result.failed:
        logger.error(
            "Artifact action follow-up run failed",
            data={
                "conversation_id": conversation_id,
                "artifact_id": artifact_id,
                "artifact_type": artifact_type,
                "action_name": action_name,
                "event_id": event_id,
                "error": result.error,
            },
        )
    return ArtifactActionFollowUp(
        seed_part_id=result.seed_part_id,
        skipped=result.skipped,
        error=result.error,
    )


__all__ = [
    "ArtifactActionFollowUp",
    "artifact_action_follow_up_display",
    "artifact_action_follow_up_part_id",
    "build_artifact_action_follow_up_prompt",
    "trigger_artifact_action_follow_up",
]
