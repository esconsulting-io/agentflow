"""Workflow-owned automation tools."""

from __future__ import annotations

import asyncio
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
from framework.execution.runtime_context import RuntimeContext
from framework.goals.models import GOAL_ACTIVE_STATUSES
from framework.logging.enhanced_logger import get_logger
from framework.security.redaction import redact_text
from framework.services.automation_api_client import (
    create_automation_via_api,
    delete_automation_via_api,
    get_automation_journey_via_api,
    launch_automation_via_api,
    list_automation_entry_triggers_via_api,
    list_automation_journeys_via_api,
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
from framework.services.goal_service import GoalService
from tools.automation.event_guidance import EVENT_TRIGGER_GUIDANCE

logger = get_logger()

AutomationName = Annotated[str, Field(min_length=1, max_length=255)]
AutomationJourneyUuid = Annotated[
    str,
    Field(
        min_length=1,
        description="Exact journey_uuid from list_automations, or from create_automation in the same conversation.",
    ),
]
AutomationInstructions = Annotated[str | None, Field(default=None, max_length=AGENT_REQUEST_MESSAGE_MAX_CHARS)]
AutomationTriggerKind = Literal["ONE_TIME", "RECURRING", "EVENT"]
AutomationTarget = Literal["current_conversation", "none"]
AutomationTargetUpdate = Literal["current_conversation", "none", "leave_unchanged"]
AutomationWorkflowType = Literal["DETERMINISTIC", "AGENTIC_PLAYBOOK"]
GENERIC_AUTOMATION_SOURCE = "agentflow_workflow"
GENERIC_AUTOMATION_TRIGGER_KEY = "agent-automation-trigger"
AUTOMATION_TRIGGER_FETCH_CONCURRENCY = 8
TRIGGER_KIND_REQUIREMENTS = (
    "Trigger requirements: ONE_TIME requires run_at and accepts no other trigger fields; "
    "RECURRING requires schedule and timezone, and may include run_immediately or expires_at; "
    "EVENT requires event_config, may include expires_at, and must not include run_at, schedule, timezone, "
    "or run_immediately."
)
CREATE_AUTOMATION_CLAIM_TIMEOUT = timedelta(minutes=10)
GOAL_WAIT_AUTOMATION_MESSAGE = (
    "create_automation is not the goal wait engine. For active goals, use delay, wait_until, or wait_for_any."
)


def _any_provided(*values: Any) -> bool:
    return any(value is not None for value in values)


def _tool_error(tool_name: str, message: str) -> ToolError:
    return ToolError(message, tool_name=tool_name, is_retryable=False, error_type="VALIDATION_ERROR")


def _require_runtime_id(value: Any, field_name: str, tool_name: str) -> str:
    if not isinstance(value, str) or not value or value.strip() != value:
        raise _tool_error(tool_name, f"{field_name} is required")
    return value


async def _reject_active_goal_wait_fallback(conversation_id: str, request_context: Any, *, tool_name: str) -> None:
    if isinstance(request_context, RuntimeContext) and request_context.goal_mode_active:
        raise _tool_error(tool_name, GOAL_WAIT_AUTOMATION_MESSAGE)
    active_goal = await GoalService.get_active_goal(conversation_id)
    if active_goal is not None and active_goal.goal.status in GOAL_ACTIVE_STATUSES:
        raise _tool_error(tool_name, GOAL_WAIT_AUTOMATION_MESSAGE)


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
        parsed = datetime.fromisoformat(text)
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
        parsed = datetime.fromisoformat(value)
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
        f"{TRIGGER_KIND_REQUIREMENTS} "
        f"{EVENT_TRIGGER_GUIDANCE} "
        "Do not use this to manage goal waits; goal waits use delay, wait_until, or wait_for_any. "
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
    enable_reflection: bool | None = None,
    reasoning_effort: str | None = None,
    verbose: bool | None = None,
    **kwargs: Any,
) -> dict[str, Any]:
    """Create a persistent scheduled or event-driven automation.

    Args:
        name: Exact human-readable automation name, 1-255 characters, for example "Daily renewal risk review".
        trigger_kind: Trigger type. Use "ONE_TIME" with run_at, "RECURRING" with schedule and timezone, or "EVENT"
            with event_config.
        instructions: Natural-language task for the automation's agentic playbook. Required when nodes is omitted.
            Do not provide this with explicit nodes.
        target: Where future automation run output should go. Use "current_conversation" to append runs to this chat,
            or "none" for a standalone workflow.
        run_at: ISO 8601 datetime with timezone, required only when trigger_kind is "ONE_TIME", for example
            "2026-07-05T09:00:00Z" or "2026-07-05T09:00:00-04:00".
        schedule: Cron expression required when trigger_kind is "RECURRING", for example "0 9 * * MON" for Mondays
            at 09:00 in timezone.
        timezone: IANA timezone name required when trigger_kind is "RECURRING", for example "America/New_York".
        run_immediately: Optional RECURRING-only boolean. Set true to queue the first recurring run immediately after
            creation; omit or false to wait for the next scheduled time.
        expires_at: Optional ISO 8601 datetime with timezone for RECURRING or EVENT triggers, for example
            "2026-12-31T23:59:59Z". Do not use it with ONE_TIME.
        event_config: EVENT-only configuration object. Must include exact workflow event names as "source" and
            "eventType", for example {"source":"slack","eventType":"message_posted"}.
        object_type: Optional exact backend object type for the automation, when the caller knows the workflow-owned
            object category to create.
        workflow_type: Workflow implementation type. Use the default "AGENTIC_PLAYBOOK" for normal instruction-driven
            automations; "DETERMINISTIC" is for advanced raw workflow graph creation with nodes.
        nodes: Advanced escape hatch for supplying raw workflow graph nodes directly. Omit for normal automation
            creation; when provided, do not provide agent request fields such as instructions, selected_tools, or model.
        edges: Advanced raw workflow graph edges. Only provide with nodes; omit to let the tool send an empty edge list.
        launch: Whether to launch the automation immediately after creation. Defaults to true. Set false to create it
            without launching, then use launch_automation later when ready.
        title: Optional title for the generated agent request/playbook, for example "Renewal risk review".
        selected_tools: Optional run-scoped callable selection. Omit it to use the full runtime callable catalog,
            pass [] to disable every callable, or pass a catalog subset such as ["search_web", "send_email"].
            Context-limited callables still depend on the run; "planning" includes "update_plan" when it is visible.
        tool_approval_policies: Optional approval policy overrides for tools used by the automation agent.
        knowledge_bases: Optional list of exact knowledge base identifiers available to the automation agent.
        skills: Optional list of exact skill identifiers available to the automation agent.
        artifacts: Optional list of exact artifact identifiers available to the automation agent.
        model: Optional exact model identifier for the automation agent, for example "openai/gpt-5.4".
        temperature: Optional model temperature for the automation agent, using the model provider's numeric range.
        max_tokens: Optional maximum response token budget for each automation agent turn.
        max_turns: Optional maximum number of automation agent turns before stopping.
        enable_reflection: Optional boolean controlling whether the automation agent may run reflection.
        reasoning_effort: Optional reasoning effort for models that support it, for example "low", "medium", or "high".
        verbose: Optional boolean controlling verbose execution details for the automation agent.

    Returns:
        Automation creation result with the automation artifact id and backend automation snapshot.
    """
    tool_name = "create_automation"
    conversation_id = _require_runtime_id(kwargs.get("conversation_id"), "conversation_id", tool_name)
    call_id = _require_runtime_id(kwargs.get("call_id"), "call_id", tool_name)
    await _reject_active_goal_wait_fallback(conversation_id, kwargs.get("request_context"), tool_name=tool_name)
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
        "Get journey_uuid from list_automations. "
        f"{TRIGGER_KIND_REQUIREMENTS} "
        f"{EVENT_TRIGGER_GUIDANCE}"
    ),
    tags=["automation", "workflow"],
    group="Automation",
    icon="pencil-square",
    progress_updates=(("updating_automation", "Updating the automation..."),),
)
async def update_automation(
    journey_uuid: AutomationJourneyUuid,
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
    enable_reflection: bool | None = None,
    reasoning_effort: str | None = None,
    verbose: bool | None = None,
    **kwargs: Any,
) -> dict[str, Any]:
    """Update an existing persistent automation.

    Args:
        journey_uuid: Exact backend journey UUID from list_automations, or from create_automation in the same
            conversation.
        artifact_id: Optional automation artifact id to refresh after the backend update.
        name: Optional replacement human-readable automation name, 1-255 characters, for example
            "Daily renewal risk review".
        trigger_kind: Trigger type to set when changing trigger fields. Required if run_at, schedule, timezone,
            run_immediately, expires_at, or event_config is provided. Use "ONE_TIME", "RECURRING", or "EVENT".
        instructions: Optional replacement natural-language task for the automation's agentic playbook.
        target: Output destination update. Use "leave_unchanged" to preserve existing metadata, "current_conversation"
            to append future runs to this chat, or "none" to remove the conversation target.
        run_at: ISO 8601 datetime with timezone, required only when trigger_kind is "ONE_TIME", for example
            "2026-07-05T09:00:00Z" or "2026-07-05T09:00:00-04:00".
        schedule: Cron expression required when trigger_kind is "RECURRING", for example "0 9 * * MON" for Mondays
            at 09:00 in timezone.
        timezone: IANA timezone name required when trigger_kind is "RECURRING", for example "America/New_York".
        run_immediately: Optional RECURRING-only boolean. Set true to queue the first recurring run immediately after
            the trigger update; omit or false to wait for the next scheduled time.
        expires_at: Optional ISO 8601 datetime with timezone for RECURRING or EVENT triggers, for example
            "2026-12-31T23:59:59Z". Do not use it with ONE_TIME.
        event_config: EVENT-only configuration object. Must include exact workflow event names as "source" and
            "eventType", for example {"source":"slack","eventType":"message_posted"}.
        object_type: Optional exact backend object type to set when the caller knows the workflow-owned object category.
        title: Optional replacement title for the automation agent request/playbook, for example "Renewal risk review".
        selected_tools: Optional replacement run-scoped callable selection. Omit it to leave the current selection
            unchanged, pass [] to disable every callable, or pass a catalog subset such as ["search_web", "send_email"].
            Context-limited callables still depend on the run; "planning" includes "update_plan" when it is visible.
        tool_approval_policies: Optional replacement approval policy overrides for tools used by the automation agent.
        knowledge_bases: Optional replacement list of exact knowledge base identifiers available to the automation
            agent.
        skills: Optional replacement list of exact skill identifiers available to the automation agent.
        artifacts: Optional replacement list of exact artifact identifiers available to the automation agent.
        model: Optional replacement exact model identifier for the automation agent, for example "openai/gpt-5.4".
        temperature: Optional replacement model temperature for the automation agent, using the model provider's
            numeric range.
        max_tokens: Optional replacement maximum response token budget for each automation agent turn.
        max_turns: Optional replacement maximum number of automation agent turns before stopping.
        enable_reflection: Optional boolean controlling whether the automation agent may run reflection.
        reasoning_effort: Optional replacement reasoning effort for models that support it, for example "low",
            "medium", or "high".
        verbose: Optional boolean controlling verbose execution details for the automation agent.

    Returns:
        Automation update result with the refreshed artifact id, when available, and backend automation snapshot.
    """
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


