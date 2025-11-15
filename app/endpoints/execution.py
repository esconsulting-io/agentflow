"""
Agent Execution Endpoints.

This module contains endpoints for executing agents, tools, and sub-agents
"""

import asyncio
import json
import time
from contextlib import contextmanager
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

# Create router
router = APIRouter(prefix="/agent", tags=["agent-execution"])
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


# =============================================================================
# HELPER FUNCTIONS
# =============================================================================


async def _generate_title_background(conversation_id: str, user_message: str):
    """Background task to generate conversation title from first user message."""
    try:
        logger.info(f"🏷️ Generating title for new conversation: {conversation_id}")
        title = await title_service.generate_title(user_message, conversation_id, max_length=60)
        if title:
            logger.info(f"Generated title for {conversation_id}: '{title}'")
        else:
            logger.warning(f"Title generation returned None for {conversation_id}")
    except Exception as e:
        logger.error(f"Failed to generate title for {conversation_id}: {e}", exc_info=True)


@contextmanager
def temporary_capability_overrides(target_config, capability_overrides: dict[str, Any]):
    """Context manager to temporarily apply capability overrides and restore them."""
    original_config = {}

    # Apply overrides
    for capability, value in capability_overrides.items():
        if hasattr(target_config, capability):
            original_config[capability] = getattr(target_config, capability)
            setattr(target_config, capability, value)

    try:
        yield
    finally:
        # Restore original values
        for capability, original_value in original_config.items():
            setattr(target_config, capability, original_value)


def extract_text_parts_from_vision_content(vision_content: list[dict[str, Any]]) -> str:
    """Extract text parts from vision content and join them."""
    text_parts = [part["text"] for part in vision_content if isinstance(part, dict) and part.get("type") == "text"]
    return "\n".join(text_parts)


