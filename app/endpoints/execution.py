"""
Agent Execution Endpoints.

This module contains endpoints for executing agents, tools, and sub-agents
"""

import asyncio
import json
import uuid
from datetime import datetime, timezone
from typing import Any, Callable, cast

import litellm
from fastapi import APIRouter, Depends, HTTPException, Path, Query
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
from pydantic import BaseModel
from sqlalchemy.exc import IntegrityError as SQLAlchemyIntegrityError

from app.endpoints.shared import (
    BaseAgentRequest,
    SubAgentCallRequest,
    ToolCallRequest,
    collect_events_to_json,
    get_agent_by_id,
    logger,
)

# Third-party / framework imports
from config.settings import (
    DEFAULT_AGENT_LLM_MODEL,
    DEFAULT_RETRIEVAL_SEARCH_TYPE,
    DEFAULT_RETRIEVAL_SIMILARITY_THRESHOLD,
    DEFAULT_RETRIEVAL_TOP_K,
)

# Import execution utilities directly
from framework.utils.kwargs_utils import (
    build_capability_overrides,
    build_call_id,
    build_execution_kwargs,
    extract_client_ids,
)
from framework.models.executable import Event, EventMetadata, EventType, ExecutionContext
from framework.models.enums import FileType
from framework.middleware.auth0_middleware import Auth0User, get_current_user
from framework.prompts.context_aggregation import add_prompt_context
from framework.services.access_control_service import require_conversation_access
from framework.services.conversation_service import ConversationService
from framework.services.conversation_title_service import ConversationTitleService
from framework.services.sfdc_context_service import (
    build_salesforce_defaults_block,
    build_sfdc_user_context_block,
    get_sfdc_entity_contexts,
)
from framework.services.salesforce_integration_service import get_salesforce_instance_url
from framework.services.settings_service import get_settings_service
from framework.utils.sse import create_sse_response
from framework.vision import get_default_vision_model
from framework.context.tool_context import set_full_context
from framework.llm.model_registry import get_model_context_window
from framework.agents.conversation_memory import (
    ConversationMemoryManager,
    MemoryConfig,
)
from framework.utils.salesforce_links import build_salesforce_record_url
from framework.knowledge.multi_kb_search import search_knowledge_bases_by_ids
from app.execution.attachments import (
    format_message_with_attachments,
    gather_attachment_contents,
)

# Create router with authentication required for all routes
router = APIRouter(
    prefix="/agent",
    tags=["agent-execution"],
)
security = HTTPBearer(auto_error=False)

# Initialize title service - will get LLM service from registry when needed
title_service = ConversationTitleService()

# Constants
IMAGE_FILE_TYPES = {
    FileType.JPG.value,
    FileType.JPEG.value,
    FileType.PNG.value,
    FileType.WEBP.value,
}


def _update_vision_message_text(vision_parts: list[dict[str, Any]], text: str) -> list[dict[str, Any]]:
    """Update or insert the text part in a vision message parts list.
    
    Args:
        vision_parts: List of vision message parts (text, image_url, etc.)
        text: The text content to set
        
    Returns:
        Updated list with the text part replaced or inserted at the beginning
    """
    updated_parts: list[dict[str, Any]] = []
    text_part_updated = False
    for part in vision_parts:
        if isinstance(part, dict) and part.get("type") == "text" and not text_part_updated:
            updated_parts.append({"type": "text", "text": text})
            text_part_updated = True
        else:
            updated_parts.append(part)
    if not text_part_updated:
        updated_parts.insert(0, {"type": "text", "text": text})
    return updated_parts


