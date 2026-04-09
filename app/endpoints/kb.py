"""
Agent Knowledge Base Endpoints.

This module contains endpoints for agent knowledge base operations:
- GET /kb - List agent knowledge bases
- POST /kb/{kb_id}/search - Search agent knowledge base
"""

import asyncio

from fastapi import APIRouter, Depends, HTTPException, Path

from app.endpoints.knowledge_bases.helpers import get_kb_from_database
from app.endpoints.knowledge_bases.models import KBSearchRequest
from app.endpoints.knowledge_bases.serialization import search_documents_payload
from app.endpoints.shared import get_agent_by_id, logger
from config.settings import DEFAULT_CONCURRENCY_LIMIT
from framework.middleware.auth0_middleware import Auth0User, get_current_user

# Router with authentication required for all routes
router = APIRouter(
    prefix="/agent",
    tags=["agent-knowledge"],
)

# =============================================================================
# KNOWLEDGE BASE ENDPOINTS
# =============================================================================


@router.get("/{agent_id}/kb")
async def list_agent_knowledge_bases(
    agent_id: str = Path(..., description="The agent ID"), current_user: Auth0User = Depends(get_current_user)
):
    """List all knowledge bases available to an agent."""
    # Verify agent exists
    await get_agent_by_id(agent_id)

    # Get KB IDs from agent_kbs junction table
    from framework.database.connection import get_database

    db = await get_database()
    kb_ids = await db.get_agent_kb_ids(agent_id)
    logger.debug(f"Agent {agent_id} has {len(kb_ids)} knowledge bases from junction table")

    async def _load_kb(kb_id: str) -> dict | None:
        try:
            kb = await get_kb_from_database(kb_id)
            kb_stats = await kb.get_stats()
        except Exception:  # noqa: BLE001
            logger.warning(f"Could not load KB '{kb_id}' for agent {agent_id}, skipping")
            return None
        return {
            "id": kb.id,
            "name": kb.name,
            "description": getattr(kb, "description", None),
            "document_count": getattr(kb, "document_count", 0),
            "status": getattr(kb, "status", "active"),
            "search_type": getattr(kb, "search_type", "semantic"),
            "file_count": (len(kb.source_paths) if kb.source_paths else 0),
            "chunk_count": kb_stats.get("total_chunks", 0),
            "tags": getattr(kb, "tags", []),
            "group": getattr(kb, "group", "Knowledge Bases"),
            "icon": getattr(kb, "icon", "circle-stack"),
            "icon_variant": getattr(kb, "icon_variant", "outline"),
            "icon_color": getattr(kb, "icon_color", "blue"),
            "top_k": getattr(kb, "top_k", 5),
            "similarity_threshold": getattr(kb, "similarity_threshold", 0.3),
            "created_at": kb_stats.get("created_at", ""),
            "updated_at": kb_stats.get("updated_at", ""),
        }

    sem = asyncio.Semaphore(DEFAULT_CONCURRENCY_LIMIT)

    async def _bounded_load_kb(kb_id: str) -> dict | None:
        async with sem:
            return await _load_kb(kb_id)

    results = await asyncio.gather(*(_bounded_load_kb(kb_id) for kb_id in kb_ids))
    knowledge_bases = [r for r in results if r is not None]

    return {
        "agent_id": agent_id,
        "knowledge_bases": knowledge_bases,
        "total_count": len(knowledge_bases),
    }


@router.post("/{agent_id}/kb/{kb_id}/search")
async def search_agent_knowledge_base(
    request: KBSearchRequest,
    agent_id: str = Path(..., description="The agent ID"),
    kb_id: str = Path(..., description="The knowledge base ID"),
    current_user: Auth0User = Depends(get_current_user),
):
    """Search a specific knowledge base available to an agent."""
    # Verify agent exists
    await get_agent_by_id(agent_id)

    # Check if agent has access to this KB via junction table
    from framework.database.connection import get_database

    db = await get_database()
    agent_kb_ids = await db.get_agent_kb_ids(agent_id)

    if not agent_kb_ids:
        raise HTTPException(status_code=404, detail="Agent has no knowledge bases configured")

    if kb_id not in agent_kb_ids:
        raise HTTPException(
            status_code=403,
            detail=f"Agent does not have access to knowledge base '{kb_id}'",
        )

    kb = await get_kb_from_database(kb_id)

    # Build SearchParams and perform search
    from framework.knowledge.search_models import SearchParams

    params = SearchParams(
        limit=request.limit,
        search_type=request.search_type,
        similarity_threshold=request.similarity_threshold,
        enable_query_rewrite=request.enable_query_rewrite or False,
        enable_query_expansion=request.enable_query_expansion or False,
        enable_hyde=request.enable_hyde or False,
        enable_surrounding_chunks=request.enable_surrounding_chunks or False,
        neighboring_chunks_count=request.neighboring_chunks_count or 0,
        enable_mmr=request.enable_mmr or False,
        mmr_lambda=request.mmr_lambda or 0.5,
        metadata_filters=request.metadata_filters,
        filters_sql=request.filters_sql,
        alpha=request.alpha or 0.5,
        rrf_k=request.rrf_k or 60,
        freshness_boost=request.freshness_boost,
        freshness_half_life_days=request.freshness_half_life_days,
        title_alpha=request.title_alpha,
        field_alphas=request.field_alphas,
        rerank=request.rerank,
        reranker_model=request.reranker_model,
    )
    docs = await kb.search(query=request.query, params=params)

    documents = search_documents_payload(docs)
    return {
        "agent_id": agent_id,
        "kb_id": kb_id,
        "query": request.query,
        "documents": documents,
        "total_results": len(documents),
        "search_params": {"limit": request.limit, "similarity_threshold": request.similarity_threshold},
    }


@router.post("/{agent_id}/kb/{kb_id}", status_code=201)
async def assign_kb_to_agent(
    agent_id: str = Path(..., description="The agent ID"),
    kb_id: str = Path(..., description="The knowledge base ID"),
    current_user: Auth0User = Depends(get_current_user),
):
    """Assign a knowledge base to an agent."""
    await get_agent_by_id(agent_id)
    await get_kb_from_database(kb_id)

    from framework.database.connection import get_database

    db = await get_database()
    await db.assign_kb_to_agent(agent_id, kb_id)

    return {"agent_id": agent_id, "kb_id": kb_id, "assigned": True}


@router.delete("/{agent_id}/kb/{kb_id}")
async def unassign_kb_from_agent(
    agent_id: str = Path(..., description="The agent ID"),
    kb_id: str = Path(..., description="The knowledge base ID"),
    current_user: Auth0User = Depends(get_current_user),
):
    """Remove a knowledge base assignment from an agent."""
    await get_agent_by_id(agent_id)

    from framework.database.connection import get_database

    db = await get_database()
    await db.unassign_kb_from_agent(agent_id, kb_id)

    return {"agent_id": agent_id, "kb_id": kb_id, "assigned": False}
