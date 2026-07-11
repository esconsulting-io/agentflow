"""Wiki API endpoints for user-owned synthesized memory pages."""

from __future__ import annotations

from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, Field

from app.middleware.auth0_middleware import AuthenticatedPrincipal, get_current_user
from framework.database.base import WikiPageData, WikiPageSummaryData, WikiTreeEntryData
from framework.wiki import (
    MAX_WIKI_PAGE_CHARS,
    MAX_WIKI_PATH_CHARS,
    WikiPageConflict,
    WikiPageNotFound,
    delete_wiki_page,
    get_wiki_page,
    list_wiki_page_summaries,
    list_wiki_tree_entries,
    upsert_wiki_page,
    validate_wiki_expected_updated_at,
)

router = APIRouter(prefix="/wiki", tags=["wiki"])

MAX_WIKI_API_LIST_LIMIT = 200


class WikiPageSummaryResponse(BaseModel):
    path: str
    size_chars: int
    created_at: str
    updated_at: str


class WikiPageResponse(BaseModel):
    path: str
    content: str
    created_at: str
    updated_at: str


class WikiTreeEntryResponse(BaseModel):
    kind: str
    path: str
    page_count: int | None = None
    size_chars: int | None = None
    created_at: str | None = None
    updated_at: str | None = None


class WikiPageWriteRequest(BaseModel):
    path: str = Field(min_length=1, max_length=MAX_WIKI_PATH_CHARS)
    content: str = Field(min_length=1, max_length=MAX_WIKI_PAGE_CHARS)
    expected_updated_at: str | None = Field(default=None)


class WikiDeleteResponse(BaseModel):
    status: Literal["deleted"]


def _parse_expected_updated_at(value: str | None):
    try:
        return validate_wiki_expected_updated_at(value)
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e)) from e


def _summary_response(page: WikiPageSummaryData) -> WikiPageSummaryResponse:
    return WikiPageSummaryResponse(
        path=page.path,
        size_chars=page.size_chars,
        created_at=page.created_at.isoformat(),
        updated_at=page.updated_at.isoformat(),
    )


def _page_response(page: WikiPageData) -> WikiPageResponse:
    return WikiPageResponse(
        path=page.path,
        content=page.content,
        created_at=page.created_at.isoformat(),
        updated_at=page.updated_at.isoformat(),
    )


def _tree_entry_response(entry: WikiTreeEntryData) -> WikiTreeEntryResponse:
    return WikiTreeEntryResponse(
        kind=entry.kind,
        path=entry.path,
        page_count=entry.page_count,
        size_chars=entry.size_chars,
        created_at=entry.created_at.isoformat() if entry.created_at else None,
        updated_at=entry.updated_at.isoformat() if entry.updated_at else None,
    )


@router.get("/pages", response_model=list[WikiPageSummaryResponse])
async def list_wiki_pages_endpoint(
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
    directory: str | None = Query(None, description="Optional directory prefix, such as projects"),
    limit: int = Query(100, ge=1, le=MAX_WIKI_API_LIST_LIMIT),
):
    try:
        pages = await list_wiki_page_summaries(
            current_user.user_id,
            directory=directory,
            limit=limit,
        )
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e)) from e
    return [_summary_response(page) for page in pages]


@router.get("/tree", response_model=list[WikiTreeEntryResponse])
async def list_wiki_tree_endpoint(
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
    directory: str | None = Query(None, description="Optional directory prefix, such as projects/acme"),
    limit: int = Query(100, ge=1, le=MAX_WIKI_API_LIST_LIMIT),
):
    try:
        entries = await list_wiki_tree_entries(
            current_user.user_id,
            directory=directory,
            limit=limit,
        )
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e)) from e
    return [_tree_entry_response(entry) for entry in entries]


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


@router.put("/page", response_model=WikiPageResponse)
async def save_wiki_page_endpoint(
    request: WikiPageWriteRequest,
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
):
    expected_updated_at = _parse_expected_updated_at(request.expected_updated_at)
    try:
        page = await upsert_wiki_page(
            current_user.user_id,
            request.path,
            request.content,
            expected_updated_at=expected_updated_at,
        )
    except WikiPageConflict as e:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(e)) from e
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e)) from e
    return _page_response(page)


@router.delete("/page", response_model=WikiDeleteResponse)
async def delete_wiki_page_endpoint(
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
    path: str = Query(..., min_length=1, max_length=MAX_WIKI_PATH_CHARS),
    expected_updated_at: str = Query(..., min_length=1),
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
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(e)) from e
    except WikiPageNotFound as e:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(e)) from e
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e)) from e
    return WikiDeleteResponse(status="deleted")