async def _ensure_conversation_exists(
    *,
    conversation_id: str,
    current_user: Auth0User,
    agent_id: str,
    title: str = "New Conversation",
    agent_config: dict[str, Any] | None = None,
    metadata: dict[str, Any] | None = None,
) -> bool:
    """Ensure a conversation exists and is accessible.

    Returns:
        True when this request created the conversation, False when it already existed.
    """
    existing_conv = await ConversationService.get_conversation(conversation_id)
    if existing_conv:
        await require_conversation_access(conversation_id, current_user.auth0_user_id)
        return False

    try:
        await ConversationService.create_conversation(
            user_id=current_user.auth0_user_id,
            conversation_id=conversation_id,
            title=title,
            agent_id=agent_id,
            agent_config=agent_config,
            metadata=metadata,
        )
        return True
    except SQLAlchemyIntegrityError:
        # Concurrent requests can race on first-write for the same conversation_id.
        existing_after_race = await ConversationService.get_conversation(conversation_id)
        if not existing_after_race:
            raise
        await require_conversation_access(conversation_id, current_user.auth0_user_id)
        return False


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
    credentials: HTTPAuthorizationCredentials | None = Depends(security)
):
    """
    Execute an agent with the given message (tenant-scoped with bearer token).
    
    Requires authentication. Bearer token is propagated to tools that need user context.
    """
    # Streaming and non-streaming paths share most prep logic
    try:
        set_full_context(
            bearer_token=(credentials.credentials if credentials else None),
            tenant_id=current_user.tenant_name,
            user_id=current_user.auth0_user_id
        )

        # Load merged user settings once (used for model default + personalization)
        settings_service = await get_settings_service()
        user_settings = await settings_service.get_settings(
            user_id=current_user.auth0_user_id,
        )

        # Apply user's default model from DB settings (only if not overridden)
        if not request.model_override:
            if selected_model := user_settings.get("model", {}).get("selectedModel"):
                request.model_override = selected_model

        agent = await get_agent_by_id(agent_id)
        conversation_id, message_id = extract_client_ids(request)
        
        # Ensure conversation exists (race-safe under concurrent first writes).
        agent_config = None
        if hasattr(agent, "config") and hasattr(agent.config, "model_dump"):
            # Use mode='json' to ensure datetime objects are serialized as strings
            agent_config = agent.config.model_dump(mode="json", exclude_none=True)

        is_new_conversation = await _ensure_conversation_exists(
            conversation_id=conversation_id,
            current_user=current_user,
            agent_id=agent_id,
            agent_config=agent_config,
            metadata={
                "auto_created": True,
                "first_message_at": datetime.now(timezone.utc).isoformat(),
            },
        )

        # Conversation history used for execution context
        conversation_history = request.conversation_history or []
        llm_input = request.message
        vision_message_parts = None

        # Process attachments
        try:
            file_contents = await gather_attachment_contents(request.attachment_ids)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if request.attachment_ids and not file_contents:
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
            llm_input, vision_message_parts = format_message_with_attachments(
                message=request.message,
                file_contents=file_contents,
                model_override=request.model_override,
                image_detail=request.image_detail,
                has_images=has_images,
            )

        # Parallelize independent context fetching (SFDC + KB search)
        # Both can run concurrently since they don't depend on each other.
        sfdc_entities: list[dict[str, Any]] = []
        kb_results = None
        
        async def _fetch_sfdc():
            if request.sfdc_context_ids:
                return await get_sfdc_entity_contexts(request.sfdc_context_ids)
            return []
        
        async def _search_kb():
            if request.knowledge_base_ids:
                search_result = await search_knowledge_bases_by_ids(
                    query=request.message,
                    kb_ids=request.knowledge_base_ids,
                    limit=DEFAULT_RETRIEVAL_TOP_K,
                    search_type=DEFAULT_RETRIEVAL_SEARCH_TYPE,
                    similarity_threshold=DEFAULT_RETRIEVAL_SIMILARITY_THRESHOLD,
                    enable_query_rewrite=True,
                )
                if search_result.get("results") and search_result["total_results"] > 0:
                    return search_result
            return None
        
        # Run in parallel if either needed
        if request.sfdc_context_ids or request.knowledge_base_ids:
            sfdc_entities, kb_results = await asyncio.gather(_fetch_sfdc(), _search_kb())

        # Context aggregation (entities + KB + attachments) into final LLM input
        enrichment_data: dict[str, Any] | None = None
        if kb_results or file_contents or sfdc_entities:
            packed = add_prompt_context(
                message=llm_input,
                kb_results=kb_results,
                file_contents=file_contents,
                entities=sfdc_entities,
            )
            llm_input = packed.llm_input
            enrichment_data = packed.enrichment_data

        # Ensure token validation uses the same vision payload we will send to the LLM.
        if vision_message_parts:
            vision_message_parts = _update_vision_message_text(vision_message_parts, llm_input)

        # Final token validation for the complete LLM input
        token_count_model = request.model_override or DEFAULT_AGENT_LLM_MODEL
        max_context_tokens = get_model_context_window(token_count_model) or 100_000

        if vision_message_parts:
            messages_for_count = [{"role": "user", "content": vision_message_parts}]
        else:
            messages_for_count = [{"role": "user", "content": llm_input}]
        token_counter_fn = cast(
            Callable[..., int] | None, getattr(litellm, "token_counter", None)
        )
        total_tokens: int | None = None
        if token_counter_fn is not None:
            try:
                total_tokens = token_counter_fn(
                    model=token_count_model, messages=messages_for_count
                )
            except Exception:
                total_tokens = None
        
        if total_tokens is not None and total_tokens > max_context_tokens:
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
            value = getattr(request, f"{param}_override", None)
            if value is not None:
                kwargs[f"{param}_override"] = value
            # Also check direct field (without _override suffix) for reasoning params
            elif param == "reasoning_effort":
                if value := getattr(request, "reasoning_effort", None):
                    kwargs["reasoning_effort"] = value

        # Prepare input
        if vision_message_parts:
            # For vision messages, merge llm_input with image parts
            updated_vision_parts = _update_vision_message_text(vision_message_parts, llm_input)
            conversation_history.append({"role": "user", "content": updated_vision_parts})
            agent_input = llm_input
        else:
            agent_input = llm_input

        # Build per-request context (Auth0 identity + SFDC org/user context) for system prompt injection.
        request_context: dict[str, Any] = {
            "user_name": current_user.name,
            "user_email": current_user.email,
            "user_timezone": getattr(request, "client_timezone", None),
        }
        personalization = user_settings.get("personalization", {})
        if isinstance(personalization, dict):
            request_context["personalization"] = {
                "baseStyleTone": personalization.get("baseStyleTone", "default"),
                "customInstructions": personalization.get("customInstructions", ""),
                "aboutUser": personalization.get("aboutUser", ""),
            }
        sfdc_block = await build_sfdc_user_context_block()
        if sfdc_block:
            request_context["salesforce_context"] = sfdc_block

        # Build per-message sources payload for UI citations/sidebar (compact; DB-backed).
        sf_instance_url = None
        if request.sfdc_context_ids:
            try:
                sf_instance_url = await get_salesforce_instance_url()
            except Exception:
                sf_instance_url = None

        sources: dict[str, Any] = {
            "knowledge": (
                {
                    "results": (kb_results or {}).get("results", []) if kb_results else [],
                    "search_metadata": (kb_results or {}).get("search_metadata", {}) if kb_results else {},
                    "knowledge_bases_searched": (
                        (kb_results or {}).get("search_metadata", {}).get("knowledge_bases_searched", [])
                        if kb_results
                        else []
                    ),
                }
                if kb_results
                else None
            ),
            "web": [],
            "emails": [],
            "meetings": [],
            "files": [
                {
                    "file_id": (fc.get("metadata", {}) or {}).get("file_id"),
                    "original_name": (fc.get("metadata", {}) or {}).get("original_name"),
                    "file_type": (fc.get("metadata", {}) or {}).get("file_type"),
                    "file_size": (fc.get("metadata", {}) or {}).get("file_size"),
                }
                for fc in (file_contents or [])
                if isinstance(fc, dict) and isinstance(fc.get("metadata", {}), dict)
            ],
            "salesforce": [
                {
                    "type": (record_type or "").strip().lower(),
                    "id": record_id,
                    "name": m.get("name"),
                    # Include both record_url (canonical) and url (backward-compat alias)
                    "record_url": (
                        build_salesforce_record_url(sf_instance_url, record_id)
                        if sf_instance_url and record_id and len(str(record_id).strip()) in (15, 18)
                        else None
                    ),
                    "url": (
                        build_salesforce_record_url(sf_instance_url, record_id)
                        if sf_instance_url and record_id and len(str(record_id).strip()) in (15, 18)
                        else None
                    ),
                }
                for m in (request.sfdc_context_ids or [])
                if isinstance(m, dict)
                and isinstance((record_type := m.get("type")), str)
                and record_type
                and isinstance((record_id := m.get("id")), str)
                and record_id
            ],
        }

        # Reserve a unique seq range for this request so concurrent writers
        # (other chat requests/background completions) cannot collide.
        initial_seq = await ConversationService.reserve_seq_block(conversation_id) if conversation_id else 0

        # Persist the raw user message (without any context tags) exactly once.
        # This preserves a clean conversation history for the UI while allowing the LLM
        # to receive `agent_input` (which may include <DOCUMENT>/<KB>/<ENTITY> tags).
        if conversation_id and message_id:
            try:
                user_seq = initial_seq
                await ConversationService.add_user_message_part(
                    conversation_id=conversation_id,
                    content=request.message,
                    seq=user_seq,
                    enrichment_data=enrichment_data,
                    part_id=message_id,
                )
                initial_seq += 1
                
                # Link attachments to this message (relational - single source of truth)
                if request.attachment_ids:
                    from framework.attachments import link_attachment_to_part
                    for file_id in request.attachment_ids:
                        try:
                            await link_attachment_to_part(file_id, message_id)
                        except Exception:
                            logger.error(
                                "Failed to link attachment to user message conversation_id=%s message_id=%s file_id=%s",
                                conversation_id,
                                message_id,
                                file_id,
                                exc_info=True,
                            )
            except Exception:
                logger.error(
                    "Failed to persist user message before execution conversation_id=%s message_id=%s",
                    conversation_id,
                    message_id,
                    exc_info=True,
                )

        runtime_call_id = build_call_id("agent")
        event_generator = agent.run(
            input=agent_input,
            stream=request.stream,
            verbose=request.verbose,
            call_id=runtime_call_id,
            conversation_id=conversation_id,
            # Pass the persisted user message part ID so downstream tools can
            # attribute artifact writes/updates to the originating request.
            message_id=message_id,
            conversation_history=conversation_history,
            request_context=request_context,
            initial_seq=initial_seq,  # Agent starts after user message seq
            sources=sources,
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
        logger.exception("Error chatting with agent")
        raise HTTPException(status_code=500, detail="Internal error") from e


# =============================================================================
# TOOL EXECUTION
# =============================================================================


@router.post("/{agent_id}/tools/{tool_id}/run", name="run_tool")
@router.post("/{agent_id}/call_tool/{tool_id}", name="call_tool")
async def run_tool_directly(
    request: ToolCallRequest,
    agent_id: str = Path(..., description="The agent ID"),
    tool_id: str = Path(..., description="The tool ID or name"),
    current_user: Auth0User = Depends(get_current_user),
    credentials: HTTPAuthorizationCredentials | None = Depends(security)
):
    """Run a tool directly with the given arguments (tenant-scoped with bearer token)."""
    try:
        set_full_context(
            bearer_token=(credentials.credentials if credentials else None),
            tenant_id=current_user.tenant_name,
            user_id=current_user.auth0_user_id
        )
        
        agent = await get_agent_by_id(agent_id)
        
        # Try to look up tool by ID (UUID) first, then by name
        tool = None
        is_uuid = False
        try:
            uuid.UUID(tool_id)
            is_uuid = True
            tool = agent.tool_manager.get_tool_by_id(tool_id)
        except (ValueError, TypeError):
            # Not a valid UUID - try looking up by name
            tool = agent.tool_manager.get_tool(tool_id)

        # If tool not found on main agent and looking up by name, search sub-agents
        if not tool and not is_uuid:
            sub_agent_ids = agent.list_sub_agent_ids()
            for sub_agent_id in sub_agent_ids:
                sub_agent = await agent.get_sub_agent(sub_agent_id)
                if sub_agent:
                    tool = sub_agent.tool_manager.get_tool(tool_id)
                    if tool:
                        logger.info(f"Found tool '{tool_id}' on sub-agent '{sub_agent.name}'")
                        break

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
        logger.exception("Error running tool")
        raise HTTPException(status_code=500, detail="Internal error") from e


@router.post("/{agent_id}/subagents/{subagent_id}/run", name="run_sub_agent")
@router.post("/{agent_id}/call_subagent/{subagent_id}", name="call_sub_agent")
async def run_sub_agent_directly(
    request: SubAgentCallRequest,
    agent_id: str = Path(..., description="The agent ID"),
    subagent_id: str = Path(..., description="The sub-agent ID"),
    current_user: Auth0User = Depends(get_current_user),
    credentials: HTTPAuthorizationCredentials | None = Depends(security)
):
    """Run a sub-agent directly with the given message (tenant-scoped with bearer token)."""
    try:
        bearer_token = credentials.credentials if credentials else None
        set_full_context(
            bearer_token=bearer_token,
            tenant_id=current_user.tenant_name,
            user_id=current_user.auth0_user_id
        )
        
        agent = await get_agent_by_id(agent_id)
        sub_agent = await agent.get_sub_agent(subagent_id)

        if not sub_agent:
            raise HTTPException(status_code=404, detail=f"Sub-agent '{subagent_id}' not found")

        conversation_id, message_id = extract_client_ids(request)

        # Ensure conversation exists (race-safe under concurrent first writes).
        await _ensure_conversation_exists(
            conversation_id=conversation_id,
            current_user=current_user,
            agent_id=agent_id,
            metadata={
                "auto_created": True,
                "first_message_at": datetime.now(timezone.utc).isoformat(),
                "direct_sub_agent": True,
                "sub_agent_id": subagent_id,
            },
        )

        kwargs = build_execution_kwargs(
            request,
            include_ids=False,
            include_capabilities=False,
            additional_overrides=["max_turns", "max_reflection_attempts"],
        )

        kwargs.pop("stream", None)
        kwargs.pop("verbose", None)
        kwargs.pop("conversation_history", None)

        if getattr(request, "reset_conversation_history", None) is not None:
            kwargs["reset_conversation_history"] = request.reset_conversation_history

        # Reserve a unique seq range for this request to avoid seq collisions.
        initial_seq = await ConversationService.reserve_seq_block(conversation_id) if conversation_id else 0

        # Persist the raw user message once so direct sub-agent runs have
        # deterministic turn history across repeated invocations.
        if conversation_id and message_id:
            try:
                await ConversationService.add_user_message_part(
                    conversation_id=conversation_id,
                    content=request.message,
                    seq=initial_seq,
                    part_id=message_id,
                )
                initial_seq += 1
            except Exception:
                logger.error(
                    "Failed to persist direct sub-agent user message conversation_id=%s message_id=%s",
                    conversation_id,
                    message_id,
                    exc_info=True,
                )

        # Per-request context for sub-agent system prompt (only enrich SalesforceAgent).
        # Include global personalization for all sub-agents; add Salesforce context as needed.
        settings_service = await get_settings_service()
        user_settings = await settings_service.get_settings(
            user_id=current_user.auth0_user_id,
        )
        request_context: dict[str, Any] = {
            "user_name": current_user.name,
            "user_email": current_user.email,
            "user_timezone": getattr(request, "client_timezone", None),
        }
        personalization = user_settings.get("personalization", {})
        if isinstance(personalization, dict):
            request_context["personalization"] = {
                "baseStyleTone": personalization.get("baseStyleTone", "default"),
                "customInstructions": personalization.get("customInstructions", ""),
                "aboutUser": personalization.get("aboutUser", ""),
            }

        if getattr(sub_agent, "name", None) == "SalesforceAgent":
            sfdc_block = await build_sfdc_user_context_block()
            if sfdc_block:
                request_context["salesforce_context"] = sfdc_block
            defaults_block = await build_salesforce_defaults_block()
            if defaults_block:
                request_context["salesforce_defaults"] = defaults_block

        event_generator = sub_agent.run(
            input=request.message,
            stream=request.stream,
            verbose=request.verbose,
            conversation_id=conversation_id,
            message_id=message_id,
            conversation_history=request.conversation_history or [],
            initial_seq=initial_seq,
            request_context=request_context,
            **kwargs,
        )

        # Return streaming or collected response based on user preference
        if request.stream:
            return create_sse_response(event_generator)
        else:
            events = await collect_events_to_json(event_generator)
            return {"events": events}
    except HTTPException:
        raise
    except Exception as e:
        logger.exception("Error running sub-agent")
        raise HTTPException(status_code=500, detail="Internal error") from e


# =============================================================================
# CONVERSATION TITLE ENDPOINTS
# =============================================================================


@router.get("/conversations/{conversation_id}/title")
async def get_conversation_title(
    conversation_id: str = Path(..., description="The conversation ID"),
    current_user: Auth0User = Depends(get_current_user),
):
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
        logger.exception("Error getting conversation title for %s", conversation_id)
        raise HTTPException(status_code=500, detail="Internal error") from e


@router.get("/conversations/titles")
async def get_all_conversation_titles(current_user: Auth0User = Depends(get_current_user)):
    """Get all conversation titles (database-backed)."""
    try:
        # Fetch from database
        conversations = await ConversationService.list_conversations(
            user_id=current_user.auth0_user_id,
            limit=1000,
            offset=0,
        )
        
        # Return as dict keyed by conversation_id
        titles = {conv.conversation_id: conv.title or "New Conversation" for conv in conversations}
        return {"titles": titles}
    except HTTPException:
        raise
    except Exception as e:
        logger.exception("Error getting conversation titles")
        raise HTTPException(status_code=500, detail="Internal error") from e


@router.get("/conversations", response_model=ConversationListResponse)
async def list_conversations(
    limit: int = Query(50, ge=1, le=100, description="Number of conversations to return"),
    offset: int = Query(0, ge=0, description="Number of conversations to skip"),
    agent_id: str | None = Query(None, description="Filter by agent ID"),
    current_user: Auth0User = Depends(get_current_user),
):
    """List conversations with pagination for sidebar display."""
    try:
        conversations = await ConversationService.list_conversations(
            user_id=current_user.auth0_user_id,
            limit=limit,
            offset=offset,
            agent_id=agent_id,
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
    except HTTPException:
        raise
    except Exception as e:
        logger.exception("Error listing conversations")
        raise HTTPException(status_code=500, detail="Internal error") from e


@router.get("/conversations/{conversation_id}", response_model=FullConversationResponse)
async def get_full_conversation(
    conversation_id: str = Path(..., description="The conversation ID"),
    current_user: Auth0User = Depends(get_current_user),
):
    """Get a full conversation with all messages."""
    try:
        # Get conversation metadata
        conversation = await ConversationService.get_conversation(conversation_id)
        if not conversation:
            raise HTTPException(
                status_code=404,
                detail=f"Conversation not found: {conversation_id}",
            )
        
        parts = await ConversationService.get_conversation_parts(conversation_id)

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
                message_id=p.part_id,
                conversation_id=p.conversation_id,
                role="assistant" if p.part_type == "agent" else p.part_type,
                content=p.content or "",
                tool_calls=None,
                timestamp=p.started_at.isoformat() if p.started_at else "",
            )
            for p in parts
            if p.part_type in ("user", "agent")
        ]

        return FullConversationResponse(
            conversation=conversation_summary,
            messages=message_summaries,
        )
    except HTTPException:
        raise
    except Exception as e:
        logger.exception("Error getting conversation %s", conversation_id)
        raise HTTPException(status_code=500, detail="Internal error") from e


