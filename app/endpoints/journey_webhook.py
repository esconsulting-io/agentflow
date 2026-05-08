# pyright: reportArgumentType=false
"""
Internal Journey webhook endpoint for third-party journey nodes.
"""

import asyncio
from datetime import datetime, timezone
import hashlib
import os
import re
from typing import Any
import uuid

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from app.endpoints.principal_guards import require_machine_principal
from app.endpoints.shared import collect_events_to_json, compact_metadata_values, get_agent_registry
from app.middleware.auth0_middleware import Auth0User, get_current_principal
from config.settings import MAIN_AGENT_NAME
from framework.context.tool_context import (
    clear_context,
    set_artifacts,
    set_full_context,
    set_knowledge_bases,
    set_personalization,
    set_skills,
)
from framework.database.base import AGENT_TEXT_PART_TYPE
from framework.database.connection import get_database, set_current_tenant
from framework.logging.enhanced_logger import get_logger
from framework.personalization import DEFAULT_PERSONALIZATION, normalize_style, normalize_voice
from framework.services.agent_follow_up_service import remove_seed_part_from_history
from framework.services.conversation_service import ConversationService, is_duplicate_conversation_part_error
from framework.streaming.artifact_parsers import prime_tenant_artifact_types_best_effort
from framework.utils.tool_selection import normalize_selected_tools_override

logger = get_logger()
router = APIRouter(prefix="/internal/journey", tags=["journey-webhook"])

TEMPLATE_PATTERN = re.compile(r"\{\{([^}]+)\}\}")
_TERMINAL_STATUSES = {"completed", "failed", "cancelled"}


class NodeExecutionPayload(BaseModel):
    journeyUuid: str
    journeyName: str = ""
    journeyVersion: int = 0
    instanceUuid: str
    tenantName: str
    requestedByUserId: str
    triggeredByUserId: str | None = None
    triggerType: str | None = None
    entryTriggerId: int | None = None
    nodeId: int
    nodeKey: str
    nodeLabel: str | None = None
    context: dict[str, Any]
    config: dict[str, Any]
    correlationId: str


class NodeExecutionResponse(BaseModel):
    success: bool
    result: dict[str, Any] | None = None
    error: str | None = None
    updatedContext: dict[str, Any] | None = None
    nextNodeKey: str | None = None


class ScheduledTaskExecutionPayload(BaseModel):
    tenantName: str
    conversationId: str
    scheduledTaskId: str
    requestedByUserId: str
    executionKey: str
    taskName: str
    instructions: str
    scheduledFor: str
    scheduleKind: str
    schedule: str | None = None
    timezone: str | None = None


def _validate_payload_principal_context(
    *,
    payload_tenant_name: str,
    payload_user_id: str,
    current_principal: Auth0User,
) -> None:
    if not payload_tenant_name or payload_tenant_name != current_principal.tenant_name:
        raise HTTPException(
            status_code=403,
            detail="Payload tenantName must match authenticated tenant context.",
        )
    if not payload_user_id or payload_user_id != current_principal.auth0_user_id:
        raise HTTPException(
            status_code=403,
            detail="Payload requestedByUserId must match authenticated machine user context.",
        )


def _resolve_path(data: dict[str, Any], path: str) -> Any:
    current: Any = data
    for part in path.split("."):
        if not isinstance(current, dict) or part not in current:
            return None
        current = current[part]
    return current


def _render_template(template: str, context: dict[str, Any]) -> tuple[str, list[str]]:
    """Render ``{{path.to.var}}`` templates against *context*.

    Returns ``(rendered_string, list_of_unresolved_variable_paths)``.
    """
    unresolved: list[str] = []

    def _replace(match: re.Match[str]) -> str:
        path = match.group(1).strip()
        value = _resolve_path(context, path)
        if value is None:
            unresolved.append(path)
            return ""
        return str(value)

    rendered = TEMPLATE_PATTERN.sub(_replace, template).strip()
    return rendered, unresolved


