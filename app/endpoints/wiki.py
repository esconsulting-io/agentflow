"""Wiki API endpoints for user-owned synthesized memory pages."""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Literal, TypeAlias

from fastapi import APIRouter, Depends, HTTPException, Query, status
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from app.endpoints.admin_scopes import (
    ScopeRefRequest,
    _ensure_known_scope_provider,
    _plugin_principal,
    _require_scope_admin,
    _resolve_effective_path,
    _scope_ref_from_request,
    get_scoped_resource_binding_service,
)
from app.endpoints.personal_scope import PersonalResourceContext, get_personal_resource_context
from app.endpoints.shared import AGENTFLOW_ERROR_CODE_HEADER, conflict_error
from app.middleware.auth0_middleware import AuthenticatedPrincipal, get_current_user
from framework.database.base import (
    WikiDirectoryTreeEntryData,
    WikiPageData,
    WikiPageSummaryData,
    WikiPageTreeEntryData,
    WikiTreeEntryData,
)
from framework.plugins.contracts import ScopeRef
from framework.services.scoped_resource_binding_service import ScopedResourceBindingService
from framework.wiki import (
    MAX_WIKI_CURSOR_CHARS,
    MAX_WIKI_PAGE_CHARS,
    MAX_WIKI_PATH_CHARS,
    MAX_WIKI_SEARCH_CURSOR_CHARS,
    MAX_WIKI_SEARCH_LINE_CHARS,
    MAX_WIKI_SEARCH_MATCHES,
    MAX_WIKI_SEARCH_QUERY_CHARS,
    MAX_WIKI_UPDATED_AT_CHARS,
    WIKI_EXPECTED_UPDATED_AT_PATTERN,
    WikiPageConflict,
    WikiPageMoveCollision,
    WikiPageNotFound,
    WikiScopePartition,
    WikiSearchMatch,
    delete_wiki_page,
    get_wiki_page,
    list_wiki_page_summary_page,
    list_wiki_tree_page,
    move_wiki_page,
    search_wiki,
    upsert_wiki_page,
    validate_wiki_expected_updated_at,
)
from framework.wiki.managed_wiki_service import (
    ManagedWikiPageData,
    get_managed_wiki_page,
    get_managed_wiki_page_for_admin,
    list_managed_wiki_pages,
    list_managed_wiki_pages_for_admin,
    upsert_managed_wiki_page,
)

router = APIRouter(prefix="/wiki", tags=["wiki"])

MAX_WIKI_API_LIST_LIMIT = 200
WIKI_PAGE_CONFLICT_ERROR_CODE = "wiki_page_conflict"
WIKI_PAGE_NOT_FOUND_ERROR_CODE = "wiki_page_not_found"


class StrictWikiApiModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class WikiPageSummaryResponse(StrictWikiApiModel):
    path: str
    size_chars: int
    created_at: datetime
    updated_at: datetime


class WikiPageResponse(StrictWikiApiModel):
    path: str
    content: str
    created_at: datetime
    updated_at: datetime


class ManagedWikiPageResponse(StrictWikiApiModel):
    id: str
    provider: str
    owner_scope_type: str
    owner_scope_id: str
    path: str
    content: str
    status: Literal["draft", "published"]
    created_by_user_id: str
    created_at: datetime
    updated_at: datetime


class ManagedWikiAdminTargetRequest(StrictWikiApiModel):
    provider_id: str = Field(min_length=1, max_length=64)
    scope: ScopeRefRequest
    path: list[ScopeRefRequest] = Field(min_length=1)


class ManagedWikiAdminPageQueryRequest(StrictWikiApiModel):
    target: ManagedWikiAdminTargetRequest
    page_id: str = Field(min_length=1, max_length=64)


class ManagedWikiPageWriteRequest(StrictWikiApiModel):
    target: ManagedWikiAdminTargetRequest
    page_path: str = Field(min_length=1, max_length=MAX_WIKI_PATH_CHARS)
    content: str = Field(min_length=1, max_length=MAX_WIKI_PAGE_CHARS)
    status: Literal["draft", "published"] = "draft"


