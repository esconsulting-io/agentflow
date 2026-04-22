# pyright: reportArgumentType=false
"""
Conversation Endpoints (canonical DB-backed UI view).

Multi-tenant aware: All endpoints require authentication and filter by tenant.
"""

import asyncio
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Path, Query
from pydantic import BaseModel

from app.endpoints.timeline_builder import TimelineBuilder
from framework.agents.agent import Agent
from framework.database.base import ConversationPartData
from framework.database.connection import get_database
from framework.logging.enhanced_logger import get_logger
from framework.middleware.auth0_middleware import Auth0User, get_current_user
from framework.scheduling.store import (
    SCHEDULED_WAKEUP_STATUS_CANCELLED,
    SCHEDULED_WAKEUP_STATUS_COMPLETED,
    SCHEDULED_WAKEUP_STATUS_FAILED,
    cancel_scheduled_wakeup,
    get_scheduled_wakeup,
    list_scheduled_wakeups_for_conversation,
)
from framework.services.access_control_service import require_conversation_access
from framework.services.conversation_service import ConversationService

logger = get_logger()


class ScheduledWakeupResponse(BaseModel):
    """API response model for scheduled wake-up rows."""

    wakeup_id: str
    conversation_id: str
    tool_call_id: str
    note: str
    scheduled_seconds: int
    run_at: str
    status: str
    attempts: int
    max_attempts: int
    claimed_at: str | None = None
    completed_at: str | None = None
    last_error: str | None = None
    created_at: str
    updated_at: str


class ScheduledWakeupCancelResponse(BaseModel):
    """Response model for scheduled wake-up cancellation."""

    success: bool
    wakeup_id: str
    status: str
    message: str


def _to_iso(value: Any) -> str | None:
    if value is None:
        return None
    if hasattr(value, "isoformat"):
        return value.isoformat()
    return str(value)


def _scheduled_wakeup_to_response(record: dict[str, Any]) -> ScheduledWakeupResponse:
    return ScheduledWakeupResponse(
        wakeup_id=str(record["wakeup_id"]),
        conversation_id=str(record["conversation_id"]),
        tool_call_id=str(record["tool_call_id"]),
        note=str(record["note"]),
        scheduled_seconds=int(record["scheduled_seconds"]),
        run_at=_to_iso(record.get("run_at")) or "",
        status=str(record["status"]),
        attempts=int(record["attempts"]),
        max_attempts=int(record["max_attempts"]),
        claimed_at=_to_iso(record.get("claimed_at")),
        completed_at=_to_iso(record.get("completed_at")),
        last_error=(str(record["last_error"]) if record.get("last_error") is not None else None),
        created_at=_to_iso(record.get("created_at")) or "",
        updated_at=_to_iso(record.get("updated_at")) or "",
    )


# ---------------------------------------------------------------------------
# UI View Builder
# ---------------------------------------------------------------------------


