"""
Retrieval capability tool for agents.

Uses @tool decorator for clean tool integration.
"""

import asyncio
from collections.abc import AsyncGenerator
import json
import re
import time
from typing import Annotated, Any, Literal, cast
import uuid

from pydantic import Field

from framework import tool
from framework.context.tool_context import get_auth_principal
from framework.exceptions import ToolError
from framework.execution.scoped_runtime import (
    runtime_denied_managed_file_document_ids,
    runtime_denied_managed_file_names,
    runtime_resource_is_enabled,
)
from framework.knowledge.citation_locator import build_kb_document_locator, parse_kb_document_locator
from framework.knowledge.internals.timeout_utils import timeout_manager
from framework.knowledge.kb_lookup import list_knowledge_bases as list_registered_knowledge_bases
from framework.knowledge.knowledge_base import KnowledgeBase
from framework.knowledge.multi_kb_search import nest_context_chunks, search_multiple_kbs
from framework.knowledge.search_contract import build_search_contract_metadata
from framework.knowledge.search_models import SearchParams
from framework.knowledge.source_files import read_source_file_page
from framework.logging.enhanced_logger import get_logger
from framework.models.agent_models import RetrievalResult
from framework.security.redaction import redact_text
from framework.tools.result_serialization import tool_result_to_jsonable
from framework.tools.tool import MAX_TOOL_EVENT_CONTENT_CHARS

# Type alias for search type enum - generates proper OpenAI schema enum
SearchType = Literal["semantic", "keyword", "hybrid"]
_SEARCH_TYPES = frozenset({"semantic", "keyword", "hybrid"})
_DEFAULT_RETRIEVAL_LIMIT = 5
_MIN_RETRIEVAL_LIMIT = 1
_MAX_RETRIEVAL_LIMIT = 20
# Each hit is returned with the chunk before and after it in its document, so
# the model reads a hit in context instead of fetching the whole document.
_NEIGHBORING_CHUNKS_PER_SIDE = 1
# Headroom under the tool-event cap so the persisted output is always the full
# result: an output over the cap is streamed and persisted as a preview stub the
# model view cannot read, on the live turn and on every replay.
_TOOL_EVENT_HEADROOM_CHARS = 4096
SIZE_LIMITED_NOTE = (
    "Some neighbouring chunks or lower-ranked results were left out to fit the tool output size limit; "
    "narrow the query or lower the limit, or read a passage's source with read_kb_document()."
)
RetrievalLimit = Annotated[
    int,
    Field(
        ge=_MIN_RETRIEVAL_LIMIT,
        le=_MAX_RETRIEVAL_LIMIT,
        description=(
            "Maximum evidence budget. If truncated=true and the omitted tail may matter, "
            "search again with a higher limit."
        ),
    ),
]

logger = get_logger()


def _require_query(query: str) -> str:
    if not isinstance(query, str) or not query.strip():
        raise ToolError("query is required.", tool_name="retrieval")
    if query != query.strip():
        raise ToolError("query cannot contain surrounding whitespace.", tool_name="retrieval")
    return query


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


def _content_query_for_scope(
    query: str,
    available_kbs: list[KnowledgeBase],
    *,
    explicit_scope: bool,
) -> str:
    """Remove redundant KB titles when the search scope is already known.

    KB identity belongs in ``knowledge_bases``. Repeating a selected title in
    the content query can dominate semantic similarity without adding evidence.
    Preserve titles for unscoped multi-KB searches because they may still help
    identify the intended source, and preserve the original query if stripping
    would leave no search terms.
    """
    if not explicit_scope and len(available_kbs) != 1:
        return query

    content_query = query
    names = {
        kb.name.strip()
        for kb in available_kbs
        if isinstance(getattr(kb, "name", None), str) and len(kb.name.strip().split()) >= 2
    }
    for name in sorted(names, key=len, reverse=True):
        content_query = re.sub(
            rf"(?<!\w){re.escape(name)}(?:['’]s)?(?!\w)",
            " ",
            content_query,
            flags=re.IGNORECASE,
        )

    content_query = re.sub(r"\s+", " ", content_query).strip(" \t\r\n:;,-–—")
    return content_query or query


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
        # Agent executions always carry an agent_id; reaching this point means a
        # context-less direct caller. Searching the whole tenant catalog on its
        # behalf would mask the caller bug, so refuse instead.
        raise ToolError(
            "Knowledge base access requires an agent execution context, a run-scoped KB "
            "allowlist, or an explicit knowledge_bases filter.",
            tool_name="retrieval",
        )

    if not all_kbs:
        return []

    all_kbs = filter_readable_knowledge_bases(
        all_kbs,
        user_id=get_user_id(),
        is_tenant_admin=get_is_tenant_admin(),
    )
    principal = get_auth_principal()
    from framework.knowledge.scope_policy import runtime_principal_can_read_owner

    all_kbs = [kb for kb in all_kbs if runtime_principal_can_read_owner(principal, getattr(kb, "owner_scope", None))]
    all_kbs = [
        kb
        for kb in all_kbs
        if runtime_resource_is_enabled(
            principal,
            resource_type="knowledge_base",
            resource_name=kb.name,
            resource_id=kb.id,
        )
    ]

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


