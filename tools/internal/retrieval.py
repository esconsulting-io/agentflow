"""
Retrieval capability tool for agents.

Uses @tool decorator for clean tool integration.
"""

import asyncio
from collections.abc import AsyncGenerator
import time
from typing import Annotated, Any, Literal, cast
import uuid

from pydantic import Field

from config.settings import MAIN_AGENT_NAME
from framework import tool
from framework.exceptions import ToolError
from framework.knowledge.internals.timeout_utils import TimeoutCategory, timeout_manager
from framework.knowledge.kb_lookup import list_knowledge_bases as list_registered_knowledge_bases
from framework.knowledge.knowledge_base import KnowledgeBase
from framework.knowledge.multi_kb_search import search_multiple_kbs
from framework.knowledge.search_models import SearchParams
from framework.logging.enhanced_logger import get_logger
from framework.models.agent_models import RetrievalResult
from framework.security.redaction import redact_text

# Type alias for search type enum - generates proper OpenAI schema enum
SearchType = Literal["semantic", "keyword", "hybrid"]
_SEARCH_TYPES = frozenset({"semantic", "keyword", "hybrid"})
_DEFAULT_RETRIEVAL_LIMIT = 5
_MIN_RETRIEVAL_LIMIT = 1
_MAX_RETRIEVAL_LIMIT = 20
RetrievalLimit = Annotated[
    int,
    Field(ge=_MIN_RETRIEVAL_LIMIT, le=_MAX_RETRIEVAL_LIMIT, description="Maximum result chunks to return."),
]

logger = get_logger()


def _require_query(query: str) -> str:
    if not isinstance(query, str) or not query.strip():
        raise ToolError("query is required.", tool_name="retrieval")
    return query.strip()


def _validate_limit(limit: int) -> int:
    if isinstance(limit, bool) or not isinstance(limit, int):
        raise ToolError("limit must be an integer.", tool_name="retrieval")
    if limit < _MIN_RETRIEVAL_LIMIT or limit > _MAX_RETRIEVAL_LIMIT:
        raise ToolError(
            f"limit must be between {_MIN_RETRIEVAL_LIMIT} and {_MAX_RETRIEVAL_LIMIT}.",
            tool_name="retrieval",
        )
    return limit


def _require_search_type(search_type: str) -> SearchType:
    if not isinstance(search_type, str) or search_type not in _SEARCH_TYPES:
        raise ToolError("search_type must be 'semantic', 'keyword', or 'hybrid'.", tool_name="retrieval")
    return cast(SearchType, search_type)


