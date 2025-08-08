"""
Agent Knowledge Base Endpoints.

This module contains endpoints for agent knowledge base operations:
- GET /kb - List agent knowledge bases
- POST /kb/{kb_id}/search - Search agent knowledge base
"""

from typing import List, Dict, Any
from fastapi import APIRouter, HTTPException, Path

from .shared import (
    KnowledgeBaseSearchRequest, get_agent_by_id, logger
)

# Create router
router = APIRouter(prefix="/agent", tags=["agent-knowledge"])

# =============================================================================
# KNOWLEDGE BASE ENDPOINTS
# =============================================================================

@router.get("/{agent_id}/kb")
async def list_agent_knowledge_bases(
    agent_id: str = Path(..., description="The agent ID")
):
    """List all knowledge bases available to an agent."""
    try:
        agent = get_agent_by_id(agent_id)
        
        # Get knowledge bases from agent
        knowledge_bases = []
        if hasattr(agent, 'knowledge_bases') and agent.knowledge_bases:
            for kb_id in agent.knowledge_bases:
                try:
                    # Try to get KB info from registry
                    from framework.knowledge.knowledge_base import KnowledgeBase
                    kb = KnowledgeBase.get_by_id(kb_id)
                    if kb:
                        knowledge_bases.append({
                            "id": kb_id,
                            "name": getattr(kb, 'name', kb_id),
                            "description": getattr(kb, 'description', None),
                            "document_count": getattr(kb, 'document_count', 0),
                            "status": getattr(kb, 'status', 'active')
                        })
                except Exception as e:
                    logger.warning(f"Error getting KB {kb_id}: {e}")
                    # Add basic info even if KB can't be loaded
                    knowledge_bases.append({
                        "id": kb_id,
                        "name": kb_id,
                        "description": None,
                        "document_count": 0,
                        "status": "unknown"
                    })
        
        return {
            "agent_id": agent_id,
            "knowledge_bases": knowledge_bases,
            "total_count": len(knowledge_bases)
        }
        
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error listing knowledge bases: {e}")
        raise HTTPException(status_code=500, detail=str(e))

@router.post("/{agent_id}/kb/{kb_id}/search")
async def search_agent_knowledge_base(
    request: KnowledgeBaseSearchRequest,
    agent_id: str = Path(..., description="The agent ID"),
    kb_id: str = Path(..., description="The knowledge base ID")
):
    """Search a specific knowledge base available to an agent."""
    try:
        agent = get_agent_by_id(agent_id)
        
        # Check if agent has access to this KB
        if not hasattr(agent, 'knowledge_bases') or not agent.knowledge_bases:
            raise HTTPException(
                status_code=404, 
                detail="Agent has no knowledge bases configured"
            )
        
        if kb_id not in agent.knowledge_bases:
            raise HTTPException(
                status_code=403, 
                detail=f"Agent does not have access to knowledge base '{kb_id}'"
            )
        
        # Get the knowledge base
        try:
            from framework.knowledge.knowledge_base import KnowledgeBase
            kb = KnowledgeBase.get_by_id(kb_id)
            if not kb:
                raise HTTPException(
                    status_code=404, 
                    detail=f"Knowledge base '{kb_id}' not found"
                )
        except Exception as e:
            logger.error(f"Error loading knowledge base {kb_id}: {e}")
            raise HTTPException(
                status_code=500, 
                detail=f"Error loading knowledge base: {str(e)}"
            )
        
        # Perform the search
        try:
            results = await kb.search(
                query=request.query,
                top_k=request.limit,
                similarity_threshold=request.threshold
            )
            
            # Format results
            formatted_results = []
            for result in results:
                formatted_results.append({
                    "content": result.get("content", ""),
                    "metadata": result.get("metadata", {}),
                    "score": result.get("score", 0.0),
                    "source": result.get("source", ""),
                    "chunk_id": result.get("chunk_id", "")
                })
            
            return {
                "agent_id": agent_id,
                "kb_id": kb_id,
                "query": request.query,
                "results": formatted_results,
                "total_results": len(formatted_results),
                "search_params": {
                    "limit": request.limit,
                    "threshold": request.threshold
                }
            }
            
        except Exception as e:
            logger.error(f"Error searching knowledge base: {e}")
            raise HTTPException(
                status_code=500, 
                detail=f"Error searching knowledge base: {str(e)}"
            )
        
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error in knowledge base search: {e}")
        raise HTTPException(status_code=500, detail=str(e)) 