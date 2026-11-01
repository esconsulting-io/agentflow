from __future__ import annotations

from datetime import datetime
import json
from unittest.mock import AsyncMock

from fastapi import FastAPI, HTTPException
from httpx import ASGITransport, AsyncClient
from pydantic import ValidationError
import pytest

from app.endpoints import wiki
from app.endpoints.personal_scope import PersonalResourceContext
from app.middleware.auth0_middleware import AuthenticatedPrincipal, get_current_user
from framework.database.base import WikiDirectoryTreeEntryData, WikiPageData, WikiPageSummaryData
from framework.wiki import (
    WikiPageConflict,
    WikiPageMoveCollision,
    WikiPageNotFound,
    WikiPageSummaryPage,
    WikiScopePartition,
    WikiSearchMatch,
    WikiSearchPage,
    WikiTreePage,
)
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]


def _test_user() -> AuthenticatedPrincipal:
    return authenticated_principal_fixture(
        user_id=canonical_test_user_id("auth0|user_test"),
        email="test@example.com",
        tenant_name="tenant-a",
        name="Test User",
    )


def _personal_context(scope_partition_key: str | None = None) -> PersonalResourceContext:
    return PersonalResourceContext(
        principal=_test_user(),
        scope_partition_key=scope_partition_key,
    )


def _page(path: str = "home.md", content: str = "# Home") -> WikiPageData:
    timestamp = datetime(2026, 5, 24, 12, 0, 0)
    return WikiPageData(
        owner_user_id=canonical_test_user_id("auth0|user_test"),
        path=path,
        content=content,
        created_at=timestamp,
        updated_at=timestamp,
    )


def _wiki_test_app() -> FastAPI:
    app = FastAPI()
    app.include_router(wiki.router, prefix="/api/v1")
    app.dependency_overrides[get_current_user] = _test_user
    return app


async def test_list_wiki_pages_endpoint_uses_current_user(monkeypatch: pytest.MonkeyPatch) -> None:
    mock_list = AsyncMock(
        return_value=WikiPageSummaryPage(
            entries=[
                WikiPageSummaryData(
                    owner_user_id=canonical_test_user_id("auth0|user_test"),
                    path="home.md",
                    size_chars=12,
                    created_at=datetime(2026, 5, 24, 12, 0, 0),
                    updated_at=datetime(2026, 5, 24, 12, 30, 0),
                )
            ],
            next_cursor="page-cursor",
            has_more=True,
        )
    )
    monkeypatch.setattr(wiki, "list_wiki_page_summary_page", mock_list)

    scope_partition_key = "scope:v1:tenant-a:account:account-1"
    response = await wiki.list_wiki_pages_endpoint(
        context=_personal_context(scope_partition_key),
        directory="projects",
        cursor="current-cursor",
        limit=25,
    )

    assert response.entries[0].path == "home.md"
    assert response.next_cursor == "page-cursor"
    assert response.has_more is True
    mock_list.assert_awaited_once_with(
        canonical_test_user_id("auth0|user_test"),
        directory="projects",
        cursor="current-cursor",
        limit=25,
        partition=WikiScopePartition(scope_partition_key),
    )