def _managed_page_response(page: ManagedWikiPageData) -> ManagedWikiPageResponse:
    return ManagedWikiPageResponse(
        id=page.id,
        provider=page.provider,
        owner_scope_type=page.owner_scope_type,
        owner_scope_id=page.owner_scope_id,
        path=page.path,
        content=page.content,
        status=page.status,
        created_by_user_id=page.created_by_user_id,
        created_at=page.created_at,
        updated_at=page.updated_at,
    )


async def _managed_admin_path(
    target: ManagedWikiAdminTargetRequest,
    current_principal: AuthenticatedPrincipal,
) -> tuple[ScopeRef, ...]:
    provider_id = _ensure_known_scope_provider(target.provider_id)
    scope = _scope_ref_from_request(target.scope, default_provider_id=provider_id)
    path = [_scope_ref_from_request(ref, default_provider_id=provider_id) for ref in target.path]
    return await _resolve_effective_path(
        provider_id=provider_id,
        principal=_plugin_principal(current_principal),
        scope=scope,
        path=path,
    )


class WikiDirectoryTreeEntryResponse(StrictWikiApiModel):
    kind: Literal["directory"]
    path: str
    page_count: int


class WikiPageTreeEntryResponse(StrictWikiApiModel):
    kind: Literal["page"]
    path: str
    size_chars: int
    created_at: datetime
    updated_at: datetime


WikiTreeEntryResponse: TypeAlias = Annotated[
    WikiDirectoryTreeEntryResponse | WikiPageTreeEntryResponse,
    Field(discriminator="kind"),
]


class CompleteWikiPagination(StrictWikiApiModel):
    next_cursor: None = None
    has_more: Literal[False] = False


class ContinuingWikiPagination(StrictWikiApiModel):
    next_cursor: str
    has_more: Literal[True] = True


class CompleteWikiPageSummaryListResponse(CompleteWikiPagination):
    entries: list[WikiPageSummaryResponse]


class ContinuingWikiPageSummaryListResponse(ContinuingWikiPagination):
    entries: list[WikiPageSummaryResponse]


WikiPageSummaryListResponse: TypeAlias = Annotated[
    CompleteWikiPageSummaryListResponse | ContinuingWikiPageSummaryListResponse,
    Field(discriminator="has_more"),
]


class CompleteWikiTreeListResponse(CompleteWikiPagination):
    entries: list[WikiTreeEntryResponse]


class ContinuingWikiTreeListResponse(ContinuingWikiPagination):
    entries: list[WikiTreeEntryResponse]


WikiTreeListResponse: TypeAlias = Annotated[
    CompleteWikiTreeListResponse | ContinuingWikiTreeListResponse,
    Field(discriminator="has_more"),
]


class WikiPageCreateRequest(StrictWikiApiModel):
    path: str = Field(min_length=1, max_length=MAX_WIKI_PATH_CHARS)
    content: str = Field(min_length=1, max_length=MAX_WIKI_PAGE_CHARS)


class WikiPageUpdateRequest(StrictWikiApiModel):
    path: str = Field(min_length=1, max_length=MAX_WIKI_PATH_CHARS)
    content: str = Field(min_length=1, max_length=MAX_WIKI_PAGE_CHARS)
    expected_updated_at: str = Field(
        max_length=MAX_WIKI_UPDATED_AT_CHARS,
        pattern=WIKI_EXPECTED_UPDATED_AT_PATTERN,
    )


WikiPageWriteRequest: TypeAlias = Annotated[
    WikiPageCreateRequest | WikiPageUpdateRequest,
    Field(union_mode="smart"),
]


class WikiPageMoveRequest(StrictWikiApiModel):
    # Path validation stays in the service boundary so malformed paths use the
    # move endpoint's exact structured 400 contract instead of FastAPI's 422 envelope.
    source_path: str
    destination_path: str
    expected_updated_at: str = Field(
        min_length=1,
        max_length=MAX_WIKI_UPDATED_AT_CHARS,
        pattern=WIKI_EXPECTED_UPDATED_AT_PATTERN,
    )


