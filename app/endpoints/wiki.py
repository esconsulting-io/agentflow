"""Wiki API endpoints for user-owned synthesized memory pages."""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Literal, TypeAlias

from fastapi import APIRouter, Depends, HTTPException, Query, status
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from app.endpoints.shared import AGENTFLOW_ERROR_CODE_HEADER, conflict_error
from app.middleware.auth0_middleware import AuthenticatedPrincipal, get_current_user
from framework.database.base import (
    WikiDirectoryTreeEntryData,
    WikiPageData,
    WikiPageSummaryData,
    WikiPageTreeEntryData,
    WikiTreeEntryData,
)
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


@router.get("/pages", response_model=WikiPageSummaryListResponse)
async def list_wiki_pages_endpoint(
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
    directory: Annotated[str | None, Query(description="Optional directory prefix, such as projects")] = None,
    cursor: Annotated[str | None, Query(max_length=MAX_WIKI_CURSOR_CHARS)] = None,
    limit: Annotated[int, Query(ge=1, le=MAX_WIKI_API_LIST_LIMIT)] = 100,
) -> WikiPageSummaryListResponse:
    try:
        page = await list_wiki_page_summary_page(
            current_user.user_id,
            directory=directory,
            cursor=cursor,
            limit=limit,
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
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
    directory: Annotated[str | None, Query(description="Optional directory prefix, such as projects/acme")] = None,
    cursor: Annotated[str | None, Query(max_length=MAX_WIKI_CURSOR_CHARS)] = None,
    limit: Annotated[int, Query(ge=1, le=MAX_WIKI_API_LIST_LIMIT)] = 100,
) -> WikiTreeListResponse:
    try:
        page = await list_wiki_tree_page(
            current_user.user_id,
            directory=directory,
            cursor=cursor,
            limit=limit,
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
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
    query: str = Query(..., min_length=1, max_length=MAX_WIKI_SEARCH_QUERY_CHARS),
    directory: str | None = Query(None, description="Optional directory prefix, such as projects/acme"),
    cursor: str | None = Query(None, max_length=MAX_WIKI_SEARCH_CURSOR_CHARS),
    limit: int = Query(20, ge=1, le=MAX_WIKI_SEARCH_MATCHES),
) -> WikiSearchResponse:
    try:
        search_page = await search_wiki(
            current_user.user_id,
            query,
            directory=directory,
            cursor=cursor,
            limit=limit,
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
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
    path: str = Query(..., min_length=1, max_length=MAX_WIKI_PATH_CHARS),
):
    try:
        page = await get_wiki_page(current_user.user_id, path)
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
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
):
    expected_updated_at = _parse_expected_updated_at(
        request.expected_updated_at if isinstance(request, WikiPageUpdateRequest) else None
    )
    try:
        page = await upsert_wiki_page(
            current_user.user_id,
            request.path,
            request.content,
            expected_updated_at=expected_updated_at,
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
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
) -> WikiPageResponse | JSONResponse:
    try:
        expected_updated_at = validate_wiki_expected_updated_at(request.expected_updated_at)
    except ValueError as e:
        return _move_error(status.HTTP_400_BAD_REQUEST, "invalid_move", str(e))
    if expected_updated_at is None:
        return _move_error(status.HTTP_400_BAD_REQUEST, "invalid_move", "expected_updated_at is required")
    try:
        page = await move_wiki_page(
            current_user.user_id,
            request.source_path,
            request.destination_path,
            expected_updated_at=expected_updated_at,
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
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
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
            current_user.user_id,
            path,
            expected_updated_at=parsed_expected_updated_at,
        )
    except WikiPageConflict as e:
        raise _wiki_page_conflict(path=path, operation="delete") from e
    except WikiPageNotFound as e:
        raise _wiki_page_not_found(path=path, operation="delete") from e
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e)) from e
    return WikiDeleteResponse(status="deleted")