def _journey_chat_digest(correlation_id: str) -> str:
    return hashlib.sha256(correlation_id.encode("utf-8")).hexdigest()[:24]


def _journey_chat_call_id(correlation_id: str) -> str:
    return f"journey_chat_{_journey_chat_digest(correlation_id)}"


def _journey_chat_part_id(correlation_id: str) -> str:
    return f"msg_jchat_{_journey_chat_digest(correlation_id)}"


def _scheduled_task_digest(execution_key: str) -> str:
    return hashlib.sha256(execution_key.encode("utf-8")).hexdigest()[:24]


def _scheduled_task_call_id(execution_key: str) -> str:
    return f"scheduled_task_{_scheduled_task_digest(execution_key)}"


def _scheduled_task_part_id(execution_key: str) -> str:
    return f"msg_schedtask_{_scheduled_task_digest(execution_key)}"


def _xml_escape(value: Any) -> str:
    return str(value).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;")


def _format_attrs(attrs: dict[str, Any]) -> str:
    """Format a dict of attribute → value pairs as ` key="value"` tokens, skipping empties."""
    out: list[str] = []
    for key, value in attrs.items():
        if value is None:
            continue
        stringified = str(value).strip()
        if not stringified:
            continue
        out.append(f' {key}="{_xml_escape(stringified)}"')
    return "".join(out)


def _render_primary_object_block(primary: dict[str, Any]) -> str | None:
    """Render a structured <primary_object> block for the agent's system prompt.

    Relies on API-side enrichment to populate kind/name/account_id/account_name
    at the top level of primary_object. Returns None when kind is missing or
    unsupported (e.g. legacy journey types) so the block is simply omitted.
    """
    kind = primary.get("kind")
    if kind not in ("account", "contact", "opportunity"):
        return None

    object_id = str(primary.get("id") or "").strip()
    object_name = str(primary.get("name") or "").strip()
    account_id = str(primary.get("account_id") or "").strip()
    account_name = str(primary.get("account_name") or "").strip()
    properties = primary.get("properties") or {}

    header = f"<primary_object{_format_attrs({'kind': kind, 'id': object_id, 'name': object_name})}"

    owner_id = str(properties.get("owner_user_id") or "").strip()
    owner_name = str(properties.get("owner_name") or "").strip()
    owner_email = str(properties.get("owner_email") or "").strip()
    owner_tag = ""
    if owner_id or owner_name or owner_email:
        owner_attrs = _format_attrs({"id": owner_id, "name": owner_name, "email": owner_email})
        owner_tag = f"  <owner{owner_attrs}/>\n"

    account_tag = ""
    if kind != "account" and (account_id or account_name):
        account_attrs = _format_attrs({"id": account_id, "name": account_name})
        account_tag = f"  <account{account_attrs}/>\n"

    extras = ""
    if kind == "contact":
        extras = _format_attrs(
            {
                "email": properties.get("email"),
                "title": properties.get("title"),
            }
        )
    elif kind == "opportunity":
        extras = _format_attrs(
            {
                "stage": properties.get("stageName"),
                "amount": properties.get("amount"),
                "close_date": properties.get("closeDate"),
            }
        )

    inner = account_tag + owner_tag
    if not inner:
        return f"{header}{extras}/>"
    return f"{header}{extras}>\n{inner}</primary_object>"


def _build_journey_request_context(payload: NodeExecutionPayload) -> dict[str, Any]:
    """Build request_context for the journey agent run.

    Produces one structured <primary_object> block (registered under its own
    runtime_prompt_blocks key, not the overloaded "context") so the system
    prefix stays cache-stable via _build_session_context_block.
    """
    request_context: dict[str, Any] = {
        "user_company": payload.tenantName,
    }

    primary_object = payload.context.get("primary_object") or {}
    block = _render_primary_object_block(primary_object)
    if block:
        request_context["runtime_prompt_blocks"] = {"primary_object": block}

    return request_context


