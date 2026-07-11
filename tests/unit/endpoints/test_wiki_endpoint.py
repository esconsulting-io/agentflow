from __future__ import annotations

from datetime import datetime
from unittest.mock import AsyncMock

from fastapi import HTTPException
import pytest

from app.endpoints import wiki
from app.middleware.auth0_middleware import AuthenticatedPrincipal
from framework.database.base import WikiPageData, WikiPageSummaryData, WikiTreeEntryData
from framework.wiki import WikiPageConflict, WikiPageNotFound
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]


def _test_user() -> AuthenticatedPrincipal:
    return authenticated_principal_fixture(
        user_id=canonical_test_user_id("auth0|user_test"),
        email="test@example.com",
        tenant_name="tenant-a",
        name="Test User",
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


async def test_list_wiki_pages_endpoint_uses_current_user(monkeypatch: pytest.MonkeyPatch) -> None:
    mock_list = AsyncMock(
        return_value=[
            WikiPageSummaryData(
                owner_user_id=canonical_test_user_id("auth0|user_test"),
                path="home.md",
                size_chars=12,
                created_at=datetime(2026, 5, 24, 12, 0, 0),
                updated_at=datetime(2026, 5, 24, 12, 30, 0),
            )
        ]
    )
    monkeypatch.setattr(wiki, "list_wiki_page_summaries", mock_list)

    response = await wiki.list_wiki_pages_endpoint(
        current_user=_test_user(),
        directory="projects",
        limit=25,
    )

    assert response[0].path == "home.md"
    mock_list.assert_awaited_once_with(canonical_test_user_id("auth0|user_test"), directory="projects", limit=25)


async def test_get_wiki_page_endpoint_returns_404_for_missing_page(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(wiki, "get_wiki_page", AsyncMock(return_value=None))

    with pytest.raises(HTTPException) as exc_info:
        await wiki.get_wiki_page_endpoint(current_user=_test_user(), path="missing.md")

    assert exc_info.value.status_code == 404


async def test_list_wiki_tree_endpoint_uses_current_user(monkeypatch: pytest.MonkeyPatch) -> None:
    mock_list = AsyncMock(return_value=[WikiTreeEntryData(kind="directory", path="projects", page_count=2)])
    monkeypatch.setattr(wiki, "list_wiki_tree_entries", mock_list)

    response = await wiki.list_wiki_tree_endpoint(
        current_user=_test_user(),
        directory=None,
        limit=25,
    )

    assert response[0].path == "projects"
    assert response[0].kind == "directory"
    mock_list.assert_awaited_once_with(canonical_test_user_id("auth0|user_test"), directory=None, limit=25)


async def test_save_wiki_page_endpoint_passes_cas_timestamp(monkeypatch: pytest.MonkeyPatch) -> None:
    mock_save = AsyncMock(return_value=_page(content="# Updated"))
    monkeypatch.setattr(wiki, "upsert_wiki_page", mock_save)

    response = await wiki.save_wiki_page_endpoint(
        request=wiki.WikiPageWriteRequest(
            path="home.md",
            content="# Updated",
            expected_updated_at="2026-05-24T12:00:00",
        ),
        current_user=_test_user(),
    )

    assert response.content == "# Updated"
    mock_save.assert_awaited_once_with(
        canonical_test_user_id("auth0|user_test"),
        "home.md",
        "# Updated",
        expected_updated_at=datetime(2026, 5, 24, 12, 0, 0),
    )


async def test_save_wiki_page_endpoint_maps_conflict(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(wiki, "upsert_wiki_page", AsyncMock(side_effect=WikiPageConflict("stale")))

    with pytest.raises(HTTPException) as exc_info:
        await wiki.save_wiki_page_endpoint(
            request=wiki.WikiPageWriteRequest(path="home.md", content="# Updated"),
            current_user=_test_user(),
        )

    assert exc_info.value.status_code == 409


async def test_delete_wiki_page_endpoint_maps_not_found(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(wiki, "delete_wiki_page", AsyncMock(side_effect=WikiPageNotFound("missing")))

    with pytest.raises(HTTPException) as exc_info:
        await wiki.delete_wiki_page_endpoint(
            current_user=_test_user(),
            path="missing.md",
            expected_updated_at="2026-05-24T12:00:00",
        )

    assert exc_info.value.status_code == 404
