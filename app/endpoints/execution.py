"""
Agent Execution Endpoints.

This module contains endpoints for executing agents, tools, and sub-agents
"""

import asyncio
import inspect
import json
from datetime import datetime
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Path, Query
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
from pydantic import BaseModel

from app.endpoints.shared import (
    BaseAgentRequest,
    SubAgentCallRequest,
    ToolCallRequest,
    collect_events_to_json,
    get_agent_by_id,
    logger,
)

# Import execution utilities directly (only used by this module)
from framework.utils.kwargs_utils import (
    build_capability_overrides,
    build_execution_kwargs,
    extract_client_ids,
)
from framework.attachments import get_attachment_content
import litellm
from config.settings import DEFAULT_AGENT_LLM_MODEL
from framework.models.enums import FileType
from framework.middleware.auth0_middleware import Auth0User, get_current_user
from framework.services.conversation_service import ConversationService
from framework.services.conversation_title_service import ConversationTitleService
from framework.utils.sse import create_sse_response
from framework.vision import (
    create_vision_message,
    get_default_vision_model,
    supports_vision_model,
)
from framework.llm.tool_context import set_full_context
from framework.llm.model_registry import get_model_context_window

# Create router with authentication required for all routes
router = APIRouter(
    prefix="/agent",
    tags=["agent-execution"],
    dependencies=[Depends(get_current_user)]
)
security = HTTPBearer()

# Initialize title service - will get LLM service from registry when needed
title_service = ConversationTitleService()

# Constants
IMAGE_FILE_TYPES = {
    FileType.JPG.value,
    FileType.JPEG.value,
    FileType.PNG.value,
    FileType.WEBP.value,
}

# =============================================================================
# RESPONSE MODELS
# =============================================================================


class ConversationSummary(BaseModel):
    """Summary of a conversation for list responses."""

    conversation_id: str
    title: str | None
    agent_id: str | None
    created_at: str
    updated_at: str
    is_active: bool


class ConversationListResponse(BaseModel):
    """Response for listing conversations."""

    conversations: list[ConversationSummary]
    total: int
    limit: int
    offset: int


class MessageSummary(BaseModel):
    """Summary of a message in a conversation."""

    message_id: str
    conversation_id: str
    role: str
    content: str
    tool_calls: list[dict[str, Any]] | None
    timestamp: str


class FullConversationResponse(BaseModel):
    """Response for getting a full conversation with messages."""

    conversation: ConversationSummary
    messages: list[MessageSummary]


async def _generate_title_background(conversation_id: str, user_message: str):
    """Background task to generate conversation title from first user message."""
    title = await title_service.generate_title(user_message, conversation_id, max_length=60)
    if not title:
        logger.warning(f"Title generation failed for {conversation_id}")


# =============================================================================
# AGENT EXECUTION
# =============================================================================