WikiPageMoveErrorCode = Literal[
    "invalid_move",
    "source_not_found",
    "source_conflict",
    "destination_exists",
]


class WikiPageMoveErrorResponse(StrictWikiApiModel):
    code: WikiPageMoveErrorCode
    message: str


class WikiDeleteResponse(StrictWikiApiModel):
    status: Literal["deleted"]


class WikiSearchMatchResponse(StrictWikiApiModel):
    path: str = Field(min_length=1, max_length=MAX_WIKI_PATH_CHARS)
    line_number: int = Field(ge=0)
    snippet: str = Field(max_length=MAX_WIKI_SEARCH_LINE_CHARS)
    match_type: Literal["path", "content"]


class CompleteWikiSearchResponse(CompleteWikiPagination):
    matches: list[WikiSearchMatchResponse]


class ContinuingWikiSearchResponse(ContinuingWikiPagination):
    matches: list[WikiSearchMatchResponse]
    next_cursor: str = Field(min_length=1, max_length=MAX_WIKI_SEARCH_CURSOR_CHARS)


WikiSearchResponse: TypeAlias = Annotated[
    CompleteWikiSearchResponse | ContinuingWikiSearchResponse,
    Field(discriminator="has_more"),
]


class WikiPageConflictDetail(StrictWikiApiModel):
    error_code: Literal["wiki_page_conflict"]
    message: str
    path: str
    operation: Literal["save", "delete"]


class WikiPageConflictResponse(StrictWikiApiModel):
    detail: WikiPageConflictDetail


class WikiPageNotFoundDetail(StrictWikiApiModel):
    error_code: Literal["wiki_page_not_found"]
    message: str
    path: str
    operation: Literal["save", "delete"]


class WikiPageNotFoundResponse(StrictWikiApiModel):
    detail: WikiPageNotFoundDetail


def _parse_expected_updated_at(value: str | None):
    try:
        return validate_wiki_expected_updated_at(value)
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e)) from e


def _summary_response(page: WikiPageSummaryData) -> WikiPageSummaryResponse:
    return WikiPageSummaryResponse(
        path=page.path,
        size_chars=page.size_chars,
        created_at=page.created_at,
        updated_at=page.updated_at,
    )


def _page_response(page: WikiPageData) -> WikiPageResponse:
    return WikiPageResponse(
        path=page.path,
        content=page.content,
        created_at=page.created_at,
        updated_at=page.updated_at,
    )


def _wiki_page_conflict(*, path: str, operation: Literal["save", "delete"]) -> HTTPException:
    return conflict_error(
        error_code=WIKI_PAGE_CONFLICT_ERROR_CODE,
        message="Wiki page changed since it was loaded.",
        extra={"path": path, "operation": operation},
    )


def _wiki_page_not_found(*, path: str, operation: Literal["save", "delete"]) -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_404_NOT_FOUND,
        detail={
            "error_code": WIKI_PAGE_NOT_FOUND_ERROR_CODE,
            "message": "Wiki page no longer exists.",
            "path": path,
            "operation": operation,
        },
        headers={AGENTFLOW_ERROR_CODE_HEADER: WIKI_PAGE_NOT_FOUND_ERROR_CODE},
    )


def _tree_entry_response(entry: WikiTreeEntryData) -> WikiTreeEntryResponse:
    if isinstance(entry, WikiDirectoryTreeEntryData):
        return WikiDirectoryTreeEntryResponse(kind="directory", path=entry.path, page_count=entry.page_count)
    if isinstance(entry, WikiPageTreeEntryData):
        return WikiPageTreeEntryResponse(
            kind="page",
            path=entry.path,
            size_chars=entry.size_chars,
            created_at=entry.created_at,
            updated_at=entry.updated_at,
        )
    raise TypeError(f"Unsupported wiki tree entry type: {type(entry).__name__}")


