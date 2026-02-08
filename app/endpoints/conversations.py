"""
Conversation Endpoints (canonical DB-backed UI view).

Multi-tenant aware: All endpoints require authentication and filter by tenant.
"""

from typing import Any
from fastapi import APIRouter, HTTPException, Path, Query, Depends

from framework.logging.enhanced_logger import get_logger
from framework.middleware.auth0_middleware import Auth0User, get_current_user
from framework.database.connection import get_database
from framework.services.conversation_service import ConversationService
from framework.services.access_control_service import require_conversation_access
from framework.services.source_derivation import (
    derive_sources_from_tool_calls as _derive_sources_from_tool_calls,
    merge_sources as _merge_sources,
)

logger = get_logger()

# ---------------------------------------------------------------------------
# UI View Builder
# ---------------------------------------------------------------------------

def _build_timeline(
    *, 
    messages: list[Any], 
    tool_calls: list[Any], 
    metrics: list[Any],
    attachments: list[Any] | None = None,
) -> list[dict[str, Any]]:
    """
    Build UI-ready messages (chat bubbles + unifiedEvents timeline) from DB rows.

    Canonical contract:
    - user/system messages are visible
    - tool messages are hidden (rendered via tool_calls timeline)
    - assistant messages are visible ONLY for the root execution
    - nested tool/sub-agent executions render inside the assistant's unifiedEvents
    - attachments are included on user messages (linked via message_id)
    """
    # Group attachments by message_id for O(1) lookup
    attachments_by_message: dict[str, list[dict[str, Any]]] = {}
    for att in (attachments or []):
        msg_id = att.message_id
        if msg_id:
            if msg_id not in attachments_by_message:
                attachments_by_message[msg_id] = []
            attachments_by_message[msg_id].append({
                "file_id": att.attachment_id,
                "original_name": att.filename,
                "file_type": att.file_type,
                "file_size": att.file_size,
                "estimated_tokens": att.metadata.get("estimated_tokens") if att.metadata else None,
                "summary": att.metadata.get("summary") if att.metadata else None,
            })
    # Ensure messages are sorted by seq (defensive - DB should already sort)
    messages = sorted(messages, key=lambda m: getattr(m, 'seq', 0) or 0)
    tool_calls = sorted(tool_calls, key=lambda tc: getattr(tc, 'seq', 0) or 0)
    
    tool_calls_payload = [
        {
            "call_id": tc.call_id,
            "tool_name": tc.tool_name,
            "execution_type": tc.execution_type.value,
            "input": tc.input_data,
            "output": tc.output_data,
            "error": tc.error_info,
            "parent_call_id": tc.parent_call_id,
            "root_call_id": tc.root_call_id,
            "call_depth": tc.call_depth,
            "started_at": tc.started_at.isoformat(),
            "completed_at": tc.completed_at.isoformat() if tc.completed_at else None,
            "duration_ms": tc.duration_ms,
            "status": tc.status,
            "display_metadata": tc.display_metadata,
            "seq": tc.seq,
        }
        for tc in tool_calls
    ]

    tool_call_by_id: dict[str, dict[str, Any]] = {tc["call_id"]: tc for tc in tool_calls_payload}

    grouped: list[Any] = []
    for msg in messages:
        role = msg.role.value
        if role in ("user", "system"):
            grouped.append(msg)
            continue
        if role == "tool":
            continue
        if role != "assistant":
            continue

        # Skip nested assistant messages (sub-agent responses)
        if msg.call_depth and msg.call_depth > 0:
            continue

        # Skip if this message's root_call_id matches a tool_call (it's a nested execution)
        if msg.root_call_id and msg.root_call_id in tool_call_by_id:
            continue

        grouped.append(msg)

    metrics_by_call_id: dict[str, Any] = {m.call_id: m for m in metrics}

    ui_messages: list[dict[str, Any]] = []
    for msg in grouped:
        role = msg.role.value
        root_call_id = msg.root_call_id
        metric = metrics_by_call_id.get(root_call_id) if root_call_id else None

        unified_events: list[dict[str, Any]] = []
        tool_calls_for_message: list[dict[str, Any]] = []
        if role == "assistant":
            ref_call_ids = set()
            if msg.tool_calls and isinstance(msg.tool_calls, list):
                for tc in msg.tool_calls:
                    tc_id = tc.get("id") if isinstance(tc, dict) else None
                    if isinstance(tc_id, str) and tc_id:
                        ref_call_ids.add(tc_id)

            if root_call_id:
                tool_calls_for_message.extend(
                    [tc for tc in tool_calls_payload if tc.get("root_call_id") == root_call_id]
                )
            for tc_id in ref_call_ids:
                tc = tool_call_by_id.get(tc_id)
                if tc and tc not in tool_calls_for_message:
                    tool_calls_for_message.append(tc)

            if tool_calls_for_message and root_call_id:
                # Find the minimum seq among tool calls for ordering the agent start event
                min_tc_seq = min((tc.get("seq", 0) for tc in tool_calls_for_message), default=0)
                earliest_started_at = None
                for tc in tool_calls_for_message:
                    ts = tc.get("started_at")
                    if not ts:
                        continue
                    if earliest_started_at is None or ts < earliest_started_at:
                        earliest_started_at = ts

                agent_start_ts = earliest_started_at or msg.timestamp.isoformat()
                unified_events.append(
                    {
                        "type": "start",
                        "call_id": root_call_id,
                        "parent_call_id": None,
                        "root_call_id": root_call_id,
                        "content": {},
                        "metadata": {"display_name": "Assistant"},
                        "timestamp": agent_start_ts,
                        "call_type": "agent",
                        "call_name": "Assistant",
                        "seq": msg.seq - 1 if msg.seq > 0 else min_tc_seq - 1,
                    }
                )

                for tc in tool_calls_for_message:
                    dm = tc.get("display_metadata") or {}
                    tc_seq = tc.get("seq", 0)
                    unified_events.append(
                        {
                            "type": "start",
                            "call_id": tc["call_id"],
                            "parent_call_id": tc.get("parent_call_id"),
                            "root_call_id": tc.get("root_call_id") or tc["call_id"],
                            "content": {"input": tc.get("input")},
                            "display_config": {
                                "icon": dm.get("icon"),
                                "icon_color": dm.get("icon_color"),
                                "animation_type": dm.get("animation_type"),
                                "title": dm.get("display_name") or tc.get("tool_name"),
                            },
                            "metadata": {
                                "display_name": dm.get("display_name") or tc.get("tool_name"),
                                "content_type": dm.get("content_type"),
                            },
                            "timestamp": tc.get("started_at"),
                            "call_type": tc.get("execution_type"),
                            "call_name": tc.get("tool_name"),
                            "seq": tc_seq,
                        }
                    )

                    # Reconstruct sub-agent intermediate text segments from
                    # content_parts stored in output_data. This mirrors the main
                    # agent's content_parts reconstruction (below) so the frontend
                    # can interleave sub-agent text with its child tool containers.
                    if tc.get("execution_type") == "sub_agent":
                        tc_output = tc.get("output")
                        if isinstance(tc_output, dict):
                            sub_content_parts = tc_output.get("content_parts")
                            if sub_content_parts and isinstance(sub_content_parts, list):
                                for part in sub_content_parts:
                                    if isinstance(part, dict) and part.get("content"):
                                        unified_events.append(
                                            {
                                                "type": "delta",
                                                "call_id": tc["call_id"],
                                                "parent_call_id": tc.get("parent_call_id"),
                                                "root_call_id": tc.get("root_call_id") or tc["call_id"],
                                                "content": part["content"],
                                                "timestamp": tc.get("started_at"),
                                                "call_type": tc.get("execution_type"),
                                                "call_name": tc.get("tool_name"),
                                                "seq": part.get("seq", 0),
                                            }
                                        )

                    if tc.get("status") == "completed" and tc.get("completed_at"):
                        unified_events.append(
                            {
                                "type": "end",
                                "call_id": tc["call_id"],
                                "parent_call_id": tc.get("parent_call_id"),
                                "root_call_id": tc.get("root_call_id") or tc["call_id"],
                                "content": tc.get("output"),
                                "display_config": {
                                    "icon": dm.get("icon"),
                                    "icon_color": dm.get("icon_color"),
                                    "animation_type": dm.get("animation_type"),
                                    "title": dm.get("display_name") or tc.get("tool_name"),
                                    "duration_ms": tc.get("duration_ms"),
                                },
                                "metadata": {
                                    "display_name": dm.get("display_name") or tc.get("tool_name"),
                                    "content_type": dm.get("content_type"),
                                },
                                "timestamp": tc.get("completed_at"),
                                "call_type": tc.get("execution_type"),
                                "call_name": tc.get("tool_name"),
                                "seq": tc_seq,
                            }
                        )

                    if tc.get("status") == "failed" and tc.get("error"):
                        unified_events.append(
                            {
                                "type": "error",
                                "call_id": tc["call_id"],
                                "parent_call_id": tc.get("parent_call_id"),
                                "root_call_id": tc.get("root_call_id") or tc["call_id"],
                                "content": tc.get("error"),
                                "display_config": {
                                    "icon": "exclamation-circle",
                                    "title": tc.get("tool_name"),
                                    "duration_ms": tc.get("duration_ms"),
                                },
                                "metadata": {"display_name": tc.get("tool_name")},
                                "timestamp": tc.get("completed_at") or tc.get("started_at"),
                                "call_type": tc.get("execution_type"),
                                "call_name": tc.get("tool_name"),
                                "seq": tc_seq,
                            }
                        )

                # Reconstruct intermediate text segments from stored content_parts
                # so the frontend can interleave them with tool call containers.
                msg_meta = msg.metadata if isinstance(msg.metadata, dict) else {}
                stored_content_parts = msg_meta.get("content_parts")
                if stored_content_parts and isinstance(stored_content_parts, list):
                    for part in stored_content_parts:
                        if isinstance(part, dict) and part.get("content"):
                            unified_events.append(
                                {
                                    "type": "delta",
                                    "call_id": root_call_id,
                                    "parent_call_id": None,
                                    "root_call_id": root_call_id,
                                    "content": part["content"],
                                    "timestamp": msg.timestamp.isoformat(),
                                    "call_type": "agent",
                                    "call_name": "Assistant",
                                    "seq": part.get("seq", 0),
                                }
                            )

                unified_events.append(
                    {
                        "type": "end",
                        "call_id": root_call_id,
                        "parent_call_id": None,
                        "root_call_id": root_call_id,
                        "content": {"result": msg.content},
                        "metadata": {"display_name": "Assistant", "icon": "check_circle"},
                        "timestamp": msg.timestamp.isoformat(),
                        "call_type": "agent",
                        "call_name": "Assistant",
                        "seq": msg.seq,
                    }
                )

                # Sort unified events by seq for deterministic ordering
                unified_events.sort(key=lambda e: (e.get("seq", 0), 0 if e.get("type") == "start" else 1))

        ts_ms = int(msg.timestamp.timestamp() * 1000)
        md = msg.metadata if isinstance(msg.metadata, dict) else {}
        llm_params = msg.llm_params or {}

        # Lift citations/sources to top-level API fields (stable contract).
        base_sources = md.get("sources") if isinstance(md, dict) else None
        derived_sources = _derive_sources_from_tool_calls(tool_calls_for_message) if tool_calls_for_message else {}
        sources = _merge_sources(base_sources, derived_sources) if (base_sources or derived_sources) else None
        citations = md.get("citations") if isinstance(md, dict) else None

        # Build message dict
        message_dict: dict[str, Any] = {
            "id": msg.message_id,
            "role": role,
            "content": msg.content,
            "timestamp": ts_ms,
            "seq": msg.seq,
            "tool_calls": msg.tool_calls,
            "sources": sources,
            "citations": citations,
            "metadata": {
                **md,
                "tokens": getattr(metric, "total_tokens", None) if metric else None,
                "cost": getattr(metric, "total_cost", None) if metric else None,
                "duration": getattr(metric, "duration_ms", None) if metric else None,
                "model": llm_params.get("model"),
                "context_window_size": llm_params.get("context_window_size")
                or (
                    (metric.custom_metrics.get("primary_context_window_size")
                     or metric.custom_metrics.get("context_window_size"))
                    if metric and metric.custom_metrics
                    else None
                ),
                "context_usage_percentage": (
                    (metric.custom_metrics.get("primary_context_usage_percentage")
                     or metric.custom_metrics.get("context_usage_percentage"))
                    if metric and metric.custom_metrics
                    else None
                ),
                "custom_metrics": (
                    metric.custom_metrics
                    if metric and metric.custom_metrics
                    else None
                ),
                "temperature": llm_params.get("temperature"),
                "reasoning_effort": llm_params.get("reasoning_effort"),
                "max_tokens": llm_params.get("max_tokens"),
                "top_p": llm_params.get("top_p"),
                "frequency_penalty": llm_params.get("frequency_penalty"),
                "presence_penalty": llm_params.get("presence_penalty"),
            },
            "unifiedEvents": unified_events,
        }
        
        # Include attachments for user messages (linked via message_id)
        if role == "user" and msg.message_id in attachments_by_message:
            message_dict["attachments"] = attachments_by_message[msg.message_id]
        
        ui_messages.append(message_dict)

    # Sort final messages by seq for deterministic ordering
    # Ensure integer comparison and handle None/missing values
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

        messages = await ConversationService.get_conversation_messages(
            conversation_id, limit=1000
        )
        tool_calls = await ConversationService.list_tool_calls(
            conversation_id, limit=1000
        )

        db = await get_database()
        metrics = await db.get_conversation_metrics(conversation_id)
        
        # Fetch attachments for this conversation (linked via message_id)
        attachments = await db.get_conversation_attachments(conversation_id)

        ui_messages = _build_timeline(
            messages=messages, 
            tool_calls=tool_calls, 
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
        # Get all messages for the conversation
        messages = await ConversationService.get_conversation_messages(
            conversation_id, limit=1000, offset=0
        )
        
        if not messages:
            raise HTTPException(
                status_code=404, 
                detail=f"No messages found for conversation {conversation_id}"
            )
        
        # Convert message objects to dict format (LLM-compatible format)
        message_dicts = []
        for msg in messages:
            msg_dict = {
                "role": msg.role.value if hasattr(msg.role, 'value') else msg.role,
                "content": msg.content or "",  # Ensure content is never None
                "timestamp": msg.timestamp.isoformat() if msg.timestamp else None,
                "message_id": msg.message_id,
            }
            
            # Add optional fields if present
            if msg.tool_calls:
                msg_dict["tool_calls"] = msg.tool_calls
            name = getattr(msg, "name", None)
            if name:
                msg_dict["name"] = name
            if msg.llm_params:
                msg_dict["llm_params"] = msg.llm_params
            if msg.metadata:
                msg_dict["metadata"] = msg.metadata
                
            message_dicts.append(msg_dict)
        
        # LLM-compatible messages (filter to valid roles)
        llm_messages = [m for m in message_dicts if m["role"] in ("user", "assistant", "tool", "system")]
        
        # Build per-turn context reconstruction
        # This shows what conversation history was available at each agent call
        turn_contexts = []
        current_history = []
        
        for i, msg_dict in enumerate(message_dicts):
            # Skip tool messages for turn reconstruction (they're part of the same turn)
            if msg_dict["role"] == "tool":
                current_history.append(msg_dict)
                continue
                
            # For assistant messages, capture what context was available before this response
            if msg_dict["role"] == "assistant":
                # Find the user message that triggered this response
                user_msg = None
                for j in range(len(current_history) - 1, -1, -1):
                    if current_history[j]["role"] == "user":
                        user_msg = current_history[j]
                        break
                
                # Extract the actual messages sent to LLM from llm_params if available
                llm_params = msg_dict.get("llm_params", {})
                messages_sent_to_llm = llm_params.get("messages_sent_to_llm")
                
                # If we don't have captured messages, fall back to reconstruction
                if not messages_sent_to_llm:
                    messages_sent_to_llm = [m for m in current_history if m["role"] in ("user", "assistant", "tool", "system")]
                
                turn_context = {
                    "turn_index": len(turn_contexts),
                    "assistant_message_id": msg_dict["message_id"],
                    "user_message": user_msg["content"] if user_msg else None,
                    "conversation_history_before": messages_sent_to_llm,
                    "llm_params": llm_params,
                    "metadata": msg_dict.get("metadata"),
                    "timestamp": msg_dict.get("timestamp"),
                }
                turn_contexts.append(turn_context)
            
            # Add this message to history for next turn
            current_history.append(msg_dict)
        
        return {
            "conversation_id": conversation_id,
            "message_count": len(llm_messages),
            "turn_count": len(turn_contexts),
            "final_state": {
                "messages": llm_messages,
                "note": "Complete conversation history in LLM format"
            },
            "turn_contexts": turn_contexts,
            "raw_messages": message_dicts,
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