@router.post("/{agent_id}/chat")
async def chat_with_agent(
    request: BaseAgentRequest, 
    agent_id: str = Path(..., description="The agent ID"),
    current_user: Auth0User = Depends(get_current_user),
    credentials: HTTPAuthorizationCredentials = Depends(security)
):
    """
    Execute an agent with the given message (tenant-scoped with bearer token).
    
    Requires authentication. Bearer token is propagated to tools that need user context.
    """
    try:
        set_full_context(
            bearer_token=credentials.credentials,
            tenant_id=current_user.tenant_id,
            user_id=current_user.user_id
        )

        # Apply user's default model from DB settings
        if not request.model_override:
            from framework.services.settings_service import get_settings_service
            settings_service = await get_settings_service()
            user_settings = await settings_service.get_settings(
                user_id=current_user.user_id,
                tenant_id=current_user.tenant_id
            )
            if selected_model := user_settings.get("model", {}).get("selectedModel"):
                request.model_override = selected_model

        agent = await get_agent_by_id(agent_id)
        conversation_id, message_id = extract_client_ids(request)
        
        # Ensure conversation exists
        existing_conv = await ConversationService.get_conversation(conversation_id)
        if not existing_conv:
            is_new_conversation = True
            agent_config = None
            if hasattr(agent, 'config') and hasattr(agent.config, 'model_dump'):
                agent_config = agent.config.model_dump(exclude_none=True)
            
            await ConversationService.create_conversation(
                tenant_id=current_user.tenant_id,
                user_id=current_user.user_id,
                conversation_id=conversation_id,
                title="New Conversation",
                agent_id=agent_id,
                agent_config=agent_config,
                metadata={"auto_created": True, "first_message_at": datetime.utcnow().isoformat()}
            )
        else:
            is_new_conversation = False
            from framework.services.access_control_service import require_conversation_access
            await require_conversation_access(conversation_id, current_user.tenant_id, current_user.user_id)

        # Conversation history used for execution context
        conversation_history = request.conversation_history or []
        enhanced_message = request.message
        vision_message_parts = None

        # Process attachments
        file_contents = []
        if request.attachment_ids:
            for file_id in request.attachment_ids:
                if content := await get_attachment_content(file_id):
                    file_contents.append(content)
            
            if not file_contents:
                raise HTTPException(status_code=400, detail="No valid attachments found")

        # Auto-select vision model if images present
        has_images = any(
            fc.get("metadata", {}).get("file_type") in IMAGE_FILE_TYPES
            for fc in file_contents
        )
        if has_images and not request.model_override:
            request.model_override = get_default_vision_model()

        # Format message with attachments
        if file_contents:
            using_vision = request.model_override and supports_vision_model(request.model_override)
            enhanced_content = create_vision_message(
                request.message, file_contents, using_vision, request.image_detail or "auto"
            )

            if isinstance(enhanced_content, list):
                vision_message_parts = enhanced_content
                # Inline text extraction
                text_parts = [p["text"] for p in enhanced_content if isinstance(p, dict) and p.get("type") == "text"]
                enhanced_message = "\n".join(text_parts)
                if has_images:
                    enhanced_message += "\n\n[Note: This message includes image attachments]"
            else:
                enhanced_message = enhanced_content

        # Knowledge base search
        kb_results = None
        if request.knowledge_base_ids:
            from config.settings import (
                DEFAULT_RETRIEVAL_SEARCH_TYPE,
                DEFAULT_RETRIEVAL_SIMILARITY_THRESHOLD,
                DEFAULT_RETRIEVAL_TOP_K,
            )
            from tools.internal.retrieval import search_knowledge_bases

            if inspect.iscoroutinefunction(search_knowledge_bases):
                search_result = await search_knowledge_bases(
                    query=request.message,
                    top_k=DEFAULT_RETRIEVAL_TOP_K,
                    search_type=DEFAULT_RETRIEVAL_SEARCH_TYPE,
                    similarity_threshold=DEFAULT_RETRIEVAL_SIMILARITY_THRESHOLD,
                    enable_query_rewrite=True,
                    kb_filter=request.knowledge_base_ids,
                    agent_name=getattr(agent, "name", None),
                )
            else:
                search_result = await asyncio.to_thread(
                    lambda: search_knowledge_bases(
                        query=request.message,
                        top_k=DEFAULT_RETRIEVAL_TOP_K,
                        search_type=DEFAULT_RETRIEVAL_SEARCH_TYPE,
                        similarity_threshold=DEFAULT_RETRIEVAL_SIMILARITY_THRESHOLD,
                        enable_query_rewrite=True,
                        kb_filter=request.knowledge_base_ids,
                        agent_name=getattr(agent, "name", None),
                    )
                )
            if search_result.get("results") and search_result["total_results"] > 0:
                kb_results = search_result

        # Format KB context if available
        if kb_results:
            from framework.prompts.formatters import format_documents, format_file_documents as format_file_documents_for_context
            
            # Format KB results
            kb_docs = []
            kb_sources = set()
            for r in kb_results["results"]:
                chunk = r.get("chunk", {})
                kb_name = r.get("kb_name", "Unknown")
                kb_sources.add(kb_name)
                kb_docs.append({
                    "content": chunk.get("content", ""),
                    "source": f"{kb_name}: {chunk.get('source_file', 'unknown')}",
                    "source_file": chunk.get("source_file"),
                    "chunk_index": chunk.get("chunk_index"),
                })
            
            formatted_kb = format_documents(kb_docs)
            kb_count = kb_results['total_results']
            sources_list = ', '.join(kb_sources)
            
            # Combined (files + KB) or KB-only
            if file_contents:
                formatted_files = format_file_documents_for_context(file_contents)
                enhanced_message = f"""<combined_context>
<knowledge_base_context>
**Background Knowledge** ({len(kb_sources)} sources, {kb_count} documents):
{formatted_kb}
</knowledge_base_context>

<uploaded_documents count="{len(file_contents)}">
**Uploaded Documents**:
{formatted_files}
</uploaded_documents>

<user_query>
{enhanced_message}
</user_query>

Background knowledge from {sources_list}. Uploaded documents are primary sources. Use retrieval tool for more KB content.
</combined_context>

Guidance: Cite sources using <cite file="<source_file>" chunk_index="<chunk_index>">[n]</cite>."""
            else:
                enhanced_message = f"""<knowledge_base_context>
**Knowledge** ({len(kb_sources)} sources, {kb_count} documents):
{formatted_kb}

Retrieved from {sources_list}. Prioritize these over general knowledge.
</knowledge_base_context>

Guidance: Cite sources using <cite file="<source_file>" chunk_index="<chunk_index>">[n]</cite>.

{enhanced_message}"""

        # Inject SFDC context if present
        if request.sfdc_context_ids:
            from framework.services.sfdc_context_service import get_sfdc_context
            sfdc_context = await get_sfdc_context(request.sfdc_context_ids)
            if sfdc_context:
                enhanced_message = f"""{sfdc_context}

{enhanced_message}"""

        # Final token validation for the complete enhanced message
        token_count_model = request.model_override or DEFAULT_AGENT_LLM_MODEL
        max_context_tokens = get_model_context_window(token_count_model) or 100_000
        total_tokens = litellm.token_counter(model=token_count_model, text=enhanced_message)
        if total_tokens > max_context_tokens:
            context_details = []
            if request.attachment_ids and file_contents:
                context_details.append(f"{len(file_contents)} file attachments")
            if kb_results:
                context_details.append(f"{kb_results['total_results']} knowledge base results")

            raise HTTPException(
                status_code=400,
                detail=f"Context too large: {total_tokens:,} tokens (max: {max_context_tokens:,}). "
                f"Consider reducing {' and '.join(context_details)}.",
            )

        # Build execution kwargs
        kwargs = build_execution_kwargs(
            request,
            include_ids=False,
            include_capabilities=False,
            additional_overrides=["max_turns", "max_reflection_attempts", "selected_tools"],
        )

        kwargs.pop("stream", None)
        kwargs.pop("verbose", None)
        kwargs.pop("conversation_history", None)

        capability_overrides = build_capability_overrides(request)
        kwargs.update(capability_overrides)
        
        # Add LLM parameter overrides
        for param in [
            "max_tokens",
            "top_p",
            "frequency_penalty",
            "presence_penalty",
            "reasoning_effort",
        ]:
            if value := getattr(request, f"{param}_override", None):
                kwargs[f"{param}_override"] = value
            # Also check direct field (without _override suffix) for reasoning params
            elif param == "reasoning_effort":
                if value := getattr(request, "reasoning_effort", None):
                    kwargs["reasoning_effort"] = value

        # Prepare input
        if vision_message_parts:
            # For vision messages, merge enhanced_message with image parts
            updated_vision_parts = []
            text_part_updated = False
            for part in vision_message_parts:
                if isinstance(part, dict) and part.get("type") == "text" and not text_part_updated:
                    updated_vision_parts.append({"type": "text", "text": enhanced_message})
                    text_part_updated = True
                else:
                    updated_vision_parts.append(part)

            if not text_part_updated:
                updated_vision_parts.insert(0, {"type": "text", "text": enhanced_message})

            conversation_history.append({"role": "user", "content": updated_vision_parts})
            agent_input = enhanced_message
        else:
            agent_input = enhanced_message

        event_generator = agent.run(
            input=agent_input,
            stream=request.stream,
            verbose=request.verbose,
            call_id=request.call_id,
            conversation_id=conversation_id,
            message_id=message_id,
            conversation_history=conversation_history,
            **kwargs,
        )

        # Return response
        if request.stream:
            if is_new_conversation:
                asyncio.create_task(_generate_title_background(conversation_id, request.message))
            return create_sse_response(event_generator)
        else:
            events = await collect_events_to_json(event_generator)
            if is_new_conversation:
                await _generate_title_background(conversation_id, request.message)
            return {"events": events}

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error chatting with agent: {e}")
        raise HTTPException(status_code=500, detail=str(e))