def _is_generic_automation_journey(journey: dict[str, Any]) -> bool:
    metadata = journey.get("metadata")
    journey_uuid = journey.get("uuid")
    return (
        isinstance(metadata, dict)
        and metadata.get("automation_source") == GENERIC_AUTOMATION_SOURCE
        and isinstance(journey_uuid, str)
        and bool(journey_uuid)
        and journey_uuid.strip() == journey_uuid
    )


def _generic_automation_trigger(triggers: list[dict[str, Any]]) -> dict[str, Any] | None:
    for trigger in triggers:
        if trigger.get("key") == GENERIC_AUTOMATION_TRIGGER_KEY:
            return trigger
    return None


def _automation_trigger_kind(trigger: dict[str, Any] | None) -> str | None:
    if trigger is None:
        return None
    trigger_config = trigger.get("triggerConfig")
    if isinstance(trigger_config, dict):
        kind = trigger_config.get("kind")
        return kind if isinstance(kind, str) else None
    trigger_type = trigger.get("type")
    if trigger_type == "SCHEDULE":
        return None
    return trigger_type if isinstance(trigger_type, str) else None


def _automation_run_at(trigger: dict[str, Any] | None) -> Any:
    if trigger is None:
        return None
    trigger_config = trigger.get("triggerConfig")
    if isinstance(trigger_config, dict):
        return trigger_config.get("runAt")
    return None