@router.put("/conversations/{conversation_id}/title")
async def update_conversation_title(
    conversation_id: str = Path(..., description="The conversation ID"),
    title_data: dict[str, str] | None = None,
    current_user: Auth0User = Depends(get_current_user),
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
        
        # Update in-memory cache
        await title_service.set_title(conversation_id, new_title)
        
        return {"conversation_id": conversation_id, "title": new_title}
    except HTTPException:
        raise
    except Exception as e:
        logger.exception("Error updating conversation title")
        raise HTTPException(status_code=500, detail="Internal error") from e


@router.post("/conversations/{conversation_id}/title/generate")
async def generate_conversation_title(
    conversation_id: str = Path(..., description="The conversation ID"),
    body: dict[str, Any] | None = None,
    current_user: Auth0User = Depends(get_current_user),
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
        logger.exception("Error generating conversation title for %s", conversation_id)
        raise HTTPException(status_code=500, detail="Internal error") from e


@router.post("/{agent_id}/conversations/{conversation_id}/compress")
async def compress_conversation_history(
    agent_id: str = Path(..., description="The agent ID"),
    conversation_id: str = Path(..., description="The conversation ID"),
    current_user: Auth0User = Depends(get_current_user),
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
    async def compress_stream():
        call_id = f"compress_{conversation_id}"
        ctx = ExecutionContext(call_id=call_id)
        try:
            # Get agent
            agent = await get_agent_by_id(agent_id)
            
            # Emit start event
            yield Event.start(
                call_id=call_id,
                name="Compress Conversation",
                role="tool",
                input={"conversation_id": conversation_id},
                metadata=EventMetadata(
                    icon="sparkles",
                    display_name="Summarizing conversation",
                    description="Compressing older messages while preserving recent context",
                ),
                seq=ctx.next_seq(),
            )
            
            # Load conversation history from conversation_parts
            from framework.agents.agent import Agent
            message_dicts = await Agent._rebuild_llm_history_from_parts(conversation_id, parent_call_id=None)
            # Normalize role enums to strings for memory manager
            for md in message_dicts:
                if hasattr(md.get("role"), "value"):
                    md["role"] = md["role"].value

            yield Event.delta(
                call_id=call_id,
                content=f"Loaded {len(message_dicts)} messages from database...",
                seq=ctx.next_seq(),
            )
            
            # Apply memory management
            memory_manager = ConversationMemoryManager(
                MemoryConfig.from_agent(agent),
                llm_service=agent.llm_service,
            )
            
            yield Event.delta(
                call_id=call_id,
                content="Applying memory management...",
                seq=ctx.next_seq(),
            )
            
            pruned = await memory_manager.manage_conversation_history(message_dicts)
            
            # Check if summary was created
            has_summary = any("<conversation_summary>" in m.get("content", "") for m in pruned)
            summary_msg = None
            if has_summary:
                summary_msg = next(
                    (m for m in pruned if "<conversation_summary>" in m.get("content", "")),
                    None,
                )
            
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
                content=result,
                seq=ctx.next_seq(),
            )
            
            # Emit end event
            yield Event.end(
                call_id=call_id,
                result=result,
                seq=ctx.next_seq(),
            )
            
        except Exception as e:
            logger.error(f"Error compressing conversation {conversation_id}: {e}", exc_info=True)
            yield Event.error(
                call_id=call_id,
                error_message=str(e),
                error_type=type(e).__name__,
                seq=ctx.next_seq(),
            )
    
    return create_sse_response(compress_stream())