# =============================================================================
# TOOL EXECUTION
# =============================================================================


@router.post("/{agent_id}/tools/{tool_id}/run", name="run_tool")
@router.post("/{agent_id}/call_tool/{tool_id}", name="call_tool")
async def run_tool_directly(
    request: ToolCallRequest,
    agent_id: str = Path(..., description="The agent ID"),
    tool_id: str = Path(..., description="The tool ID"),
    current_user: Auth0User = Depends(get_current_user),
    credentials: HTTPAuthorizationCredentials = Depends(security)
):
    """Run a tool directly with the given arguments (tenant-scoped with bearer token)."""
    try:
        set_full_context(
            bearer_token=credentials.credentials,
            tenant_id=current_user.tenant_id,
            user_id=current_user.user_id
        )
        
        agent = await get_agent_by_id(agent_id)
        tool = agent.tool_manager.get_tool_by_identifier(tool_id)

        if not tool:
            raise HTTPException(status_code=404, detail=f"Tool '{tool_id}' not found")

        conversation_id, message_id = extract_client_ids(request)

        event_generator = tool.run(
            input=json.dumps(request.arguments),
            conversation_id=conversation_id,
            message_id=message_id,
            stream=request.stream,
        )

        if request.stream:
            return create_sse_response(event_generator)
        
        events = await collect_events_to_json(event_generator)
        return {"events": events}

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error running tool: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/{agent_id}/subagents/{subagent_id}/run", name="run_sub_agent")
@router.post("/{agent_id}/call_subagent/{subagent_id}", name="call_sub_agent")
async def run_sub_agent_directly(
    request: SubAgentCallRequest,
    agent_id: str = Path(..., description="The agent ID"),
    subagent_id: str = Path(..., description="The sub-agent ID"),
    current_user: Auth0User = Depends(get_current_user),
    credentials: HTTPAuthorizationCredentials = Depends(security)
):
    """Run a sub-agent directly with the given message (tenant-scoped with bearer token)."""
    try:
        bearer_token = credentials.credentials
        set_full_context(
            bearer_token=bearer_token,
            tenant_id=current_user.tenant_id,
            user_id=current_user.user_id
        )
        
        agent = await get_agent_by_id(agent_id)
        sub_agent = await agent.get_sub_agent(subagent_id)

        if not sub_agent:
            raise HTTPException(status_code=404, detail=f"Sub-agent '{subagent_id}' not found")

        conversation_id, message_id = extract_client_ids(request)

        kwargs = build_execution_kwargs(
            request,
            include_ids=False,
            include_capabilities=False,
            additional_overrides=["max_turns", "max_reflection_attempts"],
        )

        kwargs.pop("stream", None)
        kwargs.pop("verbose", None)
        kwargs.pop("conversation_history", None)

        if request.additional_context:
            kwargs["additional_context"] = request.additional_context
        if getattr(request, "reset_conversation_history", None) is not None:
            kwargs["reset_conversation_history"] = request.reset_conversation_history

        event_generator = sub_agent.run(
            input=request.message,
            stream=request.stream,
            verbose=request.verbose,
            conversation_id=conversation_id,
            message_id=message_id,
            conversation_history=request.conversation_history or [],
            **kwargs,
        )

        # Return streaming or collected response based on user preference
        if request.stream:
            return create_sse_response(event_generator)
        else:
            _collected = collect_events_to_json(event_generator)
            events = await _collected if hasattr(_collected, "__await__") else _collected
            return {"events": events}
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error running sub-agent: {e}")
        raise HTTPException(status_code=500, detail=str(e))


