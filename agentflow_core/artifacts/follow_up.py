"""Stable identifiers, payload keys and prompts for artifact action follow-ups."""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
from typing import Any

ARTIFACT_ACTION_FOLLOW_UP_OPERATION = "artifact_action_follow_up"
GOAL_PROGRESS_AFTER_ARTIFACT_ACTION_OPERATION = "goal_progress_after_artifact_action"
ARTIFACT_ACTION_PART_ID_PAYLOAD_KEY = "artifact_action_part_id"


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


def _artifact_action_event_digest(*, artifact_id: str, action_name: str, event_id: str) -> str:
    return hashlib.sha256(f"{artifact_id}|{action_name}|{event_id}".encode()).hexdigest()[:32]


def artifact_action_follow_up_call_id(*, artifact_id: str, action_name: str, event_id: str) -> str:
    """Deterministic root call id for one artifact action follow-up run."""
    digest = _artifact_action_event_digest(artifact_id=artifact_id, action_name=action_name, event_id=event_id)
    return f"artifact_follow_up_{digest}"


def artifact_action_follow_up_job_id(*, artifact_id: str, action_name: str, event_id: str) -> str:
    """Deterministic batch job id for one artifact action follow-up."""
    digest = _artifact_action_event_digest(artifact_id=artifact_id, action_name=action_name, event_id=event_id)
    return f"artifact_goal_follow_up_{digest}"


def goal_progress_after_artifact_action_job_id(*, conversation_id: str, artifact_action_part_id: str) -> str:
    """Deterministic batch job id for resuming goal progress after an artifact action."""
    digest = hashlib.sha256(f"{conversation_id}|{artifact_action_part_id}".encode()).hexdigest()
    return f"artifact_goal_progress_{digest[:32]}"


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
    artifact_action_part_id: str,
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
        f"Recorded context part ID: {artifact_action_part_id}\n\n"
        "Action summary JSON:\n"
        f"{summary_json}\n\n"
        "Respond naturally to the user's action. If this was a selection, continue "
        "from the selected option. Do not mention internal IDs unless they are useful "
        "to the user. If an active goal is present and this action changes real-world "
        "state, continue from the goal context. When success depends on another "
        "person, system, or time window, request a durable goal continuation instead "
        "of asking the user what to do next."
    )


__all__ = [
    "ARTIFACT_ACTION_FOLLOW_UP_OPERATION",
    "ARTIFACT_ACTION_PART_ID_PAYLOAD_KEY",
    "ArtifactActionFollowUp",
    "GOAL_PROGRESS_AFTER_ARTIFACT_ACTION_OPERATION",
    "artifact_action_follow_up_call_id",
    "artifact_action_follow_up_display",
    "artifact_action_follow_up_job_id",
    "artifact_action_follow_up_part_id",
    "build_artifact_action_follow_up_prompt",
    "goal_progress_after_artifact_action_job_id",
]