def _search_match_response(match: WikiSearchMatch) -> WikiSearchMatchResponse:
    return WikiSearchMatchResponse(
        path=match.path,
        line_number=match.line_number,
        snippet=match.snippet,
        match_type=match.match_type,
    )


@router.get("/managed/pages", response_model=list[ManagedWikiPageResponse])
async def list_managed_wiki_pages_endpoint(
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
) -> list[ManagedWikiPageResponse]:
    """List published scope-owned pages authorized by the signed runtime policy."""
    return [_managed_page_response(page) for page in await list_managed_wiki_pages(current_user)]


@router.get("/managed/pages/{page_id}", response_model=ManagedWikiPageResponse)
async def get_managed_wiki_page_endpoint(
    page_id: str,
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
) -> ManagedWikiPageResponse:
    try:
        page = await get_managed_wiki_page(page_id, current_user)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail="Managed wiki page not found") from exc
    if page is None:
        raise HTTPException(status_code=404, detail="Managed wiki page not found")
    return _managed_page_response(page)


@router.post("/managed/admin/pages/query", response_model=list[ManagedWikiPageResponse])
async def list_managed_wiki_pages_for_admin_endpoint(
    request: ManagedWikiAdminTargetRequest,
    current_principal: AuthenticatedPrincipal = Depends(_require_scope_admin),
) -> list[ManagedWikiPageResponse]:
    """List inherited published pages plus drafts owned by the selected leaf."""
    path = await _managed_admin_path(request, current_principal)
    return [_managed_page_response(page) for page in await list_managed_wiki_pages_for_admin(path)]


@router.post("/managed/admin/page/query", response_model=ManagedWikiPageResponse)
async def get_managed_wiki_page_for_admin_endpoint(
    request: ManagedWikiAdminPageQueryRequest,
    current_principal: AuthenticatedPrincipal = Depends(_require_scope_admin),
) -> ManagedWikiPageResponse:
    path = await _managed_admin_path(request.target, current_principal)
    try:
        page = await get_managed_wiki_page_for_admin(request.page_id, path)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail="Managed wiki page not found") from exc
    if page is None:
        raise HTTPException(status_code=404, detail="Managed wiki page not found")
    return _managed_page_response(page)


@router.put("/managed/page", response_model=ManagedWikiPageResponse)
async def put_managed_wiki_page_endpoint(
    request: ManagedWikiPageWriteRequest,
    current_user: AuthenticatedPrincipal = Depends(_require_scope_admin),
    binding_service: ScopedResourceBindingService = Depends(get_scoped_resource_binding_service),
) -> ManagedWikiPageResponse:
    """Create or replace one page owned by the verified selected leaf."""
    resolved_path = await _managed_admin_path(request.target, current_user)
    owner = resolved_path[-1]
    try:
        page = await upsert_managed_wiki_page(
            provider=owner.provider,
            owner_scope_type=owner.scope_type,
            owner_scope_id=owner.scope_id,
            path=request.page_path,
            content=request.content,
            status=request.status,
            actor_user_id=current_user.user_id,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    existing_binding = await binding_service.list_bindings(
        provider=owner.provider,
        scope_type=owner.scope_type,
        scope_id=owner.scope_id,
        resource_type="wiki",
        resource_id=page.id,
    )
    if not existing_binding:
        await binding_service.upsert_binding(
            provider=owner.provider,
            scope_type=owner.scope_type,
            scope_id=owner.scope_id,
            resource_type="wiki",
            resource_id=page.id,
            binding_action="add",
            binding_document={},
            inheritance_policy="inherit",
            included_external_scope_ids=[],
            excluded_external_scope_ids=[],
        )
    return _managed_page_response(page)


@router.get("/pages", response_model=WikiPageSummaryListResponse)
async def list_wiki_pages_endpoint(
    context: PersonalResourceContext = Depends(get_personal_resource_context),
    directory: Annotated[str | None, Query(description="Optional directory prefix, such as projects")] = None,
    cursor: Annotated[str | None, Query(max_length=MAX_WIKI_CURSOR_CHARS)] = None,
    limit: Annotated[int, Query(ge=1, le=MAX_WIKI_API_LIST_LIMIT)] = 100,
) -> WikiPageSummaryListResponse:
    try:
        page = await list_wiki_page_summary_page(
            context.principal.user_id,
            directory=directory,
            cursor=cursor,
            limit=limit,
            partition=WikiScopePartition(context.scope_partition_key),
        )
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e)) from e
    entries = [_summary_response(entry) for entry in page.entries]
    if page.has_more:
        assert page.next_cursor is not None
        return ContinuingWikiPageSummaryListResponse(entries=entries, next_cursor=page.next_cursor)
    return CompleteWikiPageSummaryListResponse(entries=entries)


