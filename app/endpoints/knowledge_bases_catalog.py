"""
Per-agent knowledge base assignment + scoped search endpoints.

Mirrors ``app/endpoints/skills.py`` and ``app/endpoints/artifact_types.py``
(list / attach / detach). Adds the agent-scoped search route since KB has
content semantics skills/artifacts don't.

Catalog CRUD + content operations (upload, refresh, document management,
unscoped search) live under ``/knowledge-bases/*`` in
``app/endpoints/knowledge_bases/``.
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Path
from pydantic import BaseModel, Field, model_validator

from app.endpoints.knowledge_bases.helpers import (
    get_kb_from_database,
    resolve_history_for_rewrite,
)
from app.endpoints.knowledge_bases.serialization import search_documents_payload
from app.endpoints.shared import MessageResponse, get_agent_by_id
from framework.database.connection import get_database
from framework.knowledge.search_models import SearchParams
from framework.knowledge_bases import KnowledgeBase, get_knowledge_base
from framework.middleware.auth0_middleware import Auth0User, get_current_user
from framework.prompts.block_registry import invalidate_tenant_prompt_block_cache

router = APIRouter(tags=["knowledge-bases"])


class KBSearchRequest(BaseModel):
    query: str = Field(min_length=1)
    limit: int = 10
    similarity_threshold: float = 0.3
    search_type: str = "hybrid"
    enable_query_rewrite: bool | None = None
    enable_query_expansion: bool = False
    enable_hyde: bool = False
    enable_surrounding_chunks: bool = False
    neighboring_chunks_count: int = 1
    enable_mmr: bool = False
    mmr_lambda: float = 0.7
    metadata_filters: dict | None = None
    filters_sql: str | None = None
    alpha: float | None = None
    rrf_k: int | None = None
    freshness_boost: float | None = None
    freshness_half_life_days: float | None = None
    title_alpha: float | None = None
    field_alphas: dict | None = None
    rerank: bool | None = None
    conversation_id: str | None = None

    @model_validator(mode="after")
    def _reject_raw_sql_filters(self) -> KBSearchRequest:
        if self.filters_sql:
            if self.filters_sql.strip():
                raise ValueError("filters_sql is no longer supported; use metadata_filters instead")
            self.filters_sql = None
        return self


def _kb_to_dict(kb: KnowledgeBase) -> dict:
    return {"id": kb.id, "name": kb.name, "description": kb.description}


@router.get(
    "/agents/{id}/knowledge-bases",
    summary="List Agent Knowledge Bases",
    dependencies=[Depends(get_current_user)],
)
async def get_agent_knowledge_bases(id: str = Path(..., description="The agent ID")):
    agent = await get_agent_by_id(id)
    return [_kb_to_dict(kb) for kb in await agent.list_knowledge_bases()]


@router.post(
    "/agents/{id}/knowledge-bases/{knowledge_base_id}",
    summary="Attach Knowledge Base to Agent",
    response_model=MessageResponse,
)
async def attach_knowledge_base_to_agent(
    id: str = Path(..., description="The agent ID"),
    knowledge_base_id: str = Path(..., description="Knowledge base ID"),
    current_user: Auth0User = Depends(get_current_user),
):
    await get_agent_by_id(id)
    db = await get_database()
    if await get_knowledge_base(db, knowledge_base_id) is None:
        raise HTTPException(status_code=404, detail=f"Knowledge base '{knowledge_base_id}' not found")
    await db.assign_knowledge_base(id, knowledge_base_id)
    invalidate_tenant_prompt_block_cache(current_user.tenant_name)
    return MessageResponse(message=f"Knowledge base '{knowledge_base_id}' attached to agent '{id}'")


@router.delete(
    "/agents/{id}/knowledge-bases/{knowledge_base_id}",
    summary="Detach Knowledge Base from Agent",
    response_model=MessageResponse,
)
async def detach_knowledge_base_from_agent(
    id: str = Path(..., description="The agent ID"),
    knowledge_base_id: str = Path(..., description="Knowledge base ID"),
    current_user: Auth0User = Depends(get_current_user),
):
    await get_agent_by_id(id)
    db = await get_database()
    removed = await db.unassign_knowledge_base(id, knowledge_base_id)
    if not removed:
        raise HTTPException(
            status_code=404,
            detail=f"Knowledge base '{knowledge_base_id}' not assigned to agent '{id}'",
        )
    invalidate_tenant_prompt_block_cache(current_user.tenant_name)
    return MessageResponse(message=f"Knowledge base '{knowledge_base_id}' detached from agent '{id}'")


@router.post(
    "/agents/{id}/knowledge-bases/{knowledge_base_id}/search",
    summary="Search a Knowledge Base scoped to an Agent",
)
async def search_agent_knowledge_base(
    request: KBSearchRequest,
    id: str = Path(..., description="The agent ID"),
    knowledge_base_id: str = Path(..., description="Knowledge base ID"),
    _user: Auth0User = Depends(get_current_user),
):
    await get_agent_by_id(id)
    db = await get_database()
    assigned = await db.get_knowledge_bases(id)
    if knowledge_base_id not in assigned:
        raise HTTPException(
            status_code=403,
            detail=f"Agent does not have access to knowledge base '{knowledge_base_id}'",
        )

    kb = await get_kb_from_database(knowledge_base_id)
    history = await resolve_history_for_rewrite(
        conversation_id=request.conversation_id,
        enable_query_rewrite=bool(request.enable_query_rewrite),
    )
    params = SearchParams(
        limit=request.limit,
        search_type=request.search_type,
        similarity_threshold=request.similarity_threshold,
        enable_query_rewrite=request.enable_query_rewrite or False,
        enable_query_expansion=request.enable_query_expansion,
        enable_hyde=request.enable_hyde,
        enable_surrounding_chunks=request.enable_surrounding_chunks,
        neighboring_chunks_count=request.neighboring_chunks_count,
        enable_mmr=request.enable_mmr,
        mmr_lambda=request.mmr_lambda,
        metadata_filters=request.metadata_filters,
        filters_sql=request.filters_sql,
        alpha=request.alpha if request.alpha is not None else 0.5,
        rrf_k=request.rrf_k if request.rrf_k is not None else 60,
        freshness_boost=request.freshness_boost,
        freshness_half_life_days=request.freshness_half_life_days,
        title_alpha=request.title_alpha,
        field_alphas=request.field_alphas,
        rerank=request.rerank,
        conversation_history=history,
    )
    docs = await kb.search(query=request.query, params=params)
    documents = search_documents_payload(docs)
    return {
        "agent_id": id,
        "knowledge_base_id": knowledge_base_id,
        "query": request.query,
        "documents": documents,
        "total_results": len(documents),
    }