def _extract_configured_response_preferences(config: dict[str, Any]) -> dict[str, str] | None:
    """Return explicit node response preferences, if they should affect the prompt."""
    voice = normalize_voice(config.get("voice"))
    style = normalize_style(config.get("style"))
    if voice == DEFAULT_PERSONALIZATION["voice"] and style == DEFAULT_PERSONALIZATION["style"]:
        return None
    return {
        "voice": voice,
        "style": style,
        "customInstructions": "",
        "aboutUser": "",
    }


def _build_scheduled_task_prompt(payload: ScheduledTaskExecutionPayload) -> str:
    lines = [
        "A scheduled task is due.",
        f"- task_id: {payload.scheduledTaskId}",
        f"- name: {payload.taskName}",
        f"- scheduled_for: {payload.scheduledFor}",
        f"- schedule_kind: {payload.scheduleKind}",
    ]
    if payload.schedule:
        lines.append(f"- schedule: {payload.schedule}")
    if payload.timezone:
        lines.append(f"- timezone: {payload.timezone}")
    lines.extend(["", "Follow these instructions exactly:", payload.instructions])
    return "\n".join(lines).strip()


def _build_agent_run_kwargs(config: dict[str, Any]) -> dict[str, Any]:
    run_kwargs: dict[str, Any] = {}

    for key in (
        "model",
        "temperature",
        "max_tokens",
        "max_turns",
        "enable_planning",
        "enable_reflection",
        "reasoning_effort",
    ):
        val = config.get(key)
        if val is not None:
            run_kwargs[key] = val

    if normalized_tools := normalize_selected_tools_override(config.get("selected_tools")):
        run_kwargs["selected_tools"] = normalized_tools

    return run_kwargs


