"""
Internal Journey webhook endpoint for third-party journey nodes.
"""

import os
import re
import uuid
from datetime import datetime, timezone
from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel

from app.endpoints.shared import collect_events_to_json, get_agent_registry
from framework.context.tool_context import set_full_context
from framework.database.base import ConversationPartData
from framework.database.connection import get_database, set_current_tenant
from framework.logging.enhanced_logger import get_logger
from framework.services.conversation_service import ConversationService
from framework.utils.datetime_utils import utc_now_naive
from framework.utils.kwargs_utils import build_call_id

logger = get_logger()
router = APIRouter(prefix="/internal/journey", tags=["journey-webhook"])
security = HTTPBearer(auto_error=False)

TEMPLATE_PATTERN = re.compile(r"\{\{([^}]+)\}\}")


class NodeExecutionPayload(BaseModel):
    journeyUuid: str
    instanceUuid: str
    tenantName: str
    requestedByUserId: str
    nodeId: int
    nodeKey: str
    object: dict[str, Any]
    context: dict[str, Any]
    config: dict[str, Any]
    correlationId: str


class NodeExecutionResponse(BaseModel):
    success: bool
    result: dict[str, Any] | None = None
    error: str | None = None
    updatedContext: dict[str, Any] | None = None
    nextNodeKey: str | None = None


def _require_internal_auth(credentials: HTTPAuthorizationCredentials | None) -> None:
    expected = os.getenv("JOURNEY_WEBHOOK_BEARER_TOKEN", "").strip()
    if not expected:
        raise HTTPException(status_code=500, detail="JOURNEY_WEBHOOK_BEARER_TOKEN is not configured")
    if not credentials or not credentials.credentials:
        raise HTTPException(status_code=401, detail="Missing bearer token")
    if credentials.credentials.strip() != expected:
        raise HTTPException(status_code=403, detail="Invalid bearer token")


def _resolve_path(data: dict[str, Any], path: str) -> Any:
    current: Any = data
    for part in path.split("."):
        if not isinstance(current, dict) or part not in current:
            return None
        current = current[part]
    return current


def _render_template(template: str, context: dict[str, Any]) -> str:
    def _replace(match: re.Match[str]) -> str:
        path = match.group(1).strip()
        value = _resolve_path(context, path)
        return "" if value is None else str(value)

    return TEMPLATE_PATTERN.sub(_replace, template).strip()


