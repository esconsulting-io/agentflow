from fastapi import HTTPException
import pytest

from app.endpoints.knowledge_bases import search as search_endpoint
from app.middleware.auth0_middleware import AuthenticatedPrincipal
from app.schemas.knowledge_bases import KBSearchRequest, MultiKBSearchRequest
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id


def _auth_user(tenant_name: str) -> AuthenticatedPrincipal:
    return authenticated_principal_fixture(
        user_id=canonical_test_user_id("auth0|test"), email="test@example.com", tenant_name=tenant_name
    )


class _FakeSearchKB:
    name = "Website KB"
    source_type = "website"
    source_config = {"website": {"needs_refresh": True}}
    _initialized = True

    async def initialize(self) -> None:
        raise AssertionError("stale website KBs should not initialize before search")

    async def search(self, **_kwargs):
        raise AssertionError("stale website KBs should not be searched")


class _FakeProcessingWebsiteKB(_FakeSearchKB):
    source_config = {"website": {"processing_status": "queued"}}


@pytest.mark.asyncio
async def test_website_search_requires_refresh_when_index_is_stale(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fake_get_authorized_kb_from_database(_id: str, _current_user) -> _FakeSearchKB:
        return _FakeSearchKB()

    monkeypatch.setattr(search_endpoint, "get_authorized_kb_from_database", fake_get_authorized_kb_from_database)

    with pytest.raises(HTTPException) as exc_info:
        await search_endpoint.search_knowledge_base(
            KBSearchRequest(query="pricing"),
            id="kb-id",
            current_user=_auth_user("syncly"),
        )

    assert exc_info.value.status_code == 409
    assert exc_info.value.detail == "Website knowledge base 'Website KB' must be refreshed before search"


@pytest.mark.asyncio
async def test_website_search_blocks_queued_background_crawls(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fake_get_authorized_kb_from_database(_id: str, _current_user) -> _FakeProcessingWebsiteKB:
        return _FakeProcessingWebsiteKB()

    monkeypatch.setattr(search_endpoint, "get_authorized_kb_from_database", fake_get_authorized_kb_from_database)

    with pytest.raises(HTTPException) as exc_info:
        await search_endpoint.search_knowledge_base(
            KBSearchRequest(query="pricing"),
            id="kb-id",
            current_user=_auth_user("syncly"),
        )

    assert exc_info.value.status_code == 409
    assert exc_info.value.detail == (
        "Website knowledge base 'Website KB' is still processing and cannot be searched yet"
    )


@pytest.mark.asyncio
async def test_multi_kb_search_requires_refresh_for_stale_website_kb(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fake_get_authorized_kb_from_database(_id: str, _current_user) -> _FakeSearchKB:
        return _FakeSearchKB()

    monkeypatch.setattr(search_endpoint, "get_authorized_kb_from_database", fake_get_authorized_kb_from_database)

    with pytest.raises(HTTPException) as exc_info:
        await search_endpoint.search_multiple_knowledge_bases(
            MultiKBSearchRequest(query="pricing", kb_ids=["kb-id"]),
            current_user=_auth_user("syncly"),
        )

    assert exc_info.value.status_code == 409
    # The multi-KB path enforces the gate inside ``search_multiple_kbs`` so all
    # entry points (REST, agent-scoped search, retrieval tool) share it. The
    # detail aggregates every stale website KB so the UI can prompt for them
    # in a single round-trip.
    assert exc_info.value.detail == ("Website knowledge base(s) must be refreshed before search: 'Website KB'")