def _build_timeline_from_parts(
    *,
    parts: list[ConversationPartData],
    metrics: list[Any],
    attachments: list[Any] | None = None,
    conversation_metadata: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Build UI-ready messages from conversation_parts rows.

    Delegates to TimelineBuilder (see app/endpoints/timeline_builder.py).
    """
    return TimelineBuilder(parts, metrics, attachments, conversation_metadata).build()


# Router with authentication required for all routes
router = APIRouter(
    prefix="/api/conversations",
    tags=["conversations"],
)


@router.get("")
async def list_all_conversations(
    current_user: Auth0User = Depends(get_current_user),
    limit: int = Query(50, ge=1, le=100, description="Number of conversations to return"),
    offset: int = Query(0, ge=0, description="Number of conversations to skip"),
    agent_id: str | None = Query(None, description="Filter by agent ID"),
    all_users: bool = Query(False, description="Include conversations from all users in the tenant"),
    source_ref_id: str | None = Query(None, description="Filter by source_ref.playbookUuid in metadata"),
    source: str | None = Query(None, description="Filter by metadata.source (e.g. 'playground', 'sidebar')"),
    exclude_source: str | None = Query(None, description="Exclude conversations with this metadata.source"),
):
    """
    List all conversations with pagination (tenant-scoped).

    Returns conversation summaries for sidebar display filtered by authenticated user's tenant.
    Pass ``all_users=true`` to list all tenant conversations (e.g. for playbook views where
    conversations are created under account-owner identity, not the browsing user).
    Pass ``source_ref_id`` to filter to conversations created by a specific playbook.
    Pass ``source`` to include only conversations from a specific source.
    Pass ``exclude_source`` to exclude conversations from a specific source.

    Requires authentication.
    """
    try:
        if all_users and not source_ref_id:
            raise HTTPException(
                status_code=400,
                detail="source_ref_id is required when all_users=true",
            )
        user_filter = None if all_users else current_user.auth0_user_id
        conversations = await ConversationService.list_conversations(
            user_id=user_filter,
            limit=limit,
            offset=offset,
            agent_id=agent_id,
            source_ref_id=source_ref_id,
            source=source,
            exclude_source=exclude_source,
        )

        return {
            "conversations": [
                {
                    "conversation_id": conv.conversation_id,
                    "title": conv.title or "New Conversation",
                    "agent_id": conv.agent_id,
                    "user_id": conv.user_id,
                    "created_at": conv.created_at.isoformat(),
                    "updated_at": conv.updated_at.isoformat(),
                    "is_active": conv.is_active,
                    "metadata": conv.metadata or {},
                }
                for conv in conversations
            ],
            "total": len(conversations),
            "limit": limit,
            "offset": offset,
        }
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error listing conversations: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to list conversations") from e


@router.get("/{conversation_id}")
async def get_conversation(
    conversation_id: str = Path(..., description="The conversation ID"),
    current_user: Auth0User = Depends(get_current_user),
):
    """Get conversation metadata only (no messages or timeline).

    Cheap lookup for polling whether a conversation has been updated. For the
    full message history use ``/timeline``.
    """
    try:
        await require_conversation_access(
            conversation_id,
            current_user.auth0_user_id,
        )

        conversation = await ConversationService.get_conversation(conversation_id)
        if not conversation:
            raise HTTPException(status_code=404, detail=f"Conversation {conversation_id} not found")

        return {
            "conversation_id": conversation.conversation_id,
            "title": conversation.title,
            "agent_id": conversation.agent_id,
            "user_id": conversation.user_id,
            "created_at": conversation.created_at.isoformat(),
            "updated_at": conversation.updated_at.isoformat(),
            "is_active": conversation.is_active,
            "metadata": conversation.metadata or {},
        }
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error retrieving conversation {conversation_id}: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to retrieve conversation") from e


@router.get("/{conversation_id}/timeline")
async def get_conversation_timeline(
    conversation_id: str = Path(..., description="The conversation ID"),
    current_user: Auth0User = Depends(get_current_user),
):
    """
    Get a canonical UI-ready conversation timeline.

    Returns:
    - user-visible messages ordered by seq
    - timeline events (tool/sub-agent containers) attached per assistant message, ordered by seq
    """
    try:
        await require_conversation_access(
            conversation_id,
            current_user.auth0_user_id,
        )

        conversation = await ConversationService.get_conversation(conversation_id)
        if not conversation:
            raise HTTPException(status_code=404, detail=f"Conversation {conversation_id} not found")

        db = await get_database()
        metrics, attachments, conv_parts = await asyncio.gather(
            db.get_conversation_metrics(conversation_id),
            db.get_conversation_attachments(conversation_id),
            ConversationService.get_conversation_parts(conversation_id, limit=None),
        )
        ui_messages = _build_timeline_from_parts(
            parts=conv_parts,
            metrics=metrics,
            attachments=attachments,
            conversation_metadata=conversation.metadata,
        )

        return {
            "conversation": {
                "id": conversation.conversation_id,
                "title": conversation.title,
                "agent_id": conversation.agent_id,
                "created_at": conversation.created_at.isoformat(),
                "updated_at": conversation.updated_at.isoformat(),
                "is_active": conversation.is_active,
                "metadata": conversation.metadata,
            },
            "messages": ui_messages,
        }
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error retrieving UI view for conversation {conversation_id}: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to retrieve conversation timeline") from e


@router.get("/{conversation_id}/llm-format")
async def get_conversation_llm_format(
    conversation_id: str = Path(..., description="The conversation ID"),
    current_user: Auth0User = Depends(get_current_user),
):
    """
    Get conversation history in the exact format passed to the LLM.

    This endpoint returns the conversation messages exactly as they would be
    formatted and sent to the LLM, including:
    - System messages
    - User messages
    - Assistant messages with tool calls
    - Tool response messages

    Additionally, it reconstructs the conversation state at each turn to show
    what context was available when each message was generated.

    This is useful for debugging and understanding what context the LLM receives.

    Args:
        conversation_id: The unique conversation identifier

    Returns:
        Complete conversation debug information including:
        - Final conversation state (all messages)
        - Per-turn context (what was passed to agent for each message)
    """
    try:
        await require_conversation_access(
            conversation_id,
            current_user.auth0_user_id,
        )

        conv_parts, llm_history = await asyncio.gather(
            ConversationService.get_conversation_parts(conversation_id, limit=None),
            Agent._rebuild_llm_history_from_parts(conversation_id, parent_call_id=None),
        )
        llm_messages = []
        for h in llm_history:
            role = h.get("role")
            if hasattr(role, "value"):
                role = role.value
            llm_messages.append(
                {
                    "role": role,
                    "content": h.get("content", ""),
                    **({"tool_calls": h["tool_calls"]} if "tool_calls" in h else {}),
                    **({"tool_call_id": h["tool_call_id"]} if "tool_call_id" in h else {}),
                    **({"name": h["name"]} if "name" in h else {}),
                }
            )

        raw_parts = [
            {
                "part_id": p.part_id,
                "part_type": p.part_type,
                "seq": p.seq,
                "content": p.content,
                "input_data": p.input_data,
                "call_id": p.call_id,
                "parent_call_id": p.parent_call_id,
                "tool_name": p.tool_name,
                "status": p.status,
                "enrichment_data": p.enrichment_data,
            }
            for p in conv_parts
        ]

        return {
            "conversation_id": conversation_id,
            "source": "conversation_parts",
            "message_count": len(llm_messages),
            "final_state": {
                "messages": llm_messages,
                "note": "Reconstructed from conversation_parts",
            },
            "raw_parts": raw_parts,
        }
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error retrieving LLM format for conversation {conversation_id}: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to retrieve conversation LLM format") from e


@router.get(
    "/{conversation_id}/scheduled-wakeups",
    response_model=list[ScheduledWakeupResponse],
)
async def list_conversation_scheduled_wakeups(
    conversation_id: str = Path(..., description="The conversation ID"),
    include_terminal: bool = Query(
        default=False,
        description="Include completed/failed/cancelled wake-ups in results.",
    ),
    limit: int = Query(50, ge=1, le=200, description="Number of wake-ups to return"),
    offset: int = Query(0, ge=0, description="Number of wake-ups to skip"),
    current_user: Auth0User = Depends(get_current_user),
) -> list[ScheduledWakeupResponse]:
    """List scheduled wake-ups for a conversation."""
    await require_conversation_access(
        conversation_id,
        current_user.auth0_user_id,
    )
    wakeups = await list_scheduled_wakeups_for_conversation(
        conversation_id=conversation_id,
        include_terminal=include_terminal,
        limit=limit,
        offset=offset,
    )
    return [_scheduled_wakeup_to_response(record) for record in wakeups]


@router.post(
    "/{conversation_id}/scheduled-wakeups/{wakeup_id}/cancel",
    response_model=ScheduledWakeupCancelResponse,
)
async def cancel_conversation_scheduled_wakeup(
    conversation_id: str = Path(..., description="The conversation ID"),
    wakeup_id: str = Path(..., description="Scheduled wake-up ID"),
    current_user: Auth0User = Depends(get_current_user),
) -> ScheduledWakeupCancelResponse:
    """Cancel a scheduled wake-up for a conversation."""
    await require_conversation_access(
        conversation_id,
        current_user.auth0_user_id,
    )

    wakeup = await get_scheduled_wakeup(
        wakeup_id=wakeup_id,
        conversation_id=conversation_id,
    )
    if not wakeup:
        raise HTTPException(status_code=404, detail=f"Scheduled wake-up {wakeup_id} not found")

    current_status = str(wakeup.get("status") or "")
    if current_status == SCHEDULED_WAKEUP_STATUS_CANCELLED:
        return ScheduledWakeupCancelResponse(
            success=True,
            wakeup_id=wakeup_id,
            status=SCHEDULED_WAKEUP_STATUS_CANCELLED,
            message="Scheduled wake-up already cancelled",
        )
    if current_status in {
        SCHEDULED_WAKEUP_STATUS_COMPLETED,
        SCHEDULED_WAKEUP_STATUS_FAILED,
    }:
        raise HTTPException(
            status_code=409,
            detail=f"Cannot cancel scheduled wake-up in terminal state '{current_status}'",
        )

    cancelled = await cancel_scheduled_wakeup(
        wakeup_id=wakeup_id,
        conversation_id=conversation_id,
        reason=f"Cancelled by user request ({current_user.auth0_user_id})",
    )
    if not cancelled:
        refreshed = await get_scheduled_wakeup(
            wakeup_id=wakeup_id,
            conversation_id=conversation_id,
        )
        refreshed_status = str((refreshed or {}).get("status") or "unknown")
        if refreshed_status == SCHEDULED_WAKEUP_STATUS_CANCELLED:
            return ScheduledWakeupCancelResponse(
                success=True,
                wakeup_id=wakeup_id,
                status=SCHEDULED_WAKEUP_STATUS_CANCELLED,
                message="Scheduled wake-up already cancelled",
            )
        raise HTTPException(
            status_code=409,
            detail=f"Cannot cancel scheduled wake-up in state '{refreshed_status}'",
        )

    logger.info(
        "Cancelled scheduled wake-up",
        extra={
            "conversation_id": conversation_id,
            "wakeup_id": wakeup_id,
            "user_id": current_user.auth0_user_id,
        },
    )
    return ScheduledWakeupCancelResponse(
        success=True,
        wakeup_id=wakeup_id,
        status=SCHEDULED_WAKEUP_STATUS_CANCELLED,
        message="Scheduled wake-up cancelled",
    )


@router.delete("/{conversation_id}")
async def delete_conversation(
    conversation_id: str = Path(..., description="The conversation ID"),
    current_user: Auth0User = Depends(get_current_user),
):
    """
    Delete a conversation and all associated data.

    Deletes:
    - Conversation metadata
    - All messages
    - All tool calls
    - All execution metrics
    - All attachments

    Args:
        conversation_id: The unique conversation identifier

    Returns:
        Success confirmation
    """
    try:
        await require_conversation_access(
            conversation_id,
            current_user.auth0_user_id,
        )

        success = await ConversationService.delete_conversation(conversation_id)

        if not success:
            raise HTTPException(status_code=404, detail=f"Conversation {conversation_id} not found")

        return {"success": True, "conversation_id": conversation_id, "message": "Conversation deleted successfully"}
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error deleting conversation {conversation_id}: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to delete conversation") from e


@router.put("/{conversation_id}")
async def update_conversation(
    conversation_id: str = Path(..., description="The conversation ID"),
    updates: dict[str, Any] | None = None,
    current_user: Auth0User = Depends(get_current_user),
):
    """
    Update conversation metadata.

    Supports updating:
    - title
    - is_active (for archiving)
    - metadata

    Args:
        conversation_id: The unique conversation identifier
        updates: Dictionary of fields to update

    Returns:
        Updated conversation data
    """
    try:
        await require_conversation_access(
            conversation_id,
            current_user.auth0_user_id,
        )

        if not updates:
            raise HTTPException(status_code=400, detail="No updates provided")

        updated_conv = await ConversationService.update_conversation(
            conversation_id,
            title=updates.get("title"),
            is_active=updates.get("is_active"),
            metadata=updates.get("metadata"),
        )

        if not updated_conv:
            raise HTTPException(status_code=404, detail=f"Conversation {conversation_id} not found")

        return {
            "success": True,
            "conversation": {
                "id": updated_conv.conversation_id,
                "title": updated_conv.title,
                "is_active": updated_conv.is_active,
                "updated_at": updated_conv.updated_at.isoformat(),
            },
        }
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error updating conversation {conversation_id}: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to update conversation") from e