def _automation_target(metadata: dict[str, Any]) -> Any:
    target = metadata.get("target")
    if target is None:
        return "none"
    return target


def _automation_last_run_at(journey: dict[str, Any], trigger: dict[str, Any] | None) -> Any:
    journey_last_run_at = journey.get("lastRunAt")
    if journey_last_run_at is not None:
        return journey_last_run_at
    return trigger.get("lastExecutedAt") if trigger else None


def _compact_automation_row(
    journey: dict[str, Any],
    triggers: list[dict[str, Any]],
    *,
    trigger_error: str | None = None,
) -> dict[str, Any]:
    metadata = journey.get("metadata") if isinstance(journey.get("metadata"), dict) else {}
    trigger = _generic_automation_trigger(triggers)
    row = {
        "journey_uuid": journey.get("uuid"),
        "name": journey.get("name"),
        "trigger_kind": _automation_trigger_kind(trigger),
        "schedule": trigger.get("schedule") if trigger else None,
        "run_at": _automation_run_at(trigger),
        "status": journey.get("status"),
        "target": _automation_target(metadata),
        "last_run_at": _automation_last_run_at(journey, trigger),
    }
    if trigger_error is not None:
        row["trigger_error"] = trigger_error
    return row


def _detailed_automation(journey: dict[str, Any], triggers: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        **_compact_automation_row(journey, triggers),
        "route": f"/agentic-playbooks/{journey.get('uuid')}",
        "object_type": journey.get("objectType"),
        "workflow_type": journey.get("workflowType"),
        "active_version": journey.get("activeVersion"),
        "metadata": journey.get("metadata") if isinstance(journey.get("metadata"), dict) else {},
        "triggers": triggers,
        "nodes": journey.get("nodes") if isinstance(journey.get("nodes"), list) else [],
        "edges": journey.get("edges") if isinstance(journey.get("edges"), list) else [],
        "created_at": journey.get("createdAt"),
        "updated_at": journey.get("updatedAt"),
    }