@router.post("/chat", response_model=NodeExecutionResponse)
async def execute_journey_agentflow_chat(
    payload: NodeExecutionPayload,
    current_principal: Auth0User = Depends(get_current_principal),
):
    require_machine_principal(
        current_principal,
        detail="Journey internal endpoints require a machine principal.",
    )
    _validate_payload_principal_context(
        payload_tenant_name=payload.tenantName,
        payload_user_id=payload.requestedByUserId,
        current_principal=current_principal,
    )

    config = payload.config or {}
    prompt_template = (config.get("prompt_template") or "").strip()
    user_id = current_principal.auth0_user_id
    tenant_name = current_principal.tenant_name

    if not prompt_template:
        return NodeExecutionResponse(success=False, error="Missing required config: prompt_template")
    if not user_id:
        return NodeExecutionResponse(success=False, error="Missing required payload field: requestedByUserId")
    if not tenant_name:
        return NodeExecutionResponse(success=False, error="Missing required payload field: tenantName")

    rendered_prompt, _ = _render_template(prompt_template, payload.context)
    if not rendered_prompt:
        return NodeExecutionResponse(success=False, error="Rendered prompt is empty")

    try:
        set_current_tenant(tenant_name)

        registry = get_agent_registry()
        main_agent = await registry.get_agent_by_name(MAIN_AGENT_NAME)
        if not main_agent:
            return NodeExecutionResponse(success=False, error="MainAgent not found for tenant")
        agent_id = getattr(main_agent, "_db_agent_id", None)
        if not agent_id:
            return NodeExecutionResponse(success=False, error="MainAgent is missing _db_agent_id")

        set_full_context(
            bearer_token=None,
            tenant_id=tenant_name,
            user_id=user_id,
            agent_id=str(agent_id),
        )
        response_preferences = _extract_configured_response_preferences(config)
        if response_preferences is not None:
            set_personalization(response_preferences)

        runtime_call_id = _journey_chat_call_id(payload.correlationId)
        message_id = _journey_chat_part_id(payload.correlationId)

        # primary_object is enriched by the API's resolvePrimaryObject at run
        # time. Top-level fields (kind, id, name, account_id, account_name) are
        # guaranteed for supported kinds; `properties` carries raw CRM fields.
        primary_object = payload.context.get("primary_object") or {}
        primary_kind = primary_object.get("kind")
        primary_id = str(primary_object.get("id") or "")
        primary_name = str(primary_object.get("name") or "")
        primary_account_id = str(primary_object.get("account_id") or "")
        primary_account_name = str(primary_object.get("account_name") or "")

        def _build_result_primary_object() -> dict[str, Any]:
            return {
                "kind": primary_kind,
                "id": primary_id,
                "name": primary_name,
                "account_id": primary_account_id,
                "account_name": primary_account_name,
            }

        db = await get_database()
        existing_parts = await db.get_parts_by_call_id(runtime_call_id)
        if existing_parts:
            has_terminal_part = any(p.status in _TERMINAL_STATUSES for p in existing_parts)
            assistant_parts = sorted(
                [p for p in existing_parts if p.part_type == AGENT_TEXT_PART_TYPE],
                key=lambda p: p.seq,
            )
            conv_id = existing_parts[0].conversation_id
            assistant_message = "\n\n".join((p.content or "").strip() for p in assistant_parts if p.content).strip()
            assistant_part_id = assistant_parts[-1].id if assistant_parts else None
            result_payload: dict[str, Any] = {
                "conversation_id": conv_id,
                "assistant_message": assistant_message,
                "assistant_part_id": assistant_part_id,
                "owner_user_id": user_id,
                "already_processed": True,
                "in_progress": not has_terminal_part,
                "primary_object": _build_result_primary_object(),
            }
            store_key = str(config.get("store_as") or "agentflow_chat")
            return NodeExecutionResponse(
                success=True,
                result=result_payload,
                updatedContext={"related_objects": {store_key: [result_payload]}},
            )

        conversation_id = str(config.get("conversation_id") or f"conv_{uuid.uuid4().hex[:12]}")
        title_template = str(config.get("title_template") or "").strip()
        raw_title = _render_template(title_template, payload.context)[0] if title_template else ""
        title = re.sub(r"[\s—\-:]+$", "", raw_title).strip() or "New Conversation"

        source_ref = config.get("source_ref") if isinstance(config.get("source_ref"), dict) else None
        source_metadata: dict[str, Any] = {
            "journey_uuid": payload.journeyUuid,
            "journey_name": payload.journeyName,
            "journey_version": payload.journeyVersion,
            "instance_uuid": payload.instanceUuid,
            "node_key": payload.nodeKey,
            "node_label": payload.nodeLabel,
            "correlation_id": payload.correlationId,
            "primary_object_kind": primary_kind,
            "primary_object_id": primary_id,
            "primary_object_name": primary_name,
            "primary_object_account_id": primary_account_id,
            "primary_object_account_name": primary_account_name,
            "trigger_type": payload.triggerType,
            "entry_trigger_id": payload.entryTriggerId,
        }
        if primary_kind:
            source_metadata["record_type"] = str(primary_kind)
        if primary_id:
            source_metadata["record_id"] = primary_id
        if source_ref:
            source_metadata["source_ref"] = source_ref
            if source_ref.get("playbookUuid"):
                source_metadata["playbook_uuid"] = source_ref["playbookUuid"]
            if source_ref.get("playbookName"):
                source_metadata["playbook_name"] = source_ref["playbookName"]
            if source_ref.get("workflowType"):
                source_metadata["workflow_type"] = source_ref["workflowType"]
        source_metadata = compact_metadata_values(source_metadata)

        metadata: dict[str, Any] = {
            "auto_created": True,
            "first_message_at": datetime.now(timezone.utc).isoformat(),
            "system_generated": True,
            "source": "journey",
            "source_id": payload.instanceUuid,
            "source_metadata": source_metadata,
            "journey_uuid": payload.journeyUuid,
            "journey_name": payload.journeyName,
            "journey_version": payload.journeyVersion,
            "instance_uuid": payload.instanceUuid,
            "node_key": payload.nodeKey,
            "node_label": payload.nodeLabel,
            "correlation_id": payload.correlationId,
            "primary_object_kind": primary_kind,
            "primary_object_id": primary_id,
            "record_type": str(primary_kind) if primary_kind else None,
            "record_id": primary_id or None,
            "trigger_type": payload.triggerType,
            "entry_trigger_id": payload.entryTriggerId,
        }
        metadata = compact_metadata_values(metadata)
        if payload.triggeredByUserId:
            metadata["triggered_by_user_id"] = payload.triggeredByUserId
        if isinstance(config.get("type"), str) and config.get("type"):
            metadata["type"] = config["type"]
        if source_ref:
            metadata["source_ref"] = source_ref

        conversation, _ = await ConversationService.ensure_conversation(
            user_id=user_id,
            conversation_id=conversation_id,
            title=title or "New Conversation",
            agent_id=agent_id,
            metadata=metadata,
            source="journey",
            source_id=payload.instanceUuid,
            source_metadata=source_metadata,
        )
        if not conversation:
            return NodeExecutionResponse(
                success=False,
                error=f"Failed to create or retrieve conversation {conversation_id}",
            )
        if conversation.user_id and conversation.user_id != user_id:
            return NodeExecutionResponse(
                success=False,
                error="Conversation belongs to a different user",
            )

        from framework.agents.agent import Agent

        history, history_seq_map = await Agent._rebuild_llm_history_from_parts(
            conversation_id,
            parent_call_id=None,
            include_seq_map=True,
        )

        initial_seq = await ConversationService.reserve_seq_block(conversation_id)
        try:
            await ConversationService.add_user_message_part(
                conversation_id=conversation_id,
                content=rendered_prompt,
                seq=initial_seq,
                part_id=message_id,
                root_call_id=runtime_call_id,
                extra_metadata={
                    "hidden": True,
                    "system_generated": True,
                    "source": "system",
                },
            )
        except Exception as exc:
            if not is_duplicate_conversation_part_error(exc):
                raise
            history, history_seq_map = await remove_seed_part_from_history(
                conversation_id=conversation_id,
                seed_part_id=message_id,
                history=history,
                history_seq_map=history_seq_map,
            )

        request_context = _build_journey_request_context(payload)

        kb_ids = config.get("knowledge_bases")
        if isinstance(kb_ids, list) and kb_ids:
            set_knowledge_bases(kb_ids)

        skill_names = config.get("skills")
        if isinstance(skill_names, list) and skill_names:
            set_skills(skill_names)

        artifact_names = config.get("artifacts")
        if isinstance(artifact_names, list) and artifact_names:
            set_artifacts(artifact_names)

        run_kwargs = _build_agent_run_kwargs(config)

        # Prime the streaming middleware's per-tenant artifact-type cache so
        # tenant-created artifact XML tags get buffered. Defaults stay
        # available even if this fails.
        await prime_tenant_artifact_types_best_effort(tenant_name)

        timeout = int(os.getenv("JOURNEY_AGENT_TIMEOUT_SECONDS", "300"))
        events = await asyncio.wait_for(
            collect_events_to_json(
                main_agent.run(
                    input=rendered_prompt,
                    stream=False,
                    verbose=config.get("verbose", False),
                    call_id=runtime_call_id,
                    conversation_id=conversation_id,
                    message_id=message_id,
                    conversation_history=history,
                    conversation_history_seq_map=history_seq_map,
                    history_preloaded=True,
                    initial_seq=initial_seq + 1,
                    request_context=request_context,
                    **run_kwargs,
                )
            ),
            timeout=timeout,
        )

        error_events = [e for e in events if e.get("type") == "error"]
        if error_events:
            error_content = error_events[-1].get("content", {})
            error_msg = (
                error_content.get("error_message", "Agent execution failed")
                if isinstance(error_content, dict)
                else "Agent execution failed"
            )
            return NodeExecutionResponse(success=False, error=error_msg)

        parts = await ConversationService.get_conversation_parts(conversation_id)
        assistant_parts = [
            part
            for part in sorted(parts, key=lambda p: p.seq)
            if part.part_type == AGENT_TEXT_PART_TYPE and part.root_call_id == runtime_call_id
        ]
        if not assistant_parts:
            return NodeExecutionResponse(success=False, error="Agent produced no response")

        assistant_message = "\n\n".join(
            (part.content or "").strip() for part in assistant_parts if part.content
        ).strip()
        assistant_part_id = assistant_parts[-1].id if assistant_parts else None

        result_payload: dict[str, Any] = {
            "conversation_id": conversation_id,
            "assistant_message": assistant_message,
            "assistant_part_id": assistant_part_id,
            "owner_user_id": user_id,
            "primary_object": _build_result_primary_object(),
        }

        store_key = str(config.get("store_as") or "agentflow_chat")
        updated_context = {"related_objects": {store_key: [result_payload]}}

        return NodeExecutionResponse(
            success=True,
            result=result_payload,
            updatedContext=updated_context,
        )
    except asyncio.TimeoutError:
        logger.error(
            "Journey agent execution timed out",
            data={
                "journey_uuid": payload.journeyUuid,
                "instance_uuid": payload.instanceUuid,
                "node_key": payload.nodeKey,
            },
        )
        return NodeExecutionResponse(success=False, error="Agent execution timed out")
    except Exception as exc:
        logger.error(
            "Journey webhook execution failed",
            data={
                "journey_uuid": payload.journeyUuid,
                "instance_uuid": payload.instanceUuid,
                "node_key": payload.nodeKey,
                "error": str(exc),
            },
            exc_info=True,
        )
        return NodeExecutionResponse(success=False, error=str(exc))
    finally:
        clear_context()
        set_current_tenant(None)