def transform_kb_mentions_in_message(message: str, kb_metadata: list[dict[str, Any]]) -> str:
    """
    Transform @ mentions in the message to provide better context to the agent.

    Replaces '@[kb_name]' with '<kb_name knowledge base: UUID>' to give agents
    clear context about what was referenced, especially useful when multiple
    KBs are mentioned.

    Args:
        message: The original message text that may contain @ mentions
        kb_metadata: List of KB metadata dicts with 'name', 'id', etc.

    Returns:
        Enhanced message with @ mentions replaced with contextual references
    """
    import re

    if not kb_metadata:
        return message

    enhanced_message = message

    # Create a mapping of KB names to their metadata for quick lookup
    kb_name_to_info = {kb["name"]: kb for kb in kb_metadata}

    # Find all @ mentions in the message - match both @[name] and @name formats
    mention_patterns = [
        r"@\[([^\]]+)\]",  # @[name] format (from frontend mentions)
        r"@([a-zA-Z0-9_-]+)",  # @name format (legacy/direct typing)
    ]

    for pattern in mention_patterns:
        mentions = re.findall(pattern, enhanced_message)

        for mentioned_name in mentions:
            if mentioned_name in kb_name_to_info:
                kb_info = kb_name_to_info[mentioned_name]

                # Determine the original mention format
                if pattern.startswith(r"@\["):
                    old_mention = f"@[{mentioned_name}]"
                else:
                    old_mention = f"@{mentioned_name}"

                # Replace with contextual reference
                short_uuid = kb_info["id"][:8] + "..."  # First 8 chars + ...
                new_reference = f"<{mentioned_name} knowledge base: {short_uuid}>"

                enhanced_message = enhanced_message.replace(old_mention, new_reference)
                logger.info(f"Transformed @ mention: '{old_mention}' -> '{new_reference}'")

    return enhanced_message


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
        # 🚀 PERFORMANCE PROFILER: Track execution timing for optimization
        handler_start = time.perf_counter()

        # STEP 0: Extract bearer token for tool propagation and set in context
        bearer_token = credentials.credentials
        set_full_context(
            bearer_token=bearer_token,
            tenant_id=current_user.tenant_id,
            user_id=current_user.user_id
        )
        logger.debug(f"🔑 Bearer token and context set for user {current_user.user_id}, tenant {current_user.tenant_id}")

        # STEP 1: Agent lookup
        agent_lookup_start = time.perf_counter()
        agent = await get_agent_by_id(agent_id)
        agent_lookup_ms = (time.perf_counter() - agent_lookup_start) * 1000.0

        # DEBUG: Log agent instance and tool count
        tool_count = len(agent.get_tools())
        logger.info(f"🔍 Agent lookup: {agent.name} (id={id(agent)}, tools={tool_count})")

        # STEP 2: Extract client IDs
        ids_start = time.perf_counter()
        conversation_id, message_id = extract_client_ids(request)
        ids_ms = (time.perf_counter() - ids_start) * 1000.0
        
        # STEP 2.5: Ensure conversation exists in database (tenant-scoped)
        is_new_conversation = False
        try:
            existing_conv = await ConversationService.get_conversation(conversation_id)
            if not existing_conv:
                is_new_conversation = True
                # Auto-create conversation on first message with tenant/user context
                # Capture agent config snapshot for reference
                agent_config_snapshot = None
                if hasattr(agent, 'config'):
                    try:
                        # Try to serialize agent config
                        if hasattr(agent.config, 'model_dump'):
                            agent_config_snapshot = agent.config.model_dump(exclude_none=True)
                        elif hasattr(agent.config, 'dict'):
                            agent_config_snapshot = agent.config.dict(exclude_none=True)
                    except Exception as e:
                        logger.debug(f"Could not serialize agent config: {e}")
                
                await ConversationService.create_conversation(
                    tenant_id=current_user.tenant_id,
                    user_id=current_user.user_id,
                    conversation_id=conversation_id,
                    title="New Conversation",
                    agent_id=agent_id,
                    agent_config=agent_config_snapshot,
                    metadata={"auto_created": True, "first_message_at": datetime.utcnow().isoformat()}
                )
                logger.info(f"Auto-created conversation: {conversation_id} for tenant {current_user.tenant_id}")
            else:
                # Verify access to existing conversation
                from framework.services.access_control_service import require_conversation_access
                await require_conversation_access(
                    conversation_id,
                    current_user.tenant_id,
                    current_user.user_id
                )
        except Exception as e:
            # Log but don't fail - conversation persistence is optional
            logger.warning(f"Failed to ensure conversation exists: {e}")

        # Conversation history used for execution context
        conversation_history = request.conversation_history or []

        # STEP 3: File attachment processing
        attachments_start = time.perf_counter()
        enhanced_message = request.message
        has_images = False
        vision_message_parts = None
        file_contents = []

        if request.attachment_ids:
            # Get file contents - THIS CAN BE VERY SLOW
            for file_id in request.attachment_ids:
                file_start = time.perf_counter()
                file_content = await get_attachment_content(file_id)
                file_ms = (time.perf_counter() - file_start) * 1000.0

                if file_content:
                    file_contents.append(file_content)
                    logger.debug(f"⚡ Loaded attachment {file_id} in {file_ms:.1f}ms")

                    # Check if this attachment is an image
                    metadata = file_content.get("metadata", {})
                    file_type = metadata.get("file_type", "")
                    if file_type in IMAGE_FILE_TYPES:
                        has_images = True
                        logger.debug(f"Detected image attachment: {file_id}")
                else:
                    logger.warning(f"Attachment {file_id} not found, skipping (took {file_ms:.1f}ms)")

            if not file_contents:
                raise HTTPException(status_code=400, detail="No valid attachments found")

        attachments_ms = (time.perf_counter() - attachments_start) * 1000.0

        # Auto-select vision model if images are present and no model override specified
        if has_images and not request.model_override:
            default_vision_model = get_default_vision_model()
            logger.info(f"Images detected, automatically using vision model: {default_vision_model}")
            # Update the request to use vision model
            request.model_override = default_vision_model
        elif has_images and request.model_override:
            # Warn if model override doesn't support vision
            if not supports_vision_model(request.model_override):
                logger.warning(
                    f"Model override '{request.model_override}' does not support vision. "
                    f"Consider using a vision-capable model like {get_default_vision_model()} "
                    f"for better image analysis."
                )

        # Format message with attachments using appropriate method
        if request.attachment_ids and file_contents:
            # Determine if we should use vision formatting
            using_vision_model = (
                request.model_override and supports_vision_model(request.model_override)
            ) or has_images

            # Create enhanced message using vision formatting if appropriate
            enhanced_content = create_vision_message(
                request.message,
                file_contents,
                using_vision_model,
                request.image_detail or "auto",
            )

            # Handle different content types
            if isinstance(enhanced_content, str):
                # Text-only fallback
                enhanced_message = enhanced_content
                vision_message_parts = None
            else:
                # Vision content - preserve full message structure for the agent
                vision_message_parts = enhanced_content

                # Extract text parts only for token counting and display
                enhanced_message = extract_text_parts_from_vision_content(enhanced_content)

                # Add a note about image attachments for display
                if has_images:
                    enhanced_message += (
                        "\n\n[Note: This message includes image attachments that will be processed by the vision model]"
                    )

            logger.info(f"Enhanced message with {len(file_contents)} attachments")

        # STEP 4: Handle knowledge base search - search and add results if knowledge_base_ids are provided
        kb_search_start = time.perf_counter()
        kb_results = None
        kb_metadata_info = None  # Store KB metadata for enhanced messages
        kb_search_ms = 0.0  # Initialize timing variable

        if request.knowledge_base_ids:
            try:
                # Import centralized retrieval functionality
                from config.settings import (
                    DEFAULT_RETRIEVAL_SEARCH_TYPE,
                    DEFAULT_RETRIEVAL_SIMILARITY_THRESHOLD,
                    DEFAULT_RETRIEVAL_TOP_K,
                )
                from framework.knowledge.knowledge_base import KnowledgeBase
                from tools.internal.retrieval import search_knowledge_bases

                # Get metadata for mentioned knowledge bases
                kb_metadata_info = []
                for kb_id in request.knowledge_base_ids:
                    try:
                        # Load KB from database
                        kb = await KnowledgeBase.load_from_database(kb_id)
                        if kb:
                            kb_stats = await kb.get_stats()
                            kb_info = {
                                "id": kb.id,
                                "name": kb.name,
                                "description": kb.description,
                                "chunk_count": kb_stats.get("total_chunks", 0),
                                "file_count": (len(kb.source_paths) if kb.source_paths else 0),
                                "tags": kb.tags if kb.tags else [],
                                "group": kb.group,
                            }
                            kb_metadata_info.append(kb_info)
                        else:
                            logger.warning(f"Knowledge base with ID {kb_id} not found")
                    except Exception as e:
                        logger.warning(f"Error getting metadata for KB {kb_id}: {e}")

                logger.info(f"Retrieved metadata for {len(kb_metadata_info)} knowledge bases")

                # Perform knowledge base search using centralized defaults (supports sync/async)
                kb_search_start = time.perf_counter()
                _result = search_knowledge_bases(
                    query=request.message,  # Use the user's message as the search query
                    top_k=DEFAULT_RETRIEVAL_TOP_K,
                    search_type=DEFAULT_RETRIEVAL_SEARCH_TYPE,
                    similarity_threshold=DEFAULT_RETRIEVAL_SIMILARITY_THRESHOLD,
                    enable_query_rewrite=True,  # Enable query enhancement for better results
                    enable_query_expansion=False,
                    enable_hyde=False,
                    enable_surrounding_chunks=False,
                    neighboring_chunks_count=0,
                    metadata_filters=None,
                    kb_filter=request.knowledge_base_ids,  # Search only specified KBs
                    agent_name=agent.name if hasattr(agent, "name") else None,
                )
                search_result = await _result if hasattr(_result, "__await__") else _result
                kb_search_ms = (time.perf_counter() - kb_search_start) * 1000.0

                # Store results for later formatting
                if search_result.get("results") and search_result["total_results"] > 0:
                    kb_results = search_result
                    logger.info(
                        f"⚡ Found {search_result['total_results']} knowledge base results "
                        f"from {len(request.knowledge_base_ids)} knowledge bases in {kb_search_ms:.1f}ms"
                    )
                else:
                    logger.info(
                        f"⚡ No relevant results found in specified knowledge bases (took {kb_search_ms:.1f}ms)"
                    )

            except Exception as e:
                kb_search_ms = (time.perf_counter() - kb_search_start) * 1000.0
                logger.error(f"Error searching knowledge bases: {e} (took {kb_search_ms:.1f}ms)")
                # Don't fail the entire request - just log the error and continue without KB context
                # This ensures the chat functionality continues to work even if KB search fails
        else:
            kb_search_ms = (time.perf_counter() - kb_search_start) * 1000.0

        # Transform @ mentions in the message with KB context
        transformed_user_message = enhanced_message
        if request.knowledge_base_ids and kb_metadata_info:
            logger.info(f"Original message with mentions: {enhanced_message}")
            transformed_user_message = transform_kb_mentions_in_message(transformed_user_message, kb_metadata_info)
            logger.info(f"Transformed message: {transformed_user_message}")

        # Combine contexts: Use combined prompt if both files and KB results, otherwise use individual formats
        if request.attachment_ids and file_contents and kb_results:
            # Both files and knowledge base results - use combined template
            from framework.prompts.system_prompts import (
                format_documents,
                format_file_documents_for_context,
            )

            # Transform KB results to format expected by format_documents function
            kb_formatted_results = []
            kb_sources = set()
            for result in kb_results["results"]:
                chunk = result.get("chunk", {})
                content = chunk.get("content", "")
                source_file = chunk.get("source_file", "unknown")
                kb_name = result.get("kb_name", "Unknown KB")

                kb_formatted_results.append(
                    {
                        "content": content,
                        "source": f"{kb_name}: {source_file}",
                        "source_file": source_file,
                        "chunk_index": chunk.get("chunk_index"),
                    }
                )
                kb_sources.add(kb_name)

            # Format both contexts
            formatted_kb_documents = format_documents(kb_formatted_results)
            formatted_file_documents = format_file_documents_for_context(file_contents)

            # Build KB metadata section for combined context
            kb_info_section = ""
            if kb_metadata_info and len(kb_metadata_info) > 0:
                kb_descriptions = []
                for kb_info in kb_metadata_info:
                    kb_desc = f"**{kb_info['name']}** (UUID: {kb_info['id'][:8]}...): {kb_info['description']}"
                    if kb_info["chunk_count"] > 0:
                        kb_desc += f" [{kb_info['chunk_count']} chunks from {kb_info['file_count']} files]"
                    if kb_info["tags"]:
                        kb_desc += f" Tags: {', '.join(kb_info['tags'])}"
                    kb_descriptions.append(kb_desc)

                kb_info_section = "\n\n**Knowledge Base Sources:**\n" + "\n".join(kb_descriptions) + "\n"

            # Use enhanced combined context prompt with KB metadata
            enhanced_message = f"""<combined_context>
<knowledge_base_context source="automatic_retrieval" type="background_knowledge">
**Background Knowledge** ({len(kb_sources)} knowledge bases, {kb_results['total_results']} documents):{kb_info_section}
{formatted_kb_documents}
</knowledge_base_context>

<uploaded_documents source="user_attachments" type="primary_sources" count="{len(file_contents)}">
**Uploaded Documents** ({len(file_contents)} files):
{formatted_file_documents}
</uploaded_documents>

<user_query>
**User's Question**: {transformed_user_message}
</user_query>

The background knowledge above was automatically retrieved from the {', '.join(kb_sources)} knowledge base(s) based on the user's query, representing the top {kb_results['total_results']} most similar chunks. The uploaded documents are the user's primary sources. If you need more knowledge base content, use your retrieval tool to search these knowledge bases by name. For images, use your vision capabilities to analyze them directly. Use both the background knowledge and uploaded documents to provide a comprehensive response. Prioritize the uploaded documents for specific details and the background knowledge for broader context.
</combined_context>

Guidance: When referencing the above knowledge base material, include inline citations using the <cite file=\"<source_file>\" chunk_index=\"<chunk_index>\">[n]</cite> tag near the relevant text. Only cite sources you actually used."""

        elif kb_results:
            # Only knowledge base results - use enhanced KB template with metadata
            from framework.prompts.system_prompts import format_documents

            # Transform results to format expected by format_documents function
            formatted_results = []
            kb_sources = set()
            for result in kb_results["results"]:
                chunk = result.get("chunk", {})
                content = chunk.get("content", "")
                source_file = chunk.get("source_file", "unknown")
                kb_name = result.get("kb_name", "Unknown KB")

                formatted_results.append(
                    {
                        "content": content,
                        "source": f"{kb_name}: {source_file}",
                        "source_file": source_file,
                        "chunk_index": chunk.get("chunk_index"),
                    }
                )
                kb_sources.add(kb_name)

            # Build enhanced KB context with metadata
            formatted_documents = format_documents(formatted_results)

            # Include KB metadata in context
            kb_info_section = ""
            if kb_metadata_info and len(kb_metadata_info) > 0:
                kb_descriptions = []
                for kb_info in kb_metadata_info:
                    kb_desc = f"**{kb_info['name']}** (UUID: {kb_info['id'][:8]}...): {kb_info['description']}"
                    if kb_info["chunk_count"] > 0:
                        kb_desc += f" [{kb_info['chunk_count']} chunks from {kb_info['file_count']} files]"
                    if kb_info["tags"]:
                        kb_desc += f" Tags: {', '.join(kb_info['tags'])}"
                    kb_descriptions.append(kb_desc)

                kb_info_section = "\n\n**Knowledge Base Sources:**\n" + "\n".join(kb_descriptions) + "\n"

            # Use enhanced retrieval context prompt with metadata
            kb_context = f"""<knowledge_base_context source="automatic_retrieval" type="background_knowledge">
Here is relevant background knowledge to help provide context and guide our thinking as we answer the user's question comprehensively:
{kb_info_section}
**Knowledge Sources** ({len(kb_sources)} sources, {kb_results['total_results']} documents):
{formatted_documents}

The above examples were automatically retrieved from the {', '.join(kb_sources)} knowledge base(s) based on the user's query. They represent the top {kb_results['total_results']} most similar chunks. If you would like to retrieve more chunks, use your retrieval tool to search these knowledge bases by name. Please prioritize these sources over any general knowledge since they likely reflect more correct and up-to-date information.
</knowledge_base_context>

Guidance: When referencing the above knowledge base material, include inline citations using the <cite file=\"<source_file>\" chunk_index=\"<chunk_index>\">[n]</cite> tag near the relevant text. Only cite sources you actually used."""

            # Prepend knowledge base context to the transformed user message
            enhanced_message = kb_context + "\n\n" + transformed_user_message

        # Final token validation for the complete enhanced message
        total_tokens = litellm.token_counter(model=DEFAULT_AGENT_LLM_MODEL, text=enhanced_message)
        if total_tokens > 100_000:
            context_details = []
            if request.attachment_ids and file_contents:
                context_details.append(f"{len(file_contents)} file attachments")
            if kb_results:
                context_details.append(f"{kb_results['total_results']} knowledge base results")

            raise HTTPException(
                status_code=400,
                detail=f"Context too large: {total_tokens:,} tokens (max: 100,000). "
                f"Consider reducing {' and '.join(context_details)}.",
            )

        # Log final context summary
        context_summary = []
        if request.attachment_ids and file_contents:
            context_summary.append(f"{len(file_contents)} attachments")
        if kb_results:
            context_summary.append(f"{kb_results['total_results']} KB results")

        if context_summary:
            logger.info(f"Final enhanced message with {', '.join(context_summary)} ({total_tokens:,} tokens total)")

        # Build execution kwargs WITHOUT capability overrides (they need special handling)
        kwargs = build_execution_kwargs(
            request,
            include_ids=False,  # We handle IDs separately
            include_capabilities=False,  # We handle capabilities separately
            additional_overrides=[
                "max_turns",
                "max_reflection_attempts",
                "selected_tools",
            ],
        )

        # Remove parameters we handle separately to avoid conflicts
        kwargs.pop("stream", None)
        kwargs.pop("verbose", None)
        kwargs.pop("conversation_history", None)  # We handle this ourselves

        # =================================================================
        # CAPABILITY OVERRIDE PROCESSING
        # =================================================================
        # Capability overrides control whether capabilities run automatically
        # at their designated phases. They do NOT affect tool availability
        # for LLM function calling - all capability tools are always available.
        #
        # Automatic execution phases:
        # - retrieval & planning: PRE-CONVERSATION (before main chat loop)
        # - reasoning: POST-TOOL (after non-capability tool calls during conversation)
        # - reflection: POST-RESPONSE (after LLM generates response)
        #
        # Priority order for capability resolution:
        # 1. Request override (enable_retrieval=True/False in this API call)
        # 2. Agent's default configuration (enable_retrieval in agent config)
        # 3. Global default (False)

        capability_overrides = build_capability_overrides(request)

        # Pass capability overrides as parameters to agent.run()
        # The agent's _do() method will use these for PRE-CONVERSATION execution
        kwargs.update(capability_overrides)

        # Map LLM overrides with explicit names expected by Agent methods
        if (
            "model_override" in kwargs
            or "temperature_override" in kwargs
            or hasattr(request, "max_tokens_override")
            or hasattr(request, "top_p_override")
            or hasattr(request, "frequency_penalty_override")
            or hasattr(request, "presence_penalty_override")
        ):
            if hasattr(request, "max_tokens_override") and request.max_tokens_override is not None:
                kwargs["max_tokens_override"] = request.max_tokens_override
            if hasattr(request, "top_p_override") and request.top_p_override is not None:
                kwargs["top_p_override"] = request.top_p_override
            if hasattr(request, "frequency_penalty_override") and request.frequency_penalty_override is not None:
                kwargs["frequency_penalty_override"] = request.frequency_penalty_override
            if hasattr(request, "presence_penalty_override") and request.presence_penalty_override is not None:
                kwargs["presence_penalty_override"] = request.presence_penalty_override

        # Add reasoning parameters if provided
        if hasattr(request, "reasoning_effort") and request.reasoning_effort is not None:
            kwargs["reasoning_effort"] = request.reasoning_effort

        with temporary_capability_overrides(agent.config, capability_overrides):
            # Execute the agent with appropriate message format
            if vision_message_parts:
                # For vision content, add the multimodal user message to conversation history
                # The agent will detect this and skip adding a duplicate user message
                conversation_history.append(
                    {
                        "role": "user",
                        "content": vision_message_parts,  # List with text + image parts
                    }
                )

                # Pass the text portion as input (agent won't duplicate since user message already exists)
                text_input = (
                    extract_text_parts_from_vision_content(vision_message_parts) or "Analyze the provided image"
                )

                # PERFORMANCE SUMMARY: Log preparation timing breakdown
                prep_total_ms = (time.perf_counter() - handler_start) * 1000.0
                logger.info(
                    f"⚡ Request prep breakdown: "
                    f"agent_lookup={agent_lookup_ms:.1f}ms, "
                    f"ids={ids_ms:.1f}ms, "
                    f"attachments={attachments_ms:.1f}ms, "
                    f"kb_search={kb_search_ms if 'kb_search_ms' in locals() else 0:.1f}ms, "
                    f"TOTAL_PREP={prep_total_ms:.1f}ms"
                )

                event_generator = agent.run(
                    input=text_input,
                    stream=request.stream,
                    verbose=request.verbose,
                    call_id=request.call_id,
                    conversation_id=conversation_id,
                    message_id=message_id,
                    conversation_history=conversation_history,
                    **kwargs,
                )
            else:
                # PERFORMANCE SUMMARY: Log preparation timing breakdown
                prep_total_ms = (time.perf_counter() - handler_start) * 1000.0
                logger.info(
                    f"⚡ Request prep breakdown: "
                    f"agent_lookup={agent_lookup_ms:.1f}ms, "
                    f"ids={ids_ms:.1f}ms, "
                    f"attachments={attachments_ms:.1f}ms, "
                    f"kb_search={kb_search_ms if 'kb_search_ms' in locals() else 0:.1f}ms, "
                    f"TOTAL_PREP={prep_total_ms:.1f}ms"
                )

                # Text-only or KB/combined context message - pass the fully enhanced message
                event_generator = agent.run(
                    input=enhanced_message,
                    stream=request.stream,
                    verbose=request.verbose,
                    call_id=request.call_id,
                    conversation_id=conversation_id,
                    message_id=message_id,
                    conversation_history=conversation_history,
                    **kwargs,
                )

            # Return streaming or collected response based on user preference
            if request.stream:
                # Log handler prep time before starting SSE
                try:
                    prep_ms = (time.perf_counter() - handler_start) * 1000.0
                    logger.info(
                        f"[Latency] /agent/{agent_id}/chat HandlerPrepBeforeSSE_ms={prep_ms:.1f} conv={conversation_id}"
                    )
                except Exception:
                    pass

                async def _timed_event_generator():
                    llm_start = time.perf_counter()
                    first_logged = False
                    try:
                        async for event in event_generator:
                            if not first_logged:
                                try:
                                    ttft_ms = (time.perf_counter() - llm_start) * 1000.0
                                    logger.info(
                                        f"[Latency] /agent/{agent_id}/chat TTFT_ms={ttft_ms:.1f} conv={conversation_id}"
                                    )
                                except Exception:
                                    pass
                                first_logged = True
                            yield event
                    finally:
                        try:
                            total_ms = (time.perf_counter() - llm_start) * 1000.0
                            logger.info(
                                f"[Latency] /agent/{agent_id}/chat StreamTotal_ms={total_ms:.1f} conv={conversation_id}"
                            )
                        except Exception:
                            pass

                resp = create_sse_response(_timed_event_generator())
                try:
                    prep_ms = (time.perf_counter() - handler_start) * 1000.0
                    resp.headers["X-Handler-Prep-ms"] = f"{prep_ms:.1f}"
                except Exception:
                    pass
                
                # For streaming, use background task (don't block first token)
                if is_new_conversation:
                    asyncio.create_task(_generate_title_background(conversation_id, request.message))
                
                return resp
            else:
                # Support both async and sync collectors. If the collector is sync (e.g., a test stub),
                # prime the async generator so side-effects (e.g., FakeAgent.last_input) occur.
                import inspect as _inspect

                ns_start = time.perf_counter()
                try:
                    if not _inspect.iscoroutinefunction(collect_events_to_json):
                        try:
                            agen = event_generator
                            # Start the generator; ignore StopAsyncIteration (empty stream)
                            await agen.__anext__()
                        except StopAsyncIteration:
                            pass
                        except Exception:
                            pass
                except Exception:
                    pass
                _collected = collect_events_to_json(event_generator)
                events = await _collected if hasattr(_collected, "__await__") else _collected
                try:
                    total_ms = (time.perf_counter() - ns_start) * 1000.0
                    logger.info(
                        f"[Latency] /agent/{agent_id}/chat NonStreamTotal_ms={total_ms:.1f} conv={conversation_id}"
                    )
                except Exception:
                    pass
                
                # For non-streaming, run synchronously (user already waiting for full response)
                if is_new_conversation:
                    try:
                        await _generate_title_background(conversation_id, request.message)
                        logger.info(f"Title generated synchronously for non-streaming response")
                    except Exception as title_error:
                        logger.warning(f"Title generation failed: {title_error}")
                
                return {"events": events}

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error chatting with agent: {e}")
        raise HTTPException(status_code=500, detail=str(e))