@router.get("/tree", response_model=WikiTreeListResponse)
async def list_wiki_tree_endpoint(
    context: PersonalResourceContext = Depends(get_personal_resource_context),
    directory: Annotated[str | None, Query(description="Optional directory prefix, such as projects/acme")] = None,
    cursor: Annotated[str | None, Query(max_length=MAX_WIKI_CURSOR_CHARS)] = None,
    limit: Annotated[int, Query(ge=1, le=MAX_WIKI_API_LIST_LIMIT)] = 100,
) -> WikiTreeListResponse:
    try:
        page = await list_wiki_tree_page(
            context.principal.user_id,
            directory=directory,
            cursor=cursor,
            limit=limit,
            partition=WikiScopePartition(context.scope_partition_key),
        )
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e)) from e
    entries = [_tree_entry_response(entry) for entry in page.entries]
    if page.has_more:
        assert page.next_cursor is not None
        return ContinuingWikiTreeListResponse(entries=entries, next_cursor=page.next_cursor)
    return CompleteWikiTreeListResponse(entries=entries)


@router.get("/search", response_model=WikiSearchResponse)
async def search_wiki_endpoint(
    context: PersonalResourceContext = Depends(get_personal_resource_context),
    query: str = Query(..., min_length=1, max_length=MAX_WIKI_SEARCH_QUERY_CHARS),
    directory: str | None = Query(None, description="Optional directory prefix, such as projects/acme"),
    cursor: str | None = Query(None, max_length=MAX_WIKI_SEARCH_CURSOR_CHARS),
    limit: int = Query(20, ge=1, le=MAX_WIKI_SEARCH_MATCHES),
) -> WikiSearchResponse:
    try:
        search_page = await search_wiki(
            context.principal.user_id,
            query,
            directory=directory,
            cursor=cursor,
            limit=limit,
            partition=WikiScopePartition(context.scope_partition_key),
        )
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e)) from e
    matches = [_search_match_response(match) for match in search_page.matches]
    if search_page.has_more:
        assert search_page.next_cursor is not None
        return ContinuingWikiSearchResponse(matches=matches, next_cursor=search_page.next_cursor)
    return CompleteWikiSearchResponse(matches=matches)


@router.get("/page", response_model=WikiPageResponse)
async def get_wiki_page_endpoint(
    context: PersonalResourceContext = Depends(get_personal_resource_context),
    path: str = Query(..., min_length=1, max_length=MAX_WIKI_PATH_CHARS),
):
    try:
        page = await get_wiki_page(
            context.principal.user_id,
            path,
            partition=WikiScopePartition(context.scope_partition_key),
        )
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e)) from e
    if page is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Wiki page not found")
    return _page_response(page)


