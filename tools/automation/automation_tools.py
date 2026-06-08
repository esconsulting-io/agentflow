"""Workflow-owned automation tools."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Annotated, Any, Literal

from pydantic import Field, ValidationError

from framework.agent_request_options import (
    AGENT_REQUEST_MESSAGE_MAX_CHARS,
    AgentRequestOptions,
    ToolApprovalPoliciesRequest,
)
from framework.decorators.tool import tool
from framework.exceptions import ToolError
from framework.logging.enhanced_logger import get_logger
from framework.services.automation_api_client import (
    create_automation_via_api,
    delete_automation_via_api,
    launch_automation_via_api,
    pause_automation_via_api,
    resume_automation_via_api,
    run_automation_now_via_api,
    update_automation_via_api,
)
from framework.services.automation_artifacts import (
    automation_artifact_id_for_call,
    claim_automation_artifact_creation,
    get_automation_artifact,
    mark_automation_artifact_creation_failed,
    mark_automation_artifact_creation_started,
    update_automation_artifact,
)

logger = get_logger()

AutomationName = Annotated[str, Field(min_length=1, max_length=255)]
AutomationInstructions = Annotated[str | None, Field(default=None, max_length=AGENT_REQUEST_MESSAGE_MAX_CHARS)]
AutomationTriggerKind = Literal["ONE_TIME", "RECURRING", "EVENT"]
AutomationTarget = Literal["current_conversation", "none"]
AutomationTargetUpdate = Literal["current_conversation", "none", "leave_unchanged"]
AutomationWorkflowType = Literal["DETERMINISTIC", "AGENTIC_PLAYBOOK"]
EVENT_TRIGGER_GUIDANCE = (
    "For EVENT triggers, event_config must use workflow event names exactly, for example "
    '{"source":"slack","eventType":"message_posted"} for Slack messages, '
    '{"source":"slack","eventType":"agent_mentioned"} for Slack app mentions, or '
    '{"source":"mail","eventType":"email_received"} for received email.'
)
CREATE_AUTOMATION_CLAIM_TIMEOUT = timedelta(minutes=10)


def _any_provided(*values: Any) -> bool:
    return any(value is not None for value in values)


def _tool_error(tool_name: str, message: str) -> ToolError:
    return ToolError(message, tool_name=tool_name, is_retryable=False, error_type="VALIDATION_ERROR")


def _require_runtime_id(value: Any, field_name: str, tool_name: str) -> str:
    if not isinstance(value, str) or not value or value.strip() != value:
        raise _tool_error(tool_name, f"{field_name} is required")
    return value


def _exact_string(value: Any, field_name: str, tool_name: str) -> str:
    if not isinstance(value, str) or not value or value.strip() != value:
        raise _tool_error(tool_name, f"{field_name} must be a non-empty exact string")
    return value


def _optional_exact_string(value: Any, field_name: str, tool_name: str) -> str | None:
    if value is None:
        return None
    return _exact_string(value, field_name, tool_name)


def _optional_iso(value: Any, field_name: str, tool_name: str) -> str | None:
    text = _optional_exact_string(value, field_name, tool_name)
    if text is None:
        return None
    return _validate_iso_text(text, field_name, tool_name)


def _exact_iso(value: Any, field_name: str, tool_name: str) -> str:
    text = _exact_string(value, field_name, tool_name)
    return _validate_iso_text(text, field_name, tool_name)


def _validate_iso_text(text: str, field_name: str, tool_name: str) -> str:
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError as exc:
        raise _tool_error(tool_name, f"{field_name} must be an ISO datetime") from exc
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise _tool_error(tool_name, f"{field_name} must include a timezone")
    return text


def _optional_bool(value: Any, field_name: str, tool_name: str) -> bool | None:
    if value is None:
        return None
    if not isinstance(value, bool):
        raise _tool_error(tool_name, f"{field_name} must be a boolean")
    return value


def _automation_ref(conversation_id: str) -> dict[str, str]:
    return {"type": "conversation", "id": conversation_id}


def _metadata_for_current_conversation(
    *,
    conversation_id: str,
    artifact_id: str,
    target: AutomationTarget,
) -> dict[str, Any]:
    metadata: dict[str, Any] = {
        "source": _automation_ref(conversation_id),
        "artifactId": artifact_id,
    }
    if target == "current_conversation":
        metadata["target"] = _automation_ref(conversation_id)
    return metadata


def _metadata_update_for_current_conversation(
    *,
    conversation_id: str,
    artifact_id: str | None,
    target: AutomationTargetUpdate,
) -> dict[str, Any] | None:
    if target == "leave_unchanged" and artifact_id is None:
        return None
    metadata: dict[str, Any] = {}
    if artifact_id is not None:
        metadata["artifactId"] = artifact_id
    if target == "current_conversation":
        metadata["target"] = _automation_ref(conversation_id)
    if target == "none":
        metadata["target"] = None
    return metadata


def _parse_claimed_at(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value or value.strip() != value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        return None
    return parsed


def _syncing_claim_is_stale(state: dict[str, Any]) -> bool:
    if state.get("sync_status") != "syncing":
        return False
    claimed_at = _parse_claimed_at(state.get("last_operation_at"))
    if claimed_at is None:
        return False
    return datetime.now(timezone.utc) - claimed_at.astimezone(timezone.utc) >= CREATE_AUTOMATION_CLAIM_TIMEOUT


def _existing_create_result(artifact: Any, tool_name: str) -> dict[str, Any] | None:
    if not isinstance(artifact.content, dict):
        raise _tool_error(tool_name, "existing automation artifact content is invalid")
    journey_uuid = artifact.content.get("journeyUuid")
    if isinstance(journey_uuid, str) and journey_uuid and journey_uuid.strip() == journey_uuid:
        return {
            "message": "Automation already created for this tool call",
            "artifact_id": artifact.id,
            "automation": artifact.content,
        }
    state = artifact.state if isinstance(getattr(artifact, "state", None), dict) else {}
    if state.get("sync_status") == "error":
        return None
    if _syncing_claim_is_stale(state):
        return None
    return {
        "message": "Automation creation already in progress for this tool call",
        "artifact_id": artifact.id,
        "automation": artifact.content,
    }


def _validate_create_shape(
    *,
    tool_name: str,
    nodes: list[dict[str, Any]] | None,
    edges: list[dict[str, Any]] | None,
    instructions: str | None,
    title: str | None,
    selected_tools: list[str] | None,
    tool_approval_policies: ToolApprovalPoliciesRequest | None,
    knowledge_bases: list[str] | None,
    skills: list[str] | None,
    artifacts: list[str] | None,
    model: str | None,
    temperature: float | int | None,
    max_tokens: int | None,
    max_turns: int | None,
    enable_planning: bool | None,
    enable_reflection: bool | None,
    reasoning_effort: str | None,
    verbose: bool | None,
) -> None:
    has_agent_request_fields = _any_provided(
        instructions,
        title,
        selected_tools,
        tool_approval_policies,
        knowledge_bases,
        skills,
        artifacts,
        model,
        temperature,
        max_tokens,
        max_turns,
        enable_planning,
        enable_reflection,
        reasoning_effort,
        verbose,
    )
    if nodes is not None and has_agent_request_fields:
        raise _tool_error(tool_name, "agent request fields cannot be used with explicit nodes")
    if nodes is None and edges is not None:
        raise _tool_error(tool_name, "edges require explicit nodes")


def _validate_update_shape(
    *,
    tool_name: str,
    trigger_kind: AutomationTriggerKind | None,
    run_at: str | None,
    schedule: str | None,
    timezone: str | None,
    run_immediately: bool | None,
    expires_at: str | None,
    event_config: dict[str, Any] | None,
) -> None:
    if trigger_kind is None and _any_provided(
        run_at,
        schedule,
        timezone,
        run_immediately,
        expires_at,
        event_config,
    ):
        raise _tool_error(tool_name, "trigger_kind is required when updating trigger fields")


def _build_trigger(
    *,
    tool_name: str,
    trigger_kind: AutomationTriggerKind,
    run_at: str | None,
    schedule: str | None,
    timezone: str | None,
    run_immediately: bool | None,
    expires_at: str | None,
    event_config: dict[str, Any] | None,
) -> dict[str, Any]:
    if trigger_kind == "ONE_TIME":
        if (
            schedule is not None
            or timezone is not None
            or run_immediately is not None
            or expires_at is not None
            or event_config is not None
        ):
            raise _tool_error(tool_name, "ONE_TIME triggers only accept run_at")
        return {"kind": "ONE_TIME", "runAt": _exact_iso(run_at, "run_at", tool_name)}

    if trigger_kind == "RECURRING":
        if run_at is not None or event_config is not None:
            raise _tool_error(
                tool_name,
                "RECURRING triggers accept schedule, timezone, run_immediately, and expires_at",
            )
        trigger = {
            "kind": "RECURRING",
            "schedule": _exact_string(schedule, "schedule", tool_name),
            "timezone": _exact_string(timezone, "timezone", tool_name),
        }
        if run_immediately is not None:
            trigger["runImmediately"] = _optional_bool(run_immediately, "run_immediately", tool_name)
        if expires_at is not None:
            trigger["expiresAt"] = _optional_iso(expires_at, "expires_at", tool_name)
        return trigger

    if run_at is not None or schedule is not None or timezone is not None or run_immediately is not None:
        raise _tool_error(tool_name, "EVENT triggers only accept event_config and expires_at")
    if not isinstance(event_config, dict):
        raise _tool_error(tool_name, "event_config is required for EVENT triggers")
    if "expiresAt" in event_config:
        raise _tool_error(tool_name, "Use expires_at instead of event_config.expiresAt")
    source = _exact_string(event_config.get("source"), "event_config.source", tool_name)
    event_type = _exact_string(event_config.get("eventType"), "event_config.eventType", tool_name)
    trigger = {
        "kind": "EVENT",
        "eventConfig": {**event_config, "source": source, "eventType": event_type},
    }
    if expires_at is not None:
        trigger["expiresAt"] = _optional_iso(expires_at, "expires_at", tool_name)
    return trigger


def _build_agent_request(
    *,
    tool_name: str,
    instructions: str | None,
    title: str | None,
    selected_tools: list[str] | None,
    tool_approval_policies: ToolApprovalPoliciesRequest | None,
    knowledge_bases: list[str] | None,
    skills: list[str] | None,
    artifacts: list[str] | None,
    model: str | None,
    temperature: float | int | None,
    max_tokens: int | None,
    max_turns: int | None,
    enable_planning: bool | None,
    enable_reflection: bool | None,
    reasoning_effort: str | None,
    verbose: bool | None,
) -> dict[str, Any] | None:
    if not _any_provided(
        instructions,
        title,
        selected_tools,
        tool_approval_policies,
        knowledge_bases,
        skills,
        artifacts,
        model,
        temperature,
        max_tokens,
        max_turns,
        enable_planning,
        enable_reflection,
        reasoning_effort,
        verbose,
    ):
        return None
    try:
        return AgentRequestOptions(
            instructions=instructions,
            title=title,
            selected_tools=selected_tools,
            tool_approval_policies=tool_approval_policies,
            knowledge_bases=knowledge_bases,
            skills=skills,
            artifacts=artifacts,
            model=model,
            temperature=temperature,
            max_tokens=max_tokens,
            max_turns=max_turns,
            enable_planning=enable_planning,
            enable_reflection=enable_reflection,
            reasoning_effort=reasoning_effort,
            verbose=verbose,
        ).to_workflow_api_payload()
    except ValidationError as exc:
        raise _tool_error(tool_name, str(exc)) from exc


def _artifact_id_from_automation(automation: dict[str, Any]) -> str | None:
    metadata = automation.get("metadata")
    if not isinstance(metadata, dict):
        return None
    automation_metadata = metadata.get("automation")
    if not isinstance(automation_metadata, dict):
        return None
    artifact_id = automation_metadata.get("artifactId")
    return artifact_id if isinstance(artifact_id, str) and artifact_id and artifact_id.strip() == artifact_id else None


async def _update_attached_artifact(
    *,
    artifact_id: str | None,
    call_id: str,
    operation: str,
    automation: dict[str, Any],
    tool_name: str,
) -> str | None:
    resolved_artifact_id = _optional_exact_string(
        artifact_id, "artifact_id", tool_name
    ) or _artifact_id_from_automation(automation)
    if resolved_artifact_id:
        await update_automation_artifact(
            artifact_id=resolved_artifact_id,
            call_id=call_id,
            automation=automation,
            operation=operation,
        )
    return resolved_artifact_id


async def _persist_claimed_artifact_or_delete_automation(
    *,
    call_id: str,
    artifact_id: str,
    automation: dict[str, Any],
    tool_name: str,
) -> Any:
    try:
        artifact = await update_automation_artifact(
            artifact_id=artifact_id,
            call_id=call_id,
            automation=automation,
            operation="create",
        )
        if artifact is None:
            raise RuntimeError("automation artifact claim disappeared before persistence")
        return artifact
    except Exception as exc:
        journey_uuid = automation.get("journeyUuid")
        if isinstance(journey_uuid, str) and journey_uuid and journey_uuid.strip() == journey_uuid:
            try:
                await delete_automation_via_api(journey_uuid, tool_name=tool_name)
            except Exception as cleanup_error:  # noqa: BLE001 - best-effort compensation
                logger.warning(f"Failed to clean up automation after artifact update failure: {cleanup_error}")
        try:
            await mark_automation_artifact_creation_failed(artifact_id=artifact_id, error=str(exc))
        except Exception as mark_error:  # noqa: BLE001 - preserve original failure
            logger.warning(f"Failed to mark automation artifact creation failed: {mark_error}")
        raise


@tool(
    name="create_automation",
    agent=["MainAgent"],
    label="Create Automation",
    description=(
        "Create a workflow-owned automation. Use target='current_conversation' when future runs should append to "
        "this chat, or target='none' for a standalone workflow that runs independently. "
        f"{EVENT_TRIGGER_GUIDANCE} "
        "The tool creates a first-class automation artifact for review."
    ),
    tags=["automation", "workflow", "scheduling"],
    group="Automation",
    icon="agentic-playbook",
    progress_updates=(("creating_automation", "Creating the automation..."),),
)
async def create_automation(
    name: AutomationName,
    trigger_kind: AutomationTriggerKind,
    instructions: AutomationInstructions = None,
    target: AutomationTarget = "current_conversation",
    run_at: str | None = None,
    schedule: str | None = None,
    timezone: str | None = None,
    run_immediately: bool | None = None,
    expires_at: str | None = None,
    event_config: dict[str, Any] | None = None,
    object_type: str | None = None,
    workflow_type: AutomationWorkflowType = "AGENTIC_PLAYBOOK",
    nodes: list[dict[str, Any]] | None = None,
    edges: list[dict[str, Any]] | None = None,
    launch: bool = True,
    title: str | None = None,
    selected_tools: list[str] | None = None,
    tool_approval_policies: ToolApprovalPoliciesRequest | None = None,
    knowledge_bases: list[str] | None = None,
    skills: list[str] | None = None,
    artifacts: list[str] | None = None,
    model: str | None = None,
    temperature: float | int | None = None,
    max_tokens: int | None = None,
    max_turns: int | None = None,
    enable_planning: bool | None = None,
    enable_reflection: bool | None = None,
    reasoning_effort: str | None = None,
    verbose: bool | None = None,
    **kwargs: Any,
) -> dict[str, Any]:
    tool_name = "create_automation"
    conversation_id = _require_runtime_id(kwargs.get("conversation_id"), "conversation_id", tool_name)
    call_id = _require_runtime_id(kwargs.get("call_id"), "call_id", tool_name)
    artifact_id = automation_artifact_id_for_call(conversation_id, call_id)
    existing_artifact = await get_automation_artifact(artifact_id)
    if existing_artifact is not None:
        existing_result = _existing_create_result(existing_artifact, tool_name)
        if existing_result is not None:
            return existing_result
    _validate_create_shape(
        tool_name=tool_name,
        nodes=nodes,
        edges=edges,
        instructions=instructions,
        title=title,
        selected_tools=selected_tools,
        tool_approval_policies=tool_approval_policies,
        knowledge_bases=knowledge_bases,
        skills=skills,
        artifacts=artifacts,
        model=model,
        temperature=temperature,
        max_tokens=max_tokens,
        max_turns=max_turns,
        enable_planning=enable_planning,
        enable_reflection=enable_reflection,
        reasoning_effort=reasoning_effort,
        verbose=verbose,
    )
    exact_name = _exact_string(name, "name", tool_name)

    input_payload: dict[str, Any] = {
        "name": exact_name,
        "workflowType": workflow_type,
        "metadata": _metadata_for_current_conversation(
            conversation_id=conversation_id,
            artifact_id=artifact_id,
            target=target,
        ),
        "trigger": _build_trigger(
            tool_name=tool_name,
            trigger_kind=trigger_kind,
            run_at=run_at,
            schedule=schedule,
            timezone=timezone,
            run_immediately=run_immediately,
            expires_at=expires_at,
            event_config=event_config,
        ),
        "launch": launch,
    }
    if object_type is not None:
        input_payload["objectType"] = _exact_string(object_type, "object_type", tool_name)
    if nodes is not None:
        input_payload["nodes"] = nodes
        input_payload["edges"] = [] if edges is None else edges
    else:
        agent_request = _build_agent_request(
            tool_name=tool_name,
            instructions=instructions,
            title=title,
            selected_tools=selected_tools,
            tool_approval_policies=tool_approval_policies,
            knowledge_bases=knowledge_bases,
            skills=skills,
            artifacts=artifacts,
            model=model,
            temperature=temperature,
            max_tokens=max_tokens,
            max_turns=max_turns,
            enable_planning=enable_planning,
            enable_reflection=enable_reflection,
            reasoning_effort=reasoning_effort,
            verbose=verbose,
        )
        if agent_request is None:
            raise _tool_error(tool_name, "instructions is required when nodes are not provided")
        if instructions is None:
            raise _tool_error(tool_name, "instructions is required when nodes are not provided")
        input_payload["agentRequest"] = agent_request

    claimed_artifact, is_new_claim = await claim_automation_artifact_creation(
        conversation_id=conversation_id,
        call_id=call_id,
        artifact_id=artifact_id,
        name=exact_name,
    )
    if not is_new_claim:
        existing_result = _existing_create_result(claimed_artifact, tool_name)
        if existing_result is not None:
            return existing_result
        await mark_automation_artifact_creation_started(artifact_id=artifact_id, call_id=call_id, name=exact_name)

    try:
        result = await create_automation_via_api(input_payload, tool_name=tool_name)
    except Exception as exc:
        try:
            await mark_automation_artifact_creation_failed(artifact_id=artifact_id, error=str(exc))
        except Exception as mark_error:  # noqa: BLE001 - preserve original failure
            logger.warning(f"Failed to mark automation artifact creation failed: {mark_error}")
        raise
    automation = result["automation"]
    artifact = await _persist_claimed_artifact_or_delete_automation(
        call_id=call_id,
        artifact_id=artifact_id,
        automation=automation,
        tool_name=tool_name,
    )
    return {"message": result.get("message"), "artifact_id": artifact.id, "automation": automation}


@tool(
    name="update_automation",
    agent=["MainAgent"],
    label="Update Automation",
    description=(
        "Update an existing workflow-owned automation and refresh its automation artifact when provided. "
        f"{EVENT_TRIGGER_GUIDANCE}"
    ),
    tags=["automation", "workflow"],
    group="Automation",
    icon="pencil-square",
    progress_updates=(("updating_automation", "Updating the automation..."),),
)
async def update_automation(
    journey_uuid: str,
    artifact_id: str | None = None,
    name: str | None = None,
    trigger_kind: AutomationTriggerKind | None = None,
    instructions: AutomationInstructions = None,
    target: AutomationTargetUpdate = "leave_unchanged",
    run_at: str | None = None,
    schedule: str | None = None,
    timezone: str | None = None,
    run_immediately: bool | None = None,
    expires_at: str | None = None,
    event_config: dict[str, Any] | None = None,
    object_type: str | None = None,
    title: str | None = None,
    selected_tools: list[str] | None = None,
    tool_approval_policies: ToolApprovalPoliciesRequest | None = None,
    knowledge_bases: list[str] | None = None,
    skills: list[str] | None = None,
    artifacts: list[str] | None = None,
    model: str | None = None,
    temperature: float | int | None = None,
    max_tokens: int | None = None,
    max_turns: int | None = None,
    enable_planning: bool | None = None,
    enable_reflection: bool | None = None,
    reasoning_effort: str | None = None,
    verbose: bool | None = None,
    **kwargs: Any,
) -> dict[str, Any]:
    tool_name = "update_automation"
    conversation_id = _require_runtime_id(kwargs.get("conversation_id"), "conversation_id", tool_name)
    call_id = _require_runtime_id(kwargs.get("call_id"), "call_id", tool_name)
    _validate_update_shape(
        tool_name=tool_name,
        trigger_kind=trigger_kind,
        run_at=run_at,
        schedule=schedule,
        timezone=timezone,
        run_immediately=run_immediately,
        expires_at=expires_at,
        event_config=event_config,
    )
    input_payload: dict[str, Any] = {"journeyUuid": _exact_string(journey_uuid, "journey_uuid", tool_name)}
    if name is not None:
        input_payload["name"] = _exact_string(name, "name", tool_name)
    if object_type is not None:
        input_payload["objectType"] = _exact_string(object_type, "object_type", tool_name)
    metadata = _metadata_update_for_current_conversation(
        conversation_id=conversation_id,
        artifact_id=artifact_id,
        target=target,
    )
    if metadata is not None:
        input_payload["metadata"] = metadata
    if trigger_kind is not None:
        input_payload["trigger"] = _build_trigger(
            tool_name=tool_name,
            trigger_kind=trigger_kind,
            run_at=run_at,
            schedule=schedule,
            timezone=timezone,
            run_immediately=run_immediately,
            expires_at=expires_at,
            event_config=event_config,
        )
    agent_request = _build_agent_request(
        tool_name=tool_name,
        instructions=instructions,
        title=title,
        selected_tools=selected_tools,
        tool_approval_policies=tool_approval_policies,
        knowledge_bases=knowledge_bases,
        skills=skills,
        artifacts=artifacts,
        model=model,
        temperature=temperature,
        max_tokens=max_tokens,
        max_turns=max_turns,
        enable_planning=enable_planning,
        enable_reflection=enable_reflection,
        reasoning_effort=reasoning_effort,
        verbose=verbose,
    )
    if agent_request is not None:
        input_payload["agentRequest"] = agent_request
    if len(input_payload) == 1:
        raise _tool_error(tool_name, "at least one automation field is required to update")
    result = await update_automation_via_api(input_payload, tool_name=tool_name)
    automation = result["automation"]
    resolved_artifact_id = await _update_attached_artifact(
        artifact_id=artifact_id,
        call_id=call_id,
        operation="update",
        automation=automation,
        tool_name=tool_name,
    )
    return {"message": result.get("message"), "artifact_id": resolved_artifact_id, "automation": automation}


async def _automation_lifecycle_tool(
    *,
    tool_name: str,
    journey_uuid: str,
    artifact_id: str | None,
    call_id: str,
    operation: str,
    api_call,
) -> dict[str, Any]:
    result = await api_call(_exact_string(journey_uuid, "journey_uuid", tool_name), tool_name=tool_name)
    automation = result["automation"]
    resolved_artifact_id = await _update_attached_artifact(
        artifact_id=artifact_id,
        call_id=call_id,
        operation=operation,
        automation=automation,
        tool_name=tool_name,
    )
    return {"message": result.get("message"), "artifact_id": resolved_artifact_id, "automation": automation}


@tool(
    name="launch_automation",
    agent=["MainAgent"],
    label="Launch Automation",
    description="Publish a draft automation so its triggers can run.",
    tags=["automation", "workflow"],
    group="Automation",
    icon="play",
)
async def launch_automation(journey_uuid: str, artifact_id: str | None = None, **kwargs: Any) -> dict[str, Any]:
    call_id = _require_runtime_id(kwargs.get("call_id"), "call_id", "launch_automation")
    return await _automation_lifecycle_tool(
        tool_name="launch_automation",
        journey_uuid=journey_uuid,
        artifact_id=artifact_id,
        call_id=call_id,
        operation="launch",
        api_call=launch_automation_via_api,
    )


@tool(
    name="pause_automation",
    agent=["MainAgent"],
    label="Pause Automation",
    description="Pause an active automation without deleting it.",
    tags=["automation", "workflow"],
    group="Automation",
    icon="pause",
)
async def pause_automation(journey_uuid: str, artifact_id: str | None = None, **kwargs: Any) -> dict[str, Any]:
    call_id = _require_runtime_id(kwargs.get("call_id"), "call_id", "pause_automation")
    return await _automation_lifecycle_tool(
        tool_name="pause_automation",
        journey_uuid=journey_uuid,
        artifact_id=artifact_id,
        call_id=call_id,
        operation="pause",
        api_call=pause_automation_via_api,
    )


@tool(
    name="resume_automation",
    agent=["MainAgent"],
    label="Resume Automation",
    description="Resume a paused automation.",
    tags=["automation", "workflow"],
    group="Automation",
    icon="play",
)
async def resume_automation(journey_uuid: str, artifact_id: str | None = None, **kwargs: Any) -> dict[str, Any]:
    call_id = _require_runtime_id(kwargs.get("call_id"), "call_id", "resume_automation")
    return await _automation_lifecycle_tool(
        tool_name="resume_automation",
        journey_uuid=journey_uuid,
        artifact_id=artifact_id,
        call_id=call_id,
        operation="resume",
        api_call=resume_automation_via_api,
    )


@tool(
    name="delete_automation",
    agent=["MainAgent"],
    label="Delete Automation",
    description="Archive/delete an automation and mark its artifact deleted when provided.",
    tags=["automation", "workflow"],
    group="Automation",
    icon="trash",
)
async def delete_automation(journey_uuid: str, artifact_id: str | None = None, **kwargs: Any) -> dict[str, Any]:
    call_id = _require_runtime_id(kwargs.get("call_id"), "call_id", "delete_automation")
    return await _automation_lifecycle_tool(
        tool_name="delete_automation",
        journey_uuid=journey_uuid,
        artifact_id=artifact_id,
        call_id=call_id,
        operation="delete",
        api_call=delete_automation_via_api,
    )


@tool(
    name="run_automation_now",
    agent=["MainAgent"],
    label="Run Automation Now",
    description="Queue an immediate run for an automation schedule trigger.",
    tags=["automation", "workflow"],
    group="Automation",
    icon="bolt",
)
async def run_automation_now(
    journey_uuid: str,
    artifact_id: str | None = None,
    trigger_key: str | None = None,
    **kwargs: Any,
) -> dict[str, Any]:
    tool_name = "run_automation_now"
    call_id = _require_runtime_id(kwargs.get("call_id"), "call_id", tool_name)
    result = await run_automation_now_via_api(
        _exact_string(journey_uuid, "journey_uuid", tool_name),
        trigger_key=_optional_exact_string(trigger_key, "trigger_key", tool_name),
        tool_name=tool_name,
    )
    automation = result["automation"]
    resolved_artifact_id = await _update_attached_artifact(
        artifact_id=artifact_id,
        call_id=call_id,
        operation="run_now",
        automation=automation,
        tool_name=tool_name,
    )
    return {"message": result.get("message"), "artifact_id": resolved_artifact_id, "automation": automation}
