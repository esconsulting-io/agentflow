"""Agent-automation artifact endpoint helpers."""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from typing import Annotated, Any

from fastapi import HTTPException
from fastapi.security import HTTPAuthorizationCredentials
from pydantic import BaseModel, ConfigDict, StringConstraints, ValidationError, ValidationInfo, field_validator
from pydantic.alias_generators import to_camel

from app.endpoints._artifact_action_helpers import (
    RequireArtifact,
    WriteActionContext,
    apply_artifact_state_delta as _apply_state_delta,
)
from app.endpoints.request_context import set_request_tool_context as _set_request_tool_context
from app.middleware.auth0_middleware import Auth0User
from framework.artifacts.state_models import DraftAgentAutomationState
from framework.database.base import ArtifactData
from framework.exceptions import ToolError
from framework.logging.enhanced_logger import get_logger
from framework.services.access_control_service import require_conversation_access
from framework.services.artifact_service import ArtifactService
from framework.utils.graphql_helper import execute_graphql

logger = get_logger()

AUTOMATION_NODE_KEY = "agent_chat"
AUTOMATION_NODE_TYPE = "agentflow_chat"
AUTOMATION_TRIGGER_KEY = "agent-automation-schedule"
AUTOMATION_OBJECT_TYPE = "schedule"
AUTOMATION_WORKFLOW_TYPE = "AGENTIC_PLAYBOOK"
AUTOMATION_CREATING_STALE_SECONDS = 300

_CREATE_LOCKS: dict[str, asyncio.Lock] = {}
_CREATE_LOCKS_GUARD = asyncio.Lock()


class AutomationCreationInProgressError(Exception):
    """Raised when another request already owns automation creation for an artifact."""


JOURNEYS_QUERY = """
query AgentAutomationExistingJourneys {
  journeys {
    uuid
    name
    objectType
    workflowType
    status
    activeVersion
    metadata
  }
}
"""

JOURNEY_QUERY = """
query AgentAutomationJourney($uuid: ID!) {
  journey(uuid: $uuid) {
    uuid
    name
    objectType
    workflowType
    status
    activeVersion
    metadata
  }
}
"""

ENTRY_TRIGGERS_QUERY = """
query AgentAutomationEntryTriggers($journeyUuid: ID!) {
  entryTriggers(journeyUuid: $journeyUuid) {
    uuid
    key
    type
    active
    nextExecutionAt
  }
}
"""

CREATE_JOURNEY_WITH_GRAPH_MUTATION = """
mutation CreateJourneyWithGraph($input: CreateJourneyWithGraphInput!) {
  createJourneyWithGraph(input: $input) {
    uuid
    name
    status
    activeVersion
    metadata
  }
}
"""

UPSERT_ENTRY_TRIGGER_MUTATION = """
mutation UpsertEntryTrigger($input: UpsertEntryTriggerInput!) {
  upsertEntryTrigger(input: $input) {
    uuid
    key
    type
    active
    nextExecutionAt
  }
}
"""

PUBLISH_JOURNEY_MUTATION = """
mutation PublishJourney($uuid: ID!, $throwOnTriggerSyncError: Boolean) {
  publishJourney(uuid: $uuid, throwOnTriggerSyncError: $throwOnTriggerSyncError) {
    uuid
    name
    status
    activeVersion
    metadata
  }
}
"""

TOGGLE_TRIGGER_ACTIVE_MUTATION = """
mutation ToggleTriggerActive($triggerId: ID!, $active: Boolean!) {
  toggleTriggerActive(triggerId: $triggerId, active: $active) {
    uuid
    key
    type
    active
    nextExecutionAt
  }
}
"""

DELETE_JOURNEY_MUTATION = """
mutation DeleteJourney($uuid: ID!) {
  deleteJourney(uuid: $uuid)
}
"""