@router.put(
    "/page",
    response_model=WikiPageResponse,
    responses={
        status.HTTP_404_NOT_FOUND: {"model": WikiPageNotFoundResponse},
        status.HTTP_409_CONFLICT: {"model": WikiPageConflictResponse},
    },
)
async def save_wiki_page_endpoint(
    request: WikiPageWriteRequest,
    context: PersonalResourceContext = Depends(get_personal_resource_context),
):
    expected_updated_at = _parse_expected_updated_at(
        request.expected_updated_at if isinstance(request, WikiPageUpdateRequest) else None
    )
    try:
        page = await upsert_wiki_page(
            context.principal.user_id,
            request.path,
            request.content,
            expected_updated_at=expected_updated_at,
            partition=WikiScopePartition(context.scope_partition_key),
        )
    except WikiPageConflict as e:
        raise _wiki_page_conflict(path=request.path, operation="save") from e
    except WikiPageNotFound as e:
        raise _wiki_page_not_found(path=request.path, operation="save") from e
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e)) from e
    return _page_response(page)


def _move_error(status_code: int, code: WikiPageMoveErrorCode, message: str) -> JSONResponse:
    error = WikiPageMoveErrorResponse(code=code, message=message)
    return JSONResponse(status_code=status_code, content=error.model_dump())


@router.post(
    "/page/move",
    response_model=WikiPageResponse,
    responses={
        status.HTTP_400_BAD_REQUEST: {"model": WikiPageMoveErrorResponse},
        status.HTTP_404_NOT_FOUND: {"model": WikiPageMoveErrorResponse},
        status.HTTP_409_CONFLICT: {"model": WikiPageMoveErrorResponse},
    },
)
async def move_wiki_page_endpoint(
    request: WikiPageMoveRequest,
    context: PersonalResourceContext = Depends(get_personal_resource_context),
) -> WikiPageResponse | JSONResponse:
    try:
        expected_updated_at = validate_wiki_expected_updated_at(request.expected_updated_at)
    except ValueError as e:
        return _move_error(status.HTTP_400_BAD_REQUEST, "invalid_move", str(e))
    if expected_updated_at is None:
        return _move_error(status.HTTP_400_BAD_REQUEST, "invalid_move", "expected_updated_at is required")
    try:
        page = await move_wiki_page(
            context.principal.user_id,
            request.source_path,
            request.destination_path,
            expected_updated_at=expected_updated_at,
            partition=WikiScopePartition(context.scope_partition_key),
        )
    except WikiPageMoveCollision as e:
        return _move_error(status.HTTP_409_CONFLICT, "destination_exists", str(e))
    except WikiPageConflict as e:
        return _move_error(status.HTTP_409_CONFLICT, "source_conflict", str(e))
    except WikiPageNotFound as e:
        return _move_error(status.HTTP_404_NOT_FOUND, "source_not_found", str(e))
    except ValueError as e:
        return _move_error(status.HTTP_400_BAD_REQUEST, "invalid_move", str(e))
    return _page_response(page)


@router.delete(
    "/page",
    response_model=WikiDeleteResponse,
    responses={
        status.HTTP_404_NOT_FOUND: {"model": WikiPageNotFoundResponse},
        status.HTTP_409_CONFLICT: {"model": WikiPageConflictResponse},
    },
)
async def delete_wiki_page_endpoint(
    context: PersonalResourceContext = Depends(get_personal_resource_context),
    path: str = Query(..., min_length=1, max_length=MAX_WIKI_PATH_CHARS),
    expected_updated_at: str = Query(
        ...,
        min_length=1,
        max_length=MAX_WIKI_UPDATED_AT_CHARS,
        pattern=WIKI_EXPECTED_UPDATED_AT_PATTERN,
    ),
) -> WikiDeleteResponse:
    parsed_expected_updated_at = _parse_expected_updated_at(expected_updated_at)
    if parsed_expected_updated_at is None:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="expected_updated_at is required")
    try:
        await delete_wiki_page(
            context.principal.user_id,
            path,
            expected_updated_at=parsed_expected_updated_at,
            partition=WikiScopePartition(context.scope_partition_key),
        )
    except WikiPageConflict as e:
        raise _wiki_page_conflict(path=path, operation="delete") from e
    except WikiPageNotFound as e:
        raise _wiki_page_not_found(path=path, operation="delete") from e
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e)) from e
    return WikiDeleteResponse(status="deleted")