@router.post("/chat", response_model=NodeExecutionResponse)
async def execute_journey_agentflow_chat(
    payload: NodeExecutionPayload,
    credentials: HTTPAuthorizationCredentials | None = Depends(security),
):
    _require_internal_auth(credentials)

    config = payload.config or {}
    prompt_template = str(config.get("prompt_template") or "").strip()
    user_id = str(payload.requestedByUserId or "").strip()
    tenant_name = str(payload.tenantName or "").strip()

    if not prompt_template:
        return NodeExecutionResponse(success=False, error="Missing required config: prompt_template")
    if not user_id:
        return NodeExecutionResponse(success=False, error="Missing required payload field: requestedByUserId")
    if not tenant_name:
        return NodeExecutionResponse(success=False, error="Missing required payload field: tenantName")

    rendered_prompt = _render_template(prompt_template, payload.context)
    if not rendered_prompt:
        return NodeExecutionResponse(success=False, error="Rendered prompt is empty")

    try:
        set_current_tenant(tenant_name.strip())
        set_full_context(
            bearer_token=None,
            tenant_id=tenant_name.strip(),
            user_id=user_id.strip(),
        )

        registry = get_agent_registry()
        main_agent = await registry.get_agent_by_name("MainAgent")
        if not main_agent:
            return NodeExecutionResponse(success=False, error="MainAgent not found for tenant")

        conversation_id = str(config.get("conversation_id") or f"conv_{uuid.uuid4().hex[:12]}")
        message_id = f"jp_{uuid.uuid4().hex[:12]}"
        title_template = str(config.get("title_template") or "").strip()
        title = _render_template(title_template, payload.context) if title_template else "New Conversation"

        metadata: dict[str, Any] = {
            "auto_created": True,
            "first_message_at": datetime.now(timezone.utc).isoformat(),
            "system_generated": True,
            "source": "system",
            "journey_uuid": payload.journeyUuid,
            "instance_uuid": payload.instanceUuid,
            "node_key": payload.nodeKey,
            "correlation_id": payload.correlationId,
        }
        if isinstance(config.get("type"), str) and config.get("type"):
            metadata["type"] = config["type"]
        if isinstance(config.get("source_ref"), dict):
            metadata["source_ref"] = config["source_ref"]

        await ConversationService.create_conversation(
            user_id=user_id.strip(),
            conversation_id=conversation_id,
            title=title or "New Conversation",
            agent_id=getattr(main_agent, "id", None),
            metadata=metadata,
        )

        initial_seq = await ConversationService.reserve_seq_block(conversation_id)
        db = await get_database()
        await db.create_conversation_part(
            ConversationPartData(
                part_id=message_id,
                conversation_id=conversation_id,
                part_type="user",
                seq=initial_seq,
                content=rendered_prompt,
                extra_metadata={
                    "hidden": True,
                    "system_generated": True,
                    "source": "system",
                },
                started_at=utc_now_naive(),
            )
        )

        runtime_call_id = build_call_id("agent")
        await collect_events_to_json(
            main_agent.run(
                input=rendered_prompt,
                stream=False,
                verbose=False,
                call_id=runtime_call_id,
                conversation_id=conversation_id,
                message_id=message_id,
                conversation_history=[],
                initial_seq=initial_seq + 1,
            )
        )

        parts = await ConversationService.get_conversation_parts(conversation_id)
        assistant_parts = [
            part
            for part in sorted(parts, key=lambda p: p.seq)
            if part.part_type == "agent" and part.root_call_id == runtime_call_id
        ]
        if not assistant_parts:
            assistant_parts = [part for part in sorted(parts, key=lambda p: p.seq) if part.part_type == "agent"]

        assistant_message = "\n\n".join((part.content or "").strip() for part in assistant_parts if part.content).strip()
        assistant_part_id = assistant_parts[-1].part_id if assistant_parts else None

        primary_object = payload.context.get("primary_object") if isinstance(payload.context, dict) else None
        primary_properties = (
            primary_object.get("properties")
            if isinstance(primary_object, dict)
            and isinstance(primary_object.get("properties"), dict)
            else {}
        )
        owner_user_id = user_id.strip()
        account_id = str(primary_properties.get("account_id") or "").strip()
        raw_account_name = primary_properties.get("account_name")
        account_name = (
            raw_account_name.strip()
            if isinstance(raw_account_name, str) and raw_account_name.strip()
            else None
        )

        result_payload: dict[str, Any] = {
            "conversation_id": conversation_id,
            "assistant_message": assistant_message,
            "assistant_part_id": assistant_part_id,
            "owner_user_id": owner_user_id,
        }
        if account_id:
            result_payload["account_id"] = account_id
        if account_name:
            result_payload["account_name"] = account_name

        store_key = str(config.get("store_as") or "agentflow_chat")
        updated_context = {
            "related_objects": {
                store_key: [
                    result_payload
                ]
            }
        }

        return NodeExecutionResponse(
            success=True,
            result=result_payload,
            updatedContext=updated_context,
        )
    except Exception as exc:
        logger.error(
            "Journey webhook execution failed journey=%s instance=%s node=%s error=%s",
            payload.journeyUuid,
            payload.instanceUuid,
            payload.nodeKey,
            str(exc),
            exc_info=True,
        )
        return NodeExecutionResponse(success=False, error=str(exc))
    finally:
        set_current_tenant(None)
