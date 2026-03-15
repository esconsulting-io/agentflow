"""
Retrieval capability tool for agents.

Uses @tool decorator for clean tool integration.
"""

import asyncio
import time
import uuid
from collections.abc import AsyncGenerator
from typing import Any, Literal

from framework import tool

# Type alias for search type enum - generates proper OpenAI schema enum
SearchType = Literal["semantic", "keyword", "hybrid"]
from framework.exceptions import ToolError
from framework.knowledge.knowledge_base import KnowledgeBase
from framework.knowledge.multi_kb_search import search_multiple_kbs
from framework.logging.enhanced_logger import get_logger
from framework.models.agent_models import RetrievalResult

logger = get_logger()


async def _get_available_kbs(
    kb_filter: list[str] | None = None,
    agent_id: str | None = None,
) -> list[KnowledgeBase]:
    """
    Get available knowledge bases, filtered by agent access and optional ID/name filter.

    Args:
        kb_filter: Optional list of KB IDs or names to search (from tool parameter)
        agent_id: Optional agent ID to filter by agent's assigned KBs

    Tries in-memory registry first, falls back to database if empty.
    If agent_id is provided, only returns KBs assigned to that agent.
    """
    # Try in-memory registry first (fast path)
    all_kbs = KnowledgeBase.list()

    # If registry is empty, load from database
    if not all_kbs:
        logger.info("KB registry empty, loading from database...")
        from app.endpoints.knowledge_bases.helpers import list_kbs_from_database

        all_kbs = await list_kbs_from_database(limit=100)

    if not all_kbs:
        return []

    # Filter by agent's assigned KBs if agent_id is provided
    if agent_id:
        from framework.database.connection import get_database

        db = await get_database()
        assigned_kb_ids = await db.get_agent_kb_ids(agent_id)

        if assigned_kb_ids:
            # Filter to only KBs assigned to this agent
            all_kbs = [kb for kb in all_kbs if kb.id in assigned_kb_ids]
            logger.debug(f"Filtered to {len(all_kbs)} KBs assigned to agent {agent_id}")
        else:
            # No KBs assigned to agent - check if there are any public KBs
            # If agent has no specific assignments, allow access to public KBs only
            public_kbs = [kb for kb in all_kbs if getattr(kb, "is_public", False)]
            if public_kbs:
                all_kbs = public_kbs
                logger.debug(f"Agent {agent_id} has no KB assignments, using {len(public_kbs)} public KBs")
            else:
                logger.warning(f"Agent {agent_id} has no KB assignments and no public KBs available")
                return []

    # Further filter if specific KBs requested
    if kb_filter:
        all_kbs = [kb for kb in all_kbs if kb.id in kb_filter or kb.name in kb_filter]

    return all_kbs


async def _get_kb_counts_from_database(kb_ids: list[str]) -> dict[str, dict[str, int]]:
    """Return authoritative file/chunk counts per KB from kb_documents."""
    if not kb_ids:
        return {}

    import sqlalchemy as sa

    from framework.database.connection import get_database
    from framework.database.migration_models import KBDocumentModel

    kb_uuid_ids: list[uuid.UUID] = []
    for kb_id in kb_ids:
        try:
            kb_uuid_ids.append(uuid.UUID(str(kb_id)))
        except ValueError:
            logger.warning(f"Skipping KB with invalid UUID format while counting documents: {kb_id}")

    if not kb_uuid_ids:
        return {}

    db = await get_database()
    async with db.async_session_factory() as session:
        result = await session.execute(
            sa.select(
                KBDocumentModel.kb_id,
                sa.func.count().label("chunk_count"),
                sa.func.count(sa.distinct(KBDocumentModel.source_file)).label("file_count"),
            )
            .where(KBDocumentModel.kb_id.in_(kb_uuid_ids))
            .group_by(KBDocumentModel.kb_id)
        )
        rows = result.all()

    counts_by_kb: dict[str, dict[str, int]] = {}
    for kb_uuid, chunk_count, file_count in rows:
        counts_by_kb[str(kb_uuid)] = {
            "chunk_count": int(chunk_count or 0),
            "file_count": int(file_count or 0),
        }

    return counts_by_kb