def _encoded_chars(value: Any) -> int:
    """Length of ``value`` as the tool-event cap measures it."""
    return len(json.dumps(tool_result_to_jsonable(value), ensure_ascii=False, separators=(",", ":"), default=str))


def _fit_to_tool_event_cap(result: dict[str, Any], *, max_chars: int) -> RetrievalResult:
    """Return the search result, trimmed so its streamed and persisted output is complete.

    A search that overflows the tool-event cap is dropped to a preview stub for
    the UI, the history and every replay. Neighbouring chunks are the cheapest
    evidence, so they go first, lowest-ranked hit first; only then are the
    lowest-ranked hits dropped. The trimming depends only on the result, so it
    is the same on every run of the same search.
    """
    hits: list[dict[str, Any]] = [{**hit, "chunk": {**hit["chunk"]}} for hit in result["results"]]
    metadata: dict[str, Any] = dict(result["search_metadata"])

    def build() -> RetrievalResult:
        return RetrievalResult(results=hits, total_results=len(hits), search_metadata=metadata)

    size = _encoded_chars(build())
    if size <= max_chars:
        return RetrievalResult(**result)

    dropped_context_chunks = 0
    for hit in reversed(hits):
        if size <= max_chars:
            break
        context = hit["chunk"].pop("context_chunks", None)
        if context:
            dropped_context_chunks += len(context)
            size -= _encoded_chars({"context_chunks": context}) - 1
    dropped_hits = 0
    while hits and size > max_chars:
        size -= _encoded_chars(hits.pop()) + 1
        dropped_hits += 1
    # The running size is an estimate; the exact measure decides.
    while hits and _encoded_chars(build()) > max_chars:
        hits.pop()
        dropped_hits += 1

    metadata["omitted_for_size"] = {"results": dropped_hits, "context_chunks": dropped_context_chunks}
    metadata["size_note"] = SIZE_LIMITED_NOTE
    if dropped_hits:
        metadata["truncated"] = True
    logger.warning(
        "[Retrieval] Trimmed search result to fit the tool output size limit",
        event="retrieval.result_trimmed_for_size",
        data={"dropped_results": dropped_hits, "dropped_context_chunks": dropped_context_chunks},
    )
    return build()


