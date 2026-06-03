"""Agent-automation artifact endpoint helpers."""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from math import isfinite
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import HTTPException
from fastapi.security import HTTPAuthorizationCredentials
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    StrictFloat,
    StrictInt,
    StrictStr,
    ValidationError,
    ValidationInfo,
    field_validator,
    model_validator,
)
from pydantic.alias_generators import to_camel

from app.endpoints._artifact_action_helpers import (
    InvalidBackendPayload,
    RequireArtifact,
    apply_artifact_state_delta_if_matches as _apply_state_delta_if_matches,
    backend_action_event,
)
from app.endpoints.request_context import set_request_tool_context as _set_request_tool_context
from app.endpoints.shared import (
    CONTEXT_REF_FIELD_MAX_CHARS,
    REASONING_EFFORT_VALUES,
    REQUEST_ID_LIST_MAX_ITEMS,
    ToolApprovalPolicies,
    ToolApprovalPoliciesRequest,
    _validate_tool_approval_policy_selection,
    get_artifact_lock,
    release_artifact_lock,
)
from app.middleware.auth0_middleware import Auth0User
from framework.artifacts.state_models import DraftAgentAutomationState
from framework.database.base import ArtifactData
from framework.exceptions import ToolError
from framework.logging.enhanced_logger import get_logger
from framework.services.access_control_service import require_conversation_access
from framework.services.artifact_service import ARTIFACT_WRITE_ACCESS_LEVEL, ArtifactService
from framework.utils.graphql_helper import execute_graphql
from framework.utils.tool_selection import SELECTED_TOOLS_MAX_ITEMS

logger = get_logger()

AUTOMATION_CREATING_STALE_SECONDS = 300
_AGENT_AUTOMATION_LABEL = "Agent Automation"

_CREATE_LOCKS: dict[str, asyncio.Lock] = {}
_CREATE_LOCKS_GUARD = asyncio.Lock()


class AutomationCreationInProgressError(Exception):
    """Raised when another request already owns automation creation for an artifact."""


CREATE_AGENT_AUTOMATION_MUTATION = """
mutation CreateAgentAutomationFromArtifact($input: CreateAgentAutomationFromArtifactInput!) {
  createAgentAutomationFromArtifact(input: $input) {
    success
    message
    error
    journeyUuid
    triggerUuid
    active
    nextExecutionAt
    route
    status
    activeVersion
  }
}
"""

TOGGLE_AGENT_AUTOMATION_MUTATION = """
mutation ToggleAgentAutomationFromArtifact($input: ToggleAgentAutomationFromArtifactInput!) {
  toggleAgentAutomationFromArtifact(input: $input) {
    success
    message
    error
    journeyUuid
    triggerUuid
    active
    nextExecutionAt
    route
    status
    activeVersion
  }
}
"""

DELETE_AGENT_AUTOMATION_MUTATION = """
mutation DeleteAgentAutomationFromArtifact($journeyUuid: ID!) {
  deleteAgentAutomationFromArtifact(journeyUuid: $journeyUuid) {
    success
    message
    error
    journeyUuid
    triggerUuid
    active
    nextExecutionAt
    route
    status
    activeVersion
  }
}
"""


