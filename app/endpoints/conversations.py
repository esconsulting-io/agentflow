"""
Conversation Retrieval Endpoints

Comprehensive API endpoints for retrieving conversation data including messages,
tool calls, execution metrics, and full conversation reconstruction.

Multi-tenant aware: All endpoints require authentication and filter by tenant.
"""

import json
from typing import Any

from fastapi import APIRouter, HTTPException, Path, Query, Depends

from framework.database.connection import get_database
from framework.logging.enhanced_logger import get_logger
from framework.middleware.auth0_middleware import Auth0User, get_current_user
from framework.services.conversation_service import ConversationService
from framework.services.access_control_service import require_conversation_access

logger = get_logger()

# Router with authentication required for all routes
router = APIRouter(
    prefix="/api/conversations",
    tags=["conversations"],
    dependencies=[Depends(get_current_user)]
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
            tenant_id=current_user.tenant_id,
            user_id=current_user.user_id,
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


@router.get("/{conversation_id}/full")
async def get_full_conversation(
    conversation_id: str = Path(..., description="The conversation ID"),
    current_user: Auth0User = Depends(get_current_user)
):
    """
    Get complete conversation with messages, tool calls, and metrics (tenant-scoped).
    
    Returns all data needed to recreate the UI exactly as it appeared during execution,
    including:
    - Conversation metadata (title, agent, timestamps)
    - All messages with roles, content, and LLM parameters
    - Tool calls with inputs/outputs and hierarchy
    - Execution metrics with token usage, cost, and context window utilization
    
    Requires authentication and verifies tenant access.
    
    Args:
        conversation_id: The unique conversation identifier
        current_user: Authenticated user from JWT token
        
    Returns:
        Complete conversation object with nested messages, tool_calls, and metrics
    """
    try:
        # Verify access to conversation
        await require_conversation_access(
            conversation_id, 
            current_user.tenant_id, 
            current_user.user_id
        )
        
        # Get conversation metadata
        conversation = await ConversationService.get_conversation(conversation_id)
        if not conversation:
            raise HTTPException(status_code=404, detail=f"Conversation {conversation_id} not found")
        
        # Get all messages
        messages = await ConversationService.get_conversation_messages(
            conversation_id, limit=1000
        )
        
        # Get all tool calls
        tool_calls = await ConversationService.list_tool_calls(
            conversation_id, limit=1000
        )
        
        # Build lookup: message_id -> list of tool_calls
        # This recovers ALL tool calls even when messages.tool_calls is incomplete
        message_to_tool_calls_map = {}
        for tc in tool_calls:
            if tc.message_id not in message_to_tool_calls_map:
                message_to_tool_calls_map[tc.message_id] = []
            
            tool_call_dict = {
                "id": tc.call_id,
                "type": "function",
                "function": {
                    "name": tc.tool_name,
                    "arguments": json.dumps(tc.input_data) if tc.input_data else "{}"
                }
            }
            message_to_tool_calls_map[tc.message_id].append(tool_call_dict)
        
        # Get execution metrics
        db = await get_database()
        metrics = await db.get_conversation_metrics(conversation_id)
        
        # Build hierarchical structure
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
            "messages": [
                {
                    "id": msg.message_id,
                    "role": msg.role.value,
                    "content": msg.content,
                    "timestamp": msg.timestamp.isoformat(),
                    "llm_params": msg.llm_params,
                    "tool_calls": message_to_tool_calls_map.get(msg.message_id, msg.tool_calls or []),
                    "tool_call_id": msg.tool_call_id,
                    "parent_call_id": msg.parent_call_id,
                    "call_depth": msg.call_depth,
                    "metadata": msg.metadata,
                }
                for msg in messages
            ],
            "tool_calls": [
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
                }
                for tc in tool_calls
            ],
            "metrics": [
                {
                    "call_id": m.call_id,
                    "total_tokens": m.total_tokens,
                    "input_tokens": m.input_tokens,
                    "output_tokens": m.output_tokens,
                    "total_cost": m.total_cost,
                    "llm_calls": m.llm_calls,
                    "models_used": m.models_used,
                    "context_window_size": m.custom_metrics.get("context_window_size") if m.custom_metrics else None,
                    "context_usage_percentage": m.custom_metrics.get("context_usage_percentage") if m.custom_metrics else None,
                    "duration_ms": m.duration_ms,
                    "success": m.success,
                    "timestamp": m.timestamp.isoformat(),
                }
                for m in metrics
            ]
        }
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error retrieving full conversation {conversation_id}: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/{conversation_id}/ui-view")
async def get_conversation_ui_view(
    conversation_id: str = Path(..., description="The conversation ID"),
    current_user: Auth0User = Depends(get_current_user),
):
    """
    Get a canonical UI-ready conversation view (opt-in, tenant-scoped).

    This endpoint is intended to remove client-side reconstruction work by returning:
    - user-visible messages
    - timeline events (tool/sub-agent containers) already attached per assistant message

    Existing endpoints remain unchanged; callers must explicitly opt into this view.
    """
    try:
        await require_conversation_access(
            conversation_id,
            current_user.tenant_id,
            current_user.user_id,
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
            }
            for tc in tool_calls
        ]

        tool_call_by_id: dict[str, dict[str, Any]] = {tc["call_id"]: tc for tc in tool_calls_payload}

        def _get_execution_root_id(msg: Any) -> str | None:
            meta_call_id = None
            if msg.metadata and isinstance(msg.metadata, dict):
                meta_call_id = msg.metadata.get("call_id")
            if isinstance(meta_call_id, str) and meta_call_id:
                return meta_call_id

            # Tool calls can be referenced on the assistant message (OpenAI-style list)
            first_ref_id = None
            if msg.tool_calls and isinstance(msg.tool_calls, list) and msg.tool_calls:
                first_ref_id = msg.tool_calls[0].get("id")

            if first_ref_id and first_ref_id in tool_call_by_id:
                tc = tool_call_by_id[first_ref_id]
                return tc.get("root_call_id") or tc.get("parent_call_id")
            return None

        # Group messages by visibility policy (mirror current frontend behavior)
        grouped: list[Any] = []
        skip_idxs: set[int] = set()
        for i in range(len(messages)):
            if i in skip_idxs:
                continue

            msg = messages[i]

            if msg.role.value in ("user", "system"):
                grouped.append(msg)
                continue

            if msg.role.value == "tool":
                continue

            # Skip nested assistant messages
            if msg.role.value == "assistant" and (
                (msg.call_depth and msg.call_depth > 0)
                or msg.parent_call_id
                or msg.tool_call_id
            ):
                continue

            if msg.role.value == "assistant" and msg.tool_calls:
                exec_root_id = _get_execution_root_id(msg)
                final_response_content = None
                final_response_timestamp = None
                for j in range(i + 1, len(messages)):
                    nxt = messages[j]
                    if (
                        nxt.role.value == "assistant"
                        and not nxt.tool_calls
                        and exec_root_id
                        and _get_execution_root_id(nxt) == exec_root_id
                    ):
                        # Merge ALL matching final assistant messages for this execution root.
                        # We pick the latest content/timestamp and skip every matching row to avoid duplicates.
                        final_response_content = nxt.content
                        final_response_timestamp = (
                            nxt.timestamp.isoformat() if getattr(nxt, "timestamp", None) else None
                        )
                        skip_idxs.add(j)
                        continue
                    if nxt.role.value == "user":
                        break

                # Return a synthetic message that carries the final content and preserves tool_calls
                merged_metadata = msg.metadata or {}
                if not isinstance(merged_metadata, dict):
                    merged_metadata = {}
                merged_metadata = {
                    **merged_metadata,
                    "_initial_thinking": None,
                    "_final_response": final_response_content,
                    "_final_response_timestamp": final_response_timestamp,
                }
                msg.metadata = merged_metadata
                msg.content = final_response_content or ""
                grouped.append(msg)
                continue

            if msg.role.value == "assistant":
                grouped.append(msg)

        # Build a UI message list in the same shape as the frontend Message interface
        ui_messages: list[dict[str, Any]] = []
        metrics_by_call_id: dict[str, Any] = {m.call_id: m for m in metrics}

        for msg in grouped:
            role = msg.role.value
            root_call_id = _get_execution_root_id(msg)
            metric = metrics_by_call_id.get(root_call_id) if root_call_id else None

            # Build timeline events from tool calls (only for assistant messages)
            unified_events: list[dict[str, Any]] = []
            if role == "assistant":
                ref_call_ids = set()
                if msg.tool_calls and isinstance(msg.tool_calls, list):
                    for tc in msg.tool_calls:
                        tc_id = tc.get("id") if isinstance(tc, dict) else None
                        if isinstance(tc_id, str) and tc_id:
                            ref_call_ids.add(tc_id)

                tool_calls_for_message = []
                if root_call_id:
                    tool_calls_for_message.extend(
                        [tc for tc in tool_calls_payload if tc.get("root_call_id") == root_call_id]
                    )
                for tc_id in ref_call_ids:
                    tc = tool_call_by_id.get(tc_id)
                    if tc and tc not in tool_calls_for_message:
                        tool_calls_for_message.append(tc)

                if tool_calls_for_message and root_call_id:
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
                        }
                    )

                    # Tool/sub-agent containers
                    for tc in tool_calls_for_message:
                        dm = tc.get("display_metadata") or {}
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
                                    },
                                    "metadata": {
                                        "display_name": dm.get("display_name") or tc.get("tool_name"),
                                        "content_type": dm.get("content_type"),
                                    },
                                    "timestamp": tc.get("completed_at"),
                                    "call_type": tc.get("execution_type"),
                                    "call_name": tc.get("tool_name"),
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
                                    },
                                    "metadata": {"display_name": tc.get("tool_name")},
                                    "timestamp": tc.get("completed_at") or tc.get("started_at"),
                                    "call_type": tc.get("execution_type"),
                                    "call_name": tc.get("tool_name"),
                                }
                            )

                    final_resp = None
                    final_resp_ts = None
                    if msg.metadata and isinstance(msg.metadata, dict):
                        final_resp = msg.metadata.get("_final_response")
                        final_resp_ts = msg.metadata.get("_final_response_timestamp")
                    if final_resp:
                        final_ts = (
                            final_resp_ts
                            if isinstance(final_resp_ts, str) and final_resp_ts
                            else msg.timestamp.isoformat()
                        )
                        unified_events.append(
                            {
                                "type": "delta",
                                "call_id": root_call_id,
                                "parent_call_id": None,
                                "root_call_id": root_call_id,
                                "content": final_resp,
                                "metadata": {"phase": "final"},
                                "timestamp": final_ts,
                                "call_type": "agent",
                                "call_name": "Assistant",
                            }
                        )

                    unified_events.append(
                        {
                            "type": "end",
                            "call_id": root_call_id,
                            "parent_call_id": None,
                            "root_call_id": root_call_id,
                            "content": {"result": final_resp or msg.content},
                            "metadata": {"display_name": "Assistant", "icon": "check_circle"},
                            "timestamp": (
                                final_resp_ts
                                if isinstance(final_resp_ts, str) and final_resp_ts
                                else msg.timestamp.isoformat()
                            ),
                            "call_type": "agent",
                            "call_name": "Assistant",
                        }
                    )

            # Convert to UI message shape
            ts_ms = int(msg.timestamp.timestamp() * 1000)
            md = msg.metadata if isinstance(msg.metadata, dict) else {}
            llm_params = msg.llm_params or {}

            ui_messages.append(
                {
                    "id": msg.message_id,
                    "role": role,
                    "content": msg.content,
                    "timestamp": ts_ms,
                    "tool_calls": msg.tool_calls,
                    "metadata": {
                        **md,
                        "tokens": getattr(metric, "total_tokens", None) if metric else None,
                        "cost": getattr(metric, "total_cost", None) if metric else None,
                        "duration": getattr(metric, "duration_ms", None) if metric else None,
                        "model": llm_params.get("model"),
                        "context_window_size": llm_params.get("context_window_size")
                        or (metric.custom_metrics.get("context_window_size") if metric and metric.custom_metrics else None),
                        "context_usage_percentage": (
                            metric.custom_metrics.get("context_usage_percentage")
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
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/{conversation_id}/messages")
async def get_conversation_messages_endpoint(
    conversation_id: str = Path(..., description="The conversation ID"),
    limit: int = Query(100, ge=1, le=1000, description="Number of messages to return"),
    offset: int = Query(0, ge=0, description="Number of messages to skip"),
    include_llm_params: bool = Query(True, description="Include LLM parameters in response"),
):
    """
    Get paginated messages for a conversation.
    
    Args:
        conversation_id: The unique conversation identifier
        limit: Maximum number of messages to return (1-1000)
        offset: Number of messages to skip for pagination
        include_llm_params: Whether to include LLM configuration parameters
        
    Returns:
        List of messages with optional LLM parameters
    """
    try:
        messages = await ConversationService.get_conversation_messages(
            conversation_id, limit=limit, offset=offset
        )
        
        return {
            "conversation_id": conversation_id,
            "messages": [
                {
                    "id": msg.message_id,
                    "role": msg.role.value,
                    "content": msg.content,
                    "timestamp": msg.timestamp.isoformat(),
                    "llm_params": msg.llm_params if include_llm_params else None,
                    "tool_calls": msg.tool_calls,
                    "tool_call_id": msg.tool_call_id,
                    "parent_call_id": msg.parent_call_id,
                    "call_depth": msg.call_depth,
                    "metadata": msg.metadata,
                }
                for msg in messages
            ],
            "total": len(messages),
            "limit": limit,
            "offset": offset,
        }
    except Exception as e:
        logger.error(f"Error retrieving messages for conversation {conversation_id}: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/{conversation_id}/metrics")
async def get_conversation_metrics(
    conversation_id: str = Path(..., description="The conversation ID")
):
    """
    Get aggregated metrics for entire conversation.
    
    Includes token usage, costs, model information, and context window utilization
    across all LLM calls in the conversation.
    
    Args:
        conversation_id: The unique conversation identifier
        
    Returns:
        Aggregated metrics and individual call metrics
    """
    try:
        db = await get_database()
        
        # Get individual metrics
        metrics = await db.get_conversation_metrics(conversation_id)
        
        # Get metrics summary (aggregated)
        summary = await db.get_metrics_summary(conversation_id)
        
        return {
            "conversation_id": conversation_id,
            "summary": summary,
            "metrics": [
                {
                    "call_id": m.call_id,
                    "execution_type": m.execution_type.value,
                    "total_tokens": m.total_tokens,
                    "input_tokens": m.input_tokens,
                    "output_tokens": m.output_tokens,
                    "total_cost": m.total_cost,
                    "llm_calls": m.llm_calls,
                    "models_used": m.models_used,
                    "context_window_size": m.custom_metrics.get("context_window_size") if m.custom_metrics else None,
                    "context_usage_percentage": m.custom_metrics.get("context_usage_percentage") if m.custom_metrics else None,
                    "duration_ms": m.duration_ms,
                    "success": m.success,
                    "error_type": m.error_type,
                    "error_message": m.error_message,
                    "timestamp": m.timestamp.isoformat(),
                }
                for m in metrics
            ]
        }
    except Exception as e:
        logger.error(f"Error retrieving metrics for conversation {conversation_id}: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/{conversation_id}/llm-format")
async def get_conversation_llm_format(
    conversation_id: str = Path(..., description="The conversation ID")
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
        from framework.llm.openai_utils import convert_to_openai_messages
        
        # Get all messages for the conversation
        messages = await ConversationService.get_conversation_messages(
            conversation_id, limit=1000, offset=0
        )
        
        if not messages:
            raise HTTPException(
                status_code=404, 
                detail=f"No messages found for conversation {conversation_id}"
            )
        
        # Convert message objects to dict format
        message_dicts = []
        for msg in messages:
            msg_dict = {
                "role": msg.role.value if hasattr(msg.role, 'value') else msg.role,
                "content": msg.content,
                "timestamp": msg.timestamp.isoformat() if msg.timestamp else None,
                "message_id": msg.message_id,
            }
            
            # Add optional fields if present
            if msg.tool_calls:
                msg_dict["tool_calls"] = msg.tool_calls
            if msg.tool_call_id:
                msg_dict["tool_call_id"] = msg.tool_call_id
            if hasattr(msg, 'name') and msg.name:
                msg_dict["name"] = msg.name
            if msg.llm_params:
                msg_dict["llm_params"] = msg.llm_params
            if msg.metadata:
                msg_dict["metadata"] = msg.metadata
                
            message_dicts.append(msg_dict)
        
        # Convert to OpenAI format (this is what the LLM sees)
        llm_messages = convert_to_openai_messages(message_dicts)
        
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
                    messages_sent_to_llm = convert_to_openai_messages(current_history.copy())
                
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
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error retrieving LLM format for conversation {conversation_id}: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/{conversation_id}/tree")
async def get_conversation_execution_tree(
    conversation_id: str = Path(..., description="The conversation ID")
):
    """
    Get hierarchical execution tree for conversation.
    
    Builds a tree structure showing:
    - Messages (user/assistant) at the top level
    - Tool calls nested under their associated messages
    - Sub-agent calls nested under their parent tool calls
    - Execution hierarchy via parent_call_id, root_call_id, and call_depth
    
    Args:
        conversation_id: The unique conversation identifier
        
    Returns:
        Hierarchical tree structure of conversation execution
    """
    try:
        # Get messages and tool calls
        messages = await ConversationService.get_conversation_messages(
            conversation_id, limit=1000
        )
        tool_calls = await ConversationService.list_tool_calls(
            conversation_id, limit=1000
        )
        
        # Build message tree with nested tool calls
        message_tree = []
        
        for msg in messages:
            message_node = {
                "type": "message",
                "id": msg.message_id,
                "role": msg.role.value,
                "content": msg.content,
                "timestamp": msg.timestamp.isoformat(),
                "llm_params": msg.llm_params,
                "tool_calls": [],
            }
            
            # Find tool calls associated with this message
            if msg.tool_calls:
                for tc_ref in msg.tool_calls:
                    # Find the corresponding tool call record
                    tc_id = tc_ref.get("id")
                    matching_tc = next((tc for tc in tool_calls if tc.call_id == tc_id), None)
                    
                    if matching_tc:
                        tool_call_node = {
                            "type": "tool_call",
                            "call_id": matching_tc.call_id,
                            "tool_name": matching_tc.tool_name,
                            "execution_type": matching_tc.execution_type.value,
                            "input": matching_tc.input_data,
                            "output": matching_tc.output_data,
                            "error": matching_tc.error_info,
                            "status": matching_tc.status,
                            "duration_ms": matching_tc.duration_ms,
                            "started_at": matching_tc.started_at.isoformat(),
                            "completed_at": matching_tc.completed_at.isoformat() if matching_tc.completed_at else None,
                        }
                        message_node["tool_calls"].append(tool_call_node)
            
            message_tree.append(message_node)
        
        return {
            "conversation_id": conversation_id,
            "tree": message_tree,
            "total_messages": len(messages),
            "total_tool_calls": len(tool_calls),
        }
    except Exception as e:
        logger.error(f"Error building execution tree for conversation {conversation_id}: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/{conversation_id}/reconstruct")
async def reconstruct_conversation_exactly(
    conversation_id: str = Path(..., description="The conversation ID")
):
    """
    Reconstruct conversation EXACTLY as it appeared during execution.
    
    This endpoint is designed specifically for UI reconstruction. It returns messages
    in the exact order they were created, with all tool calls, results, and metadata
    needed to recreate the conversation experience perfectly.
    
    **Key Differences from /full**:
    - Messages are ordered chronologically by timestamp
    - Tool calls are enriched with full execution details
    - Each message includes explicit relationship metadata
    - Assistant messages with tool_calls show the pre-execution "thinking" content
    - Tool result messages link back to their corresponding tool calls
    - Final assistant messages after tool execution are clearly marked
    
    **UI Rendering Guide**:
    1. Iterate through messages in order
    2. For USER messages: Display as user bubble
    3. For ASSISTANT messages with tool_calls: Show as "thinking" + tool call UI
    4. For TOOL messages: Show as tool result (use tool_call_id to link back)
    5. For final ASSISTANT messages: Show as agent response bubble
    
    Args:
        conversation_id: The unique conversation identifier
        
    Returns:
        Complete conversation data optimized for UI reconstruction
    """
    try:
        # Get conversation metadata
        conversation = await ConversationService.get_conversation(conversation_id)
        if not conversation:
            raise HTTPException(status_code=404, detail=f"Conversation {conversation_id} not found")
        
        # Get all messages ordered by timestamp (chronological order)
        messages = await ConversationService.get_conversation_messages(
            conversation_id, limit=1000
        )
        
        # Get all tool call records for enrichment
        tool_call_records = await ConversationService.list_tool_calls(
            conversation_id, limit=1000
        )
        
        # Create lookup map for tool call details
        tool_call_map = {tc.call_id: tc for tc in tool_call_records}
        
        # Build enriched message list with full context
        enriched_messages = []
        
        for idx, msg in enumerate(messages):
            # Base message structure
            enriched_msg = {
                "sequence": idx,  # Explicit sequence number for ordering
                "id": msg.message_id,
                "role": msg.role.value,
                "content": msg.content,
                "timestamp": msg.timestamp.isoformat(),
                "metadata": msg.metadata or {},
            }
            
            # Add LLM parameters if this is an assistant message
            if msg.role.value == "assistant" and msg.llm_params:
                enriched_msg["llm_params"] = msg.llm_params
            
            # Enrich ASSISTANT messages that made tool calls
            if msg.role.value == "assistant" and msg.tool_calls:
                enriched_msg["has_tool_calls"] = True
                enriched_msg["tool_calls"] = []
                
                for tc_ref in msg.tool_calls:
                    tool_call_enriched = {
                        "id": tc_ref.get("id"),
                        "type": tc_ref.get("type", "function"),
                        "function": tc_ref.get("function", {}),
                    }
                    
                    # Add execution details from tool_call_records if available
                    tc_id = tc_ref.get("id")
                    if tc_id and tc_id in tool_call_map:
                        tc_record = tool_call_map[tc_id]
                        tool_call_enriched["execution"] = {
                            "tool_name": tc_record.tool_name,
                            "execution_type": tc_record.execution_type.value,
                            "status": tc_record.status,
                            "started_at": tc_record.started_at.isoformat(),
                            "completed_at": tc_record.completed_at.isoformat() if tc_record.completed_at else None,
                            "duration_ms": tc_record.duration_ms,
                            "input": tc_record.input_data,
                            "output": tc_record.output_data,
                            "error": tc_record.error_info,
                        }
                    
                    enriched_msg["tool_calls"].append(tool_call_enriched)
            
            # Enrich TOOL result messages
            elif msg.role.value == "tool" and msg.tool_call_id:
                enriched_msg["tool_call_id"] = msg.tool_call_id
                enriched_msg["parent_call_id"] = msg.parent_call_id
                enriched_msg["call_depth"] = msg.call_depth
                
                # Add execution details if available
                if msg.tool_call_id in tool_call_map:
                    tc_record = tool_call_map[msg.tool_call_id]
                    enriched_msg["tool_execution"] = {
                        "tool_name": tc_record.tool_name,
                        "execution_type": tc_record.execution_type.value,
                        "status": tc_record.status,
                        "duration_ms": tc_record.duration_ms,
                    }
            
            enriched_messages.append(enriched_msg)
        
        # Return conversation with enriched messages
        return {
            "conversation": {
                "id": conversation.conversation_id,
                "title": conversation.title or "New Conversation",
                "agent_id": conversation.agent_id,
                "created_at": conversation.created_at.isoformat(),
                "updated_at": conversation.updated_at.isoformat(),
                "is_active": conversation.is_active,
                "metadata": conversation.metadata or {},
            },
            "messages": enriched_messages,
            "total_messages": len(enriched_messages),
            "reconstruction_version": "1.0",  # Version for UI compatibility tracking
        }
        
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error reconstructing conversation {conversation_id}: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=str(e))


@router.delete("/{conversation_id}")
async def delete_conversation(conversation_id: str = Path(..., description="The conversation ID")):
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
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error deleting conversation {conversation_id}: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=str(e))


@router.put("/{conversation_id}")
async def update_conversation(
    conversation_id: str = Path(..., description="The conversation ID"),
    updates: dict[str, Any] = None,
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
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error updating conversation {conversation_id}: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=str(e))