# =============================================================================
# CONVERSATION TITLE ENDPOINTS
# =============================================================================


@router.get("/conversations/{conversation_id}/title")
async def get_conversation_title(conversation_id: str = Path(..., description="The conversation ID")):
    """Get the title for a specific conversation."""
    try:
        title = await title_service.get_title(conversation_id)
        if title is None:
            raise HTTPException(
                status_code=404,
                detail=f"Conversation title not found for {conversation_id}. Title may still be generating or generation failed.",
            )
        return {"conversation_id": conversation_id, "title": title}
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error getting conversation title for {conversation_id}: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/conversations/titles")
async def get_all_conversation_titles():
    """Get all conversation titles (database-backed)."""
    try:
        # Fetch from database instead of in-memory cache
        conversations = await ConversationService.list_conversations(limit=1000, offset=0)
        
        # Return as dict for backward compatibility
        titles = {conv.conversation_id: conv.title or "New Conversation" for conv in conversations}
        return {"titles": titles}
    except Exception as e:
        logger.error(f"Error getting conversation titles: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/conversations", response_model=ConversationListResponse)
async def list_conversations(
    limit: int = Query(50, ge=1, le=100, description="Number of conversations to return"),
    offset: int = Query(0, ge=0, description="Number of conversations to skip"),
    agent_id: str | None = Query(None, description="Filter by agent ID"),
):
    """List conversations with pagination for sidebar display."""
    try:
        conversations = await ConversationService.list_conversations(
            limit=limit, offset=offset, agent_id=agent_id
        )
        
        # Convert to response format
        conversation_summaries = [
            ConversationSummary(
                conversation_id=conv.conversation_id,
                title=conv.title or "New Conversation",
                agent_id=conv.agent_id,
                created_at=conv.created_at.isoformat(),
                updated_at=conv.updated_at.isoformat(),
                is_active=conv.is_active,
            )
            for conv in conversations
        ]
        
        return ConversationListResponse(
            conversations=conversation_summaries,
            total=len(conversation_summaries),
            limit=limit,
            offset=offset,
        )
    except Exception as e:
        logger.error(f"Error listing conversations: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/conversations/{conversation_id}", response_model=FullConversationResponse)
