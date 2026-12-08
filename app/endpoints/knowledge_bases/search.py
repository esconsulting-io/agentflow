import asyncio

from fastapi import Depends, Request, status
import sqlalchemy as sa

from app.api_errors import ApiError, api_error_responses
from app.endpoints.knowledge_bases import router
from app.endpoints.knowledge_bases.authorization import (
    KnowledgeBaseIdPath,
    get_authorized_kb_from_database,
    resolve_history_for_rewrite,
    selected_knowledge_base_operation_scope,
)
from app.endpoints.knowledge_bases.catalog_access import knowledge_base_catalog_access
from app.endpoints.knowledge_bases.response_models import KnowledgeBaseSearchResponse
from app.endpoints.knowledge_bases.serialization import document_to_chunk, search_documents_payload
from app.middleware.auth0_middleware import AuthenticatedPrincipal, get_current_user
from app.schemas.knowledge_bases import KBSearchRequest, MultiKBSearchRequest
from config.settings import DEFAULT_CONCURRENCY_LIMIT
from framework.budget.context import budget_context_scope
from framework.database.connection import get_async_session
from framework.database.migration_models import KnowledgeBaseModel
from framework.error_codes import ErrorCode
from framework.knowledge.exceptions import SearchError
from framework.knowledge.internals.timeout_utils import TimeoutConfig
from framework.knowledge.kb_lookup import resolve_knowledge_base_record
from framework.knowledge.knowledge_base import KnowledgeBase
from framework.knowledge.multi_kb_search import search_knowledge_bases, search_multiple_kbs
from framework.knowledge.search_contract import build_search_contract_metadata, score_kind_for_search


def _search_invalid(exc: TypeError | ValueError) -> ApiError:
    return ApiError(status.HTTP_422_UNPROCESSABLE_ENTITY, ErrorCode.KNOWLEDGE_BASE_SEARCH_INVALID, str(exc))


def _search_timed_out() -> ApiError:
    return ApiError(
        status.HTTP_504_GATEWAY_TIMEOUT, ErrorCode.KNOWLEDGE_BASE_SEARCH_TIMEOUT, "Knowledge base search timed out."
    )


def _search_failed(exc: SearchError) -> ApiError:
    return ApiError(status.HTTP_500_INTERNAL_SERVER_ERROR, ErrorCode.KNOWLEDGE_BASE_SEARCH_FAILED, exc.message)


def _knowledge_bases_unavailable() -> ApiError:
    return ApiError(
        status.HTTP_404_NOT_FOUND,
        ErrorCode.KNOWLEDGE_BASES_UNAVAILABLE,
        "One or more selected knowledge bases are unavailable.",
    )


@router.post(
    "/{knowledge_base_id}/search",
    response_model=KnowledgeBaseSearchResponse,
    summary="Search Knowledge Base",
    description="Search a specific knowledge base using various search methods and parameters",
    response_description="Search results with documents, metadata, and search statistics",
    responses={
        200: {
            "description": "Search completed successfully",
            "content": {
                "application/json": {
                    "example": {
                        "documents": [
                            {
                                "id": ("123e4567-e89b-12d3-a456-426614174000:123e4567-e89b-12d3-a456-426614174000:0:0"),
                                "content": "Example document content...",
                                "metadata": {
                                    "source_file": "example.pdf",
                                    "chunk_index": 0,
                                    "score_kind": "rrf",
                                },
                                "score": 0.0328,
                                "score_kind": "rrf",
                                "citation_id": (
                                    "123e4567-e89b-12d3-a456-426614174000:123e4567-e89b-12d3-a456-426614174000:0:0"
                                ),
                            }
                        ],
                        "total_results": 5,
                        "search_metadata": {
                            "query": "example search",
                            "search_type": "hybrid",
                            "limit": 10,
                            "similarity_threshold": 0.1,
                            "score_kind": "rrf",
                            "threshold_applied_to": "semantic_branch",
                            "explanation": (
                                "Fused rank (RRF); the similarity threshold gates only the semantic branch, "
                                "so lexical matches can still appear."
                            ),
                        },
                    }
                }
            },
        },
        **api_error_responses(403, 404, 422, 500, 504),
    },
)
async def search_knowledge_base(
    http_request: Request,
    search_request: KBSearchRequest,
    knowledge_base_id: KnowledgeBaseIdPath,
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
) -> KnowledgeBaseSearchResponse:
    """
    Search a knowledge base for relevant documents.

    This endpoint provides comprehensive search capabilities including:
    - **Semantic search**: Uses embeddings to find semantically similar content
    - **Keyword search**: Uses lexical full-text ranking for exact term matching
    - **Hybrid search**: Combines semantic and keyword search for best results
    - **Advanced features**: Query rewriting, HyDE, surrounding chunks, and more

    Search results are ranked by relevance and can be filtered using metadata
    with metadata filters for precise control over returned documents.
    """
    _, current_user = await selected_knowledge_base_operation_scope(http_request, current_user)
    kb = await get_authorized_kb_from_database(str(knowledge_base_id), current_user, request=http_request)

    history_for_rewrite = await resolve_history_for_rewrite(
        conversation_id=search_request.conversation_id,
        enable_query_rewrite=bool(search_request.enable_query_rewrite),
        user_id=current_user.user_id,
    )
    try:
        params = search_request.to_search_params(conversation_history=history_for_rewrite)
        with budget_context_scope(current_user.runtime_budget_context):
            async with asyncio.timeout(TimeoutConfig().get_timeout(1)):
                search = await search_knowledge_bases([kb], params, limit=params.top_k)
    except (TypeError, ValueError) as e:
        raise _search_invalid(e) from e
    except TimeoutError as e:
        raise _search_timed_out() from e
    except SearchError as e:
        raise _search_failed(e) from e

    score_kind = score_kind_for_search(search_request.search_type)
    documents = search_documents_payload(
        search.documents,
        kb_id=kb.id,
        score_kind=score_kind,
        default_source_type=getattr(kb, "source_type", None),
    )
    return KnowledgeBaseSearchResponse.model_validate(
        {
            "documents": documents,
            "total_results": len(documents),
            "search_metadata": build_search_contract_metadata(
                query=search_request.query,
                search_type=search_request.search_type,
                limit=search_request.limit,
                similarity_threshold=search_request.similarity_threshold,
                knowledge_bases_searched=[kb.name],
            ),
        }
    )


