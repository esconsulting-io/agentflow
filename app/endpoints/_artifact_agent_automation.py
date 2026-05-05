"""Agent-automation artifact endpoint helpers."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Annotated, Any

from fastapi import HTTPException
from fastapi.security import HTTPAuthorizationCredentials
from pydantic import BaseModel, ConfigDict, StringConstraints, field_validator
from pydantic.alias_generators import to_camel

from app.endpoints.request_context import set_request_tool_context as _set_request_tool_context
from app.middleware.auth0_middleware import Auth0User
from framework.database.base import ArtifactData
from framework.exceptions import ToolError
from framework.logging.enhanced_logger import get_logger
from framework.services.access_control_service import require_conversation_access
from framework.services.artifact_service import ArtifactService
from framework.utils.graphql_helper import execute_graphql

logger = get_logger()


CREATE_AGENT_AUTOMATION_MUTATION = """
mutation CreateAgentAutomation($input: CreateAgentAutomationInput!) {
  createAgentAutomation(input: $input) {
    journeyUuid
    journeyName
    triggerUuid
    active
    status
    activeVersion
    nextExecutionAt
    route
  }
}
"""

SET_AGENT_AUTOMATION_ACTIVE_MUTATION = """
mutation SetAgentAutomationActive($journeyUuid: ID!, $active: Boolean!) {
  setAgentAutomationActive(journeyUuid: $journeyUuid, active: $active) {
    journeyUuid
    journeyName
    triggerUuid
    active
    status
    activeVersion
    nextExecutionAt
    route
  }
}
"""

DELETE_AGENT_AUTOMATION_MUTATION = """
mutation DeleteAgentAutomation($journeyUuid: ID!) {
  deleteAgentAutomation(journeyUuid: $journeyUuid)
}
"""


_NonBlankStr = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]


class CreateAgentAutomationFromArtifactRequest(BaseModel):
    """Request body for creating an Agent Playbook automation from a review artifact."""

    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True)

    name: _NonBlankStr
    instructions: _NonBlankStr
    schedule: _NonBlankStr
    timezone: _NonBlankStr
    run_immediately: bool | None = None
    selected_tools: list[str] | None = None
    knowledge_bases: list[str] | None = None
    skills: list[str] | None = None
    artifacts: list[str] | None = None
    model: str | None = None
    temperature: float | None = None
    max_tokens: int | None = None
    max_turns: int | None = None
    enable_planning: bool | None = None
    enable_reflection: bool | None = None
    reasoning_effort: str | None = None
    verbose: bool | None = None

    @field_validator(
        "model",
        "reasoning_effort",
        mode="before",
    )
    @classmethod
    def _strip_optional_string(cls, value: Any) -> Any:
        if isinstance(value, str):
            stripped = value.strip()
            return stripped or None
        return value

    @field_validator("selected_tools", "knowledge_bases", "skills", "artifacts", mode="before")
    @classmethod
    def _strip_optional_list(cls, value: Any) -> Any:
        if not isinstance(value, list):
            return value
        normalized = [item.strip() for item in value if isinstance(item, str) and item.strip()]
        return normalized or None


class ToggleAgentAutomationActiveRequest(BaseModel):
    """Request body for toggling an automation active state."""

    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True)

    active: bool


class AgentAutomationFromArtifactResponse(BaseModel):
    """Response for agent automation artifact actions."""

    success: bool
    message: str | None = None
    error: str | None = None
    journey_uuid: str | None = None
    trigger_uuid: str | None = None
    active: bool | None = None
    next_run_at: str | None = None
    route: str | None = None


RequireArtifact = Callable[[str], Awaitable[ArtifactData]]
WriteActionContext = Callable[[ArtifactData, dict[str, Any], dict[str, Any]], Awaitable[None]]


_DELETE_STATE_DELTA: dict[str, Any] = {
    "automation_created": False,
    "deleted": True,
    "active": False,
    "journey_uuid": None,
    "trigger_uuid": None,
    "next_run_at": None,
    "route": None,
    "status": None,
    "active_version": None,
}


def _require_draft_agent_automation_artifact(artifact: ArtifactData, artifact_id: str) -> None:
    if artifact.artifact_type != "draft_agent_automation":
        raise HTTPException(
            status_code=400,
            detail=f"Artifact {artifact_id} is not a draft_agent_automation artifact",
        )


def _artifact_journey_uuid(artifact: ArtifactData) -> str | None:
    state = artifact.state if isinstance(artifact.state, dict) else {}
    value = state.get("journey_uuid")
    if not isinstance(value, str) or not value.strip():
        return None
    return value.strip()


def _automation_state_update(automation: dict[str, Any]) -> dict[str, Any]:
    return {
        "automation_created": True,
        "deleted": False,
        "journey_uuid": automation.get("journeyUuid"),
        "trigger_uuid": automation.get("triggerUuid"),
        "active": bool(automation.get("active")),
        "next_run_at": automation.get("nextExecutionAt"),
        "route": automation.get("route"),
        "status": automation.get("status"),
        "active_version": automation.get("activeVersion"),
    }


def _automation_response(
    *,
    success: bool,
    message: str | None = None,
    error: str | None = None,
    automation: dict[str, Any] | None = None,
) -> AgentAutomationFromArtifactResponse:
    return AgentAutomationFromArtifactResponse(
        success=success,
        message=message,
        error=error,
        journey_uuid=str(automation.get("journeyUuid"))
        if isinstance(automation, dict) and automation.get("journeyUuid")
        else None,
        trigger_uuid=str(automation.get("triggerUuid"))
        if isinstance(automation, dict) and automation.get("triggerUuid")
        else None,
        active=bool(automation.get("active"))
        if isinstance(automation, dict) and automation.get("active") is not None
        else None,
        next_run_at=str(automation.get("nextExecutionAt"))
        if isinstance(automation, dict) and automation.get("nextExecutionAt") is not None
        else None,
        route=str(automation.get("route")) if isinstance(automation, dict) and automation.get("route") else None,
    )


def _backend_rejection_response(
    *,
    action: str,
    artifact_id: str,
    current_user: Auth0User,
    exc: ToolError,
) -> AgentAutomationFromArtifactResponse:
    logger.warning(
        f"Automation {action} rejected by backend",
        data={
            "artifact_id": artifact_id,
            "user_id": current_user.auth0_user_id,
            "error": exc.message,
        },
    )
    return _automation_response(success=False, error=exc.message)


def _build_agent_automation_input(
    *,
    artifact: ArtifactData,
    body: CreateAgentAutomationFromArtifactRequest,
) -> dict[str, Any]:
    input_payload: dict[str, Any] = {
        "name": body.name,
        "instructions": body.instructions,
        "schedule": body.schedule,
        "timezone": body.timezone,
        "runImmediately": bool(body.run_immediately),
        "sourceConversationId": artifact.conversation_id,
        "sourceArtifactId": artifact.id,
    }

    optional_fields = {
        "selectedTools": body.selected_tools,
        "knowledgeBases": body.knowledge_bases,
        "skills": body.skills,
        "artifacts": body.artifacts,
        "model": body.model,
        "temperature": body.temperature,
        "maxTokens": body.max_tokens,
        "maxTurns": body.max_turns,
        "enablePlanning": body.enable_planning,
        "enableReflection": body.enable_reflection,
        "reasoningEffort": body.reasoning_effort,
        "verbose": body.verbose,
    }
    for key, value in optional_fields.items():
        if value is not None:
            input_payload[key] = value

    return input_payload


async def _apply_state_delta(
    *,
    artifact_id: str,
    delta: dict[str, Any],
    write_action_context: WriteActionContext,
) -> None:
    updated_artifact, previous_state = await ArtifactService.update_artifact_state_with_previous(
        artifact_id,
        delta,
    )
    if updated_artifact is None:
        raise HTTPException(status_code=404, detail=f"Artifact {artifact_id} not found")
    await write_action_context(updated_artifact, previous_state, updated_artifact.state)


async def create_agent_automation(
    *,
    artifact_id: str,
    body: CreateAgentAutomationFromArtifactRequest,
    current_user: Auth0User,
    credentials: HTTPAuthorizationCredentials | None,
    require_artifact: RequireArtifact,
    write_action_context: WriteActionContext,
) -> AgentAutomationFromArtifactResponse:
    """Create and activate an Agent Playbook from a draft_agent_automation artifact."""
    artifact = await require_artifact(artifact_id)
    await require_conversation_access(artifact.conversation_id, current_user.auth0_user_id)
    _require_draft_agent_automation_artifact(artifact, artifact_id)

    if _artifact_journey_uuid(artifact) is not None:
        raise HTTPException(status_code=400, detail="Artifact already has an automation")

    try:
        await _set_request_tool_context(current_user=current_user, credentials=credentials)
        input_payload = _build_agent_automation_input(artifact=artifact, body=body)
        result = await execute_graphql(
            "CreateAgentAutomation",
            CREATE_AGENT_AUTOMATION_MUTATION,
            {"input": input_payload},
            tool_name="create_agent_automation_from_artifact",
        )
        automation = result.get("createAgentAutomation") if isinstance(result, dict) else None
        if not isinstance(automation, dict):
            return _automation_response(
                success=False,
                error="Automation creation failed: invalid backend response",
            )

        await _apply_state_delta(
            artifact_id=artifact_id,
            delta=_automation_state_update(automation),
            write_action_context=write_action_context,
        )
        return _automation_response(
            success=True,
            message="Automation created successfully",
            automation=automation,
        )
    except HTTPException:
        raise
    except ToolError as exc:
        return _backend_rejection_response(
            action="creation",
            artifact_id=artifact_id,
            current_user=current_user,
            exc=exc,
        )
    except Exception:
        logger.error(
            f"Failed to create automation from artifact artifact_id={artifact_id} user_id={current_user.auth0_user_id}",
            exc_info=True,
        )
        raise HTTPException(status_code=500, detail="Failed to create automation") from None


async def toggle_agent_automation(
    *,
    artifact_id: str,
    body: ToggleAgentAutomationActiveRequest,
    current_user: Auth0User,
    credentials: HTTPAuthorizationCredentials | None,
    require_artifact: RequireArtifact,
    write_action_context: WriteActionContext,
) -> AgentAutomationFromArtifactResponse:
    """Toggle an Agent Playbook automation active state."""
    artifact = await require_artifact(artifact_id)
    await require_conversation_access(artifact.conversation_id, current_user.auth0_user_id)
    _require_draft_agent_automation_artifact(artifact, artifact_id)

    journey_uuid = _artifact_journey_uuid(artifact)
    if journey_uuid is None:
        raise HTTPException(status_code=400, detail="Artifact does not have an automation to toggle")

    try:
        await _set_request_tool_context(current_user=current_user, credentials=credentials)
        result = await execute_graphql(
            "SetAgentAutomationActive",
            SET_AGENT_AUTOMATION_ACTIVE_MUTATION,
            {"journeyUuid": journey_uuid, "active": body.active},
            tool_name="toggle_agent_automation_from_artifact",
        )
        automation = result.get("setAgentAutomationActive") if isinstance(result, dict) else None
        if not isinstance(automation, dict):
            return _automation_response(
                success=False,
                error="Automation toggle failed: invalid backend response",
            )

        await _apply_state_delta(
            artifact_id=artifact_id,
            delta=_automation_state_update(automation),
            write_action_context=write_action_context,
        )
        return _automation_response(
            success=True,
            message="Automation updated successfully",
            automation=automation,
        )
    except HTTPException:
        raise
    except ToolError as exc:
        return _backend_rejection_response(
            action="toggle",
            artifact_id=artifact_id,
            current_user=current_user,
            exc=exc,
        )
    except Exception:
        logger.error(
            f"Failed to toggle automation from artifact artifact_id={artifact_id} user_id={current_user.auth0_user_id}",
            exc_info=True,
        )
        raise HTTPException(status_code=500, detail="Failed to toggle automation") from None


async def delete_agent_automation(
    *,
    artifact_id: str,
    current_user: Auth0User,
    credentials: HTTPAuthorizationCredentials | None,
    require_artifact: RequireArtifact,
    write_action_context: WriteActionContext,
) -> AgentAutomationFromArtifactResponse:
    """Archive an Agent Playbook automation from its review artifact."""
    artifact = await require_artifact(artifact_id)
    await require_conversation_access(artifact.conversation_id, current_user.auth0_user_id)
    _require_draft_agent_automation_artifact(artifact, artifact_id)

    journey_uuid = _artifact_journey_uuid(artifact)
    if journey_uuid is None:
        await _apply_state_delta(
            artifact_id=artifact_id,
            delta=dict(_DELETE_STATE_DELTA),
            write_action_context=write_action_context,
        )
        return _automation_response(success=True, message="Automation already deleted")

    try:
        await _set_request_tool_context(current_user=current_user, credentials=credentials)
        result = await execute_graphql(
            "DeleteAgentAutomation",
            DELETE_AGENT_AUTOMATION_MUTATION,
            {"journeyUuid": journey_uuid},
            tool_name="delete_agent_automation_from_artifact",
        )
        if not isinstance(result, dict) or result.get("deleteAgentAutomation") is not True:
            return _automation_response(
                success=False,
                error="Automation delete failed: invalid backend response",
            )

        await _apply_state_delta(
            artifact_id=artifact_id,
            delta=dict(_DELETE_STATE_DELTA),
            write_action_context=write_action_context,
        )
        return _automation_response(success=True, message="Automation deleted successfully")
    except HTTPException:
        raise
    except ToolError as exc:
        return _backend_rejection_response(
            action="delete",
            artifact_id=artifact_id,
            current_user=current_user,
            exc=exc,
        )
    except Exception:
        logger.error(
            f"Failed to delete automation from artifact artifact_id={artifact_id} user_id={current_user.auth0_user_id}",
            exc_info=True,
        )
        raise HTTPException(status_code=500, detail="Failed to delete automation") from None


__all__ = [
    "AgentAutomationFromArtifactResponse",
    "CreateAgentAutomationFromArtifactRequest",
    "ToggleAgentAutomationActiveRequest",
    "create_agent_automation",
    "delete_agent_automation",
    "toggle_agent_automation",
]