async def get_full_conversation(conversation_id: str = Path(..., description="The conversation ID")):
    """Get a full conversation with all messages."""
    try:
        # Get conversation metadata
        conversation = await ConversationService.get_conversation(conversation_id)
        if not conversation:
            raise HTTPException(
                status_code=404,
                detail=f"Conversation not found: {conversation_id}",
            )
        
        # Get all messages for the conversation
        messages = await ConversationService.get_conversation_messages(conversation_id, limit=1000)
        
        # Convert to response format
        conversation_summary = ConversationSummary(
            conversation_id=conversation.conversation_id,
            title=conversation.title or "New Conversation",
            agent_id=conversation.agent_id,
            created_at=conversation.created_at.isoformat(),
            updated_at=conversation.updated_at.isoformat(),
            is_active=conversation.is_active,
        )
        
        message_summaries = [
            MessageSummary(
                message_id=msg.message_id,
                conversation_id=msg.conversation_id,
                role=msg.role,
                content=msg.content,
                tool_calls=msg.tool_calls,
                timestamp=msg.timestamp.isoformat(),
            )
            for msg in messages
        ]
        
        return FullConversationResponse(
            conversation=conversation_summary,
            messages=message_summaries,
        )
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error getting conversation {conversation_id}: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@router.put("/conversations/{conversation_id}/title")
async def update_conversation_title(
    conversation_id: str = Path(..., description="The conversation ID"),
    title_data: dict[str, str] = None,
):
    """Update the title for a specific conversation."""
    try:
        if not title_data or "title" not in title_data:
            raise HTTPException(status_code=400, detail="Title is required")

        new_title = title_data["title"].strip()
        if not new_title:
            raise HTTPException(status_code=400, detail="Title cannot be empty")

        # Persist to database
        await ConversationService.update_conversation(conversation_id, title=new_title)
        
        # Update in-memory cache for backward compatibility
        await title_service.set_title(conversation_id, new_title)
        
        return {"conversation_id": conversation_id, "title": new_title}
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error updating conversation title: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/conversations/{conversation_id}/title/generate")
async def generate_conversation_title(
    conversation_id: str = Path(..., description="The conversation ID"),
    body: dict[str, Any] = None,
):
    """Generate (or regenerate) a title for a conversation using a provided seed message.

    Body:
      - seed_message: str (required) The message content to base the title on
      - force: bool (optional) Regenerate even if a title already exists
    """
    try:
        seed_message = None
        force = False
        if body:
            seed_message = body.get("seed_message")
            force = bool(body.get("force", False))

        if not seed_message or not str(seed_message).strip():
            raise HTTPException(status_code=400, detail="'seed_message' is required")

        if not force:
            existing = await title_service.get_title(conversation_id)
            if existing is not None:
                return {"conversation_id": conversation_id, "title": existing}

        title = await title_service.generate_title(str(seed_message), conversation_id)
        if not title:
            raise HTTPException(status_code=500, detail="Title generation failed")
        
        logger.info(f"Generated title for {conversation_id}: '{title}'")
        return {"conversation_id": conversation_id, "title": title}
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error generating conversation title for {conversation_id}: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/{agent_id}/conversations/{conversation_id}/compress")
async def compress_conversation_history(
    agent_id: str = Path(..., description="The agent ID"),
    conversation_id: str = Path(..., description="The conversation ID"),
):
    """
    Compress (summarize) conversation history on-demand.
    
    This endpoint:
    1. Loads full conversation from database
    2. Applies memory management (system + summary + recent N messages)
    3. Streams the compression process as SSE events
    4. Shows user what the agent will see going forward
    
    The summary is generated but NOT saved to database - it only affects
    future LLM calls. The UI still shows full conversation history.
    """
    from framework.models.executable import Event, EventType, EventMetadata
    from framework.utils.sse import create_sse_response
    from framework.agents.conversation_memory import ConversationMemoryManager, MemoryConfig
    
    async def compress_stream():
        try:
            # Get agent
            agent = await get_agent_by_id(agent_id)
            
            # Emit start event
            call_id = f"compress_{conversation_id}"
            yield Event(
                type=EventType.START,
                call_id=call_id,
                content={"name": "Compress Conversation", "role": "tool", "input": {"conversation_id": conversation_id}},
                metadata=EventMetadata(
                    icon="sparkles",
                    display_name="Summarizing conversation",
                    description="Compressing older messages while preserving recent context"
                )
            )
            
            # Load full conversation from database
            messages = await ConversationService.get_conversation_messages(conversation_id, limit=1000)
            
            yield Event.delta(
                call_id=call_id,
                content=f"Loaded {len(messages)} messages from database..."
            )
            
            # Convert to dict format
            message_dicts = [
                {
                    "role": msg.role.value,
                    "content": msg.content,
                    "tool_calls": msg.tool_calls,
                    "tool_call_id": msg.tool_call_id,
                }
                for msg in messages
            ]
            
            # Apply memory management
            memory_manager = ConversationMemoryManager(
                MemoryConfig(
                    max_total_messages=50,
                    target_messages=10,
                    preserve_recent_turns=5,
                    enable_summarization=True,
                    summary_max_tokens=10_000,
                ),
                llm_service=agent.llm_service
            )
            
            yield Event.delta(
                call_id=call_id,
                content="Applying memory management..."
            )
            
            pruned = await memory_manager.manage_conversation_history(message_dicts)
            
            # Check if summary was created
            has_summary = any("[Summary" in m.get("content", "") for m in pruned)
            summary_msg = None
            if has_summary:
                summary_msg = next((m for m in pruned if "[Summary" in m.get("content", "")), None)
            
            # Emit success with details
            result = {
                "conversation_id": conversation_id,
                "original_message_count": len(message_dicts),
                "compressed_message_count": len(pruned),
                "summary_created": has_summary,
                "summary_text": summary_msg.get("content") if summary_msg else None,
                "messages_dropped": len(message_dicts) - len(pruned),
            }
            
            yield Event.delta(
                call_id=call_id,
                content=result
            )
            
            # Emit end event
            yield Event.end(
                call_id=call_id,
                result=result
            )
            
        except Exception as e:
            logger.error(f"Error compressing conversation {conversation_id}: {e}", exc_info=True)
            yield Event.error(
                call_id=call_id or "compress_error",
                error_message=str(e),
                error_type=type(e).__name__
            )
    
    return create_sse_response(compress_stream())
