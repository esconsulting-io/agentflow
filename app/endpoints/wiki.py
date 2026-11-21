"""Wiki API endpoints for user-owned synthesized memory pages."""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Literal, TypeAlias
import uuid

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
    WikiPageVersionOp,
    WikiPageVersionSummaryData,
    WikiTreeEntryData,
)
from framework.plugins.contracts import PluginProviderUnavailableError, ScopeRef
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
    WikiPageExists,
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
from framework.wiki.history_service import (
    WikiPageVersionNotFound,
    WikiPageVersionPage,
    get_wiki_page_version,
    list_wiki_page_history_page,
    list_wiki_trash_page,
    restore_wiki_page_version,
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
WIKI_PAGE_EXISTS_ERROR_CODE = "wiki_page_exists"
WIKI_PAGE_VERSION_NOT_FOUND_ERROR_CODE = "wiki_page_version_not_found"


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


WikiPageOperation = Literal["save", "delete", "restore"]


class WikiPageConflictDetail(StrictWikiApiModel):
    error_code: Literal["wiki_page_conflict", "wiki_page_exists"]
    message: str
    path: str
    operation: WikiPageOperation


class WikiPageConflictResponse(StrictWikiApiModel):
    detail: WikiPageConflictDetail


class WikiPageNotFoundDetail(StrictWikiApiModel):
    error_code: Literal["wiki_page_not_found"]
    message: str
    path: str
    operation: WikiPageOperation


class WikiPageNotFoundResponse(StrictWikiApiModel):
    detail: WikiPageNotFoundDetail


class WikiPageVersionSummaryResponse(StrictWikiApiModel):
    id: str
    path: str
    op: WikiPageVersionOp
    size_chars: int
    created_at: datetime
    updated_at: datetime
    recorded_at: datetime
    agent_id: str | None


class WikiPageVersionResponse(WikiPageVersionSummaryResponse):
    content: str


class CompleteWikiPageVersionListResponse(CompleteWikiPagination):
    entries: list[WikiPageVersionSummaryResponse]


class ContinuingWikiPageVersionListResponse(ContinuingWikiPagination):
    entries: list[WikiPageVersionSummaryResponse]


WikiPageVersionListResponse: TypeAlias = Annotated[
    CompleteWikiPageVersionListResponse | ContinuingWikiPageVersionListResponse,
    Field(discriminator="has_more"),
]


class WikiPageRestoreRequest(StrictWikiApiModel):
    """Omit or null ``expected_updated_at`` to restore into an empty path; pass the live page's to restore over it."""

    expected_updated_at: str | None = Field(
        None,
        max_length=MAX_WIKI_UPDATED_AT_CHARS,
        pattern=WIKI_EXPECTED_UPDATED_AT_PATTERN,
    )


class WikiPageVersionNotFoundDetail(StrictWikiApiModel):
    error_code: Literal["wiki_page_version_not_found"]
    message: str
    version_id: str


class WikiPageVersionNotFoundResponse(StrictWikiApiModel):
    detail: WikiPageVersionNotFoundDetail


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


def _wiki_page_conflict(*, path: str, operation: WikiPageOperation) -> HTTPException:
    return conflict_error(
        error_code=WIKI_PAGE_CONFLICT_ERROR_CODE,
        message="Wiki page changed since it was loaded.",
        extra={"path": path, "operation": operation},
    )


def _wiki_page_not_found(*, path: str, operation: WikiPageOperation) -> HTTPException:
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
    except PluginProviderUnavailableError as exc:
        raise HTTPException(status_code=503, detail="Scope reference validation is temporarily unavailable.") from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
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
    except WikiPageExists as e:
        raise conflict_error(
            error_code=WIKI_PAGE_EXISTS_ERROR_CODE,
            message="A page already exists at this path. Open it to edit, or choose another path.",
            extra={"path": e.path, "operation": "save"},
        ) from e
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


def _version_summary_response(version: WikiPageVersionSummaryData) -> WikiPageVersionSummaryResponse:
    return WikiPageVersionSummaryResponse(
        id=version.id,
        path=version.path,
        op=version.op,
        size_chars=version.size_chars,
        created_at=version.created_at,
        updated_at=version.updated_at,
        recorded_at=version.recorded_at,
        agent_id=version.agent_id,
    )


def _version_list_response(page: WikiPageVersionPage) -> WikiPageVersionListResponse:
    entries = [_version_summary_response(entry) for entry in page.entries]
    if page.has_more:
        assert page.next_cursor is not None
        return ContinuingWikiPageVersionListResponse(entries=entries, next_cursor=page.next_cursor)
    return CompleteWikiPageVersionListResponse(entries=entries)


def _wiki_page_version_not_found(version_id: str) -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_404_NOT_FOUND,
        detail={
            "error_code": WIKI_PAGE_VERSION_NOT_FOUND_ERROR_CODE,
            "message": "Wiki page version not found; it may have been restored or expired.",
            "version_id": version_id,
        },
        headers={AGENTFLOW_ERROR_CODE_HEADER: WIKI_PAGE_VERSION_NOT_FOUND_ERROR_CODE},
    )