class CreateAgentAutomationFromArtifactRequest(BaseModel):
    """Request body for creating an Agent Playbook automation from a review artifact."""

    model_config = ConfigDict(alias_generator=to_camel, extra="forbid", populate_by_name=True)

    name: StrictStr
    instructions: StrictStr
    schedule: StrictStr
    timezone: StrictStr
    run_immediately: StrictBool = False
    selected_tools: list[StrictStr] | None = None
    tool_approval_policies: ToolApprovalPoliciesRequest | None = None
    knowledge_bases: list[StrictStr] | None = None
    skills: list[StrictStr] | None = None
    artifacts: list[StrictStr] | None = None
    model: StrictStr | None = None
    temperature: StrictFloat | None = None
    max_tokens: StrictInt | None = None
    max_turns: StrictInt | None = None
    enable_planning: StrictBool | None = None
    enable_reflection: StrictBool | None = None
    reasoning_effort: StrictStr | None = None
    verbose: StrictBool | None = None

    @field_validator(
        "name",
        "instructions",
        "schedule",
        "timezone",
        "model",
        "reasoning_effort",
    )
    @classmethod
    def _reject_blank_padded_or_unsupported_text(cls, value: str | None, info: ValidationInfo) -> str | None:
        if value is None:
            return value
        if not value:
            raise ValueError(f"'{info.field_name}' cannot be blank")
        if value != value.strip():
            raise ValueError(f"'{info.field_name}' cannot include leading or trailing whitespace")
        if info.field_name == "reasoning_effort" and value not in REASONING_EFFORT_VALUES:
            supported = ", ".join(sorted(REASONING_EFFORT_VALUES))
            raise ValueError(f"'reasoning_effort' must be one of: {supported}")
        return value

    @field_validator("temperature", mode="before")
    @classmethod
    def _validate_temperature(cls, value: Any) -> Any:
        if value is None:
            return None
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError("'temperature' must be a number")
        numeric = float(value)
        if not isfinite(numeric) or numeric < 0 or numeric > 2:
            raise ValueError("'temperature' must be between 0 and 2")
        return numeric

    @field_validator("max_tokens", "max_turns", mode="before")
    @classmethod
    def _validate_positive_integer_limits(cls, value: Any, info: ValidationInfo) -> Any:
        if value is None:
            return None
        if isinstance(value, bool) or not isinstance(value, int):
            raise ValueError(f"'{info.field_name}' must be an integer")
        max_value = 25 if info.field_name == "max_turns" else None
        if value < 1:
            raise ValueError(f"'{info.field_name}' must be greater than or equal to 1")
        if max_value is not None and value > max_value:
            raise ValueError(f"'{info.field_name}' must be less than or equal to {max_value}")
        return value

    @field_validator("selected_tools", "knowledge_bases", "skills", "artifacts", mode="before")
    @classmethod
    def _strip_optional_list(cls, value: Any, info: ValidationInfo) -> Any:
        if value is None:
            return None
        if not isinstance(value, list):
            return value
        max_items = SELECTED_TOOLS_MAX_ITEMS if info.field_name == "selected_tools" else REQUEST_ID_LIST_MAX_ITEMS
        if len(value) > max_items:
            raise ValueError(f"'{info.field_name}' cannot contain more than {max_items} entries")
        for item in value:
            if not isinstance(item, str):
                raise ValueError(f"'{info.field_name}' entries must be strings")
            if not item:
                raise ValueError(f"'{info.field_name}' entries cannot be empty")
            if item != item.strip():
                raise ValueError(f"'{info.field_name}' entries cannot include leading or trailing whitespace")
            if len(item) > CONTEXT_REF_FIELD_MAX_CHARS:
                raise ValueError(f"'{info.field_name}' entries cannot exceed {CONTEXT_REF_FIELD_MAX_CHARS} characters")
        return list(value)

    @model_validator(mode="after")
    def _validate_tool_policies_reference_enabled_tools(self) -> CreateAgentAutomationFromArtifactRequest:
        _validate_tool_approval_policy_selection(
            selected_tools=self.selected_tools,
            tool_approval_policies=self.tool_approval_policies,
        )
        return self

    @field_validator("timezone")
    @classmethod
    def _validate_timezone(cls, value: str) -> str:
        try:
            ZoneInfo(value)
        except ZoneInfoNotFoundError as exc:
            raise ValueError("'timezone' must be an IANA timezone") from exc
        return value


class ToggleAgentAutomationActiveRequest(BaseModel):
    """Request body for toggling an automation active state."""

    model_config = ConfigDict(alias_generator=to_camel, extra="forbid", populate_by_name=True)

    active: StrictBool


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