async def _fetch_automation_triggers(
    journey_uuid: str,
    *,
    semaphore: asyncio.Semaphore,
    tool_name: str,
) -> list[dict[str, Any]]:
    async with semaphore:
        return await list_automation_entry_triggers_via_api(journey_uuid, tool_name=tool_name)


async def _fetch_automation_trigger_lists(
    automation_journeys: list[dict[str, Any]],
    *,
    tool_name: str,
) -> list[list[dict[str, Any]] | Exception]:
    semaphore = asyncio.Semaphore(AUTOMATION_TRIGGER_FETCH_CONCURRENCY)
    results: list[Any] = []
    fetches = []
    for journey in automation_journeys:
        try:
            journey_uuid = _exact_string(journey.get("uuid"), "journey_uuid", tool_name)
        except ToolError as exc:
            results.append(exc)
            continue
        results.append(None)
        fetches.append(
            (
                len(results) - 1,
                _fetch_automation_triggers(journey_uuid, semaphore=semaphore, tool_name=tool_name),
            )
        )

    fetched_trigger_lists = await asyncio.gather(
        *(fetch for _, fetch in fetches),
        return_exceptions=True,
    )
    for (result_index, _), fetched_trigger_list in zip(fetches, fetched_trigger_lists, strict=True):
        results[result_index] = fetched_trigger_list
    return results


@tool(
    name="list_automations",
    agent=["MainAgent"],
    label="List Automations",
    description=(
        "List workflow-owned automations the current user can manage. Use this first when the user names an existing "
        "automation so mutating tools receive the correct journey_uuid."
    ),
    tags=["automation", "workflow"],
    group="Automation",
    icon="list",
)
async def list_automations() -> dict[str, Any]:
    tool_name = "list_automations"
    journeys = await list_automation_journeys_via_api(tool_name=tool_name)
    automation_journeys = [journey for journey in journeys if _is_generic_automation_journey(journey)]
    trigger_lists = await _fetch_automation_trigger_lists(automation_journeys, tool_name=tool_name)
    rows = []
    partial_failures = []
    for journey, triggers_or_error in zip(automation_journeys, trigger_lists, strict=True):
        if isinstance(triggers_or_error, Exception):
            error = redact_text(str(triggers_or_error))
            journey_uuid = journey.get("uuid") if isinstance(journey.get("uuid"), str) else None
            logger.warning(f"Failed to load automation triggers for {journey_uuid or 'unknown journey'}: {error}")
            partial_failures.append({"journey_uuid": journey_uuid, "error": error})
            rows.append(_compact_automation_row(journey, [], trigger_error=error))
        else:
            rows.append(_compact_automation_row(journey, triggers_or_error))
    result: dict[str, Any] = {"automations": rows}
    if partial_failures:
        result["partial_failures"] = partial_failures
    return result


