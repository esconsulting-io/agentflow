"""Wiki API endpoints for user-owned synthesized memory pages.

Every expected failure is an ``ApiError`` (``{"code", "message", "details"}``). Page errors carry the page ``path``
and the ``operation`` in ``details``; version errors carry the ``version_id``. Invalid input is 422: request values
are typed with the ``framework.wiki`` annotated validators, and values only the service can judge (cursors bound to
their listing, a move onto its own path) are ``invalid_wiki_request``.
"""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Generic, Literal, TypeAlias, TypeVar
import uuid

from fastapi import APIRouter, Depends, Query, Response, status
from pydantic import BaseModel, ConfigDict, Field

from agentflow_core.app.api_errors import ApiError, api_error_responses
from agentflow_core.app.authorization import CALLER_OWNED, authorize
from agentflow_core.app.endpoints.personal_scope import PersonalResourceContext, get_personal_resource_context
from agentflow_core.citations.wiki import parse_wiki_citation_locator
from agentflow_core.database.base import (
    WikiDirectoryTreeEntryData,
    WikiPageData,
    WikiPageTreeEntryData,
    WikiPageVersionOp,
    WikiPageVersionSummaryData,
    WikiTreeEntryData,
)
from agentflow_core.error_codes import ErrorCode
from agentflow_core.execution.runtime_partition import PersonalScopePartition
from agentflow_core.wiki import (
    WikiCursor,
    WikiDirectory,
    WikiExpectedUpdatedAt,
    WikiListLimit,
    WikiPageConflict,
    WikiPageContent,
    WikiPageExists,
    WikiPageMoveCollision,
    WikiPageNotFound,
    WikiPagePath,
    WikiSearchLimit,
    WikiSearchMatch,
    WikiSearchQuery,
    delete_wiki_page,
    get_wiki_page,
    list_wiki_tree_page,
    move_wiki_page,
    search_wiki,
    upsert_wiki_page,
)
from agentflow_core.wiki.history_service import (
    WikiPageVersionNotFound,
    WikiPageVersionPage,
    get_wiki_page_version,
    list_wiki_page_history_page,
    list_wiki_trash_page,
    read_wiki_citation,
    restore_wiki_page_version,
)

router = APIRouter(prefix="/wiki", tags=["wiki"])

MAX_WIKI_API_LIST_LIMIT = 200

WikiPageOperation = Literal["read", "save", "move", "delete", "restore"]


class StrictWikiApiModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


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


class WikiSearchMatchResponse(StrictWikiApiModel):
    path: str
    line_number: int
    snippet: str
    match_type: Literal["path", "content"]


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


EntryT = TypeVar("EntryT")


class WikiListResponse(StrictWikiApiModel, Generic[EntryT]):
    """One page of a listing: ``next_cursor`` continues it while ``has_more`` is true and is null on the last page."""

    entries: list[EntryT]
    next_cursor: str | None
    has_more: bool


class WikiTreeListResponse(WikiListResponse[WikiTreeEntryResponse]):
    pass


class WikiPageVersionListResponse(WikiListResponse[WikiPageVersionSummaryResponse]):
    pass


class WikiSearchResponse(StrictWikiApiModel):
    """One page of search matches, paginated like ``WikiListResponse``."""

    matches: list[WikiSearchMatchResponse]
    next_cursor: str | None
    has_more: bool


class WikiPageSaveRequest(StrictWikiApiModel):
    """Omit or null ``expected_updated_at`` to create a page at a free path; pass the live page's to replace it."""

    path: WikiPagePath
    content: WikiPageContent
    expected_updated_at: WikiExpectedUpdatedAt | None = None


class WikiPageMoveRequest(StrictWikiApiModel):
    source_path: WikiPagePath
    destination_path: WikiPagePath
    expected_updated_at: WikiExpectedUpdatedAt


class WikiPageRestoreRequest(StrictWikiApiModel):
    """Omit or null ``expected_updated_at`` to restore into an empty path; pass the live page's to restore over it."""

    expected_updated_at: WikiExpectedUpdatedAt | None = None


def _invalid_request(error: ValueError) -> ApiError:
    return ApiError(status.HTTP_422_UNPROCESSABLE_CONTENT, ErrorCode.INVALID_WIKI_REQUEST, str(error))


def _page_not_found(path: str, operation: WikiPageOperation) -> ApiError:
    return ApiError(
        status.HTTP_404_NOT_FOUND,
        ErrorCode.WIKI_PAGE_NOT_FOUND,
        "Wiki page no longer exists.",
        {"path": path, "operation": operation},
    )


def _page_conflict(path: str, operation: WikiPageOperation) -> ApiError:
    return ApiError(
        status.HTTP_409_CONFLICT,
        ErrorCode.WIKI_PAGE_CONFLICT,
        "Wiki page changed since it was loaded.",
        {"path": path, "operation": operation},
    )


def _page_exists(path: str, operation: WikiPageOperation, message: str) -> ApiError:
    return ApiError(
        status.HTTP_409_CONFLICT, ErrorCode.WIKI_PAGE_EXISTS, message, {"path": path, "operation": operation}
    )