async def test_get_wiki_page_endpoint_returns_404_for_missing_page(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(wiki, "get_wiki_page", AsyncMock(return_value=None))

    with pytest.raises(HTTPException) as exc_info:
        await wiki.get_wiki_page_endpoint(context=_personal_context(), path="missing.md")

    assert exc_info.value.status_code == 404


async def test_list_wiki_tree_endpoint_uses_current_user(monkeypatch: pytest.MonkeyPatch) -> None:
    mock_list = AsyncMock(
        return_value=WikiTreePage(
            entries=[WikiDirectoryTreeEntryData(path="projects", page_count=2)],
            next_cursor=None,
            has_more=False,
        )
    )
    monkeypatch.setattr(wiki, "list_wiki_tree_page", mock_list)

    response = await wiki.list_wiki_tree_endpoint(
        context=_personal_context(),
        directory=None,
        cursor=None,
        limit=25,
    )

    assert response.entries[0].path == "projects"
    assert response.entries[0].kind == "directory"
    assert response.has_more is False
    mock_list.assert_awaited_once_with(
        canonical_test_user_id("auth0|user_test"),
        directory=None,
        cursor=None,
        limit=25,
        partition=WikiScopePartition(None),
    )


async def test_search_wiki_endpoint_returns_exact_paginated_contract(monkeypatch: pytest.MonkeyPatch) -> None:
    mock_search = AsyncMock(
        return_value=WikiSearchPage(
            matches=[
                WikiSearchMatch(
                    path="projects/acme.md",
                    line_number=3,
                    snippet="needle decision",
                    match_type="content",
                )
            ],
            next_cursor="next-page",
            has_more=True,
        )
    )
    monkeypatch.setattr(wiki, "search_wiki", mock_search)

    response = await wiki.search_wiki_endpoint(
        context=_personal_context(),
        query="needle",
        directory=None,
        cursor=None,
        limit=25,
    )

    assert response.model_dump() == {
        "matches": [
            {
                "path": "projects/acme.md",
                "line_number": 3,
                "snippet": "needle decision",
                "match_type": "content",
            }
        ],
        "next_cursor": "next-page",
        "has_more": True,
    }
    mock_search.assert_awaited_once_with(
        canonical_test_user_id("auth0|user_test"),
        "needle",
        directory=None,
        cursor=None,
        limit=25,
        partition=WikiScopePartition(None),
    )


async def test_search_wiki_endpoint_maps_invalid_cursor(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(wiki, "search_wiki", AsyncMock(side_effect=ValueError("cursor is invalid")))

    with pytest.raises(HTTPException) as exc_info:
        await wiki.search_wiki_endpoint(
            context=_personal_context(),
            query="needle",
            directory=None,
            cursor="bad",
            limit=20,
        )

    assert exc_info.value.status_code == 400
    assert exc_info.value.detail == "cursor is invalid"


async def test_search_wiki_response_contract_rejects_unknown_fields() -> None:
    schema = wiki.WikiSearchMatchResponse.model_json_schema()
    assert schema["additionalProperties"] is False
    assert schema["properties"]["match_type"]["enum"] == ["path", "content"]


async def test_save_wiki_page_endpoint_passes_cas_timestamp(monkeypatch: pytest.MonkeyPatch) -> None:
    mock_save = AsyncMock(return_value=_page(content="# Updated"))
    monkeypatch.setattr(wiki, "upsert_wiki_page", mock_save)

    response = await wiki.save_wiki_page_endpoint(
        request=wiki.WikiPageUpdateRequest(
            path="home.md",
            content="# Updated",
            expected_updated_at="2026-05-24T12:00:00",
        ),
        context=_personal_context(),
    )

    assert response.content == "# Updated"
    mock_save.assert_awaited_once_with(
        canonical_test_user_id("auth0|user_test"),
        "home.md",
        "# Updated",
        expected_updated_at=datetime(2026, 5, 24, 12, 0, 0),
        partition=WikiScopePartition(None),
    )


async def test_save_wiki_page_endpoint_maps_conflict(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        wiki, "upsert_wiki_page", AsyncMock(side_effect=WikiPageConflict("home.md", datetime(2026, 5, 24, 12, 0, 1)))
    )

    with pytest.raises(HTTPException) as exc_info:
        await wiki.save_wiki_page_endpoint(
            request=wiki.WikiPageCreateRequest(path="home.md", content="# Updated"),
            context=_personal_context(),
        )

    assert exc_info.value.status_code == 409
    assert exc_info.value.detail == {
        "error_code": "wiki_page_conflict",
        "message": "Wiki page changed since it was loaded.",
        "path": "home.md",
        "operation": "save",
    }
    assert exc_info.value.headers == {"X-AgentFlow-Error-Code": "wiki_page_conflict"}


async def test_save_wiki_page_endpoint_maps_concurrent_deletion(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(wiki, "upsert_wiki_page", AsyncMock(side_effect=WikiPageNotFound("home.md")))

    with pytest.raises(HTTPException) as exc_info:
        await wiki.save_wiki_page_endpoint(
            request=wiki.WikiPageUpdateRequest(
                path="home.md",
                content="# Draft",
                expected_updated_at="2026-05-24T12:00:00",
            ),
            context=_personal_context(),
        )

    assert exc_info.value.status_code == 404
    assert exc_info.value.detail == {
        "error_code": "wiki_page_not_found",
        "message": "Wiki page no longer exists.",
        "path": "home.md",
        "operation": "save",
    }
    assert exc_info.value.headers == {"X-AgentFlow-Error-Code": "wiki_page_not_found"}


async def test_delete_wiki_page_endpoint_maps_conflict(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        wiki, "delete_wiki_page", AsyncMock(side_effect=WikiPageConflict("home.md", datetime(2026, 5, 24, 12, 0, 1)))
    )

    with pytest.raises(HTTPException) as exc_info:
        await wiki.delete_wiki_page_endpoint(
            context=_personal_context(),
            path="home.md",
            expected_updated_at="2026-05-24T12:00:00",
        )

    assert exc_info.value.status_code == 409
    assert exc_info.value.detail == {
        "error_code": "wiki_page_conflict",
        "message": "Wiki page changed since it was loaded.",
        "path": "home.md",
        "operation": "delete",
    }
    assert exc_info.value.headers == {"X-AgentFlow-Error-Code": "wiki_page_conflict"}


async def test_move_wiki_page_endpoint_passes_owner_and_cas(monkeypatch: pytest.MonkeyPatch) -> None:
    mock_move = AsyncMock(return_value=_page(path="archive/home.md"))
    monkeypatch.setattr(wiki, "move_wiki_page", mock_move)

    response = await wiki.move_wiki_page_endpoint(
        request=wiki.WikiPageMoveRequest(
            source_path="home.md",
            destination_path="archive/home.md",
            expected_updated_at="2026-05-24T12:00:00",
        ),
        context=_personal_context(),
    )

    assert isinstance(response, wiki.WikiPageResponse)
    assert response.path == "archive/home.md"
    mock_move.assert_awaited_once_with(
        canonical_test_user_id("auth0|user_test"),
        "home.md",
        "archive/home.md",
        expected_updated_at=datetime(2026, 5, 24, 12, 0, 0),
        partition=WikiScopePartition(None),
    )


@pytest.mark.parametrize(
    ("error", "expected_status", "expected_code"),
    [
        (WikiPageConflict("home.md", datetime(2026, 5, 24, 12, 0, 1)), 409, "source_conflict"),
        (WikiPageMoveCollision("archive/home.md"), 409, "destination_exists"),
        (WikiPageNotFound("home.md"), 404, "source_not_found"),
        (ValueError("invalid destination"), 400, "invalid_move"),
    ],
)
async def test_move_wiki_page_endpoint_returns_structured_errors(
    monkeypatch: pytest.MonkeyPatch,
    error: Exception,
    expected_status: int,
    expected_code: str,
) -> None:
    monkeypatch.setattr(wiki, "move_wiki_page", AsyncMock(side_effect=error))

    response = await wiki.move_wiki_page_endpoint(
        request=wiki.WikiPageMoveRequest(
            source_path="home.md",
            destination_path="archive/home.md",
            expected_updated_at="2026-05-24T12:00:00",
        ),
        context=_personal_context(),
    )

    assert response.status_code == expected_status
    assert json.loads(response.body) == {"code": expected_code, "message": str(error)}


async def test_wiki_move_request_rejects_noncanonical_cas_timestamp() -> None:
    with pytest.raises(ValueError):
        wiki.WikiPageMoveRequest(
            source_path="home.md",
            destination_path="archive/home.md",
            expected_updated_at="2026-05-24 12:00:00",
        )


@pytest.mark.parametrize(
    ("destination_path", "expected_message"),
    [
        ("archive/source.txt", "wiki page paths must end with .md"),
        (f"{'a' * 498}.md", "path cannot exceed 500 characters"),
    ],
)
async def test_move_wiki_page_endpoint_returns_structured_invalid_destination(
    destination_path: str,
    expected_message: str,
) -> None:
    response = await wiki.move_wiki_page_endpoint(
        request=wiki.WikiPageMoveRequest(
            source_path="source.md",
            destination_path=destination_path,
            expected_updated_at="2026-05-24T12:00:00",
        ),
        context=_personal_context(),
    )

    assert response.status_code == 400
    assert json.loads(response.body) == {"code": "invalid_move", "message": expected_message}


async def test_move_wiki_page_endpoint_rejects_maximum_cas_with_structured_error() -> None:
    response = await wiki.move_wiki_page_endpoint(
        request=wiki.WikiPageMoveRequest(
            source_path="source.md",
            destination_path="archive/source.md",
            expected_updated_at="9999-12-31T23:59:59.999999",
        ),
        context=_personal_context(),
    )

    assert response.status_code == 400
    assert json.loads(response.body) == {
        "code": "invalid_move",
        "message": "expected_updated_at must be earlier than the maximum supported datetime",
    }


async def test_delete_wiki_page_endpoint_maps_not_found(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(wiki, "delete_wiki_page", AsyncMock(side_effect=WikiPageNotFound("home.md")))

    with pytest.raises(HTTPException) as exc_info:
        await wiki.delete_wiki_page_endpoint(
            context=_personal_context(),
            path="missing.md",
            expected_updated_at="2026-05-24T12:00:00",
        )

    assert exc_info.value.status_code == 404
    assert exc_info.value.detail["error_code"] == "wiki_page_not_found"
    assert exc_info.value.detail["operation"] == "delete"


async def test_save_wiki_page_route_rejects_unknown_request_properties(monkeypatch: pytest.MonkeyPatch) -> None:
    save_mock = AsyncMock(side_effect=AssertionError("invalid request must not reach the service"))
    monkeypatch.setattr(wiki, "upsert_wiki_page", save_mock)

    async with AsyncClient(transport=ASGITransport(app=_wiki_test_app()), base_url="http://test") as client:
        response = await client.put(
            "/api/v1/wiki/page",
            json={"path": "home.md", "content": "# Home", "unexpected": "ignored before AFW-WIKI-012"},
        )

    assert response.status_code == 422
    details = response.json()["detail"]
    assert any(
        detail["type"] == "extra_forbidden" and detail["input"] == "ignored before AFW-WIKI-012" for detail in details
    )
    save_mock.assert_not_awaited()


async def test_save_wiki_page_route_rejects_non_contract_timestamp(monkeypatch: pytest.MonkeyPatch) -> None:
    save_mock = AsyncMock(side_effect=AssertionError("invalid request must not reach the service"))
    monkeypatch.setattr(wiki, "upsert_wiki_page", save_mock)

    async with AsyncClient(transport=ASGITransport(app=_wiki_test_app()), base_url="http://test") as client:
        response = await client.put(
            "/api/v1/wiki/page",
            json={"path": "home.md", "content": "# Home", "expected_updated_at": "2026-05-24T12:00:00Z"},
        )

    assert response.status_code == 422
    details = response.json()["detail"]
    assert any(detail["type"] == "string_pattern_mismatch" for detail in details)
    assert any(detail["loc"][-1] == "expected_updated_at" for detail in details)
    save_mock.assert_not_awaited()


async def test_wiki_openapi_schema_exposes_strict_exact_contracts() -> None:
    schemas = _wiki_test_app().openapi()["components"]["schemas"]

    assert "WikiPageWriteRequest" not in schemas
    create_schema = schemas["WikiPageCreateRequest"]
    update_schema = schemas["WikiPageUpdateRequest"]
    assert create_schema["additionalProperties"] is False
    assert "expected_updated_at" not in create_schema["properties"]
    assert update_schema["additionalProperties"] is False
    timestamp_schema = update_schema["properties"]["expected_updated_at"]
    assert timestamp_schema["maxLength"] == wiki.MAX_WIKI_UPDATED_AT_CHARS
    assert timestamp_schema["pattern"] == wiki.WIKI_EXPECTED_UPDATED_AT_PATTERN

    directory_schema = schemas["WikiDirectoryTreeEntryResponse"]
    assert directory_schema["additionalProperties"] is False
    assert set(directory_schema["required"]) == {"kind", "path", "page_count"}
    assert "size_chars" not in directory_schema["properties"]
    page_entry_schema = schemas["WikiPageTreeEntryResponse"]
    assert page_entry_schema["additionalProperties"] is False
    assert set(page_entry_schema["required"]) == {"kind", "path", "size_chars", "created_at", "updated_at"}
    assert "page_count" not in page_entry_schema["properties"]

    page_schema = schemas["WikiPageResponse"]
    assert page_schema["additionalProperties"] is False
    assert page_schema["properties"]["created_at"] == {"type": "string", "format": "date-time", "title": "Created At"}
    assert page_schema["properties"]["updated_at"] == {"type": "string", "format": "date-time", "title": "Updated At"}


async def test_wiki_tree_kind_rejects_values_outside_the_wire_contract() -> None:
    with pytest.raises(ValidationError, match="Input should be 'directory'"):
        wiki.WikiDirectoryTreeEntryResponse(kind="bogus", path="projects", page_count=1)  # type: ignore[arg-type]


async def test_wiki_tree_entries_reject_hybrid_fields() -> None:
    with pytest.raises(ValidationError, match="Extra inputs are not permitted"):
        wiki.WikiDirectoryTreeEntryResponse(
            kind="directory",
            path="projects",
            page_count=1,
            size_chars=10,  # type: ignore[call-arg]
        )


async def test_wiki_pagination_models_reject_impossible_cursor_states() -> None:
    with pytest.raises(ValidationError):
        wiki.ContinuingWikiSearchResponse(matches=[], next_cursor="cursor", has_more=False)  # type: ignore[arg-type]
    with pytest.raises(ValidationError):
        wiki.CompleteWikiSearchResponse(matches=[], next_cursor="cursor")  # type: ignore[arg-type]
