"""Wiki API endpoints for the caller's personal wiki and the tenant's shared team wiki.

Every endpoint takes ``scope=personal|team`` (default ``personal``). ``personal`` addresses the caller's own pages in
their selected scope partition, exactly as before. ``team`` addresses the tenant-wide team wiki: it needs no selected
scope, any member reads it, and only people (``principal_kind == "human"``, including runs delegated by one) save,
move, delete or restore team pages; other principals get 403 ``wiki_team_change_forbidden``. Cursors are bound to
their scope. The citation endpoint takes no ``scope``: the locator names its wiki (``wiki://`` personal,
``wiki-team://`` team).

Every expected failure is an ``ApiError`` (``{"code", "message", "details"}``). Page errors carry the page ``path``
and the ``operation`` in ``details``; version errors carry the ``version_id``. Invalid input is 422: request values
are typed with the ``framework.wiki`` annotated validators, and values only the service can judge (cursors bound to
their listing, a move onto its own path) are ``invalid_wiki_request``.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Annotated, Generic, Literal, TypeAlias, TypeVar
import uuid

from fastapi import APIRouter, Depends, Query, Request, Response, status
from pydantic import BaseModel, ConfigDict, Field

from agentflow_core.app.api_errors import ApiError, api_error_responses
from agentflow_core.app.authorization import CALLER_OWNED, authorize
from agentflow_core.app.endpoints.personal_scope import get_personal_resource_context
from agentflow_core.app.middleware.auth import get_current_user
from agentflow_core.citations.wiki import parse_wiki_citation_source
from agentflow_core.database.base import (
    WikiAuthorData,
    WikiDirectoryTreeEntryData,
    WikiPageData,
    WikiPageTreeEntryData,
    WikiPageVersionOp,
    WikiPageVersionSummaryData,
    WikiScope,
    WikiTreeEntryData,
)
from agentflow_core.error_codes import ErrorCode
from agentflow_core.execution.runtime_partition import PersonalScopePartition, current_runtime_scope_partition
from agentflow_core.identity.principal import AuthenticatedPrincipal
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
    WikiSearchMode,
    WikiSearchQuery,
    delete_wiki_page,
    get_wiki_page,
    list_wiki_tree_page,
    move_wiki_page,
    search_wiki,
    upsert_wiki_page,
)
from agentflow_core.wiki.history_service import (
    WikiAuthorDetails,
    WikiPageVersionNotFound,
    WikiPageVersionPage,
    get_wiki_page_version,
    list_wiki_page_history_page,
    list_wiki_trash_page,
    load_wiki_author_details,
    read_wiki_citation,
    restore_wiki_page_version,
)
from agentflow_core.wiki.team_access import (
    TeamWikiPermissionError,
    require_team_wiki_delete,
    require_team_wiki_write,
    wiki_author,
)
from agentflow_core.wiki_spaces import TEAM_WIKI, WikiSpace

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


class WikiAuthorResponse(StrictWikiApiModel):
    """Who wrote a version's content: a person (``user``), or a service principal and the run that wrote it.

    ``display_name`` is the person's last verified display name, for ``user`` authors only. ``conversation_id`` is the
    conversation of the run, for ``service`` authors with a ``run_id`` only. Each is null when it does not apply or is
    not known (no recorded profile visible in the caller's scope, or the run is gone).
    """

    kind: Literal["user", "service"]
    id: str
    run_id: str | None
    display_name: str | None = None
    conversation_id: str | None = None


class WikiPageVersionSummaryResponse(StrictWikiApiModel):
    id: str
    path: str
    op: WikiPageVersionOp
    size_chars: int
    created_at: datetime
    updated_at: datetime
    recorded_at: datetime
    agent_id: str | None
    author: WikiAuthorResponse | None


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


def _author_response(author: WikiAuthorData | None, details: WikiAuthorDetails) -> WikiAuthorResponse | None:
    if author is None:
        return None
    return WikiAuthorResponse(
        kind=author.kind,
        id=author.id,
        run_id=author.run_id,
        display_name=details.display_names.get(author.id) if author.kind == "user" else None,
        conversation_id=details.conversation_ids.get(author.run_id) if author.run_id is not None else None,
    )


async def _author_details(
    principal: AuthenticatedPrincipal, versions: list[WikiPageVersionSummaryData]
) -> WikiAuthorDetails:
    """Resolve every author on one response in one batch, with names visible in the caller's runtime scope."""
    partition = current_runtime_scope_partition()
    return await load_wiki_author_details(
        (version.author for version in versions),
        tenant_name=principal.tenant_name,
        partition_keys=None if partition is None else (partition,),
    )


def _version_summary_response(
    version: WikiPageVersionSummaryData, details: WikiAuthorDetails
) -> WikiPageVersionSummaryResponse:
    return WikiPageVersionSummaryResponse(
        id=version.id,
        path=version.path,
        op=version.op,
        size_chars=version.size_chars,
        created_at=version.created_at,
        updated_at=version.updated_at,
        recorded_at=version.recorded_at,
        agent_id=version.agent_id,
        author=_author_response(version.author, details),
    )


async def _version_list_response(
    principal: AuthenticatedPrincipal, page: WikiPageVersionPage
) -> WikiPageVersionListResponse:
    details = await _author_details(principal, page.entries)
    return WikiPageVersionListResponse(
        entries=[_version_summary_response(entry, details) for entry in page.entries],
        next_cursor=page.next_cursor,
        has_more=page.has_more,
    )


def _permission_denied(error: TeamWikiPermissionError) -> ApiError:
    return ApiError(status.HTTP_403_FORBIDDEN, ErrorCode.WIKI_TEAM_CHANGE_FORBIDDEN, str(error))


@dataclass(frozen=True, slots=True)
class WikiResourceContext:
    """The caller and the wiki a request addresses."""

    principal: AuthenticatedPrincipal
    space: WikiSpace

    @property
    def is_team(self) -> bool:
        return self.space is TEAM_WIKI

    def author(self) -> WikiAuthorData:
        return wiki_author(self.principal, run_id=None)

    def require_write(self, *paths: str) -> None:
        if self.is_team:
            try:
                require_team_wiki_write(self.principal, paths, access=None)
            except TeamWikiPermissionError as error:
                raise _permission_denied(error) from error

    def require_delete(self) -> None:
        if self.is_team:
            try:
                require_team_wiki_delete(self.principal)
            except TeamWikiPermissionError as error:
                raise _permission_denied(error) from error


async def _resolve_wiki_context(
    request: Request, current_user: AuthenticatedPrincipal, scope: WikiScope
) -> WikiResourceContext:
    if scope == "team":
        return WikiResourceContext(principal=current_user, space=TEAM_WIKI)
    personal = await get_personal_resource_context(request, current_user)
    return WikiResourceContext(principal=personal.principal, space=PersonalScopePartition(personal.scope_partition_key))


ScopeQuery = Annotated[
    WikiScope,
    Query(description="personal (default): the caller's own wiki in the selected scope; team: the tenant's team wiki."),
]


async def get_wiki_resource_context(
    request: Request,
    scope: ScopeQuery = "personal",
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
) -> WikiResourceContext:
    """Resolve ``scope``: the personal partition as before, or the team wiki (no selected scope needed)."""
    return await _resolve_wiki_context(request, current_user, scope)


ListLimit = Annotated[WikiListLimit, Query(le=MAX_WIKI_API_LIST_LIMIT)]
DirectoryQuery = Annotated[WikiDirectory | None, Query(description="Optional directory prefix, such as projects/acme")]


class WikiCitationResponse(StrictWikiApiModel):
    path: str
    updated_at: datetime
    content: str


@router.get("/citation", response_model=WikiCitationResponse, responses=api_error_responses(403, 404, 422))
async def read_wiki_citation_endpoint(
    request: Request,
    source: Annotated[str, Query(min_length=1, max_length=8192)],
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
) -> WikiCitationResponse:
    """Read a cited revision; the locator names its wiki (``wiki://`` personal, ``wiki-team://`` team)."""
    try:
        scope, path, updated_at, _ = parse_wiki_citation_source(source)
    except ValueError as error:
        raise _invalid_request(error) from error
    context = await _resolve_wiki_context(request, current_user, scope)
    try:
        content = await read_wiki_citation(context.principal.user_id, source, partition=context.space)
    except ValueError as error:
        raise _invalid_request(error) from error
    if content is None:
        raise ApiError(404, ErrorCode.WIKI_CITATION_UNAVAILABLE, "The cited wiki revision is unavailable.")
    return WikiCitationResponse(path=path, updated_at=updated_at, content=content)


@router.get("/tree", response_model=WikiTreeListResponse, responses=api_error_responses(403, 422))
async def list_wiki_tree_endpoint(
    context: WikiResourceContext = Depends(get_wiki_resource_context),
    directory: DirectoryQuery = None,
    cursor: Annotated[WikiCursor | None, Query()] = None,
    limit: ListLimit = 100,
) -> WikiTreeListResponse:
    """List one directory level of the addressed wiki (``scope``): subdirectories with page counts, then pages."""
    try:
        page = await list_wiki_tree_page(
            context.principal.user_id,
            directory=directory,
            cursor=cursor,
            limit=limit,
            partition=context.space,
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
    context: WikiResourceContext = Depends(get_wiki_resource_context),
    directory: DirectoryQuery = None,
    cursor: Annotated[WikiCursor | None, Query()] = None,
    limit: Annotated[WikiSearchLimit, Query()] = 20,
    mode: Annotated[
        WikiSearchMode,
        Query(description="substring (default): exact case-insensitive text in path order; fulltext: ranked words."),
    ] = "substring",
) -> WikiSearchResponse:
    """Search the addressed wiki (``scope``): ``substring`` (default) matches exact text in path order; ``fulltext``
    ranks pages by words (``websearch_to_tsquery`` syntax) and returns their best lines first."""
    try:
        search_page = await search_wiki(
            context.principal.user_id,
            query,
            directory=directory,
            cursor=cursor,
            limit=limit,
            partition=context.space,
            mode=mode,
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
    context: WikiResourceContext = Depends(get_wiki_resource_context),
) -> WikiPageResponse:
    """Read one page of the addressed wiki (``scope``)."""
    page = await get_wiki_page(
        context.principal.user_id,
        path,
        partition=context.space,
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
    context: WikiResourceContext = Depends(get_wiki_resource_context),
) -> WikiPageResponse:
    """Create or replace a page of the addressed wiki (``scope``). Only people save team pages."""
    context.require_write(request.path)
    try:
        page = await upsert_wiki_page(
            context.principal.user_id,
            request.path,
            request.content,
            expected_updated_at=request.expected_updated_at,
            partition=context.space,
            author=context.author(),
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
    context: WikiResourceContext = Depends(get_wiki_resource_context),
) -> WikiPageResponse:
    """Move a page to a free path in the addressed wiki (``scope``). Only people move team pages."""
    context.require_write(request.source_path, request.destination_path)
    try:
        page = await move_wiki_page(
            context.principal.user_id,
            request.source_path,
            request.destination_path,
            expected_updated_at=request.expected_updated_at,
            partition=context.space,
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
    context: WikiResourceContext = Depends(get_wiki_resource_context),
) -> Response:
    """Delete a page of the addressed wiki (``scope``) into its trash. Only people delete team pages."""
    context.require_delete()
    try:
        await delete_wiki_page(
            context.principal.user_id,
            path,
            expected_updated_at=expected_updated_at,
            partition=context.space,
        )
    except WikiPageConflict as e:
        raise _page_conflict(path, "delete") from e
    except WikiPageNotFound as e:
        raise _page_not_found(path, "delete") from e
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get("/trash", response_model=WikiPageVersionListResponse, responses=api_error_responses(403, 422))
async def list_wiki_trash_endpoint(
    context: WikiResourceContext = Depends(get_wiki_resource_context),
    cursor: Annotated[WikiCursor | None, Query()] = None,
    limit: ListLimit = 100,
) -> WikiPageVersionListResponse:
    """List the deleted pages of the addressed wiki, newest first."""
    try:
        page = await list_wiki_trash_page(
            context.principal.user_id,
            cursor=cursor,
            limit=limit,
            partition=context.space,
        )
    except ValueError as e:
        raise _invalid_request(e) from e
    return await _version_list_response(context.principal, page)


@router.get("/page/versions", response_model=WikiPageVersionListResponse, responses=api_error_responses(403, 422))
async def list_wiki_page_versions_endpoint(
    path: Annotated[WikiPagePath, Query()],
    context: WikiResourceContext = Depends(get_wiki_resource_context),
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
            partition=context.space,
        )
    except ValueError as e:
        raise _invalid_request(e) from e
    return await _version_list_response(context.principal, page)


@router.get(
    "/versions/{version_id}",
    response_model=WikiPageVersionResponse,
    responses=api_error_responses(403, 404, 422),
)
async def get_wiki_page_version_endpoint(
    version_id: uuid.UUID,
    context: WikiResourceContext = Depends(get_wiki_resource_context),
) -> WikiPageVersionResponse:
    """Read one history or trash version of the addressed wiki (``scope``), with its content and author."""
    try:
        version = await get_wiki_page_version(
            context.principal.user_id,
            str(version_id),
            partition=context.space,
        )
    except WikiPageVersionNotFound as e:
        raise _version_not_found(str(version_id)) from e
    details = await _author_details(context.principal, [version])
    return WikiPageVersionResponse(**_version_summary_response(version, details).model_dump(), content=version.content)


@router.post(
    "/versions/{version_id}/restore",
    response_model=WikiPageResponse,
    responses=api_error_responses(403, 404, 409, 422),
    dependencies=[authorize(CALLER_OWNED)],
)
async def restore_wiki_page_version_endpoint(
    version_id: uuid.UUID,
    request: WikiPageRestoreRequest,
    context: WikiResourceContext = Depends(get_wiki_resource_context),
) -> WikiPageResponse:
    """Restore a version to its path without ever silently overwriting a live page.

    Without ``expected_updated_at`` the path must be empty (409 ``wiki_page_exists`` otherwise). With it, the live page
    must still be at that ``updated_at`` (409 ``wiki_page_conflict`` / 404 ``wiki_page_not_found`` otherwise) and its
    content is recorded in the page history before it is replaced.
    """
    if context.is_team:
        # A restore writes the version's path, which is known only once the version is read.
        context.require_write()
    try:
        page = await restore_wiki_page_version(
            context.principal.user_id,
            str(version_id),
            expected_updated_at=request.expected_updated_at,
            partition=context.space,
            author=context.author(),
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