def _version_not_found(version_id: str) -> ApiError:
    return ApiError(
        status.HTTP_404_NOT_FOUND,
        ErrorCode.WIKI_PAGE_VERSION_NOT_FOUND,
        "Wiki page version not found; it may have been restored or expired.",
        {"version_id": version_id},
    )


def _page_response(page: WikiPageData) -> WikiPageResponse:
    return WikiPageResponse(
        path=page.path,
        content=page.content,
        created_at=page.created_at,
        updated_at=page.updated_at,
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
    return WikiPageVersionListResponse(
        entries=[_version_summary_response(entry) for entry in page.entries],
        next_cursor=page.next_cursor,
        has_more=page.has_more,
    )


ListLimit = Annotated[WikiListLimit, Query(le=MAX_WIKI_API_LIST_LIMIT)]
DirectoryQuery = Annotated[WikiDirectory | None, Query(description="Optional directory prefix, such as projects/acme")]


class WikiCitationResponse(StrictWikiApiModel):
    path: str
    updated_at: datetime
    content: str


@router.get("/citation", response_model=WikiCitationResponse, responses=api_error_responses(403, 404, 422))
async def read_wiki_citation_endpoint(
    source: Annotated[str, Query(min_length=1, max_length=8192)],
    context: PersonalResourceContext = Depends(get_personal_resource_context),
) -> WikiCitationResponse:
    try:
        path, updated_at, _ = parse_wiki_citation_locator(source)
        content = await read_wiki_citation(
            context.principal.user_id, source, partition=PersonalScopePartition(context.scope_partition_key)
        )
    except ValueError as error:
        raise _invalid_request(error) from error
    if content is None:
        raise ApiError(404, ErrorCode.WIKI_CITATION_UNAVAILABLE, "The cited wiki revision is unavailable.")
    return WikiCitationResponse(path=path, updated_at=updated_at, content=content)


@router.get("/tree", response_model=WikiTreeListResponse, responses=api_error_responses(403, 422))
async def list_wiki_tree_endpoint(
    context: PersonalResourceContext = Depends(get_personal_resource_context),
    directory: DirectoryQuery = None,
    cursor: Annotated[WikiCursor | None, Query()] = None,
    limit: ListLimit = 100,
) -> WikiTreeListResponse:
    try:
        page = await list_wiki_tree_page(
            context.principal.user_id,
            directory=directory,
            cursor=cursor,
            limit=limit,
            partition=PersonalScopePartition(context.scope_partition_key),
        )
    except ValueError as e:
        raise _invalid_request(e) from e
    return WikiTreeListResponse(
        entries=[_tree_entry_response(entry) for entry in page.entries],
        next_cursor=page.next_cursor,
        has_more=page.has_more,
    )


@router.get("/search", response_model=WikiSearchResponse, responses=api_error_responses(403, 422))
async def search_wiki_endpoint(
    query: Annotated[WikiSearchQuery, Query()],
    context: PersonalResourceContext = Depends(get_personal_resource_context),
    directory: DirectoryQuery = None,
    cursor: Annotated[WikiCursor | None, Query()] = None,
    limit: Annotated[WikiSearchLimit, Query()] = 20,
) -> WikiSearchResponse:
    try:
        search_page = await search_wiki(
            context.principal.user_id,
            query,
            directory=directory,
            cursor=cursor,
            limit=limit,
            partition=PersonalScopePartition(context.scope_partition_key),
        )
    except ValueError as e:
        raise _invalid_request(e) from e
    return WikiSearchResponse(
        matches=[_search_match_response(match) for match in search_page.matches],
        next_cursor=search_page.next_cursor,
        has_more=search_page.has_more,
    )


@router.get("/page", response_model=WikiPageResponse, responses=api_error_responses(403, 404, 422))
async def get_wiki_page_endpoint(
    path: Annotated[WikiPagePath, Query()],
    context: PersonalResourceContext = Depends(get_personal_resource_context),
) -> WikiPageResponse:
    page = await get_wiki_page(
        context.principal.user_id,
        path,
        partition=PersonalScopePartition(context.scope_partition_key),
    )
    if page is None:
        raise _page_not_found(path, "read")
    return _page_response(page)


@router.put(
    "/page",
    response_model=WikiPageResponse,
    responses=api_error_responses(403, 404, 409, 422),
    dependencies=[authorize(CALLER_OWNED)],
)
async def save_wiki_page_endpoint(
    request: WikiPageSaveRequest,
    context: PersonalResourceContext = Depends(get_personal_resource_context),
) -> WikiPageResponse:
    try:
        page = await upsert_wiki_page(
            context.principal.user_id,
            request.path,
            request.content,
            expected_updated_at=request.expected_updated_at,
            partition=PersonalScopePartition(context.scope_partition_key),
        )
    except WikiPageExists as e:
        raise _page_exists(
            e.path, "save", "A page already exists at this path. Open it to edit, or choose another path."
        ) from e
    except WikiPageConflict as e:
        raise _page_conflict(request.path, "save") from e
    except WikiPageNotFound as e:
        raise _page_not_found(request.path, "save") from e
    return _page_response(page)


@router.post(
    "/page/move",
    response_model=WikiPageResponse,
    responses=api_error_responses(403, 404, 409, 422),
    dependencies=[authorize(CALLER_OWNED)],
)
async def move_wiki_page_endpoint(
    request: WikiPageMoveRequest,
    context: PersonalResourceContext = Depends(get_personal_resource_context),
) -> WikiPageResponse:
    try:
        page = await move_wiki_page(
            context.principal.user_id,
            request.source_path,
            request.destination_path,
            expected_updated_at=request.expected_updated_at,
            partition=PersonalScopePartition(context.scope_partition_key),
            agent_id=None,
        )
    except WikiPageMoveCollision as e:
        raise ApiError(
            status.HTTP_409_CONFLICT,
            ErrorCode.WIKI_DESTINATION_EXISTS,
            "A wiki page already exists at the destination path.",
            {"path": e.destination_path, "operation": "move"},
        ) from e
    except WikiPageConflict as e:
        raise _page_conflict(request.source_path, "move") from e
    except WikiPageNotFound as e:
        raise _page_not_found(request.source_path, "move") from e
    except ValueError as e:
        raise _invalid_request(e) from e
    return _page_response(page)


@router.delete(
    "/page",
    status_code=status.HTTP_204_NO_CONTENT,
    response_class=Response,
    responses=api_error_responses(403, 404, 409, 422),
    dependencies=[authorize(CALLER_OWNED)],
)
async def delete_wiki_page_endpoint(
    path: Annotated[WikiPagePath, Query()],
    expected_updated_at: Annotated[WikiExpectedUpdatedAt, Query()],
    context: PersonalResourceContext = Depends(get_personal_resource_context),
) -> Response:
    try:
        await delete_wiki_page(
            context.principal.user_id,
            path,
            expected_updated_at=expected_updated_at,
            partition=PersonalScopePartition(context.scope_partition_key),
        )
    except WikiPageConflict as e:
        raise _page_conflict(path, "delete") from e
    except WikiPageNotFound as e:
        raise _page_not_found(path, "delete") from e
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get("/trash", response_model=WikiPageVersionListResponse, responses=api_error_responses(403, 422))
async def list_wiki_trash_endpoint(
    context: PersonalResourceContext = Depends(get_personal_resource_context),
    cursor: Annotated[WikiCursor | None, Query()] = None,
    limit: ListLimit = 100,
) -> WikiPageVersionListResponse:
    """List the caller's deleted pages in this scope partition, newest first."""
    try:
        page = await list_wiki_trash_page(
            context.principal.user_id,
            cursor=cursor,
            limit=limit,
            partition=PersonalScopePartition(context.scope_partition_key),
        )
    except ValueError as e:
        raise _invalid_request(e) from e
    return _version_list_response(page)


@router.get("/page/versions", response_model=WikiPageVersionListResponse, responses=api_error_responses(403, 422))
async def list_wiki_page_versions_endpoint(
    path: Annotated[WikiPagePath, Query()],
    context: PersonalResourceContext = Depends(get_personal_resource_context),
    cursor: Annotated[WikiCursor | None, Query()] = None,
    limit: ListLimit = 100,
) -> WikiPageVersionListResponse:
    """List every recorded version (deleted, replaced, edited) of one page path, newest first."""
    try:
        page = await list_wiki_page_history_page(
            context.principal.user_id,
            path,
            cursor=cursor,
            limit=limit,
            partition=PersonalScopePartition(context.scope_partition_key),
        )
    except ValueError as e:
        raise _invalid_request(e) from e
    return _version_list_response(page)


@router.get(
    "/versions/{version_id}",
    response_model=WikiPageVersionResponse,
    responses=api_error_responses(403, 404, 422),
)
async def get_wiki_page_version_endpoint(
    version_id: uuid.UUID,
    context: PersonalResourceContext = Depends(get_personal_resource_context),
) -> WikiPageVersionResponse:
    try:
        version = await get_wiki_page_version(
            context.principal.user_id,
            str(version_id),
            partition=PersonalScopePartition(context.scope_partition_key),
        )
    except WikiPageVersionNotFound as e:
        raise _version_not_found(str(version_id)) from e
    return WikiPageVersionResponse(**_version_summary_response(version).model_dump(), content=version.content)


@router.post(
    "/versions/{version_id}/restore",
    response_model=WikiPageResponse,
    responses=api_error_responses(403, 404, 409, 422),
    dependencies=[authorize(CALLER_OWNED)],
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
    try:
        page = await restore_wiki_page_version(
            context.principal.user_id,
            str(version_id),
            expected_updated_at=request.expected_updated_at,
            partition=PersonalScopePartition(context.scope_partition_key),
        )
    except WikiPageVersionNotFound as e:
        raise _version_not_found(str(version_id)) from e
    except WikiPageExists as e:
        raise _page_exists(
            e.path, "restore", "A page already exists at this path. Pass its updated_at to restore over it."
        ) from e
    except WikiPageConflict as e:
        raise _page_conflict(e.path, "restore") from e
    except WikiPageNotFound as e:
        raise _page_not_found(e.path, "restore") from e
    return _page_response(page)
