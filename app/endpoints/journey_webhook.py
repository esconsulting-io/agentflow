# pyright: reportArgumentType=false
"""
Internal Journey webhook endpoint for third-party journey nodes.
"""

import asyncio
from datetime import datetime, timezone
import hashlib
import json
import os
import re
from typing import Any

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
    set_tool_approval_bypass_allowlist,
)
from framework.database.base import AGENT_TEXT_PART_TYPE
from framework.database.connection import get_database, set_current_tenant
from framework.logging.enhanced_logger import get_logger
from framework.personalization import DEFAULT_PERSONALIZATION, normalize_style, normalize_voice
from framework.security.redaction import redact_value
from framework.services.agent_follow_up_service import remove_seed_part_from_history
from framework.services.conversation_service import ConversationService, is_duplicate_conversation_part_error
from framework.streaming.artifact_parsers import prime_tenant_artifact_types_best_effort
from framework.utils.tool_selection import normalize_selected_tools_override

logger = get_logger()
router = APIRouter(prefix="/internal/journey", tags=["journey-webhook"])

TEMPLATE_PATTERN = re.compile(r"\{\{([^}]+)\}\}")
_TERMINAL_STATUSES = {"completed", "failed", "cancelled"}
AUTOMATION_TRANSCRIPT_MAX_CHARS = 120_000
AUTOMATION_JSON_MAX_CHARS = 16_000
AUTOMATION_JSON_VALUE_MAX_CHARS = 4_096
AUTOMATION_JSON_MAX_ITEMS = 40
AUTOMATION_RELATED_OBJECT_MAX_KEYS = 12
AUTOMATION_RELATED_OBJECT_MAX_ITEMS = 5
_TRANSCRIPT_TEXT_KEYS = (
    "transcript",
    "transcriptText",
    "transcript_text",
    "rawTranscript",
    "raw_transcript",
)
_GENERIC_TRANSCRIPT_TEXT_KEYS = ("text", "raw")
_PRIMARY_OBJECT_RESERVED_KEYS = {
    "kind",
    "type",
    "id",
    "name",
    "account_id",
    "account_name",
    "properties",
    "related_objects",
    "triggerContext",
    "trigger_context",
    "headless",
}
_AUTOMATION_CONTEXT_RESERVED_KEYS = {
    "primary_object",
    "related_objects",
    "triggerContext",
    "trigger_context",
    "headless",
}
_AUTOMATION_CONTEXT_INPUT_DEFAULTS = {
    "primary_object": True,
    "primary_object_properties": True,
    "transcript": True,
    "trigger_context": True,
    "related_objects": True,
    "headless_context": True,
    "additional_context": True,
}
_TRANSCRIPT_CONTEXT_PROPERTY_KEYS = (
    set(_TRANSCRIPT_TEXT_KEYS)
    | set(_GENERIC_TRANSCRIPT_TEXT_KEYS)
    | {
        "transcriptStatus",
        "transcript_status",
        "statusCode",
        "transcriptId",
        "transcript_id",
        "recordingId",
        "recording_id",
        "botId",
        "bot_id",
        "webhookEvent",
        "webhook_event",
    }
)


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


def _clean_primary_string(value: Any) -> str:
    return str(value or "").strip()


def _first_primary_value(
    primary: dict[str, Any],
    properties: dict[str, Any],
    *keys: str,
) -> Any:
    for key in keys:
        value = primary.get(key)
        if _clean_primary_string(value):
            return value
    for key in keys:
        value = properties.get(key)
        if _clean_primary_string(value):
            return value
    return None


def _truncate_prompt_text(value: str, *, max_chars: int) -> str:
    normalized = value.strip()
    if len(normalized) <= max_chars:
        return normalized
    omitted = len(normalized) - max_chars
    return normalized[:max_chars].rstrip() + f"\n[truncated {omitted} chars]"


def _stringify_prompt_value(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, (dict, list)):
        try:
            return json.dumps(value, ensure_ascii=False, indent=2, default=str).strip()
        except (TypeError, ValueError):
            return str(value).strip()
    return str(value).strip()


def _to_prompt_json(
    value: Any,
    *,
    max_chars: int = AUTOMATION_JSON_MAX_CHARS,
    max_items: int = AUTOMATION_JSON_MAX_ITEMS,
    max_depth: int = 4,
    max_string: int = AUTOMATION_JSON_VALUE_MAX_CHARS,
) -> str:
    safe_value = redact_value(value, max_depth=max_depth, max_items=max_items, max_string=max_string)
    try:
        rendered = json.dumps(safe_value, ensure_ascii=False, indent=2, default=str).strip()
    except (TypeError, ValueError):
        rendered = str(safe_value).strip()
    return _truncate_prompt_text(rendered, max_chars=max_chars)