@tool(
    name="get_automation",
    agent=["MainAgent"],
    label="Get Automation",
    description="Fetch full detail for one workflow-owned automation. Get journey_uuid from list_automations.",
    tags=["automation", "workflow"],
    group="Automation",
    icon="search",
)
async def get_automation(journey_uuid: AutomationJourneyUuid) -> dict[str, Any]:
    """Get an automation.

    Args:
        journey_uuid: Exact journey_uuid from list_automations.
    """
    tool_name = "get_automation"
    exact_journey_uuid = _exact_string(journey_uuid, "journey_uuid", tool_name)
    journey = await get_automation_journey_via_api(exact_journey_uuid, tool_name=tool_name)
    if journey is None or not _is_generic_automation_journey(journey):
        raise _tool_error(tool_name, "Automation was not found or is not accessible")
    triggers = await list_automation_entry_triggers_via_api(exact_journey_uuid, tool_name=tool_name)
    return {"automation": _detailed_automation(journey, triggers)}


async def _automation_lifecycle_tool(
    *,
    tool_name: str,
    journey_uuid: AutomationJourneyUuid,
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
    description="Publish a draft automation so its triggers can run. Get journey_uuid from list_automations.",
    tags=["automation", "workflow"],
    group="Automation",
    icon="play",
)
async def launch_automation(
    journey_uuid: AutomationJourneyUuid,
    artifact_id: str | None = None,
    **kwargs: Any,
) -> dict[str, Any]:
    """Launch an automation.

    Args:
        journey_uuid: Exact journey_uuid from list_automations, or from create_automation in the same conversation.
    """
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
    description="Pause an active automation without deleting it. Get journey_uuid from list_automations.",
    tags=["automation", "workflow"],
    group="Automation",
    icon="pause",
)
async def pause_automation(
    journey_uuid: AutomationJourneyUuid,
    artifact_id: str | None = None,
    **kwargs: Any,
) -> dict[str, Any]:
    """Pause an automation.

    Args:
        journey_uuid: Exact journey_uuid from list_automations, or from create_automation in the same conversation.
    """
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
    description="Resume a paused automation. Get journey_uuid from list_automations.",
    tags=["automation", "workflow"],
    group="Automation",
    icon="play",
)
async def resume_automation(
    journey_uuid: AutomationJourneyUuid,
    artifact_id: str | None = None,
    **kwargs: Any,
) -> dict[str, Any]:
    """Resume an automation.

    Args:
        journey_uuid: Exact journey_uuid from list_automations, or from create_automation in the same conversation.
    """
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
    description=(
        "Archive/delete an automation and mark its artifact deleted when provided. "
        "Get journey_uuid from list_automations."
    ),
    tags=["automation", "workflow"],
    group="Automation",
    icon="trash",
)
async def delete_automation(
    journey_uuid: AutomationJourneyUuid,
    artifact_id: str | None = None,
    **kwargs: Any,
) -> dict[str, Any]:
    """Delete an automation.

    Args:
        journey_uuid: Exact journey_uuid from list_automations, or from create_automation in the same conversation.
    """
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
    description="Queue an immediate run for an automation schedule trigger. Get journey_uuid from list_automations.",
    tags=["automation", "workflow"],
    group="Automation",
    icon="bolt",
)
async def run_automation_now(
    journey_uuid: AutomationJourneyUuid,
    artifact_id: str | None = None,
    trigger_key: str | None = None,
    **kwargs: Any,
) -> dict[str, Any]:
    """Run an automation now.

    Args:
        journey_uuid: Exact journey_uuid from list_automations, or from create_automation in the same conversation.
    """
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
