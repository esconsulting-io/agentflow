"""
Agent Capabilities Endpoints.

This module contains endpoints for agent capabilities:
- POST /capability/retrieve - Retrieval capability
- POST /capability/plan - Planning capability  
- POST /capability/reason - Reasoning capability
- POST /capability/reflect - Reflection capability
"""

from fastapi import APIRouter, HTTPException, Path

from .shared import (
    CapabilityRequest, get_agent_by_id, logger
)

# Create router
router = APIRouter(prefix="/agent", tags=["agent-capabilities"])

# =============================================================================
# CAPABILITY ENDPOINTS
# =============================================================================

@router.post("/{agent_id}/capability/retrieve")
async def call_retrieval_capability(
    request: CapabilityRequest,
    agent_id: str = Path(..., description="The agent ID")
):
    """Call the retrieval capability of an agent."""
    try:
        agent = get_agent_by_id(agent_id)
        
        # Check if agent has retrieval capability
        if not getattr(agent.config, 'enable_retrieval', False):
            raise HTTPException(
                status_code=400, 
                detail="Agent does not have retrieval capability enabled"
            )
        
        # Use internal call ID for capability calls
        call_id = request.call_id or f"retrieve_{agent_id}"
        
        # Call the retrieval capability and collect results
        result_content = ""
        async for event in agent.retrieve(
            query=request.query,
            conversation_history=request.conversation_history or [],
            call_id=call_id,
            parent_call_id=None,
            root_call_id=None
        ):
            if event.type.value == "delta" and event.content:
                if isinstance(event.content, str):
                    result_content += event.content
                elif isinstance(event.content, dict) and "result" in event.content:
                    result_content = event.content["result"]
        
        return {"result": result_content}
        
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error calling retrieval capability: {e}")
        raise HTTPException(status_code=500, detail=str(e))

@router.post("/{agent_id}/capability/plan")
async def call_planning_capability(
    request: CapabilityRequest,
    agent_id: str = Path(..., description="The agent ID")
):
    """Call the planning capability of an agent."""
    try:
        agent = get_agent_by_id(agent_id)
        
        # Check if agent has planning capability
        if not getattr(agent.config, 'enable_planning', False):
            raise HTTPException(
                status_code=400, 
                detail="Agent does not have planning capability enabled"
            )
        
        # Use internal call ID for capability calls
        call_id = request.call_id or f"plan_{agent_id}"
        
        # Call the planning capability and collect results
        result_content = ""
        async for event in agent.plan(
            query=request.query,
            conversation_history=request.conversation_history or [],
            call_id=call_id,
            parent_call_id=None,
            root_call_id=None
        ):
            if event.type.value == "delta" and event.content:
                if isinstance(event.content, str):
                    result_content += event.content
                elif isinstance(event.content, dict) and "result" in event.content:
                    result_content = event.content["result"]
        
        return {"result": result_content}
        
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error calling planning capability: {e}")
        raise HTTPException(status_code=500, detail=str(e))

@router.post("/{agent_id}/capability/reason")
async def call_reasoning_capability(
    request: CapabilityRequest,
    agent_id: str = Path(..., description="The agent ID")
):
    """Call the reasoning capability of an agent."""
    try:
        agent = get_agent_by_id(agent_id)
        
        # Check if agent has reasoning capability
        if not getattr(agent.config, 'enable_reasoning', False):
            raise HTTPException(
                status_code=400, 
                detail="Agent does not have reasoning capability enabled"
            )
        
        # Use internal call ID for capability calls
        call_id = request.call_id or f"reason_{agent_id}"
        
        # Call the reasoning capability and collect results
        result_content = ""
        async for event in agent.reason(
            query=request.query,
            conversation_history=request.conversation_history or [],
            call_id=call_id,
            parent_call_id=None,
            root_call_id=None
        ):
            if event.type.value == "delta" and event.content:
                if isinstance(event.content, str):
                    result_content += event.content
                elif isinstance(event.content, dict) and "result" in event.content:
                    result_content = event.content["result"]
        
        return {"result": result_content}
        
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error calling reasoning capability: {e}")
        raise HTTPException(status_code=500, detail=str(e))

@router.post("/{agent_id}/capability/reflect")
async def call_reflection_capability(
    request: CapabilityRequest,
    agent_id: str = Path(..., description="The agent ID")
):
    """Call the reflection capability of an agent."""
    try:
        agent = get_agent_by_id(agent_id)
        
        # Check if agent has reflection capability
        if not getattr(agent.config, 'enable_reflection', False):
            raise HTTPException(
                status_code=400, 
                detail="Agent does not have reflection capability enabled"
            )
        
        # Use internal call ID for capability calls
        call_id = request.call_id or f"reflect_{agent_id}"
        
        # Call the reflection capability
        # Reflection requires original query and response
        if not request.original_query or not request.response:
            raise HTTPException(
                status_code=400, 
                detail="Reflection requires both original_query and response"
            )
        
        # Call the reflection capability and collect results
        result_content = ""
        async for event in agent.reflect(
            response=request.response,
            original_query=request.original_query,
            conversation_history=request.conversation_history or [],
            call_id=call_id,
            parent_call_id=None,
            root_call_id=None
        ):
            if event.type.value == "delta" and event.content:
                if isinstance(event.content, str):
                    result_content += event.content
                elif isinstance(event.content, dict) and "result" in event.content:
                    result_content = event.content["result"]
        
        return {"result": result_content}
        
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error calling reflection capability: {e}")
        raise HTTPException(status_code=500, detail=str(e)) 