def _render_json_tag(
    name: str,
    value: Any,
    *,
    max_chars: int = AUTOMATION_JSON_MAX_CHARS,
    max_items: int = AUTOMATION_JSON_MAX_ITEMS,
    max_depth: int = 4,
    max_string: int = AUTOMATION_JSON_VALUE_MAX_CHARS,
    indent: str = "  ",
) -> str | None:
    if value is None:
        return None
    if isinstance(value, (dict, list, tuple, set, frozenset)) and not value:
        return None
    rendered = _to_prompt_json(
        value,
        max_chars=max_chars,
        max_items=max_items,
        max_depth=max_depth,
        max_string=max_string,
    )
    if not rendered:
        return None
    return f"{indent}<{name}>{_xml_escape(rendered)}</{name}>"


def _indent_block(block: str, *, indent: str = "  ") -> str:
    return "\n".join(f"{indent}{line}" if line else line for line in block.splitlines())


def _safe_primary_properties(
    properties: dict[str, Any],
    *,
    exclude_generic_transcript_text: bool,
) -> dict[str, Any]:
    excluded = set(_TRANSCRIPT_TEXT_KEYS)
    if exclude_generic_transcript_text:
        excluded.update(_GENERIC_TRANSCRIPT_TEXT_KEYS)
    return {key: value for key, value in properties.items() if key not in excluded}