class AgentAutomationBackendPayload(BaseModel):
    """Validated Syncly API payload for an agent-automation mutation."""

    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    success: StrictBool
    message: StrictStr | None = None
    error: StrictStr | None = None
    journey_uuid: StrictStr | None = Field(default=None, alias="journeyUuid")
    trigger_uuid: StrictStr | None = Field(default=None, alias="triggerUuid")
    active: StrictBool | None = None
    next_execution_at: StrictStr | None = Field(default=None, alias="nextExecutionAt")
    route: StrictStr | None = None
    backend_status: StrictStr | None = Field(default=None, alias="status")
    active_version: StrictInt | None = Field(default=None, alias="activeVersion")

    @field_validator("journey_uuid", "trigger_uuid", "next_execution_at", "route", "backend_status")
    @classmethod
    def _reject_blank_or_padded_state_text(cls, value: str | None, info: ValidationInfo) -> str | None:
        if value is None:
            return value
        if not value:
            raise ValueError(f"{info.field_name} cannot be blank")
        if value != value.strip():
            raise ValueError(f"{info.field_name} cannot include leading or trailing whitespace")
        return value


_DELETE_STATE_DELTA: dict[str, Any] = {
    "automation_id": None,
    "status": "deleted",
    "automation_created": False,
    "automation_creating": False,
    "automation_creating_at": None,
    "automation_create_failed_at": None,
    "deleted": True,
    "active": False,
    "trigger_id": None,
    "next_run_at": None,
    "route": None,
    "backend_status": None,
    "active_version": None,
}


def _automation_creating_is_stale(state: dict[str, Any]) -> bool:
    creating_at = state.get("automation_creating_at")
    if not creating_at:
        return True
    try:
        elapsed = (datetime.now(timezone.utc) - datetime.fromisoformat(str(creating_at))).total_seconds()
    except (TypeError, ValueError):
        return True
    return elapsed >= AUTOMATION_CREATING_STALE_SECONDS


async def _mark_creation_started(artifact_id: str) -> str:
    for _attempt in range(2):
        artifact = await ArtifactService.get_artifact(artifact_id)
        if artifact is None:
            raise HTTPException(status_code=404, detail=f"Artifact {artifact_id} not found")
        current_state = _automation_state_from_artifact(artifact, artifact_id)
        if current_state.automation_id is not None:
            raise HTTPException(status_code=400, detail="Artifact already has an automation")
        if current_state.automation_creating and not _automation_creating_is_stale(current_state.to_delta()):
            raise AutomationCreationInProgressError

        claimed_at = datetime.now(timezone.utc).isoformat()
        _updated_artifact, _previous_state, updated = await ArtifactService.update_artifact_state_if_matches(
            artifact_id,
            {
                "automation_creating": True,
                "automation_creating_at": claimed_at,
                "automation_create_failed_at": None,
            },
            {
                "automation_id": current_state.automation_id,
                "automation_creating": current_state.automation_creating,
                "automation_creating_at": current_state.automation_creating_at,
            },
        )
        if updated:
            return claimed_at
    raise AutomationCreationInProgressError


def _reject_fresh_creation_claim(state: DraftAgentAutomationState) -> None:
    if state.automation_creating and not _automation_creating_is_stale(state.to_delta()):
        raise HTTPException(status_code=409, detail="Automation creation is already in progress")


async def _clear_creation_started(artifact_id: str, claimed_at: str) -> None:
    try:
        await ArtifactService.update_artifact_state_if_matches(
            artifact_id,
            {
                "automation_creating": False,
                "automation_creating_at": None,
                "automation_create_failed_at": datetime.now(timezone.utc).isoformat(),
            },
            {
                "automation_id": None,
                "automation_creating": True,
                "automation_creating_at": claimed_at,
            },
        )
    except Exception:  # noqa: BLE001 - cleanup-only path must not replace the original backend failure.
        logger.warning(
            f"Failed to clear automation creation state for artifact_id={artifact_id}",
            exc_info=True,
        )