async def _get_available_kbs(
    kb_filter: list[str] | None = None,
    agent_id: str | None = None,
) -> list[KnowledgeBase]:
    """
    Get available knowledge bases from the database, filtered by agent access
    and optional run-scoped KB allowlist.

    Args:
        kb_filter: Optional list of KB IDs or names to search (from tool parameter)
        agent_id: Optional agent ID to filter by agent's assigned KBs
    """
    from framework.context.tool_context import get_is_tenant_admin, get_knowledge_bases, get_user_id
    from framework.knowledge.access_policy import filter_readable_knowledge_bases

    scoped_ids = get_knowledge_bases()
    if scoped_ids is not None and not scoped_ids:
        return []

    assigned_kb_ids: list[str] = []
    if agent_id:
        from framework.database.connection import get_database

        db = await get_database()
        assigned_kb_ids = await db.get_knowledge_bases(agent_id)

        if not assigned_kb_ids:
            return []
        all_kbs = await list_registered_knowledge_bases(kb_ids=assigned_kb_ids, limit=len(assigned_kb_ids))
    elif scoped_ids is not None or kb_filter:
        # `list_knowledge_bases(kb_ids=...)` matches BOTH the `id` (UUID) and
        # `name` columns via OR — see `framework/knowledge/kb_lookup.py`. So
        # mixed UUIDs and names in `kb_filter` resolve correctly in the same
        # round trip; no need to fall back to fetching all 100 and filtering
        # in Python. The downstream `kb.name in kb_filter` check below then
        # dedups against the same union.
        requested = [*(scoped_ids or []), *(kb_filter or [])]
        all_kbs = await list_registered_knowledge_bases(kb_ids=requested, limit=max(len(requested), 1))
    else:
        all_kbs = await list_registered_knowledge_bases(limit=100)

    if not all_kbs:
        return []

    all_kbs = filter_readable_knowledge_bases(
        all_kbs,
        user_id=get_user_id(),
        is_tenant_admin=get_is_tenant_admin(),
    )

    if scoped_ids is not None:
        all_kbs = [kb for kb in all_kbs if kb.id in scoped_ids]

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
    agent=[MAIN_AGENT_NAME, "JediAgent"],
    label="Search Knowledge Base",
    tags=["retrieval", "capability"],
    group="Agent Capabilities",
    icon="circle_stack",
    description=(
        "Search knowledge bases for relevant information. "
        "Your available KBs are listed in your context with IDs and descriptions. "
        "Pass relevant KB IDs to the knowledge_bases parameter to narrow search scope. "
        "Each result chunk includes a 'source' field like 'kb://<kb_id>/<document_id>' — "
        "if a chunk doesn't have enough context, pass that source URI to read_file() "
        "to fetch the full document."
    ),
    source_type="knowledge",
    evictable=True,
)
async def retrieval(
    query: str,
    knowledge_bases: list[str] | None = None,
    limit: RetrievalLimit = _DEFAULT_RETRIEVAL_LIMIT,
    search_type: SearchType = "hybrid",
) -> AsyncGenerator[RetrievalResult, None]:
    """
    Search knowledge bases for relevant information.

    Args:
        query: Natural language search query.
        knowledge_bases: KB IDs to search. Use your context to pick the most relevant KBs.
        limit: Maximum results to return (default: 5).
        search_type: "semantic", "keyword", or "hybrid" (default: "hybrid").

    Returns:
        AsyncGenerator yielding RetrievalResult with search results.

    Raises:
        ToolError: If retrieval fails after exhausting retries.
    """
    from framework.context.tool_context import get_agent_id

    query = _require_query(query)
    limit = _validate_limit(limit)
    search_type = _require_search_type(search_type)
    agent_id = get_agent_id()

    logger.info(
        f"[Retrieval] Starting: query='{query}', limit={limit}, "
        f"search_type='{search_type}', kb_filter={knowledge_bases}, agent_id={agent_id}"
    )
    start_time = time.time()

    try:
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

        params = SearchParams(
            query=query,
            top_k=limit,
            search_type=search_type,
        )
        result = await timeout_manager.execute_with_timeout(
            search_multiple_kbs,
            category=TimeoutCategory.SEARCH,
            operation="retrieval_tool_search",
            batch_size=len(available_kbs),
            knowledge_bases=available_kbs,
            params=params,
            limit=limit,
        )

        execution_time = time.time() - start_time
        result_count = result.get("total_results", 0)
        logger.info(f"[Retrieval] Completed in {execution_time:.2f}s, found {result_count} results")

        yield RetrievalResult(**result)

    except asyncio.TimeoutError:
        execution_time = time.time() - start_time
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
        safe_error = redact_text(str(e))
        logger.error(
            f"[Retrieval] Failed after {execution_time:.2f}s: {safe_error}",
            exc_info=True,
        )
        raise ToolError(
            f"Retrieval failed: {safe_error}",
            tool_name="retrieval",
            error_type="RETRIEVAL_EXECUTION_ERROR",
            is_retryable=True,
        ) from e


@tool(
    agent=[MAIN_AGENT_NAME, "JediAgent"],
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
            except (AttributeError, ValueError, KeyError) as e:
                safe_error = redact_text(str(e))
                logger.warning(f"Error getting metadata for KB '{kb.name}': {safe_error}")
                kb_list.append(
                    {
                        "id": kb.id,
                        "name": kb.name,
                        "description": kb.description,
                        "error": f"Could not retrieve full metadata: {safe_error}",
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
        safe_error = redact_text(str(e))
        logger.error(f"Error listing knowledge bases: {safe_error}", exc_info=True)
        yield {
            "knowledge_bases": [],
            "total_count": 0,
            "error": f"Failed to list knowledge bases: {safe_error}",
            "timestamp": time.time(),
        }