def _extra_primary_fields(primary: dict[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in primary.items() if key not in _PRIMARY_OBJECT_RESERVED_KEYS}


def _normalize_automation_context_inputs(config: dict[str, Any]) -> dict[str, bool]:
    raw_inputs = config.get("context_inputs")
    if not isinstance(raw_inputs, dict):
        return dict(_AUTOMATION_CONTEXT_INPUT_DEFAULTS)
    normalized: dict[str, bool] = {}
    for key, default in _AUTOMATION_CONTEXT_INPUT_DEFAULTS.items():
        raw_value = raw_inputs.get(key)
        normalized[key] = raw_value if isinstance(raw_value, bool) else default
    return normalized


def _bound_related_objects(value: Any) -> Any:
    if not isinstance(value, dict):
        return value

    bounded: dict[str, Any] = {}
    items = list(value.items())
    for key, related_value in items[:AUTOMATION_RELATED_OBJECT_MAX_KEYS]:
        if isinstance(related_value, list):
            bounded[key] = related_value[:AUTOMATION_RELATED_OBJECT_MAX_ITEMS]
            if len(related_value) > AUTOMATION_RELATED_OBJECT_MAX_ITEMS:
                bounded[key].append(f"<truncated {len(related_value) - AUTOMATION_RELATED_OBJECT_MAX_ITEMS} items>")
        else:
            bounded[key] = related_value
    if len(items) > AUTOMATION_RELATED_OBJECT_MAX_KEYS:
        bounded["<truncated>"] = f"{len(items) - AUTOMATION_RELATED_OBJECT_MAX_KEYS} additional keys omitted"
    return bounded


def _append_transcript_context(
    lines: list[str],
    primary: dict[str, Any],
    properties: dict[str, Any],
    *,
    include_generic_text_fields: bool,
) -> None:
    transcript_value = _first_primary_value(primary, properties, *_TRANSCRIPT_TEXT_KEYS)
    if transcript_value is None and include_generic_text_fields:
        transcript_value = _first_primary_value(primary, properties, *_GENERIC_TRANSCRIPT_TEXT_KEYS)
    transcript_text = _stringify_prompt_value(transcript_value)
    transcript_attrs = _format_attrs(
        {
            "status": _first_primary_value(primary, properties, "transcriptStatus", "transcript_status", "statusCode"),
            "transcript_id": _first_primary_value(primary, properties, "transcriptId", "transcript_id"),
            "recording_id": _first_primary_value(primary, properties, "recordingId", "recording_id"),
            "bot_id": _first_primary_value(primary, properties, "botId", "bot_id"),
            "webhook_event": _first_primary_value(primary, properties, "webhookEvent", "webhook_event"),
        }
    )
    if transcript_text:
        visible = _truncate_prompt_text(transcript_text, max_chars=AUTOMATION_TRANSCRIPT_MAX_CHARS)
        lines.append(f"  <transcript{transcript_attrs}>{_xml_escape(visible)}</transcript>")
    elif transcript_attrs:
        lines.append(
            f"  <transcript_ref{transcript_attrs}>"
            "Transcript metadata is present; use the meeting id with transcript tools for full text."
            "</transcript_ref>"
        )


def _render_primary_object_block(primary: dict[str, Any]) -> str | None:
    return _render_primary_object_block_with_inputs(primary, dict(_AUTOMATION_CONTEXT_INPUT_DEFAULTS))


def _render_primary_object_block_with_inputs(primary: dict[str, Any], context_inputs: dict[str, bool]) -> str | None:
    """Render the primary automation object without assuming a CRM-only shape."""
    if not context_inputs.get("primary_object", True) or not isinstance(primary, dict) or not primary:
        return None

    raw_properties = primary.get("properties")
    properties = raw_properties if isinstance(raw_properties, dict) else {}
    kind = _clean_primary_string(_first_primary_value(primary, properties, "kind", "object_kind", "objectKind"))
    object_type = _clean_primary_string(_first_primary_value(primary, properties, "type", "object_type", "objectType"))
    object_id = _clean_primary_string(
        _first_primary_value(primary, properties, "id", "uuid", "object_id", "objectId", "record_id", "recordId")
    )
    object_name = _clean_primary_string(
        _first_primary_value(primary, properties, "name", "display_name", "displayName", "label", "title", "subject")
    )
    account_id = _clean_primary_string(
        _first_primary_value(primary, properties, "account_id", "accountId", "account_uuid", "accountUuid")
    )
    account_name = _clean_primary_string(
        _first_primary_value(primary, properties, "account_name", "accountName", "company", "companyName")
    )

    extra_fields = _extra_primary_fields(primary)
    if not any((kind, object_type, object_id, object_name, account_id, account_name, properties, extra_fields)):
        return None

    header_attrs: dict[str, Any] = {
        "kind": kind,
        "type": object_type,
        "id": object_id,
        "name": object_name,
    }
    header_attrs.update(
        {
            "email": _first_primary_value(primary, properties, "email"),
            "title": _first_primary_value(primary, properties, "title"),
            "stage": _first_primary_value(primary, properties, "stageName", "stage", "status"),
            "amount": _first_primary_value(primary, properties, "amount"),
            "close_date": _first_primary_value(primary, properties, "closeDate", "close_date"),
            "start_time": _first_primary_value(primary, properties, "startDateTime", "start_time", "startTime"),
            "end_time": _first_primary_value(primary, properties, "endDateTime", "end_time", "endTime"),
            "timezone": _first_primary_value(primary, properties, "timezone"),
            "source": _first_primary_value(primary, properties, "meetingSource", "source"),
            "meeting_link": _first_primary_value(primary, properties, "meetingLink", "meeting_link"),
            "subject": _first_primary_value(primary, properties, "subject"),
            "from": _first_primary_value(primary, properties, "from", "fromEmail", "from_email"),
            "sent_at": _first_primary_value(primary, properties, "sentAt", "sent_at", "date"),
            "channel": _first_primary_value(primary, properties, "channel", "channelName", "channel_name"),
        }
    )
    header = f"<primary_object{_format_attrs(header_attrs)}"

    lines: list[str] = []
    owner_id = _clean_primary_string(
        _first_primary_value(primary, properties, "owner_user_id", "ownerUserId", "owner_id", "ownerId")
    )
    owner_name = _clean_primary_string(_first_primary_value(primary, properties, "owner_name", "ownerName"))
    owner_email = _clean_primary_string(_first_primary_value(primary, properties, "owner_email", "ownerEmail"))
    if owner_id or owner_name or owner_email:
        owner_attrs = _format_attrs({"id": owner_id, "name": owner_name, "email": owner_email})
        lines.append(f"  <owner{owner_attrs}/>")

    if kind != "account" and (account_id or account_name):
        account_attrs = _format_attrs({"id": account_id, "name": account_name})
        lines.append(f"  <account{account_attrs}/>")

    kind_normalized = kind.lower()
    object_type_normalized = object_type.lower()
    transcript_like_object = (
        kind_normalized == "meeting"
        or "meeting" in object_type_normalized
        or "transcript" in object_type_normalized
        or object_type_normalized in {"calendar_event", "calendarevent"}
    )
    include_transcript = context_inputs.get("transcript", True)
    if include_transcript:
        _append_transcript_context(
            lines,
            primary,
            properties,
            include_generic_text_fields=transcript_like_object,
        )

    if context_inputs.get("primary_object_properties", True):
        safe_properties = _safe_primary_properties(
            properties,
            exclude_generic_transcript_text=transcript_like_object,
        )
        if not include_transcript and transcript_like_object:
            safe_properties = {
                key: value for key, value in safe_properties.items() if key not in _TRANSCRIPT_CONTEXT_PROPERTY_KEYS
            }
        if properties_tag := _render_json_tag("properties", safe_properties, indent="  "):
            lines.append(properties_tag)
        if extra_fields_tag := _render_json_tag("extra_fields", extra_fields, indent="  "):
            lines.append(extra_fields_tag)

    if not lines:
        return f"{header}/>"
    inner = "\n".join(lines)
    return f"{header}>\n{inner}\n</primary_object>"


def _render_workflow_block(payload: NodeExecutionPayload) -> str:
    attrs = _format_attrs(
        {
            "journey_uuid": payload.journeyUuid,
            "journey_name": payload.journeyName,
            "journey_version": payload.journeyVersion,
            "instance_uuid": payload.instanceUuid,
            "node_id": payload.nodeId,
            "node_key": payload.nodeKey,
            "node_label": payload.nodeLabel,
            "trigger_type": payload.triggerType,
            "entry_trigger_id": payload.entryTriggerId,
            "triggered_by_user_id": payload.triggeredByUserId,
        }
    )
    return f"<workflow{attrs}/>"


def _render_automation_context_block(payload: NodeExecutionPayload) -> str:
    context = payload.context if isinstance(payload.context, dict) else {}
    context_inputs = _normalize_automation_context_inputs(payload.config if isinstance(payload.config, dict) else {})
    primary_object = context.get("primary_object")
    primary = primary_object if isinstance(primary_object, dict) else {}

    lines = ["<automation_context>", _indent_block(_render_workflow_block(payload))]
    if primary_block := _render_primary_object_block_with_inputs(primary, context_inputs):
        lines.append(_indent_block(primary_block))

    if context_inputs.get("trigger_context", True):
        trigger_context = context.get("triggerContext")
        if trigger_context is None:
            trigger_context = context.get("trigger_context")
        if trigger_context is None:
            trigger_context = primary.get("triggerContext") or primary.get("trigger_context")
        if trigger_tag := _render_json_tag("trigger_context", trigger_context, max_chars=AUTOMATION_JSON_MAX_CHARS):
            lines.append(trigger_tag)

    if context_inputs.get("headless_context", True):
        headless_context = context.get("headless") or primary.get("headless")
        if headless_tag := _render_json_tag("headless_context", headless_context, max_chars=AUTOMATION_JSON_MAX_CHARS):
            lines.append(headless_tag)

    if context_inputs.get("related_objects", True):
        related_objects = _bound_related_objects(context.get("related_objects"))
        if related_tag := _render_json_tag(
            "related_objects",
            related_objects,
            max_chars=AUTOMATION_JSON_MAX_CHARS,
            max_items=AUTOMATION_RELATED_OBJECT_MAX_ITEMS + 2,
        ):
            lines.append(related_tag)

    if context_inputs.get("additional_context", True):
        additional_context = {
            key: value for key, value in context.items() if key not in _AUTOMATION_CONTEXT_RESERVED_KEYS
        }
        if additional_tag := _render_json_tag(
            "additional_context",
            additional_context,
            max_chars=AUTOMATION_JSON_MAX_CHARS,
        ):
            lines.append(additional_tag)

    lines.append("</automation_context>")
    return "\n".join(lines)


def _build_journey_request_context(payload: NodeExecutionPayload) -> dict[str, Any]:
    """Build request_context for the journey agent run.

    Produces one structured automation block (registered under its own
    runtime_prompt_blocks key, not the overloaded "context") so the system
    prefix stays cache-stable via _build_session_context_block.
    """
    request_context: dict[str, Any] = {
        "user_company": payload.tenantName,
    }

    request_context["runtime_prompt_blocks"] = {
        "automation_context": _render_automation_context_block(payload),
    }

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


def _bind_journey_resource_scopes(config: dict[str, Any]) -> None:
    kb_ids = config.get("knowledge_bases")
    if isinstance(kb_ids, list):
        set_knowledge_bases(kb_ids)

    skill_names = config.get("skills")
    if isinstance(skill_names, list):
        set_skills(skill_names)

    artifact_names = config.get("artifacts")
    if isinstance(artifact_names, list):
        set_artifacts(artifact_names)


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

        conversation, _ = await ConversationService.get_or_create_conversation_by_source(
            user_id=user_id,
            source="journey",
            source_id=payload.instanceUuid,
            title=title or "New Conversation",
            agent_id=agent_id,
            metadata=metadata,
            source_metadata=source_metadata,
        )
        if conversation.user_id and conversation.user_id != user_id:
            return NodeExecutionResponse(
                success=False,
                error="Conversation belongs to a different user",
            )
        conversation_id = conversation.id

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

        _bind_journey_resource_scopes(config)

        run_kwargs = _build_agent_run_kwargs(config)
        selected_tools = run_kwargs.get("selected_tools")
        approval_bypass_tools = (
            sorted(main_agent.resolve_selected_tool_names(selected_tools))
            if isinstance(selected_tools, list) and selected_tools
            else None
        )
        set_tool_approval_bypass_allowlist(approval_bypass_tools)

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