@tool(
    agent="MainAgent",
    label="Search Knowledge Base",
    tags=["retrieval", "capability"],
    group="Agent Capabilities",
    icon="circle_stack",
    description="Search configured knowledge bases for relevant information",
    source_type="knowledge",
)
async def retrieval(
    query: str,
    knowledge_bases: list[str] | None = None,
    limit: int = 5,
    search_type: SearchType = "hybrid",
    similarity_threshold: float | None = None,
    enable_query_rewrite: bool = False,
    enable_query_expansion: bool = False,
    enable_hyde: bool = False,
    enable_surrounding_chunks: bool = False,
    neighboring_chunks_count: int = 0,
    enable_mmr: bool = True,
    mmr_lambda: float = 0.5,
    metadata_filters: dict[str, Any] | None = None,
    **kwargs,
) -> AsyncGenerator[RetrievalResult, None]:
    """
    Search knowledge bases for relevant information using advanced search capabilities.

    This tool searches across configured knowledge bases, returning results
    ranked by relevance using RRF (Reciprocal Rank Fusion) for multi-KB queries.

    Args:
        query: The search query string. Should be a natural language question or topic.
        knowledge_bases: Optional list of KB IDs or names to search. If None, searches all.
        limit: Maximum number of results to return (default: 5).
        search_type: Type of search - "semantic", "keyword", or "hybrid" (default: "hybrid").
        similarity_threshold: Minimum similarity score for semantic results (0.0-1.0).
        enable_query_rewrite: Enable LLM-powered query rewriting (default: False).
        enable_query_expansion: Expand query with related terms (default: False).
        enable_hyde: Use HyDE technique for better semantic matching (default: False).
        enable_surrounding_chunks: Include neighboring chunks for context (default: False).
        neighboring_chunks_count: Number of neighboring chunks to include (default: 0).
        enable_mmr: Enable MMR for result diversification (default: True).
        mmr_lambda: Diversity control (0.0=diversity, 1.0=relevance, default: 0.5).
        metadata_filters: Filters for document metadata.
        **kwargs: Additional search parameters (rerank, rrf_k, alpha).

    Returns:
        AsyncGenerator yielding RetrievalResult with search results.

    Raises:
        ToolError: If retrieval fails after exhausting retries.
    """
    # Get agent_id from context for KB access filtering
    from framework.context.tool_context import get_agent_id

    agent_id = get_agent_id()

    logger.info(
        f"[Retrieval] Starting: query='{query}', limit={limit}, "
        f"search_type='{search_type}', kb_filter={knowledge_bases}, agent_id={agent_id}"
    )
    start_time = time.time()

    try:
        # Get available knowledge bases (filtered by agent's assigned KBs)
        available_kbs = await _get_available_kbs(knowledge_bases, agent_id=agent_id)

        if not available_kbs:
            logger.warning("[Retrieval] No knowledge bases available")
            yield RetrievalResult(
                results=[],
                total_results=0,
                search_metadata={
                    "query": query,
                    "search_type": search_type,
                    "limit": limit,
                    "explanation": f"No knowledge bases available{' matching filter' if knowledge_bases else ''}",
                    "processing_time_ms": round((time.time() - start_time) * 1000, 2),
                    "knowledge_bases_searched": [],
                },
            )
            return

        # Use the shared multi-KB search utility
        from framework.knowledge.internals.timeout_utils import (
            TimeoutCategory,
            timeout_manager,
        )

        result = await timeout_manager.execute_with_timeout(
            search_multiple_kbs,
            category=TimeoutCategory.SEARCH,
            operation="retrieval_tool_search",
            batch_size=len(available_kbs),
            # Search parameters
            query=query,
            knowledge_bases=available_kbs,
            limit=limit,
            search_type=search_type,
            similarity_threshold=similarity_threshold,
            enable_query_rewrite=enable_query_rewrite,
            enable_query_expansion=enable_query_expansion,
            enable_hyde=enable_hyde,
            enable_surrounding_chunks=enable_surrounding_chunks,
            neighboring_chunks_count=neighboring_chunks_count,
            enable_mmr=enable_mmr,
            mmr_lambda=mmr_lambda,
            metadata_filters=metadata_filters,
            # Pass through advanced parameters from kwargs
            rerank=kwargs.get("rerank"),
            rrf_k=kwargs.get("rrf_k"),
            alpha=kwargs.get("alpha"),
        )

        execution_time = time.time() - start_time
        result_count = result.get("total_results", 0)
        logger.info(f"[Retrieval] Completed in {execution_time:.2f}s, found {result_count} results")

        yield RetrievalResult(**result)

    except asyncio.TimeoutError:
        execution_time = time.time() - start_time
        from framework.knowledge.internals.timeout_utils import (
            TimeoutCategory,
            timeout_manager,
        )

        timeout_limit = timeout_manager.config.get_timeout(
            TimeoutCategory.SEARCH,
            "retrieval_tool_search",
            batch_size=len(available_kbs)
            if "available_kbs" in locals()
            else (len(knowledge_bases) if knowledge_bases else None),
        )

        logger.error(f"[Retrieval] Timed out after {execution_time:.2f}s (limit: {timeout_limit}s)")

        yield RetrievalResult(
            results=[],
            total_results=0,
            search_metadata={
                "query": query,
                "search_type": search_type,
                "limit": limit,
                "explanation": f"Retrieval timed out after {timeout_limit} seconds",
                "processing_time_ms": round(execution_time * 1000, 2),
                "knowledge_bases_searched": [],
                "error": f"Timeout after {timeout_limit} seconds",
                "error_type": "TimeoutError",
            },
        )

    except GeneratorExit:
        logger.info("[Retrieval] Generator exit - consumer stopped consuming")
        return

    except Exception as e:
        execution_time = time.time() - start_time
        logger.error(
            f"[Retrieval] Failed after {execution_time:.2f}s: {e}",
            exc_info=True,
        )
        raise ToolError(
            f"Retrieval failed: {str(e)}",
            tool_name="retrieval",
            error_type="RETRIEVAL_EXECUTION_ERROR",
            is_retryable=True,
        ) from e


