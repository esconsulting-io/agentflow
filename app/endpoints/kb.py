"""
Agent Knowledge Base Endpoints.

This module contains endpoints for agent knowledge base operations:
- GET /kb - List agent knowledge bases
- POST /kb/{kb_id}/search - Search agent knowledge base
"""

from fastapi import APIRouter, HTTPException, Path

from app.endpoints.shared import KnowledgeBaseSearchRequest, get_agent_by_id, logger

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

        # Get knowledge bases from agent using the proper method
        knowledge_bases = []
        try:
            # Use the agent's list_knowledge_bases() method to get KB names
            kb_names = (
                agent.list_knowledge_bases()
                if hasattr(agent, "list_knowledge_bases")
                else []
            )
            logger.debug(
                f"Agent {agent_id} has {len(kb_names)} knowledge bases: {kb_names}"
            )

            if kb_names:
                from framework.knowledge.knowledge_base import KnowledgeBase

                for kb_name in kb_names:
                    try:
                        # Get KB by name and extract full info structure matching frontend expectations
                        kb = KnowledgeBase.get_by_name(kb_name)
                        if kb:
                            kb_stats = kb.get_stats()
                            knowledge_bases.append(
                                {
                                    "id": kb.id,
                                    "name": kb.name,
                                    "description": getattr(kb, "description", None),
                                    "document_count": getattr(kb, "document_count", 0),
                                    "status": getattr(kb, "status", "active"),
                                    # Add missing fields that frontend expects
                                    "search_type": getattr(
                                        kb, "search_type", "semantic"
                                    ),
                                    "file_count": (
                                        len(kb.source_paths) if kb.source_paths else 0
                                    ),
                                    "chunk_count": kb_stats.get("total_chunks", 0),
                                    "tags": getattr(kb, "tags", []),
                                    "group": getattr(kb, "group", "Knowledge Bases"),
                                    "icon": getattr(kb, "icon", "circle-stack"),
                                    "icon_variant": getattr(
                                        kb, "icon_variant", "outline"
                                    ),
                                    "icon_color": getattr(kb, "icon_color", "blue"),
                                    "top_k": getattr(kb, "top_k", 5),
                                    "similarity_threshold": getattr(
                                        kb, "similarity_threshold", 0.3
                                    ),
                                    "created_at": kb_stats.get(
                                        "created_at", "2024-01-01T00:00:00Z"
                                    ),
                                    "updated_at": kb_stats.get(
                                        "updated_at", "2024-01-01T00:00:00Z"
                                    ),
                                }
                            )
                        else:
                            logger.warning(
                                f"Knowledge base '{kb_name}' not found in registry"
                            )
                    except Exception as e:
                        logger.warning(f"Error getting KB '{kb_name}': {e}")
                        # Add basic info even if KB can't be loaded with all expected fields
                        knowledge_bases.append(
                            {
                                "id": kb_name,
                                "name": kb_name,
                                "description": None,
                                "document_count": 0,
                                "status": "unknown",
                                "search_type": "semantic",
                                "file_count": 0,
                                "chunk_count": 0,
                                "tags": [],
                                "group": "Knowledge Bases",
                                "icon": "circle-stack",
                                "icon_variant": "outline",
                                "icon_color": "blue",
                                "top_k": 5,
                                "similarity_threshold": 0.3,
                                "created_at": "2024-01-01T00:00:00Z",
                                "updated_at": "2024-01-01T00:00:00Z",
                            }
                        )
        except Exception as e:
            logger.warning(f"Error getting knowledge bases for agent {agent_id}: {e}")

        return {
            "agent_id": agent_id,
            "knowledge_bases": knowledge_bases,
            "total_count": len(knowledge_bases),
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
    kb_id: str = Path(..., description="The knowledge base ID"),
):
    """Search a specific knowledge base available to an agent."""
    try:
        agent = get_agent_by_id(agent_id)

        # Check if agent has access to this KB
        if not hasattr(agent, "knowledge_bases") or not agent.knowledge_bases:
            raise HTTPException(
                status_code=404, detail="Agent has no knowledge bases configured"
            )

        if kb_id not in agent.knowledge_bases:
            raise HTTPException(
                status_code=403,
                detail=f"Agent does not have access to knowledge base '{kb_id}'",
            )

        # Get the knowledge base
        try:
            from framework.knowledge.knowledge_base import KnowledgeBase

            kb = KnowledgeBase.get_by_id(kb_id)
            if not kb:
                raise HTTPException(
                    status_code=404, detail=f"Knowledge base '{kb_id}' not found"
                )
        except Exception as e:
            logger.error(f"Error loading knowledge base {kb_id}: {e}")
            raise HTTPException(
                status_code=500, detail=f"Error loading knowledge base: {str(e)}"
            )

        # Perform the search
        try:
            results = await kb.search(
                query=request.query,
                top_k=request.limit,
                similarity_threshold=request.threshold,
            )

            # Format results
            formatted_results = []
            for result in results:
                formatted_results.append(
                    {
                        "content": result.get("content", ""),
                        "metadata": result.get("metadata", {}),
                        "score": result.get("score", 0.0),
                        "source": result.get("source", ""),
                        "chunk_id": result.get("chunk_id", ""),
                    }
                )

            return {
                "agent_id": agent_id,
                "kb_id": kb_id,
                "query": request.query,
                "results": formatted_results,
                "total_results": len(formatted_results),
                "search_params": {
                    "limit": request.limit,
                    "threshold": request.threshold,
                },
            }

        except Exception as e:
            logger.error(f"Error searching knowledge base: {e}")
            raise HTTPException(
                status_code=500, detail=f"Error searching knowledge base: {str(e)}"
            )

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error in knowledge base search: {e}")
        raise HTTPException(status_code=500, detail=str(e))