# =============================================================================
# TOOL EXECUTION
# =============================================================================


@router.post("/{agent_id}/tools/{tool_id}/run")
async def run_tool_directly(
    request: ToolCallRequest,
    agent_id: str = Path(..., description="The agent ID"),
    tool_id: str = Path(..., description="The tool ID"),
    current_user: Auth0User = Depends(get_current_user),
    credentials: HTTPAuthorizationCredentials = Depends(security)
):
    """Run a tool directly with the given arguments (tenant-scoped with bearer token)."""
    try:
        # Set bearer token and tenant context for tool execution
        bearer_token = credentials.credentials
        set_full_context(
            bearer_token=bearer_token,
            tenant_id=current_user.tenant_id,
            user_id=current_user.user_id
        )
        logger.debug(f"🔑 Bearer token and context set for tool execution by user {current_user.user_id}")
        
        agent = await get_agent_by_id(agent_id)

        # Find the tool using either ID or name
        tool = agent.tool_manager.get_tool_by_identifier(tool_id)

        if not tool:
            raise HTTPException(status_code=404, detail=f"Tool '{tool_id}' not found")

        # Extract client IDs
        conversation_id, message_id = extract_client_ids(request)

        # Execute the tool using the Executable protocol
        event_generator = tool.run(
            input=json.dumps(request.arguments),
            conversation_id=conversation_id,
            message_id=message_id,
            stream=request.stream,
        )

        # Stream or aggregate consistent event format
        if request.stream:
            return create_sse_response(event_generator)
        else:
            _collected = collect_events_to_json(event_generator)
            events = await _collected if hasattr(_collected, "__await__") else _collected
            return {"events": events}

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error running tool: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/{agent_id}/call_tool/{tool_id}")
async def call_tool_directly(
    request: ToolCallRequest,
    agent_id: str = Path(..., description="The agent ID"),
    tool_id: str = Path(..., description="The tool ID"),
):
    """Call a tool directly (alias for run_tool_directly)."""
    return await run_tool_directly(request, agent_id, tool_id)


