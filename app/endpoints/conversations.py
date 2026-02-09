"""
Conversation Endpoints (canonical DB-backed UI view).

Multi-tenant aware: All endpoints require authentication and filter by tenant.
"""

from typing import Any
from fastapi import APIRouter, HTTPException, Path, Query, Depends

from framework.database.base import ConversationPartData
from framework.logging.enhanced_logger import get_logger
from framework.middleware.auth0_middleware import Auth0User, get_current_user
from framework.database.connection import get_database
from framework.services.conversation_service import ConversationService
from framework.services.access_control_service import require_conversation_access
from framework.agents.agent import Agent

logger = get_logger()

# ---------------------------------------------------------------------------
# UI View Builder
# ---------------------------------------------------------------------------


def _build_assistant_metadata(
    metric: Any | None,
    llm_params: dict[str, Any],
) -> dict[str, Any]:
    """Build flat metadata dict for an assistant message.

    Extracts primary per-request values from custom_metrics (persisted during
    execution) and falls back to aggregate metric fields. The shape matches
    what the streaming path writes so the frontend reads the same flat keys
    regardless of source.
    """
    if not metric:
        return {}

    cm = getattr(metric, "custom_metrics", None) or {}

    return {
        "model": cm.get("primary_model") or llm_params.get("model"),
        "tokens": cm.get("primary_total_tokens") or getattr(metric, "total_tokens", None),
        "cost": getattr(metric, "total_cost", None),
        "duration": getattr(metric, "duration_ms", None),
        "context_window_size": cm.get("primary_context_window_size"),
        "context_usage_percentage": cm.get("primary_context_usage_percentage"),
    }


