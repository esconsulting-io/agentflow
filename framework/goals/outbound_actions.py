"""Supervision policy for unattended goal outbound actions."""

from __future__ import annotations

from collections.abc import Mapping
from types import MappingProxyType
from typing import Literal

from framework.exceptions import ToolError

GoalAutonomy = Literal["supervised", "autonomous"]

DEFAULT_GOAL_AUTONOMY: GoalAutonomy = "supervised"
GOAL_AUTONOMY_METADATA_KEY = "autonomy"

_ARTIFACT_REPLACEMENTS = MappingProxyType(
    {
        "send_email": "create a draft_email with create_artifact_for_review",
        "create_meeting": "create a draft_meeting_invite with create_artifact_for_review",
        "post_meeting_notes_to_slack": "create a draft_slack_message with create_artifact_for_review",
        "send_slack_dm": "create a draft_slack_message with create_artifact_for_review",
        "send_slack_message": "create a draft_slack_message with create_artifact_for_review",
    }
)

_ASK_USER_REPLACEMENTS = frozenset(
    {
        "delete_meeting",
        "manage_recording_bot",
        "update_meeting",
    }
)

OUTBOUND_ACTION_TOOL_NAMES = frozenset(_ARTIFACT_REPLACEMENTS) | _ASK_USER_REPLACEMENTS


def goal_autonomy(metadata: Mapping[str, object]) -> GoalAutonomy:
    """Read the strict persisted autonomy value, defaulting older goals to supervised."""
    value = metadata.get(GOAL_AUTONOMY_METADATA_KEY, DEFAULT_GOAL_AUTONOMY)
    return validate_goal_autonomy(value, field_name="goal metadata autonomy")


def validate_goal_autonomy(value: object, *, field_name: str) -> GoalAutonomy:
    """Validate an exact autonomy enum at persistence and runtime boundaries."""
    if value == "supervised":
        return "supervised"
    if value == "autonomous":
        return "autonomous"
    raise ValueError(f"{field_name} must be 'supervised' or 'autonomous'")


def reject_reserved_goal_autonomy_metadata(metadata: Mapping[str, object]) -> None:
    """Keep the user-owned autonomy grant out of agent and workflow metadata."""
    if GOAL_AUTONOMY_METADATA_KEY in metadata:
        raise ValueError("autonomy can only be set by the user from the goal panel")


def _draft_email_reply_target_step(tool_args: Mapping[str, object]) -> str:
    """Name the reply target a blocked send_email must carry into its draft_email."""
    reply_to_email_id = tool_args.get("reply_to_email_id")
    if reply_to_email_id is None:
        return ""
    if not isinstance(reply_to_email_id, str):
        raise TypeError("send_email reply_to_email_id must be a string")
    reply_all = tool_args.get("reply_all", False)
    if not isinstance(reply_all, bool):
        raise TypeError("send_email reply_all must be a boolean")
    return (
        f" This send was a reply: set the draft_email content reply_to_email_id to {reply_to_email_id!r} "
        f"and reply_all to {str(reply_all).lower()} so the draft stays in its thread."
    )


def enforce_unattended_goal_outbound_policy(
    *,
    tool_name: str,
    tool_args: Mapping[str, object],
    goal_mode_active: bool,
    goal_unattended: bool,
    goal_autonomy_value: GoalAutonomy | None,
) -> None:
    """Refuse direct outbound execution for supervised unattended goal turns."""
    if (
        not goal_mode_active
        or not goal_unattended
        or goal_autonomy_value != "supervised"
        or tool_name not in OUTBOUND_ACTION_TOOL_NAMES
    ):
        return

    artifact_step = _ARTIFACT_REPLACEMENTS.get(tool_name)
    if artifact_step is not None:
        reply_target_step = _draft_email_reply_target_step(tool_args) if tool_name == "send_email" else ""
        raise ToolError(
            (
                f"This goal is supervised: direct {tool_name} is blocked in unattended goal work. "
                f"{artifact_step}, then call wait_for_artifact_response with its artifact_id. "
                "Present that same artifact_id in the response. The user reviews, edits, and sends it from the "
                f"review UI.{reply_target_step}"
            ),
            tool_name=tool_name,
            is_retryable=False,
            error_type="SUPERVISED_GOAL_OUTBOUND_BLOCKED",
        )

    raise ToolError(
        (
            f"This goal is supervised: direct {tool_name} is blocked in unattended goal work, and no reviewed "
            'draft executor exists for this action. Call checkpoint_goal(outcome="ask_user", '
            'attention_marker_kind="needs_approval") and ask the user to take or authorize the action in chat.'
        ),
        tool_name=tool_name,
        is_retryable=False,
        error_type="SUPERVISED_GOAL_OUTBOUND_BLOCKED",
    )


__all__ = [
    "DEFAULT_GOAL_AUTONOMY",
    "GOAL_AUTONOMY_METADATA_KEY",
    "GoalAutonomy",
    "OUTBOUND_ACTION_TOOL_NAMES",
    "enforce_unattended_goal_outbound_policy",
    "goal_autonomy",
    "reject_reserved_goal_autonomy_metadata",
    "validate_goal_autonomy",
]