def _require_draft_agent_automation_artifact(artifact: ArtifactData, artifact_id: str) -> None:
    if artifact.artifact_type != "draft_agent_automation":
        raise HTTPException(
            status_code=400,
            detail=f"Artifact {artifact_id} is not a draft_agent_automation artifact",
        )


def _automation_state_from_artifact(artifact: ArtifactData, artifact_id: str) -> DraftAgentAutomationState:
    try:
        return DraftAgentAutomationState.from_artifact(artifact)
    except ValidationError:
        raise HTTPException(status_code=400, detail=f"Artifact {artifact_id} has invalid automation state") from None


def _serialize_tool_approval_policies(value: ToolApprovalPoliciesRequest | None) -> Any:
    if isinstance(value, ToolApprovalPolicies):
        return value.model_dump(mode="json", exclude_none=True)
    return value


def _create_agent_automation_input(
    *,
    artifact: ArtifactData,
    body: CreateAgentAutomationFromArtifactRequest,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "sourceArtifactId": artifact.id,
        "sourceConversationId": artifact.conversation_id,
        "name": body.name,
        "instructions": body.instructions,
        "schedule": body.schedule,
        "timezone": body.timezone,
        "runImmediately": body.run_immediately,
    }
    optional_fields = {
        "selectedTools": body.selected_tools,
        "toolApprovalPolicies": _serialize_tool_approval_policies(body.tool_approval_policies),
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
            payload[key] = value
    return payload


async def _create_automation_via_syncly_api(
    *,
    artifact: ArtifactData,
    body: CreateAgentAutomationFromArtifactRequest,
) -> dict[str, Any] | None:
    result = await execute_graphql(
        "CreateAgentAutomationFromArtifact",
        CREATE_AGENT_AUTOMATION_MUTATION,
        {"input": _create_agent_automation_input(artifact=artifact, body=body)},
        tool_name="create_agent_automation_from_artifact",
    )
    automation = result.get("createAgentAutomationFromArtifact") if isinstance(result, dict) else None
    return automation if isinstance(automation, dict) else None


async def _toggle_automation_via_syncly_api(*, journey_uuid: str, active: bool) -> dict[str, Any] | None:
    result = await execute_graphql(
        "ToggleAgentAutomationFromArtifact",
        TOGGLE_AGENT_AUTOMATION_MUTATION,
        {"input": {"journeyUuid": journey_uuid, "active": active}},
        tool_name="toggle_agent_automation_from_artifact",
    )
    automation = result.get("toggleAgentAutomationFromArtifact") if isinstance(result, dict) else None
    return automation if isinstance(automation, dict) else None


async def _delete_automation_via_syncly_api(journey_uuid: str) -> dict[str, Any] | None:
    result = await execute_graphql(
        "DeleteAgentAutomationFromArtifact",
        DELETE_AGENT_AUTOMATION_MUTATION,
        {"journeyUuid": journey_uuid},
        tool_name="delete_agent_automation_from_artifact",
    )
    automation = result.get("deleteAgentAutomationFromArtifact") if isinstance(result, dict) else None
    return automation if isinstance(automation, dict) else None


def _automation_backend_payload(raw_payload: Any) -> AgentAutomationBackendPayload:
    if not isinstance(raw_payload, dict):
        raise InvalidBackendPayload("Automation backend response must be an object")
    try:
        return AgentAutomationBackendPayload.model_validate(raw_payload)
    except ValidationError as exc:
        raise InvalidBackendPayload("Automation backend response is invalid") from exc


def _automation_state_update(
    automation: AgentAutomationBackendPayload,
    *,
    current_state: DraftAgentAutomationState | None = None,
) -> dict[str, Any]:
    active = automation.active
    journey_uuid = automation.journey_uuid
    if active is None or journey_uuid is None:
        raise InvalidBackendPayload("Successful automation backend response is missing state fields")
    active_version = automation.active_version
    if active_version is None and current_state is not None:
        active_version = current_state.active_version
    return {
        "automation_id": journey_uuid,
        "status": "active" if active else "paused",
        "automation_created": True,
        "automation_creating": False,
        "automation_creating_at": None,
        "automation_create_failed_at": None,
        "deleted": False,
        "active": active,
        "trigger_id": automation.trigger_uuid,
        "next_run_at": automation.next_execution_at,
        "route": automation.route,
        "backend_status": automation.backend_status,
        "active_version": active_version,
    }


def _validate_toggle_backend_match(
    *,
    automation: AgentAutomationBackendPayload,
    journey_uuid: str,
    requested_active: bool,
) -> None:
    if automation.journey_uuid != journey_uuid:
        raise InvalidBackendPayload("Backend returned a different automation id")
    if automation.active is not requested_active:
        raise InvalidBackendPayload("Backend returned a different active state")


def _validate_delete_backend_match(
    *,
    automation: AgentAutomationBackendPayload,
    journey_uuid: str,
) -> None:
    if automation.journey_uuid != journey_uuid:
        raise InvalidBackendPayload("Backend returned a different automation id")


def _automation_identity_expected_state(state: DraftAgentAutomationState, journey_uuid: str | None) -> dict[str, Any]:
    expected: dict[str, Any] = {
        "automation_id": journey_uuid,
        "automation_creating": state.automation_creating,
    }
    if state.automation_creating:
        expected["automation_creating_at"] = state.automation_creating_at
    return expected


def _automation_toggle_expected_state(state: DraftAgentAutomationState, journey_uuid: str) -> dict[str, Any]:
    expected = _automation_identity_expected_state(state, journey_uuid)
    expected["active"] = state.active
    expected["active_version"] = state.active_version
    return expected


def _automation_response(
    *,
    success: bool,
    message: str | None = None,
    error: str | None = None,
    automation: AgentAutomationBackendPayload | None = None,
) -> AgentAutomationFromArtifactResponse:
    if automation is None:
        return AgentAutomationFromArtifactResponse(success=success, message=message, error=error)
    return AgentAutomationFromArtifactResponse(
        success=success,
        message=message,
        error=error,
        journey_uuid=automation.journey_uuid,
        trigger_uuid=automation.trigger_uuid,
        active=automation.active,
        next_run_at=automation.next_execution_at,
        route=automation.route,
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


async def create_agent_automation(
    *,
    artifact_id: str,
    body: CreateAgentAutomationFromArtifactRequest,
    current_user: Auth0User,
    credentials: HTTPAuthorizationCredentials | None,
    require_artifact: RequireArtifact,
) -> AgentAutomationFromArtifactResponse:
    """Create and activate an Agent Playbook from a draft_agent_automation artifact."""
    artifact = await require_artifact(artifact_id)
    await require_conversation_access(
        artifact.conversation_id,
        current_user.auth0_user_id,
        required_access_level=ARTIFACT_WRITE_ACCESS_LEVEL,
    )
    _require_draft_agent_automation_artifact(artifact, artifact_id)

    create_lock = await get_artifact_lock(
        artifact_id,
        locks=_CREATE_LOCKS,
        guard=_CREATE_LOCKS_GUARD,
    )
    try:
        async with create_lock:
            artifact = await require_artifact(artifact_id)
            await require_conversation_access(
                artifact.conversation_id,
                current_user.auth0_user_id,
                required_access_level=ARTIFACT_WRITE_ACCESS_LEVEL,
            )
            _require_draft_agent_automation_artifact(artifact, artifact_id)

            current_state = _automation_state_from_artifact(artifact, artifact_id)
            if current_state.automation_id is not None:
                raise HTTPException(status_code=400, detail="Artifact already has an automation")

            if current_state.automation_creating and not _automation_creating_is_stale(current_state.to_delta()):
                return _automation_response(
                    success=False,
                    error="Automation creation is already in progress for this draft",
                )
            if current_state.automation_creating:
                logger.warning(
                    f"Stale automation creation state for artifact_id={artifact_id} "
                    f"(automation_creating_at={current_state.automation_creating_at}), allowing retry"
                )

            try:
                claimed_at = await _mark_creation_started(artifact_id)
            except AutomationCreationInProgressError:
                return _automation_response(
                    success=False,
                    error="Automation creation is already in progress for this draft",
                )
            try:
                await _set_request_tool_context(current_user=current_user, credentials=credentials)
                raw_automation = await _create_automation_via_syncly_api(
                    artifact=artifact,
                    body=body,
                )
                try:
                    automation = _automation_backend_payload(raw_automation)
                except InvalidBackendPayload:
                    await _clear_creation_started(artifact_id, claimed_at)
                    return _automation_response(
                        success=False,
                        error="Automation creation failed: invalid backend response",
                    )
                if not automation.success:
                    await _clear_creation_started(artifact_id, claimed_at)
                    return _automation_response(
                        success=False,
                        error=automation.error or "Automation creation failed",
                    )
                try:
                    state_delta = _automation_state_update(automation)
                except InvalidBackendPayload:
                    await _clear_creation_started(artifact_id, claimed_at)
                    return _automation_response(
                        success=False,
                        error="Automation creation failed: invalid backend response",
                    )

                await _apply_state_delta_if_matches(
                    artifact_id=artifact_id,
                    delta=state_delta,
                    expected_state={
                        "automation_id": None,
                        "automation_creating": True,
                        "automation_creating_at": claimed_at,
                    },
                    conflict_detail="Automation creation was superseded by a newer request",
                )
                return _automation_response(
                    success=True,
                    message=automation.message or "Automation created successfully",
                    error=automation.error,
                    automation=automation,
                )
            except HTTPException:
                await _clear_creation_started(artifact_id, claimed_at)
                raise
            except ToolError as exc:
                await _clear_creation_started(artifact_id, claimed_at)
                return _backend_rejection_response(
                    action="creation",
                    artifact_id=artifact_id,
                    current_user=current_user,
                    exc=exc,
                )
            except Exception:
                await _clear_creation_started(artifact_id, claimed_at)
                logger.error(
                    f"Failed to create automation from artifact artifact_id={artifact_id} "
                    f"user_id={current_user.auth0_user_id}",
                    exc_info=True,
                )
                raise HTTPException(status_code=500, detail="Failed to create automation") from None
    finally:
        await release_artifact_lock(
            artifact_id,
            create_lock,
            locks=_CREATE_LOCKS,
            guard=_CREATE_LOCKS_GUARD,
        )


async def toggle_agent_automation(
    *,
    artifact_id: str,
    body: ToggleAgentAutomationActiveRequest,
    current_user: Auth0User,
    credentials: HTTPAuthorizationCredentials | None,
    require_artifact: RequireArtifact,
) -> AgentAutomationFromArtifactResponse:
    """Toggle an Agent Playbook automation active state."""
    artifact = await require_artifact(artifact_id)
    await require_conversation_access(
        artifact.conversation_id,
        current_user.auth0_user_id,
        required_access_level=ARTIFACT_WRITE_ACCESS_LEVEL,
    )
    _require_draft_agent_automation_artifact(artifact, artifact_id)

    current_state = _automation_state_from_artifact(artifact, artifact_id)
    _reject_fresh_creation_claim(current_state)
    journey_uuid = current_state.automation_id
    if journey_uuid is None:
        raise HTTPException(status_code=400, detail="Artifact does not have an automation to toggle")

    try:
        await _set_request_tool_context(current_user=current_user, credentials=credentials)
        try:
            automation = _automation_backend_payload(
                await _toggle_automation_via_syncly_api(journey_uuid=journey_uuid, active=body.active)
            )
        except InvalidBackendPayload:
            return _automation_response(
                success=False,
                error="Automation toggle failed: invalid backend response",
            )
        if not automation.success:
            return _automation_response(
                success=False,
                error=automation.error or "Automation toggle failed",
            )
        try:
            _validate_toggle_backend_match(
                automation=automation,
                journey_uuid=journey_uuid,
                requested_active=body.active,
            )
            state_delta = _automation_state_update(automation, current_state=current_state)
        except InvalidBackendPayload:
            return _automation_response(
                success=False,
                error="Automation toggle failed: invalid backend response",
            )
        await _apply_state_delta_if_matches(
            artifact_id=artifact_id,
            delta=state_delta,
            expected_state=_automation_toggle_expected_state(current_state, journey_uuid),
            conflict_detail="Automation changed while toggle was in progress",
            system_events=(
                backend_action_event(
                    artifact=artifact,
                    label=_AGENT_AUTOMATION_LABEL,
                    action_name="resume" if body.active else "pause",
                    summary={
                        "automation_id": journey_uuid,
                        "action": "resume" if body.active else "pause",
                        "active": body.active,
                    },
                ),
            ),
        )
        return _automation_response(
            success=True,
            message=automation.message or "Automation updated successfully",
            automation=automation,
        )
    except ToolError as exc:
        return _backend_rejection_response(
            action="toggle",
            artifact_id=artifact_id,
            current_user=current_user,
            exc=exc,
        )


async def delete_agent_automation(
    *,
    artifact_id: str,
    current_user: Auth0User,
    credentials: HTTPAuthorizationCredentials | None,
    require_artifact: RequireArtifact,
) -> AgentAutomationFromArtifactResponse:
    """Archive an Agent Playbook automation from its review artifact."""
    artifact = await require_artifact(artifact_id)
    await require_conversation_access(
        artifact.conversation_id,
        current_user.auth0_user_id,
        required_access_level=ARTIFACT_WRITE_ACCESS_LEVEL,
    )
    _require_draft_agent_automation_artifact(artifact, artifact_id)

    current_state = _automation_state_from_artifact(artifact, artifact_id)
    _reject_fresh_creation_claim(current_state)
    journey_uuid = current_state.automation_id
    if journey_uuid is None:
        await _apply_state_delta_if_matches(
            artifact_id=artifact_id,
            delta=dict(_DELETE_STATE_DELTA),
            expected_state=_automation_identity_expected_state(current_state, None),
            conflict_detail="Automation changed while delete was in progress",
        )
        return _automation_response(success=True, message="Automation already deleted")

    try:
        await _set_request_tool_context(current_user=current_user, credentials=credentials)
        try:
            automation = _automation_backend_payload(await _delete_automation_via_syncly_api(journey_uuid))
        except InvalidBackendPayload:
            return _automation_response(
                success=False,
                error="Automation delete failed: invalid backend response",
            )
        if not automation.success:
            return _automation_response(
                success=False,
                error=automation.error or "Automation delete failed",
            )
        try:
            _validate_delete_backend_match(automation=automation, journey_uuid=journey_uuid)
        except InvalidBackendPayload:
            return _automation_response(
                success=False,
                error="Automation delete failed: invalid backend response",
            )

        await _apply_state_delta_if_matches(
            artifact_id=artifact_id,
            delta=dict(_DELETE_STATE_DELTA),
            expected_state=_automation_identity_expected_state(current_state, journey_uuid),
            conflict_detail="Automation changed while delete was in progress",
        )
        return _automation_response(
            success=True,
            message=automation.message or "Automation deleted successfully",
            automation=automation,
        )
    except ToolError as exc:
        return _backend_rejection_response(
            action="delete",
            artifact_id=artifact_id,
            current_user=current_user,
            exc=exc,
        )


__all__ = [
    "AgentAutomationFromArtifactResponse",
    "CreateAgentAutomationFromArtifactRequest",
    "ToggleAgentAutomationActiveRequest",
    "create_agent_automation",
    "delete_agent_automation",
    "toggle_agent_automation",
]