ARCHIVE_JOURNEY_MUTATION = """
mutation ArchiveJourney($uuid: ID!) {
  archiveJourney(uuid: $uuid) {
    uuid
    name
    status
    activeVersion
    metadata
  }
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
    def _strip_optional_list(cls, value: Any, info: ValidationInfo) -> Any:
        if not isinstance(value, list):
            return value
        if any(not isinstance(item, str) for item in value):
            raise ValueError(f"'{info.field_name}' entries must be strings")
        normalized = [item.strip() for item in value if item.strip()]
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


async def _get_create_lock(artifact_id: str) -> asyncio.Lock:
    async with _CREATE_LOCKS_GUARD:
        existing_lock = _CREATE_LOCKS.get(artifact_id)
        if existing_lock is not None:
            return existing_lock
        created_lock = asyncio.Lock()
        _CREATE_LOCKS[artifact_id] = created_lock
        return created_lock


async def _release_create_lock(artifact_id: str, create_lock: asyncio.Lock) -> None:
    async with _CREATE_LOCKS_GUARD:
        current = _CREATE_LOCKS.get(artifact_id)
        if current is create_lock and not create_lock.locked():
            _CREATE_LOCKS.pop(artifact_id, None)


def _automation_creating_is_stale(state: dict[str, Any]) -> bool:
    creating_at = state.get("automation_creating_at")
    if not creating_at:
        return True
    try:
        elapsed = (datetime.now(timezone.utc) - datetime.fromisoformat(str(creating_at))).total_seconds()
    except (TypeError, ValueError):
        return True
    return elapsed >= AUTOMATION_CREATING_STALE_SECONDS


async def _mark_creation_started(artifact_id: str) -> None:
    claimed_at = datetime.now(timezone.utc).isoformat()
    updated_artifact, previous_state = await ArtifactService.update_artifact_state_with_previous(
        artifact_id,
        {
            "automation_creating": True,
            "automation_creating_at": claimed_at,
            "automation_create_failed_at": None,
        },
    )
    if updated_artifact is None:
        raise HTTPException(status_code=404, detail=f"Artifact {artifact_id} not found")
    if _state_automation_id(previous_state) is not None:
        await ArtifactService.update_artifact_state(
            artifact_id,
            {
                "automation_creating": False,
                "automation_creating_at": None,
                "automation_create_failed_at": None,
            },
        )
        raise HTTPException(status_code=400, detail="Artifact already has an automation")
    if previous_state.get("automation_creating") and not _automation_creating_is_stale(previous_state):
        await _restore_previous_creation_claim_if_current(
            artifact_id=artifact_id,
            claimed_at=claimed_at,
            previous_state=previous_state,
        )
        raise AutomationCreationInProgressError


async def _restore_previous_creation_claim_if_current(
    *,
    artifact_id: str,
    claimed_at: str,
    previous_state: dict[str, Any],
) -> None:
    try:
        await ArtifactService.update_artifact_state_if_matches(
            artifact_id,
            {
                "automation_creating": previous_state.get("automation_creating"),
                "automation_creating_at": previous_state.get("automation_creating_at"),
                "automation_create_failed_at": previous_state.get("automation_create_failed_at"),
            },
            {
                "automation_creating": True,
                "automation_creating_at": claimed_at,
            },
        )
    except (RuntimeError, OSError):
        logger.warning(
            f"Failed to restore previous automation creation claim for artifact_id={artifact_id}",
            exc_info=True,
        )


async def _clear_creation_started(artifact_id: str) -> None:
    try:
        await ArtifactService.update_artifact_state(
            artifact_id,
            {
                "automation_creating": False,
                "automation_creating_at": None,
                "automation_create_failed_at": datetime.now(timezone.utc).isoformat(),
            },
        )
    except (RuntimeError, OSError):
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


def _clean_state_id(value: Any) -> str | None:
    if not isinstance(value, str) or not value.strip():
        return None
    return value.strip()


def _automation_state_from_artifact(artifact: ArtifactData, artifact_id: str) -> DraftAgentAutomationState:
    try:
        return DraftAgentAutomationState.from_artifact(artifact)
    except ValidationError:
        raise HTTPException(status_code=400, detail=f"Artifact {artifact_id} has invalid automation state") from None


def _state_automation_id(state: dict[str, Any]) -> str | None:
    return _clean_state_id(state.get("automation_id"))


def _playbook_route(journey_uuid: str | None) -> str | None:
    if not journey_uuid:
        return None
    return f"/agentic-playbooks/{journey_uuid}"


def _source_ref(
    *,
    artifact: ArtifactData,
    playbook_name: str,
    journey_uuid: str | None = None,
) -> dict[str, Any]:
    source_ref: dict[str, Any] = {
        "automationSource": "agentflow_artifact",
        "playbookName": playbook_name,
        "sourceConversationId": artifact.conversation_id,
        "sourceArtifactId": artifact.id,
        "workflowType": AUTOMATION_WORKFLOW_TYPE,
    }
    if journey_uuid:
        source_ref["playbookUuid"] = journey_uuid
    return source_ref


def _automation_from_parts(
    *,
    journey: dict[str, Any],
    trigger: dict[str, Any] | None,
) -> dict[str, Any]:
    journey_uuid = str(journey.get("uuid") or "")
    journey_status = str(journey.get("status") or "")
    trigger_active = bool(trigger.get("active")) if isinstance(trigger, dict) else False
    return {
        "journeyUuid": journey_uuid,
        "journeyName": journey.get("name"),
        "triggerUuid": trigger.get("uuid") if isinstance(trigger, dict) else None,
        "active": trigger_active and journey_status == "ACTIVE",
        "status": journey_status,
        "activeVersion": journey.get("activeVersion"),
        "nextExecutionAt": trigger.get("nextExecutionAt") if isinstance(trigger, dict) else None,
        "route": _playbook_route(journey_uuid),
    }


def _automation_state_update(
    automation: dict[str, Any],
    *,
    current_state: DraftAgentAutomationState | None = None,
) -> dict[str, Any]:
    active = bool(automation.get("active"))
    active_version = automation.get("activeVersion")
    if active_version is None and current_state is not None:
        active_version = current_state.active_version
    return {
        "automation_id": automation.get("journeyUuid"),
        "status": "active" if active else "paused",
        "automation_created": True,
        "automation_creating": False,
        "automation_creating_at": None,
        "automation_create_failed_at": None,
        "deleted": False,
        "active": active,
        "trigger_id": automation.get("triggerUuid"),
        "next_run_at": automation.get("nextExecutionAt"),
        "route": automation.get("route"),
        "backend_status": automation.get("status"),
        "active_version": active_version,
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


def _build_node_config(
    *,
    artifact: ArtifactData,
    body: CreateAgentAutomationFromArtifactRequest,
    current_user: Auth0User,
) -> dict[str, Any]:
    config: dict[str, Any] = {
        "prompt_template": body.instructions,
        "voice": "default",
        "style": "default",
        "title_template": body.name,
        "type": "agentic_playbook",
        "user_id": current_user.auth0_user_id,
        "source_ref": _source_ref(artifact=artifact, playbook_name=body.name),
    }

    optional_fields = {
        "selected_tools": body.selected_tools,
        "knowledge_bases": body.knowledge_bases,
        "skills": body.skills,
        "artifacts": body.artifacts,
        "model": body.model,
        "temperature": body.temperature,
        "max_tokens": body.max_tokens,
        "max_turns": body.max_turns,
        "enable_planning": body.enable_planning,
        "enable_reflection": body.enable_reflection,
        "reasoning_effort": body.reasoning_effort,
        "verbose": body.verbose,
    }
    for key, value in optional_fields.items():
        if value is not None:
            config[key] = value

    return config


def _build_journey_input(
    *,
    artifact: ArtifactData,
    body: CreateAgentAutomationFromArtifactRequest,
    current_user: Auth0User,
) -> dict[str, Any]:
    return {
        "name": body.name,
        "objectType": AUTOMATION_OBJECT_TYPE,
        "workflowType": AUTOMATION_WORKFLOW_TYPE,
        "metadata": {
            "automation_source": "agentflow_artifact",
            "source_conversation_id": artifact.conversation_id,
            "source_artifact_id": artifact.id,
            "bootstrapNodeKey": AUTOMATION_NODE_KEY,
            "bootstrapNodeType": AUTOMATION_NODE_TYPE,
            "workflowType": AUTOMATION_WORKFLOW_TYPE,
            "graphMode": "single_hidden_node",
        },
        "nodes": [
            {
                "key": AUTOMATION_NODE_KEY,
                "nodeType": AUTOMATION_NODE_TYPE,
                "name": "Agent Request",
                "description": "Runs the agent request",
                "icon": "forum",
                "config": _build_node_config(artifact=artifact, body=body, current_user=current_user),
            }
        ],
        "edges": [],
    }


def _build_trigger_input(
    *,
    artifact: ArtifactData,
    body: CreateAgentAutomationFromArtifactRequest,
    current_user: Auth0User,
    journey_uuid: str,
) -> dict[str, Any]:
    return {
        "journeyUuid": journey_uuid,
        "key": AUTOMATION_TRIGGER_KEY,
        "name": "Schedule",
        "type": "SCHEDULE",
        "active": True,
        "triggerConfig": {
            "runImmediately": bool(body.run_immediately),
            "userId": current_user.auth0_user_id,
            "sourceRef": _source_ref(artifact=artifact, playbook_name=body.name, journey_uuid=journey_uuid),
        },
        "deduplication": "always",
        "schedule": body.schedule,
        "timezone": body.timezone,
    }


async def _load_journey(journey_uuid: str) -> dict[str, Any] | None:
    result = await execute_graphql(
        "AgentAutomationJourney",
        JOURNEY_QUERY,
        {"uuid": journey_uuid},
        tool_name="agent_automation_from_artifact",
    )
    journey = result.get("journey") if isinstance(result, dict) else None
    return journey if isinstance(journey, dict) else None


async def _load_automation_trigger(journey_uuid: str) -> dict[str, Any] | None:
    result = await execute_graphql(
        "AgentAutomationEntryTriggers",
        ENTRY_TRIGGERS_QUERY,
        {"journeyUuid": journey_uuid},
        tool_name="agent_automation_from_artifact",
    )
    triggers = result.get("entryTriggers") if isinstance(result, dict) else None
    if not isinstance(triggers, list):
        return None
    for trigger in triggers:
        if isinstance(trigger, dict) and trigger.get("key") == AUTOMATION_TRIGGER_KEY:
            return trigger
    return None


async def _delete_draft_journey(journey_uuid: str) -> bool:
    result = await execute_graphql(
        "DeleteJourney",
        DELETE_JOURNEY_MUTATION,
        {"uuid": journey_uuid},
        tool_name="cleanup_agent_automation_from_artifact",
    )
    return bool(result.get("deleteJourney")) if isinstance(result, dict) else False


async def _archive_journey(journey_uuid: str) -> dict[str, Any] | None:
    result = await execute_graphql(
        "ArchiveJourney",
        ARCHIVE_JOURNEY_MUTATION,
        {"uuid": journey_uuid},
        tool_name="cleanup_agent_automation_from_artifact",
    )
    archived_journey = result.get("archiveJourney") if isinstance(result, dict) else None
    return archived_journey if isinstance(archived_journey, dict) else None


async def _cleanup_failed_automation_create(journey_uuid: str | None) -> None:
    if not journey_uuid:
        return

    try:
        journey = await _load_journey(journey_uuid)
        if not isinstance(journey, dict):
            return

        status = str(journey.get("status") or "")
        if status == "DRAFT":
            try:
                await _delete_draft_journey(journey_uuid)
            except ToolError as exc:
                if "ACTIVE" not in exc.message:
                    raise
                await _archive_journey(journey_uuid)
        elif status == "ACTIVE":
            await _archive_journey(journey_uuid)
    except (ToolError, RuntimeError, OSError, TypeError, ValueError) as exc:
        logger.warning(
            "Failed to clean up failed automation create",
            data={
                "journey_uuid": journey_uuid,
                "error": str(exc),
            },
            exc_info=True,
        )


def _is_existing_artifact_playbook(journey: dict[str, Any], artifact_id: str) -> bool:
    metadata_value = journey.get("metadata")
    metadata = metadata_value if isinstance(metadata_value, dict) else {}
    return (
        journey.get("workflowType") == AUTOMATION_WORKFLOW_TYPE
        and journey.get("objectType") == AUTOMATION_OBJECT_TYPE
        and journey.get("status") in {"DRAFT", "ACTIVE"}
        and metadata.get("source_artifact_id") == artifact_id
    )


async def _find_existing_artifact_playbook_journey(artifact_id: str) -> dict[str, Any] | None:
    result = await execute_graphql(
        "AgentAutomationExistingJourneys",
        JOURNEYS_QUERY,
        {},
        tool_name="agent_automation_from_artifact",
    )
    journeys = result.get("journeys") if isinstance(result, dict) else None
    if not isinstance(journeys, list):
        return None

    for journey in journeys:
        if not isinstance(journey, dict) or not _is_existing_artifact_playbook(journey, artifact_id):
            continue
        return journey
    return None


async def _discard_incomplete_existing_automation(journey: dict[str, Any]) -> None:
    journey_uuid = str(journey.get("uuid") or "").strip()
    if not journey_uuid:
        return

    status = str(journey.get("status") or "")
    if status == "DRAFT":
        deleted = await _delete_draft_journey(journey_uuid)
        if not deleted:
            raise ToolError(
                "Failed to delete incomplete draft automation before retry",
                tool_name="agent_automation_from_artifact",
            )
    elif status == "ACTIVE":
        archived = await _archive_journey(journey_uuid)
        if not isinstance(archived, dict):
            raise ToolError(
                "Failed to archive incomplete automation before retry",
                tool_name="agent_automation_from_artifact",
            )


async def _create_automation_with_existing_journey_api(
    *,
    artifact: ArtifactData,
    body: CreateAgentAutomationFromArtifactRequest,
    current_user: Auth0User,
) -> dict[str, Any] | None:
    existing_journey = await _find_existing_artifact_playbook_journey(artifact.id)
    if existing_journey is not None:
        existing_trigger = await _load_automation_trigger(str(existing_journey.get("uuid") or ""))
        if existing_journey.get("status") == "ACTIVE" and isinstance(existing_trigger, dict):
            return _automation_from_parts(journey=existing_journey, trigger=existing_trigger)
        await _discard_incomplete_existing_automation(existing_journey)

    journey_uuid: str | None = None
    try:
        create_result = await execute_graphql(
            "CreateJourneyWithGraph",
            CREATE_JOURNEY_WITH_GRAPH_MUTATION,
            {"input": _build_journey_input(artifact=artifact, body=body, current_user=current_user)},
            tool_name="create_agent_automation_from_artifact",
        )
        created_journey = create_result.get("createJourneyWithGraph") if isinstance(create_result, dict) else None
        if not isinstance(created_journey, dict) or not created_journey.get("uuid"):
            return None

        journey_uuid = str(created_journey["uuid"])
        trigger_result = await execute_graphql(
            "UpsertEntryTrigger",
            UPSERT_ENTRY_TRIGGER_MUTATION,
            {
                "input": _build_trigger_input(
                    artifact=artifact,
                    body=body,
                    current_user=current_user,
                    journey_uuid=journey_uuid,
                )
            },
            tool_name="create_agent_automation_from_artifact",
        )
        trigger = trigger_result.get("upsertEntryTrigger") if isinstance(trigger_result, dict) else None
        if not isinstance(trigger, dict):
            await _cleanup_failed_automation_create(journey_uuid)
            return None

        publish_result = await execute_graphql(
            "PublishJourney",
            PUBLISH_JOURNEY_MUTATION,
            {
                "uuid": journey_uuid,
                "throwOnTriggerSyncError": True,
            },
            tool_name="create_agent_automation_from_artifact",
        )
        published_journey = publish_result.get("publishJourney") if isinstance(publish_result, dict) else None
        if not isinstance(published_journey, dict):
            await _cleanup_failed_automation_create(journey_uuid)
            return None

        refreshed_trigger = await _load_automation_trigger(journey_uuid)
        return _automation_from_parts(journey=published_journey, trigger=refreshed_trigger or trigger)
    except Exception:
        await _cleanup_failed_automation_create(journey_uuid)
        raise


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

    create_lock = await _get_create_lock(artifact_id)
    try:
        async with create_lock:
            artifact = await require_artifact(artifact_id)
            await require_conversation_access(artifact.conversation_id, current_user.auth0_user_id)
            _require_draft_agent_automation_artifact(artifact, artifact_id)

            current_state = _automation_state_from_artifact(artifact, artifact_id)
            if _clean_state_id(current_state.automation_id) is not None:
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
                await _mark_creation_started(artifact_id)
            except AutomationCreationInProgressError:
                return _automation_response(
                    success=False,
                    error="Automation creation is already in progress for this draft",
                )
            try:
                await _set_request_tool_context(current_user=current_user, credentials=credentials)
                automation = await _create_automation_with_existing_journey_api(
                    artifact=artifact,
                    body=body,
                    current_user=current_user,
                )
                if not isinstance(automation, dict):
                    await _clear_creation_started(artifact_id)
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
                await _clear_creation_started(artifact_id)
                raise
            except ToolError as exc:
                await _clear_creation_started(artifact_id)
                return _backend_rejection_response(
                    action="creation",
                    artifact_id=artifact_id,
                    current_user=current_user,
                    exc=exc,
                )
            except Exception:
                await _clear_creation_started(artifact_id)
                logger.error(
                    f"Failed to create automation from artifact artifact_id={artifact_id} "
                    f"user_id={current_user.auth0_user_id}",
                    exc_info=True,
                )
                raise HTTPException(status_code=500, detail="Failed to create automation") from None
    finally:
        await _release_create_lock(artifact_id, create_lock)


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

    current_state = _automation_state_from_artifact(artifact, artifact_id)
    journey_uuid = _clean_state_id(current_state.automation_id)
    if journey_uuid is None:
        raise HTTPException(status_code=400, detail="Artifact does not have an automation to toggle")

    try:
        await _set_request_tool_context(current_user=current_user, credentials=credentials)
        trigger = await _load_automation_trigger(journey_uuid)
        if not isinstance(trigger, dict) or not trigger.get("uuid"):
            return _automation_response(success=False, error="Automation schedule was not found")

        toggle_result = await execute_graphql(
            "ToggleTriggerActive",
            TOGGLE_TRIGGER_ACTIVE_MUTATION,
            {"triggerId": trigger["uuid"], "active": body.active},
            tool_name="toggle_agent_automation_from_artifact",
        )
        toggled_trigger = toggle_result.get("toggleTriggerActive") if isinstance(toggle_result, dict) else None
        if not isinstance(toggled_trigger, dict):
            return _automation_response(
                success=False,
                error="Automation toggle failed: invalid backend response",
            )

        journey = await _load_journey(journey_uuid)
        if not isinstance(journey, dict):
            return _automation_response(
                success=False,
                error="Automation toggle failed: invalid journey response",
            )

        automation = _automation_from_parts(journey=journey, trigger=toggled_trigger)
        await _apply_state_delta(
            artifact_id=artifact_id,
            delta=_automation_state_update(automation, current_state=current_state),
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

    journey_uuid = _clean_state_id(_automation_state_from_artifact(artifact, artifact_id).automation_id)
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
            "ArchiveJourney",
            ARCHIVE_JOURNEY_MUTATION,
            {"uuid": journey_uuid},
            tool_name="delete_agent_automation_from_artifact",
        )
        archived_journey = result.get("archiveJourney") if isinstance(result, dict) else None
        if not isinstance(archived_journey, dict):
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