@tool(
    agent="MainAgent",
    label="List Knowledge Bases",
    tags=["retrieval", "discovery"],
    group="Agent Capabilities",
    icon="circle_stack",
    description="List available knowledge bases with metadata for targeted searching",
)
async def list_knowledge_bases() -> AsyncGenerator[dict[str, Any], None]:
    """
    List all available knowledge bases with metadata for discovery.

    Use this to identify relevant knowledge bases before calling the
    retrieval tool with specific knowledge_bases parameter.

    Returns:
        AsyncGenerator yielding dict with knowledge_bases list and metadata.
    """
    # Get agent_id from context for KB access filtering
    from framework.context.tool_context import get_agent_id

    agent_id = get_agent_id()

    try:
        all_kbs = await _get_available_kbs(agent_id=agent_id)
        kb_counts = await _get_kb_counts_from_database([kb.id for kb in all_kbs])

        kb_list = []
        for kb in all_kbs:
            try:
                counts = kb_counts.get(kb.id, {"file_count": 0, "chunk_count": 0})

                kb_list.append(
                    {
                        "id": kb.id,
                        "name": kb.name,
                        "description": kb.description,
                        "file_count": counts["file_count"],
                        "chunk_count": counts["chunk_count"],
                        "updated_at": kb.updated_at.isoformat() if getattr(kb, "updated_at", None) else "",
                        "vector_db_type": kb.vector_db_type,
                        "enable_reranking": bool(kb.reranker_model),
                        "enable_contextual_retrieval": bool(kb.contextual_model),
                        "group": kb.group,
                        "tags": kb.tags,
                    }
                )
            except Exception as e:
                logger.warning(f"Error getting metadata for KB '{kb.name}': {e}")
                kb_list.append(
                    {
                        "id": kb.id,
                        "name": kb.name,
                        "description": kb.description,
                        "error": f"Could not retrieve full metadata: {str(e)}",
                    }
                )

        kb_list.sort(key=lambda x: x.get("name", ""))

        logger.info(f"Retrieved metadata for {len(kb_list)} knowledge bases")
        yield {
            "knowledge_bases": kb_list,
            "total_count": len(kb_list),
            "timestamp": time.time(),
        }

    except Exception as e:
        logger.error(f"Error listing knowledge bases: {e}", exc_info=True)
        yield {
            "knowledge_bases": [],
            "total_count": 0,
            "error": f"Failed to list knowledge bases: {str(e)}",
            "timestamp": time.time(),
        }