@router.get("/trash", response_model=WikiPageVersionListResponse)
async def list_wiki_trash_endpoint(
    context: PersonalResourceContext = Depends(get_personal_resource_context),
    cursor: Annotated[str | None, Query(max_length=MAX_WIKI_CURSOR_CHARS)] = None,
    limit: Annotated[int, Query(ge=1, le=MAX_WIKI_API_LIST_LIMIT)] = 100,
) -> WikiPageVersionListResponse:
    """List the caller's deleted pages in this scope partition, newest first."""
    try:
        page = await list_wiki_trash_page(
            context.principal.user_id,
            cursor=cursor,
            limit=limit,
            partition=WikiScopePartition(context.scope_partition_key),
        )
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e)) from e
    return _version_list_response(page)


@router.get("/page/versions", response_model=WikiPageVersionListResponse)
async def list_wiki_page_versions_endpoint(
    context: PersonalResourceContext = Depends(get_personal_resource_context),
    path: str = Query(..., min_length=1, max_length=MAX_WIKI_PATH_CHARS),
    cursor: Annotated[str | None, Query(max_length=MAX_WIKI_CURSOR_CHARS)] = None,
    limit: Annotated[int, Query(ge=1, le=MAX_WIKI_API_LIST_LIMIT)] = 100,
) -> WikiPageVersionListResponse:
    """List every recorded version (deleted, replaced, edited) of one page path, newest first."""
    try:
        page = await list_wiki_page_history_page(
            context.principal.user_id,
            path,
            cursor=cursor,
            limit=limit,
            partition=WikiScopePartition(context.scope_partition_key),
        )
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e)) from e
    return _version_list_response(page)


@router.get(
    "/versions/{version_id}",
    response_model=WikiPageVersionResponse,
    responses={status.HTTP_404_NOT_FOUND: {"model": WikiPageVersionNotFoundResponse}},
)
async def get_wiki_page_version_endpoint(
    version_id: uuid.UUID,
    context: PersonalResourceContext = Depends(get_personal_resource_context),
) -> WikiPageVersionResponse:
    try:
        version = await get_wiki_page_version(
            context.principal.user_id,
            str(version_id),
            partition=WikiScopePartition(context.scope_partition_key),
        )
    except WikiPageVersionNotFound as e:
        raise _wiki_page_version_not_found(str(version_id)) from e
    return WikiPageVersionResponse(**_version_summary_response(version).model_dump(), content=version.content)


@router.post(
    "/versions/{version_id}/restore",
    response_model=WikiPageResponse,
    responses={
        status.HTTP_404_NOT_FOUND: {"model": WikiPageVersionNotFoundResponse | WikiPageNotFoundResponse},
        status.HTTP_409_CONFLICT: {"model": WikiPageConflictResponse},
    },
)
async def restore_wiki_page_version_endpoint(
    version_id: uuid.UUID,
    request: WikiPageRestoreRequest,
    context: PersonalResourceContext = Depends(get_personal_resource_context),
) -> WikiPageResponse:
    """Restore a version to its path without ever silently overwriting a live page.

    Without ``expected_updated_at`` the path must be empty (409 ``wiki_page_exists`` otherwise). With it, the live page
    must still be at that ``updated_at`` (409 ``wiki_page_conflict`` / 404 ``wiki_page_not_found`` otherwise) and its
    content is recorded in the page history before it is replaced.
    """
    expected_updated_at = _parse_expected_updated_at(request.expected_updated_at)
    try:
        page = await restore_wiki_page_version(
            context.principal.user_id,
            str(version_id),
            expected_updated_at=expected_updated_at,
            partition=WikiScopePartition(context.scope_partition_key),
        )
    except WikiPageVersionNotFound as e:
        raise _wiki_page_version_not_found(str(version_id)) from e
    except WikiPageExists as e:
        raise conflict_error(
            error_code=WIKI_PAGE_EXISTS_ERROR_CODE,
            message="A page already exists at this path. Pass its updated_at to restore over it.",
            extra={"path": e.path, "operation": "restore"},
        ) from e
    except WikiPageConflict as e:
        raise _wiki_page_conflict(path=e.path, operation="restore") from e
    except WikiPageNotFound as e:
        raise _wiki_page_not_found(path=e.path, operation="restore") from e
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e)) from e
    return _page_response(page)