@router.post("/scheduled-task", response_model=NodeExecutionResponse)
async def execute_scheduled_task(
    payload: ScheduledTaskExecutionPayload,
    current_principal: Auth0User = Depends(get_current_principal),
):
    require_machine_principal(
        current_principal,
        detail="Journey internal endpoints require a machine principal.",
    )
    _validate_payload_principal_context(
        payload_tenant_name=payload.tenantName,
        payload_user_id=payload.requestedByUserId,
        current_principal=current_principal,
    )

    tenant_name = current_principal.tenant_name
    conversation_id = payload.conversationId
    scheduled_task_id = payload.scheduledTaskId
    requested_by_user_id = current_principal.auth0_user_id
    execution_key = payload.executionKey
    task_name = payload.taskName
    instructions = payload.instructions

    if not tenant_name:
        return NodeExecutionResponse(success=False, error="Missing tenantName")
    if not conversation_id:
        return NodeExecutionResponse(success=False, error="Missing conversationId")
    if not scheduled_task_id:
        return NodeExecutionResponse(success=False, error="Missing scheduledTaskId")
    if not requested_by_user_id:
        return NodeExecutionResponse(success=False, error="Missing requestedByUserId")
    if not execution_key:
        return NodeExecutionResponse(success=False, error="Missing executionKey")
    if not task_name:
        return NodeExecutionResponse(success=False, error="Missing taskName")
    if not instructions:
        return NodeExecutionResponse(success=False, error="Missing instructions")

    prompt = _build_scheduled_task_prompt(payload)
    call_id = _scheduled_task_call_id(execution_key)
    seed_part_id = _scheduled_task_part_id(execution_key)

    try:
        set_current_tenant(tenant_name)
        set_full_context(
            bearer_token=None,
            tenant_id=tenant_name,
            user_id=requested_by_user_id,
        )

        conversation = await ConversationService.get_conversation(conversation_id)
        if not conversation:
            return NodeExecutionResponse(
                success=False,
                error=f"Conversation {conversation_id} not found",
            )
        if not conversation.agent_id:
            return NodeExecutionResponse(
                success=False,
                error=f"Conversation {conversation_id} is missing an agent_id",
            )

        db = await get_database()
        existing_execution_parts = await db.get_parts_by_call_id(call_id)
        if existing_execution_parts:
            has_terminal = any(p.status in _TERMINAL_STATUSES for p in existing_execution_parts)
            return NodeExecutionResponse(
                success=True,
                result={
                    "conversation_id": conversation_id,
                    "scheduled_task_id": scheduled_task_id,
                    "execution_key": execution_key,
                    "already_processed": True,
                    "in_progress": not has_terminal,
                    "call_id": call_id,
                },
            )

        from framework.agents.agent import Agent
        from framework.agents.agent_factory import AgentFactory

        agent = await AgentFactory.create_from_db(conversation.agent_id)
        if not agent:
            return NodeExecutionResponse(
                success=False,
                error=f"Agent {conversation.agent_id} not found",
            )

        history, history_seq_map = await Agent._rebuild_llm_history_from_parts(
            conversation_id,
            parent_call_id=None,
            include_seq_map=True,
        )

        initial_seq = await ConversationService.reserve_seq_block(
            conversation_id,
            block_size=2,
        )
        try:
            await ConversationService.add_user_message_part(
                conversation_id=conversation_id,
                content=prompt,
                seq=initial_seq,
                part_id=seed_part_id,
                extra_metadata={
                    "ui_hidden": True,
                    "trigger_type": "scheduled_task",
                    "trigger_display": f"Scheduled task: {task_name}",
                    "scheduled_task_id": scheduled_task_id,
                    "execution_key": execution_key,
                },
            )
        except Exception as exc:
            if not is_duplicate_conversation_part_error(exc):
                raise
            history, history_seq_map = await remove_seed_part_from_history(
                conversation_id=conversation_id,
                seed_part_id=seed_part_id,
                history=history,
                history_seq_map=history_seq_map,
            )

        # Prime the streaming middleware's per-tenant artifact-type cache.
        await prime_tenant_artifact_types_best_effort(tenant_name)

        timeout = int(os.getenv("JOURNEY_AGENT_TIMEOUT_SECONDS", "300"))
        events = await asyncio.wait_for(
            collect_events_to_json(
                agent.run(
                    input=prompt,
                    stream=False,
                    verbose=False,
                    call_id=call_id,
                    conversation_id=conversation_id,
                    message_id=seed_part_id,
                    conversation_history=history,
                    conversation_history_seq_map=history_seq_map,
                    history_preloaded=True,
                    initial_seq=initial_seq + 1,
                )
            ),
            timeout=timeout,
        )

        error_events = [e for e in events if e.get("type") == "error"]
        if error_events:
            error_content = error_events[-1].get("content", {})
            error_msg = (
                error_content.get("error_message", "Scheduled task agent execution failed")
                if isinstance(error_content, dict)
                else "Scheduled task agent execution failed"
            )
            return NodeExecutionResponse(success=False, error=error_msg)

        return NodeExecutionResponse(
            success=True,
            result={
                "conversation_id": conversation_id,
                "scheduled_task_id": scheduled_task_id,
                "execution_key": execution_key,
                "already_processed": False,
                "call_id": call_id,
                "seed_part_id": seed_part_id,
            },
        )
    except asyncio.TimeoutError:
        logger.error(
            "Scheduled task agent execution timed out",
            data={
                "conversation_id": conversation_id,
                "scheduled_task_id": scheduled_task_id,
                "execution_key": execution_key,
            },
        )
        return NodeExecutionResponse(success=False, error="Scheduled task agent execution timed out")
    except Exception as exc:
        logger.error(
            "Scheduled task execution failed",
            data={
                "conversation_id": conversation_id,
                "scheduled_task_id": scheduled_task_id,
                "execution_key": execution_key,
                "error": str(exc),
            },
            exc_info=True,
        )
        return NodeExecutionResponse(success=False, error=str(exc))
    finally:
        clear_context()
        set_current_tenant(None)