def _build_timeline_from_parts(
    *,
    parts: list[ConversationPartData],
    metrics: list[Any],
    attachments: list[Any] | None = None,
) -> list[dict[str, Any]]:
    """Build UI-ready messages from conversation_parts rows.

    The parts list contains ALL parts for a conversation, ordered by seq.
    Root-level parts (parent_call_id IS NULL) are user messages and agent
    text segments. Tool/sub-agent execution parts have parent_call_id set
    to the agent's call_id, so they appear in children_by_parent.
    """
    if not parts:
        return []

    # Group attachments by part_id (or message_id for backward compat)
    attachments_by_id: dict[str, list[dict[str, Any]]] = {}
    for att in (attachments or []):
        att_key = getattr(att, "part_id", None) or att.message_id
        if att_key:
            if att_key not in attachments_by_id:
                attachments_by_id[att_key] = []
            attachments_by_id[att_key].append({
                "file_id": att.attachment_id,
                "original_name": att.filename,
                "file_type": att.file_type,
                "file_size": att.file_size,
                "estimated_tokens": att.metadata.get("estimated_tokens") if att.metadata else None,
                "summary": att.metadata.get("summary") if att.metadata else None,
            })

    metrics_by_call_id: dict[str, Any] = {m.call_id: m for m in metrics}

    # Separate root-level parts (parent_call_id IS NULL) from nested parts.
    # Root-level = user parts + agent text segments.
    # Nested = tool/sub-agent execution parts (parent_call_id = agent call_id)
    #          and sub-agent internal parts (parent_call_id = sub-agent call_id).
    root_parts: list[ConversationPartData] = []
    children_by_parent: dict[str, list[ConversationPartData]] = {}
    for p in parts:
        if p.parent_call_id is None:
            root_parts.append(p)
        else:
            children_by_parent.setdefault(p.parent_call_id, []).append(p)

    # Group root-level parts into "turns". A turn starts with a user part and
    # collects subsequent agent text parts until the next user part.
    turns: list[list[ConversationPartData]] = []
    current_turn: list[ConversationPartData] = []
    for p in root_parts:
        if p.part_type == "user":
            if current_turn:
                turns.append(current_turn)
            current_turn = [p]
        else:
            current_turn.append(p)
    if current_turn:
        turns.append(current_turn)

    def _tool_events(ep: ConversationPartData) -> list[dict[str, Any]]:
        """Build start/end/error events for a tool or sub-agent execution part."""
        events: list[dict[str, Any]] = []
        dm = ep.display_metadata or {}
        call_type = ep.part_type

        events.append({
            "type": "start",
            "call_id": ep.call_id,
            "parent_call_id": ep.parent_call_id,
            "root_call_id": ep.root_call_id or ep.call_id,
            "content": {"input": ep.input_data},
            "display_config": {
                "icon": dm.get("icon"),
                "icon_color": dm.get("icon_color"),
                "animation_type": dm.get("animation_type"),
                "title": dm.get("display_name") or ep.tool_name,
            },
            "metadata": {
                "display_name": dm.get("display_name") or ep.tool_name,
                "content_type": dm.get("content_type"),
            },
            "timestamp": ep.started_at.isoformat() if ep.started_at else None,
            "call_type": call_type,
            "call_name": ep.tool_name,
            "seq": ep.seq,
        })

        # Emit nested children (sub-agent text segments + sub-tools)
        if ep.call_id and ep.call_id in children_by_parent:
            for child in children_by_parent[ep.call_id]:
                if child.part_type == "agent" and child.content:
                    events.append({
                        "type": "delta",
                        "call_id": ep.call_id,
                        "parent_call_id": ep.parent_call_id,
                        "root_call_id": ep.root_call_id or ep.call_id,
                        "content": child.content,
                        "timestamp": child.started_at.isoformat() if child.started_at else None,
                        "call_type": call_type,
                        "call_name": ep.tool_name,
                        "seq": child.seq,
                    })
                elif child.part_type in ("tool", "sub_agent"):
                    events.extend(_tool_events(child))

        # Compute an END/ERROR seq that comes after any nested content.
        # The execution part's persisted `seq` is written at start time and does not change on completion.
        # For correct interleaving on page reload, END/ERROR must be ordered after all nested deltas/children.
        max_seq = ep.seq if ep.seq is not None else 0
        for ev in events:
            ev_seq = ev.get("seq")
            if isinstance(ev_seq, int) and ev_seq > max_seq:
                max_seq = ev_seq
        end_seq = max_seq + 1

        # End / error event
        if ep.status == "completed" and ep.completed_at:
            events.append({
                "type": "end",
                "call_id": ep.call_id,
                "parent_call_id": ep.parent_call_id,
                "root_call_id": ep.root_call_id or ep.call_id,
                "content": ep.output_data,
                "display_config": {
                    "icon": dm.get("icon"),
                    "icon_color": dm.get("icon_color"),
                    "title": dm.get("display_name") or ep.tool_name,
                    "duration_ms": ep.duration_ms,
                },
                "metadata": {
                    "display_name": dm.get("display_name") or ep.tool_name,
                    "content_type": dm.get("content_type"),
                },
                "timestamp": ep.completed_at.isoformat(),
                "call_type": call_type,
                "call_name": ep.tool_name,
                "seq": end_seq,
            })
        elif ep.status == "failed" and ep.error_info:
            events.append({
                "type": "error",
                "call_id": ep.call_id,
                "parent_call_id": ep.parent_call_id,
                "root_call_id": ep.root_call_id or ep.call_id,
                "content": ep.error_info,
                "display_config": {"icon": "exclamation-circle", "title": ep.tool_name, "duration_ms": ep.duration_ms},
                "metadata": {"display_name": ep.tool_name},
                "timestamp": (ep.completed_at or ep.started_at).isoformat() if (ep.completed_at or ep.started_at) else None,
                "call_type": call_type,
                "call_name": ep.tool_name,
                "seq": end_seq,
            })
        return events

    ui_messages: list[dict[str, Any]] = []

    for turn_parts in turns:
        user_part = turn_parts[0] if turn_parts and turn_parts[0].part_type == "user" else None
        agent_parts = [p for p in turn_parts if p.part_type == "agent"]

        # Emit user message
        if user_part:
            ts_ms = int(user_part.started_at.timestamp() * 1000) if user_part.started_at else 0
            user_msg: dict[str, Any] = {
                "id": user_part.part_id,
                "role": "user",
                "content": user_part.content or "",
                "timestamp": ts_ms,
                "seq": user_part.seq,
                "metadata": {},
            }
            if user_part.part_id in attachments_by_id:
                user_msg["attachments"] = attachments_by_id[user_part.part_id]
            ui_messages.append(user_msg)

        # Build assistant message with unifiedEvents
        if not agent_parts:
            continue

        root_call_id = agent_parts[0].call_id
        metric = metrics_by_call_id.get(root_call_id) if root_call_id else None
        full_content = "\n\n".join(p.content for p in agent_parts if p.content)
        last_agent = agent_parts[-1]
        ts_ms = int(last_agent.started_at.timestamp() * 1000) if last_agent.started_at else 0
        llm_params = (last_agent.extra_metadata or {}).get("llm_params", {})

        # Collect tool/sub-agent execution parts that are direct children of this agent.
        # These have parent_call_id = root_call_id (the agent's call_id).
        exec_parts = children_by_parent.get(root_call_id, []) if root_call_id else []
        exec_parts = [p for p in exec_parts if p.part_type in ("tool", "sub_agent")]

        unified_events: list[dict[str, Any]] = []

        # Agent start event (only when there are tool calls or multiple text segments)
        has_execution = bool(exec_parts)
        if root_call_id and (has_execution or len(agent_parts) > 1):
            first_part = agent_parts[0]
            # Compute the earliest seq across ALL events (text segments + execution parts).
            # When the LLM calls tools without generating text first, the first text segment
            # has a high seq (from a later iteration) while execution parts have a low seq.
            # The agent START must precede everything.
            all_seqs = [ap.seq for ap in agent_parts if ap.seq is not None]
            all_seqs.extend(ep.seq for ep in exec_parts if ep.seq is not None)
            min_seq = min(all_seqs) if all_seqs else (first_part.seq if first_part.seq else 0)
            agent_start_seq = min_seq - 1 if min_seq > 0 else 0
            unified_events.append({
                "type": "start",
                "call_id": root_call_id,
                "parent_call_id": None,
                "root_call_id": root_call_id,
                "content": {},
                "metadata": {"display_name": "Assistant"},
                "timestamp": first_part.started_at.isoformat() if first_part.started_at else None,
                "call_type": "agent",
                "call_name": "Assistant",
                "seq": agent_start_seq,
            })

        # Agent text segments as delta events
        for ap in agent_parts:
            if ap.content:
                unified_events.append({
                    "type": "delta",
                    "call_id": root_call_id,
                    "parent_call_id": None,
                    "root_call_id": root_call_id,
                    "content": ap.content,
                    "timestamp": ap.started_at.isoformat() if ap.started_at else None,
                    "call_type": "agent",
                    "call_name": "Assistant",
                    "seq": ap.seq,
                })

        # Tool/sub-agent execution events (recursive via _tool_events)
        for ep in exec_parts:
            unified_events.extend(_tool_events(ep))

        # Agent end event - seq must come after ALL events (text + execution)
        if root_call_id and (has_execution or len(agent_parts) > 1):
            all_end_seqs = [ap.seq for ap in agent_parts if ap.seq is not None]
            all_end_seqs.extend(ep.seq for ep in exec_parts if ep.seq is not None)
            agent_end_seq = max(all_end_seqs) + 1 if all_end_seqs else last_agent.seq
            unified_events.append({
                "type": "end",
                "call_id": root_call_id,
                "parent_call_id": None,
                "root_call_id": root_call_id,
                "content": {"result": full_content},
                "metadata": {"display_name": "Assistant", "icon": "check_circle"},
                "timestamp": last_agent.started_at.isoformat() if last_agent.started_at else None,
                "call_type": "agent",
                "call_name": "Assistant",
                "seq": agent_end_seq,
            })

        # Sort unified events by seq for deterministic ordering
        unified_events.sort(key=lambda e: (e.get("seq", 0), 0 if e.get("type") == "start" else 1))

        asst_msg: dict[str, Any] = {
            "id": f"msg_asst_{root_call_id}" if root_call_id else last_agent.part_id,
            "role": "assistant",
            "content": full_content,
            "timestamp": ts_ms,
            "seq": last_agent.seq,
            "metadata": _build_assistant_metadata(metric, llm_params),
            "unifiedEvents": unified_events,
        }
        ui_messages.append(asst_msg)

    ui_messages.sort(key=lambda m: int(m.get("seq") or 0))
    return ui_messages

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
):
    """
    List all conversations with pagination (tenant-scoped).
    
    Returns conversation summaries for sidebar display filtered by authenticated user's tenant.
    
    Requires authentication.
    """
    try:
        conversations = await ConversationService.list_conversations(
            user_id=current_user.auth0_user_id,
            limit=limit,
            offset=offset,
            agent_id=agent_id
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
                }
                for conv in conversations
            ],
            "total": len(conversations),
            "limit": limit,
            "offset": offset,
        }
    except Exception as e:
        logger.error(f"Error listing conversations: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=str(e))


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
        metrics = await db.get_conversation_metrics(conversation_id)
        attachments = await db.get_conversation_attachments(conversation_id)

        conv_parts = await ConversationService.get_conversation_parts(conversation_id)
        ui_messages = _build_timeline_from_parts(
            parts=conv_parts,
            metrics=metrics,
            attachments=attachments,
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
    except Exception as e:
        logger.error(f"Error retrieving UI view for conversation {conversation_id}: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=str(e))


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

        conv_parts = await ConversationService.get_conversation_parts(conversation_id)
        llm_history = await Agent._rebuild_llm_history_from_parts(conversation_id, parent_call_id=None)
        llm_messages = []
        for h in llm_history:
            role = h.get("role")
            if hasattr(role, "value"):
                role = role.value
            llm_messages.append({
                "role": role,
                "content": h.get("content", ""),
                **({"tool_call_id": h["tool_call_id"]} if "tool_call_id" in h else {}),
                **({"name": h["name"]} if "name" in h else {}),
            })

        raw_parts = [
            {
                "part_id": p.part_id,
                "part_type": p.part_type,
                "seq": p.seq,
                "content": p.content,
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
    except Exception as e:
        logger.error(f"Error retrieving LLM format for conversation {conversation_id}: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=str(e))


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
        success = await ConversationService.delete_conversation(conversation_id)
        
        if not success:
            raise HTTPException(status_code=404, detail=f"Conversation {conversation_id} not found")
        
        return {"success": True, "conversation_id": conversation_id, "message": "Conversation deleted successfully"}
    except Exception as e:
        logger.error(f"Error deleting conversation {conversation_id}: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=str(e))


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
            }
        }
    except Exception as e:
        logger.error(f"Error updating conversation {conversation_id}: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=str(e))

