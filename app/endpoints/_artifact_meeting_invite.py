"""Reviewed scheduling action for draft meeting-invite artifacts."""

from __future__ import annotations

from typing import Literal

from fastapi import HTTPException
from fastapi.security import HTTPAuthorizationCredentials
from pydantic import BaseModel, ConfigDict
from pydantic.alias_generators import to_camel

from app.endpoints import _artifact_tool_actions as tool_actions
from app.endpoints._artifact_action_helpers import RequireArtifact, queue_goal_progress_for_artifact_state_actions
from app.endpoints._artifact_response import ArtifactResponse, artifact_to_response
from app.endpoints.request_context import set_request_tool_context
from app.middleware.auth0_middleware import AuthenticatedPrincipal
from artifacts.draft_meeting_invite.schema import ReviewedMeetingInviteContent
from framework.artifacts.tool_action_execution import (
    ArtifactToolActionError,
    ArtifactToolExecutionError,
    claim_artifact_tool_action,
    complete_artifact_tool_action,
)
from framework.logging.enhanced_logger import get_logger

logger = get_logger()


class ScheduleMeetingFromArtifactRequest(BaseModel):
    """Exact meeting content the user saved and reviewed before scheduling."""

    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True, extra="forbid")

    expected_content: ReviewedMeetingInviteContent


class ScheduleMeetingFromArtifactResponse(BaseModel):
    """Response for scheduling a meeting from artifact content."""

    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True, extra="forbid")

    success: Literal[True]
    message: str | None = None
    meeting_uuid: str
    meeting_link: str | None = None
    already_scheduled: bool = False
    artifact: ArtifactResponse


async def schedule_meeting_from_artifact(
    *,
    artifact_id: str,
    body: ScheduleMeetingFromArtifactRequest,
    current_user: AuthenticatedPrincipal,
    credentials: HTTPAuthorizationCredentials | None,
    require_artifact: RequireArtifact,
) -> ScheduleMeetingFromArtifactResponse:
    """Schedule one exact saved meeting draft with the user's click as approval."""
    artifact = await tool_actions.require_writable_artifact(
        artifact_id=artifact_id,
        artifact_type="draft_meeting_invite",
        current_user=current_user,
        require_artifact=require_artifact,
    )
    expected_content = body.expected_content.model_dump(mode="json")
    config = tool_actions.require_artifact_tool_action_config("draft_meeting_invite", "schedule")
    try:
        action_claim = await claim_artifact_tool_action(
            artifact,
            config=config,
            expected_content=expected_content,
        )
        state = action_claim.artifact.state if isinstance(action_claim.artifact.state, dict) else {}
        if action_claim.already_completed:
            try:
                meeting_uuid = tool_actions.require_exact_tool_result_string(
                    state.get("meeting_uuid"),
                    field_name="meeting_uuid",
                )
                meeting_link = tool_actions.optional_exact_tool_result_string(
                    state.get("meeting_link"),
                    field_name="meeting_link",
                )
            except ArtifactToolExecutionError as exc:
                raise ArtifactToolActionError("Completed meeting state is missing its exact result.") from exc
            return ScheduleMeetingFromArtifactResponse(
                success=True,
                message="Meeting was already scheduled from this draft",
                meeting_uuid=meeting_uuid,
                meeting_link=meeting_link,
                already_scheduled=True,
                artifact=artifact_to_response(action_claim.artifact),
            )

        try:
            await set_request_tool_context(current_user=current_user, credentials=credentials)
        except Exception as exc:
            await tool_actions.try_release_artifact_tool_action_claim(artifact_id, config, expected_content)
            raise tool_actions.to_artifact_action_http_error(exc) from exc

        content = body.expected_content
        tool_name = "create_meeting"
        tool_result = await tool_actions.execute_artifact_tool_mutation(
            artifact=action_claim.artifact,
            config=config,
            tool_name=tool_name,
            arguments={
                "name": content.name,
                "start_date_time": content.startDateTime,
                "end_date_time": content.endDateTime,
                "timezone": content.timezone,
                "description": content.description,
                "attendee_emails": content.attendeeEmails if content.attendeeEmails else None,
                "attachments": expected_content["attachments"],
            },
            tenant_id=current_user.tenant_name,
            user_id=current_user.user_id,
        )

        try:
            meeting = tool_result.get("meeting") if isinstance(tool_result, dict) else None
            if not isinstance(meeting, dict):
                raise ArtifactToolExecutionError(
                    "Meeting scheduling returned an invalid response.",
                    error_type="INVALID_RESULT",
                )
            meeting_uuid = tool_actions.require_exact_tool_result_string(
                meeting.get("uuid"),
                field_name="meeting.uuid",
            )
            meeting_link = tool_actions.optional_exact_tool_result_string(
                meeting.get("meeting_link"),
                field_name="meeting.meeting_link",
            )
            completion = await complete_artifact_tool_action(
                artifact_id,
                config=config,
                expected_content=expected_content,
                tool_name=tool_name,
                result_state={
                    "meeting_uuid": meeting_uuid,
                    "meeting_link": meeting_link,
                },
            )
        except Exception as exc:
            await tool_actions.try_mark_artifact_tool_action_outcome_unknown(
                artifact_id,
                config,
                tool_name,
                expected_content,
            )
            raise tool_actions.to_artifact_action_http_error(exc) from exc

        await queue_goal_progress_for_artifact_state_actions(
            conversation_id=completion.artifact.conversation_id,
            action_events=completion.action_events,
            current_user=current_user,
            credentials=credentials,
            source="schedule_meeting",
        )
        return ScheduleMeetingFromArtifactResponse(
            success=True,
            message="Meeting scheduled successfully",
            meeting_uuid=meeting_uuid,
            meeting_link=meeting_link,
            artifact=artifact_to_response(completion.artifact),
        )
    except HTTPException:
        raise
    except ArtifactToolActionError as exc:
        raise tool_actions.to_artifact_action_http_error(exc) from exc
    except Exception as exc:
        logger.error(
            f"Failed to schedule meeting from artifact artifact_id={artifact_id} user_id={current_user.user_id}",
            exc_info=True,
        )
        raise tool_actions.to_artifact_action_http_error(exc) from exc


__all__ = [
    "ReviewedMeetingInviteContent",
    "ScheduleMeetingFromArtifactRequest",
    "ScheduleMeetingFromArtifactResponse",
    "schedule_meeting_from_artifact",
]