@router.post(
    "/search",
    response_model=KnowledgeBaseSearchResponse,
    summary="Search Multiple Knowledge Bases",
    description="Search across multiple knowledge bases and return a single ranked result set",
    responses=api_error_responses(403, 404, 422, 500, 504),
)
async def search_multiple_knowledge_bases(
    http_request: Request,
    search_request: MultiKBSearchRequest,
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
) -> KnowledgeBaseSearchResponse:
    """Search the selected knowledge bases and return one fused, ranked result set.

    Every selected KB must be readable, active and available (tenant admins may also search unavailable KBs);
    otherwise the whole request is 404 without naming which KB caused it.
    """
    _, current_user = await selected_knowledge_base_operation_scope(http_request, current_user)
    kb_ids = [str(kb_id) for kb_id in search_request.kb_ids]
    access = await knowledge_base_catalog_access(http_request, current_user)
    async with get_async_session() as session:
        # The SQL fragment comes only from the shared authorization builder.
        # codeql[py/sql-injection]
        statement = sa.select(KnowledgeBaseModel).from_statement(
            sa.text(f"""
            SELECT k.* FROM knowledge_bases k
            WHERE k.id::text = ANY(CAST(:kb_ids AS text[]))
              AND k.is_active = true {access.search_availability_sql} {access.sql}
            ORDER BY k.id
            """)  # noqa: S608  # QRY-5: access/where fragments are fixed SQL from catalog_access; values are bound
        )
        records = list((await session.execute(statement, {**access.params, "kb_ids": kb_ids})).scalars())
    if len(records) != len(kb_ids):
        raise _knowledge_bases_unavailable()
    semaphore = asyncio.Semaphore(DEFAULT_CONCURRENCY_LIMIT)

    async def load(record: KnowledgeBaseModel) -> KnowledgeBase | None:
        async with semaphore:
            return await resolve_knowledge_base_record(record, include_unavailable=access.is_tenant_admin)

    loaded = await asyncio.gather(*(load(record) for record in records))
    knowledge_bases = [kb for kb in loaded if kb is not None]
    if len(knowledge_bases) != len(records):
        raise _knowledge_bases_unavailable()

    per_kb_limit = search_request.per_kb_limit if search_request.per_kb_limit is not None else search_request.limit
    history_for_rewrite = await resolve_history_for_rewrite(
        conversation_id=search_request.conversation_id,
        enable_query_rewrite=search_request.enable_query_rewrite,
        user_id=current_user.user_id,
    )
    try:
        params = search_request.to_search_params(conversation_history=history_for_rewrite)
        with budget_context_scope(current_user.runtime_budget_context):
            async with asyncio.timeout(TimeoutConfig().get_timeout(len(knowledge_bases))):
                result = await search_multiple_kbs(
                    knowledge_bases=knowledge_bases,
                    params=params,
                    limit=search_request.limit,
                    per_kb_limit=per_kb_limit,
                )
    except (TypeError, ValueError) as e:
        raise _search_invalid(e) from e
    except TimeoutError as e:
        raise _search_timed_out() from e
    except SearchError as e:
        raise _search_failed(e) from e

    documents = [
        document_to_chunk(
            item["chunk"], kb_id=item["kb_id"], score_kind="rrf", default_source_type=item["kb_source_type"]
        )
        for item in result["results"]
    ]
    return KnowledgeBaseSearchResponse.model_validate(
        {
            "documents": documents,
            "total_results": len(documents),
            "search_metadata": {
                **result["search_metadata"],
                "fusion_method": "reciprocal_rank_fusion",
            },
        }
    )