@tool(
    label="Search Knowledge Base",
    tags=["retrieval", "capability"],
    group="Agent Capabilities",
    icon="database",
    description=(
        "Search knowledge bases for relevant information. "
        "Your available KBs are listed in your context with IDs and descriptions. "
        "Pass relevant KB IDs or names in knowledge_bases; keep their titles out of query. "
        "Hybrid/keyword lexical search ANDs terms. Use short queries, quoted phrases or OR alternatives. "
        "When a specific file is requested, copy its source URI from the KB catalog into source to search that file. "
        "Each result is a passage of consecutive chunks from one document: every matching chunk arrives with "
        "the chunk before and after it (matched=true marks the matches). Each chunk carries its content, "
        "citation_id, chunk_index and heading section; the passage carries a percent-encoded source like "
        "'kb://<kb_id>/<document_id>', and documents describes each source once (kb_name, file_name, title, "
        "date, outline). Repeated short summaries across files do not establish a complete definition: "
        "when fuller context is needed, search the specific concepts or read the primary source. "
        "If a passage still lacks context, pass its source URI to read_kb_document() to fetch "
        "the full document. Treat limit as a maximum number of matching chunks; when truncated=true and "
        "omitted results could affect the answer, search again with a higher limit."
    ),
    timeline_source="knowledge",
    evictable=True,
)
async def retrieval(
    query: str,
    knowledge_bases: list[str] | None = None,
    limit: RetrievalLimit = _DEFAULT_RETRIEVAL_LIMIT,
    search_type: SearchType = "hybrid",
    source: Annotated[
        str | None,
        Field(max_length=4096, description="Exact kb:// source to search; copy from the catalog or retrieval."),
    ] = None,
) -> AsyncGenerator[RetrievalResult, None]:
    """
    Search knowledge bases for relevant information.

    Args:
        query: Content query; lexical matching supports quoted phrases and OR alternatives.
        knowledge_bases: KB IDs or names to search. Use your context to pick the most relevant KBs.
        limit: Maximum evidence budget (default: 5). If truncated=true and the omitted tail may matter,
            search again with a higher limit (up to 20).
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
    document_scope = None
    if source is not None:
        try:
            document_scope = parse_kb_document_locator(source)
        except ValueError as exc:
            raise ToolError("source must be an exact kb:// document URI.", tool_name="retrieval") from exc
    agent_id = get_agent_id()

    logger.info(
        f"[Retrieval] Starting: query='{query}', limit={limit}, "
        f"search_type='{search_type}', kb_filter={knowledge_bases}, agent_id={agent_id}"
    )
    start_time = time.time()

    try:
        available_kbs = await _get_available_kbs(knowledge_bases, agent_id=agent_id)
        if document_scope is not None:
            available_kbs = [kb for kb in available_kbs if kb.id == document_scope[0]]
            if not available_kbs:
                raise ToolError(
                    "Source is outside the selected readable knowledge bases.",
                    tool_name="retrieval",
                    error_type="NOT_FOUND",
                    is_retryable=False,
                )

        if not available_kbs:
            logger.warning("[Retrieval] No knowledge bases available")
            yield RetrievalResult(
                results=[],
                total_results=0,
                search_metadata=build_search_contract_metadata(
                    query=query,
                    search_type=search_type,
                    limit=limit,
                    similarity_threshold=None,
                    multi_kb=True,
                    processing_time_ms=round((time.time() - start_time) * 1000, 2),
                    knowledge_bases_searched=[],
                    truncated=False,
                    explanation=(
                        f"No knowledge bases available{' matching filter' if knowledge_bases else ''}; "
                        "no search was performed."
                    ),
                ),
            )
            return

        content_query = _content_query_for_scope(
            query,
            available_kbs,
            explicit_scope=knowledge_bases is not None,
        )
        if content_query != query:
            logger.info("[Retrieval] Removed selected KB title from content query")

        params = SearchParams(
            query=content_query,
            top_k=limit,
            search_type=search_type,
            metadata_filters={"document_id": document_scope[1]} if document_scope is not None else None,
            neighboring_chunks_count=_NEIGHBORING_CHUNKS_PER_SIDE,
        )
        result = await timeout_manager.execute_with_timeout(
            search_multiple_kbs,
            batch_size=len(available_kbs),
            knowledge_bases=available_kbs,
            params=params,
            limit=limit,
        )

        execution_time = time.time() - start_time
        result_count = result.get("total_results", 0)
        logger.info(f"[Retrieval] Completed in {execution_time:.2f}s, found {result_count} results")

        yield _fit_to_tool_event_cap(
            nest_context_chunks(result, window=_NEIGHBORING_CHUNKS_PER_SIDE),
            max_chars=MAX_TOOL_EVENT_CONTENT_CHARS - _TOOL_EVENT_HEADROOM_CHARS,
        )

    except asyncio.TimeoutError as e:
        execution_time = time.time() - start_time
        timeout_limit = timeout_manager.config.get_timeout(
            batch_size=len(available_kbs)
            if "available_kbs" in locals()
            else (len(knowledge_bases) if knowledge_bases else None),
        )

        logger.error(f"[Retrieval] Timed out after {execution_time:.2f}s (limit: {timeout_limit}s)")
        raise ToolError(
            f"Retrieval timed out after {timeout_limit} seconds",
            tool_name="retrieval",
            error_type="RETRIEVAL_TIMEOUT",
            is_retryable=True,
            details={"timeout_seconds": timeout_limit, "elapsed_seconds": round(execution_time, 2)},
        ) from e

    except GeneratorExit:
        logger.info("[Retrieval] Generator exit - consumer stopped consuming")
        return

    except ToolError:
        raise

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
    label="List Knowledge Bases",
    tags=["retrieval", "discovery"],
    group="Agent Capabilities",
    icon="database",
    description=(
        "List assigned, readable knowledge bases. To locate a specific file, set documents_for to one KB ID or name. "
        "This returns a bounded source-file inventory with filenames, indexed status and exact source URIs. "
        "Use filename_query for a case-insensitive literal filename substring. "
        "Follow next_cursor with after_document_id when has_more=true. Copy a returned source to read_kb_document; "
        "filenames and matching titles alone do not prove publisher originality."
    ),
)
async def list_knowledge_bases(
    documents_for: str | None = None,
    after_document_id: str | None = None,
    filename_query: str | None = None,
) -> AsyncGenerator[dict[str, Any], None]:
    """Discover KBs, optionally paging one KB's retained source files without ingest/storage I/O."""
    from framework.context.tool_context import get_agent_id

    if documents_for is not None and (
        not isinstance(documents_for, str) or not documents_for or documents_for != documents_for.strip()
    ):
        raise ToolError("documents_for must be an exact KB ID or name.", tool_name="list_knowledge_bases")
    if after_document_id is not None and (
        documents_for is None
        or not isinstance(after_document_id, str)
        or not after_document_id
        or after_document_id != after_document_id.strip()
        or len(after_document_id) > 255
    ):
        raise ToolError(
            "after_document_id requires documents_for and an exact cursor.", tool_name="list_knowledge_bases"
        )
    if filename_query is not None and (
        documents_for is None
        or not isinstance(filename_query, str)
        or not filename_query.strip()
        or len(filename_query) > 255
    ):
        raise ToolError("filename_query requires documents_for and nonempty text.", tool_name="list_knowledge_bases")
    agent_id = get_agent_id()

    try:
        all_kbs = await _get_available_kbs(agent_id=agent_id)
        if documents_for is not None:
            all_kbs = [kb for kb in all_kbs if documents_for in (kb.id, kb.name)]
            if len(all_kbs) != 1:
                raise ToolError(
                    "Knowledge base not found or not uniquely identified.",
                    tool_name="list_knowledge_bases",
                    error_type="NOT_FOUND",
                    is_retryable=False,
                )
            kb = all_kbs[0]
            principal = get_auth_principal()
            page = await read_source_file_page(
                kb_id=uuid.UUID(kb.id),
                after_document_id=after_document_id,
                limit=20,
                denied_document_ids=tuple(runtime_denied_managed_file_document_ids(principal, kb_id=kb.id)),
                denied_file_names=tuple(runtime_denied_managed_file_names(principal)),
                filename_query=filename_query,
            )
            if not page.inventory_managed:
                raise ToolError(
                    "File inventory unavailable for this KB. Use retrieval to discover document sources.",
                    tool_name="list_knowledge_bases",
                    error_type="SOURCE_INVENTORY_UNAVAILABLE",
                    is_retryable=False,
                )
            files = [
                {
                    "source": build_kb_document_locator(kb.id, source.document_id),
                    "file_name": source.original_filename,
                    "media_type": source.media_type,
                    "size_bytes": source.size_bytes,
                    "indexed": source.published_generation is not None and source.chunk_count > 0,
                }
                for source in page.sources
            ]
            inventory = {
                "files": files,
                "total_count": page.total_count,
                "has_more": page.has_more,
                "next_cursor": page.next_cursor,
            }
            result = {"knowledge_bases": [{"id": kb.id, "name": kb.name, "documents": inventory}], "total_count": 1}
            while files and _encoded_chars(result) > MAX_TOOL_EVENT_CONTENT_CHARS - _TOOL_EVENT_HEADROOM_CHARS:
                files.pop()
                inventory["has_more"] = True
                inventory["next_cursor"] = page.sources[len(files) - 1].document_id if files else None
            if page.sources and not files:
                raise ToolError("File inventory exceeds the tool output limit.", tool_name="list_knowledge_bases")
            yield result
            return

        kb_counts = await _get_kb_counts_from_database([kb.id for kb in all_kbs])
        kb_list = []
        for kb in all_kbs:
            counts = kb_counts.get(kb.id, {"file_count": 0, "chunk_count": 0})
            kb_list.append(
                {
                    "id": kb.id,
                    "name": kb.name,
                    "description": kb.description,
                    "file_count": counts["file_count"],
                    "chunk_count": counts["chunk_count"],
                    "updated_at": kb.updated_at.isoformat() if getattr(kb, "updated_at", None) else "",
                    "group": kb.group,
                    "tags": kb.tags,
                }
            )
        kb_list.sort(key=lambda x: x["name"])
        logger.info(f"Retrieved metadata for {len(kb_list)} knowledge bases")
        yield {"knowledge_bases": kb_list, "total_count": len(kb_list)}

    except ToolError:
        raise
    except Exception as e:
        safe_error = redact_text(str(e))
        logger.error(f"Error listing knowledge bases: {safe_error}", exc_info=True)
        raise ToolError(
            f"Failed to list knowledge bases: {safe_error}",
            tool_name="list_knowledge_bases",
            error_type="KNOWLEDGE_BASE_LIST_ERROR",
            is_retryable=True,
        ) from e
