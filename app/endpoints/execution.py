"""
Agent Execution Endpoints.

This module contains endpoints for executing agents, tools, and sub-agents:
- POST /chat - Execute agents with full control over streaming/verbose behavior
- POST /tools/{tool_name}/run - Execute tools directly
- POST /subagents/{sub_name}/run - Execute sub-agents directly
- POST /call_tool/{tool_name} - Call tools directly
- POST /call_subagent/{sub_name} - Call sub-agents directly
"""

from fastapi import APIRouter, HTTPException, Path
from typing import Optional

from framework.attachments import get_attachment_content
from framework.prompts import format_file_attachments, format_single_file_attachment, estimate_attachment_tokens
from framework.llm.token_counter import default_token_counter
from framework.vision import (
    supports_vision_model,
    get_default_vision_model,
    create_vision_message
)
from framework.models.enums import SupportedModel, FileType
from .shared import (
    BaseAgentRequest, ToolCallRequest, SubAgentCallRequest,
    get_agent_by_id, extract_client_ids, build_execution_kwargs, build_capability_overrides,
    create_event_stream_response, collect_events_to_json, logger
)

# Create router
router = APIRouter(prefix="/agent", tags=["agent-execution"])

# =============================================================================
# AGENT EXECUTION
# =============================================================================

@router.post("/{agent_id}/chat")
async def chat_with_agent(
    request: BaseAgentRequest,
    agent_id: str = Path(..., description="The agent ID")
):
    """Execute an agent with the given message. Stream/verbose behavior controlled by request parameters."""
    try:
        agent = get_agent_by_id(agent_id)
        
        # Extract client IDs
        conversation_id, message_id = extract_client_ids(request)
        
        # Handle file attachments - assemble context if attachments are provided
        enhanced_message = request.message
        conversation_history = request.conversation_history or []
        has_images = False
        vision_message_parts = None  # Initialize to avoid UnboundLocalError
        
        if request.attachment_ids:
            # Get file contents
            file_contents = []
            for file_id in request.attachment_ids:
                file_content = get_attachment_content(file_id)
                if file_content:
                    file_contents.append(file_content)
                    
                    # Check if this attachment is an image
                    metadata = file_content.get("metadata", {})
                    file_type = metadata.get("file_type", "")
                    if file_type in [FileType.JPG.value, FileType.JPEG.value, FileType.PNG.value, FileType.WEBP.value]:
                        has_images = True
                        logger.debug(f"Detected image attachment: {file_id}")
                else:
                    logger.warning(f"Attachment {file_id} not found, skipping")
            
            if not file_contents:
                raise HTTPException(
                    status_code=400,
                    detail="No valid attachments found"
                )
        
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
                request.image_detail or "auto"  # Use request image_detail or default to auto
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
                text_parts = [
                    part["text"] for part in enhanced_content 
                    if isinstance(part, dict) and part.get("type") == "text"
                ]
                enhanced_message = "\n".join(text_parts)
                
                # Add a note about image attachments for display
                if has_images:
                    enhanced_message += "\n\n[Note: This message includes image attachments that will be processed by the vision model]"
            
            # For token counting, use the text content
            token_count_text = enhanced_message
            
            # Simple token validation
            total_tokens = default_token_counter.count_tokens(token_count_text)
            if total_tokens > 100_000:
                raise HTTPException(
                    status_code=400,
                    detail=f"Context too large: {total_tokens:,} tokens (max: 100,000). "
                           f"Consider reducing file count or size."
                )
            
            logger.info(
                f"Enhanced message with {len(file_contents)} attachments "
                f"({total_tokens:,} tokens total)"
            )
        
        # Build execution kwargs WITHOUT capability overrides (they need special handling)
        kwargs = build_execution_kwargs(
            request, 
            include_ids=False,  # We handle IDs separately
            include_capabilities=False,  # We handle capabilities separately
            additional_overrides=['max_turns', 'max_reflection_attempts']
        )
        
        # Remove parameters we handle separately to avoid conflicts
        kwargs.pop('stream', None)
        kwargs.pop('verbose', None)
        kwargs.pop('conversation_history', None)  # We handle this ourselves
        
        # Extract capability overrides and apply them temporarily
        capability_overrides = build_capability_overrides(request)
        original_config = {}
        
        # Temporarily override agent capabilities
        for capability, value in capability_overrides.items():
            if hasattr(agent.config, capability):
                original_config[capability] = getattr(agent.config, capability)
                setattr(agent.config, capability, value)
        
        try:
            # Execute the agent with appropriate message format
            if vision_message_parts:
                # For vision content, add the multimodal user message to conversation history
                # The agent will detect this and skip adding a duplicate user message
                conversation_history.append({
                    "role": "user",
                    "content": vision_message_parts  # List with text + image parts
                })
                
                # Pass the text portion as input (agent won't duplicate since user message already exists)
                text_parts = [
                    part["text"] for part in vision_message_parts 
                    if isinstance(part, dict) and part.get("type") == "text"
                ]
                text_input = "\n".join(text_parts) or "Analyze the provided image"
                
                event_generator = agent.run(
                    input=text_input,
                    stream=request.stream,
                    verbose=request.verbose,
                    conversation_id=conversation_id,
                    message_id=message_id,
                    conversation_history=conversation_history,
                    **kwargs
                )
            else:
                # Text-only message - use normal flow
                event_generator = agent.run(
                    input=enhanced_message,
                    stream=request.stream,
                    verbose=request.verbose,
                    conversation_id=conversation_id,
                    message_id=message_id,
                    conversation_history=conversation_history,
                    **kwargs
                )
            
            # Return streaming or collected response based on user preference
            if request.stream:
                return create_event_stream_response(event_generator)
            else:
                events = await collect_events_to_json(event_generator)
                return {"events": events}
            
        finally:
            # Restore original configuration
            for capability, original_value in original_config.items():
                setattr(agent.config, capability, original_value)
        
    except HTTPException:
        # Re-raise HTTP exceptions
        raise
    except Exception as e:
        logger.error(f"Error chatting with agent: {e}")
        raise HTTPException(status_code=500, detail=str(e))