# =============================================================================
# SUB-AGENT EXECUTION
# =============================================================================


@router.post("/{agent_id}/subagents/{subagent_id}/run")
async def run_sub_agent_directly(
    request: SubAgentCallRequest,
    agent_id: str = Path(..., description="The agent ID"),
    subagent_id: str = Path(..., description="The sub-agent ID"),
    current_user: Auth0User = Depends(get_current_user),
    credentials: HTTPAuthorizationCredentials = Depends(security)
):
    """Run a sub-agent directly with the given message (tenant-scoped with bearer token)."""
    try:
        # Set bearer token and tenant context for sub-agent execution
        bearer_token = credentials.credentials
        set_full_context(
            bearer_token=bearer_token,
            tenant_id=current_user.tenant_id,
            user_id=current_user.user_id
        )
        logger.debug(f"🔑 Bearer token and context set for sub-agent execution by user {current_user.user_id}")
        
        agent = await get_agent_by_id(agent_id)

        # Find the sub-agent by ID
        sub_agent = await agent.get_sub_agent(subagent_id)

        if not sub_agent:
            raise HTTPException(status_code=404, detail=f"Sub-agent '{subagent_id}' not found")

        # Extract client IDs
        conversation_id, message_id = extract_client_ids(request)

        # Build execution kwargs for sub-agent WITHOUT capability overrides (they need special handling)
        kwargs = build_execution_kwargs(
            request,
            include_ids=False,  # We handle IDs separately
            include_capabilities=False,  # We handle capabilities separately
            additional_overrides=["max_turns", "max_reflection_attempts"],
        )

        # Remove parameters we handle separately to avoid conflicts
        kwargs.pop("stream", None)
        kwargs.pop("verbose", None)
        kwargs.pop("conversation_history", None)

        # Add additional context if provided
        if request.additional_context:
            kwargs["additional_context"] = request.additional_context
        # Forward reset flag if provided
        if getattr(request, "reset_conversation_history", None) is not None:
            kwargs["reset_conversation_history"] = request.reset_conversation_history

        # NOTE: Sub-agents use their instance configuration capabilities and ignore overrides
        # This ensures sub-agents maintain their designed behavior regardless of calling context
        # Extract capability overrides from request (if any) but don't apply them to sub-agents
        capability_overrides = build_capability_overrides(request)

        # Log if capability overrides were attempted but ignored for sub-agents
        if capability_overrides:
            logger.info(
                f"Sub-agent '{subagent_id}' ignoring capability overrides: {capability_overrides}. "
                "Sub-agents use only their instance configuration capabilities."
            )

        # Execute the sub-agent without capability overrides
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


@router.post("/{agent_id}/call_subagent/{subagent_id}")
async def call_sub_agent_directly(
    request: SubAgentCallRequest,
    agent_id: str = Path(..., description="The agent ID"),
    subagent_id: str = Path(..., description="The sub-agent ID"),
):
    """Call a sub-agent directly (alias for run_sub_agent_directly)."""
    return await run_sub_agent_directly(request, agent_id, subagent_id)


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