# =============================================================================
# TOOL EXECUTION
# =============================================================================

@router.post("/{agent_id}/tools/{tool_identifier}/run")
async def run_tool_directly(
    request: ToolCallRequest,
    agent_id: str = Path(..., description="The agent ID"),
    tool_identifier: str = Path(..., description="The tool ID or name")
):
    """Run a tool directly with the given arguments."""
    try:
        agent = get_agent_by_id(agent_id)
        
        # Find the tool using either ID or name
        tool = agent.tool_manager.get_tool_by_identifier(tool_identifier)
        
        if not tool:
            raise HTTPException(status_code=404, detail=f"Tool '{tool_identifier}' not found")
        
        # Extract client IDs
        conversation_id, message_id = extract_client_ids(request)
        
        # Execute the tool using the Executable protocol
        import json
        event_generator = tool.run(
            input=json.dumps(request.arguments),
            conversation_id=conversation_id,
            message_id=message_id
        )
        
        # Collect the result from the events
        result = None
        async for event in event_generator:
            if hasattr(event, 'content') and event.content is not None:
                result = event.content
                break
        
        if result is None:
            result = "Tool execution completed"
        
        return {"result": result}
        
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error running tool: {e}")
        raise HTTPException(status_code=500, detail=str(e))

@router.post("/{agent_id}/call_tool/{tool_identifier}")
async def call_tool_directly(
    request: ToolCallRequest,
    agent_id: str = Path(..., description="The agent ID"),
    tool_identifier: str = Path(..., description="The tool ID or name")
):
    """Call a tool directly (alias for run_tool_directly)."""
    return await run_tool_directly(request, agent_id, tool_identifier)

# =============================================================================
# SUB-AGENT EXECUTION
# =============================================================================

@router.post("/{agent_id}/subagents/{subagent_identifier}/run")
async def run_sub_agent_directly(
    request: SubAgentCallRequest,
    agent_id: str = Path(..., description="The agent ID"),
    subagent_identifier: str = Path(..., description="The sub-agent ID or name")
):
    """Run a sub-agent directly with the given message."""
    try:
        agent = get_agent_by_id(agent_id)
        
        # Find the sub-agent using either ID or name
        sub_agent = agent.get_sub_agent_by_identifier(subagent_identifier)
        
        if not sub_agent:
            raise HTTPException(status_code=404, detail=f"Sub-agent '{subagent_identifier}' not found")
        
        # Extract client IDs
        conversation_id, message_id = extract_client_ids(request)
        
        # Build execution kwargs for sub-agent WITHOUT capability overrides (they need special handling)
        kwargs = build_execution_kwargs(
            request, 
            include_ids=False,  # We handle IDs separately
            include_capabilities=False,  # We handle capabilities separately
            additional_overrides=['max_turns', 'max_reflection_attempts']
        )
        
        # Remove parameters we handle separately to avoid conflicts
        kwargs.pop('stream', None)
        kwargs.pop('verbose', None)
        kwargs.pop('conversation_history', None)
        
        # Add additional context if provided
        if request.additional_context:
            kwargs['additional_context'] = request.additional_context
        
        # Extract capability overrides and apply them temporarily
        capability_overrides = build_capability_overrides(request)
        original_config = {}
        
        # Temporarily override sub-agent capabilities
        for capability, value in capability_overrides.items():
            if hasattr(sub_agent.config, capability):
                original_config[capability] = getattr(sub_agent.config, capability)
                setattr(sub_agent.config, capability, value)
        
        try:
            # Execute the sub-agent
            event_generator = sub_agent.run(
                input=request.message,
                conversation_id=conversation_id,
                message_id=message_id,
                conversation_history=request.conversation_history or [],
                **kwargs
            )
        finally:
            # Restore original configuration
            for capability, original_value in original_config.items():
                setattr(sub_agent.config, capability, original_value)
        
        # Return streaming response
        return create_event_stream_response(event_generator)
        
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error running sub-agent: {e}")
        raise HTTPException(status_code=500, detail=str(e))

@router.post("/{agent_id}/call_subagent/{subagent_identifier}")
async def call_sub_agent_directly(
    request: SubAgentCallRequest,
    agent_id: str = Path(..., description="The agent ID"),
    subagent_identifier: str = Path(..., description="The sub-agent ID or name")
):
    """Call a sub-agent directly (alias for run_sub_agent_directly)."""
    return await run_sub_agent_directly(request, agent_id, subagent_identifier) 