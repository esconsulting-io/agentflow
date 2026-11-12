from fastapi import HTTPException
import pytest
from starlette.requests import Request

from app.endpoints.knowledge_bases import search as search_endpoint
from app.middleware.auth0_middleware import AuthenticatedPrincipal
from app.schemas.knowledge_bases import KBSearchRequest, MultiKBSearchRequest
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id


def _auth_user(tenant_name: str) -> AuthenticatedPrincipal:
    return authenticated_principal_fixture(
        user_id=canonical_test_user_id("auth0|test"), email="test@example.com", tenant_name=tenant_name
    )


def _request() -> Request:
    return Request({"type": "http", "method": "POST", "path": "/api/v1/knowledge-bases/search", "headers": []})


class _FakeSearchKB:
    id = "kb-id"
    name = "Website KB"
    source_type = "website"
    source_config = {"website": {"needs_refresh": True}}
    _initialized = True

    async def initialize(self) -> None:
        self._initialized = True

    async def search(self, **_kwargs):
        return []


class _FakeProcessingWebsiteKB(_FakeSearchKB):
    source_config = {"processing_status": "queued", "website": {}}


class _StaleEmbeddingKB(_FakeSearchKB):
    async def search(self, **_kwargs):
        raise HTTPException(
            status_code=409,
            detail="Knowledge base embeddings are out of date for the selected model.",
        )


@pytest.mark.asyncio
async def test_website_search_uses_last_published_index_when_refresh_is_needed(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fake_get_authorized_kb_from_database(_id: str, _current_user, **_kwargs) -> _FakeSearchKB:
        return _FakeSearchKB()

    monkeypatch.setattr(search_endpoint, "get_authorized_kb_from_database", fake_get_authorized_kb_from_database)

    result = await search_endpoint.search_knowledge_base(
        _request(),
        KBSearchRequest(query="pricing"),
        knowledge_base_id="kb-id",
        current_user=_auth_user("contoso"),
    )

    assert result["total_results"] == 0
    assert result["search_metadata"]["knowledge_bases_searched"] == ["Website KB"]


@pytest.mark.asyncio
async def test_search_endpoint_does_not_reinterpret_source_processing_state(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fake_get_authorized_kb_from_database(_id: str, _current_user, **_kwargs) -> _FakeProcessingWebsiteKB:
        return _FakeProcessingWebsiteKB()

    monkeypatch.setattr(search_endpoint, "get_authorized_kb_from_database", fake_get_authorized_kb_from_database)

    result = await search_endpoint.search_knowledge_base(
        _request(),
        KBSearchRequest(query="pricing"),
        knowledge_base_id="kb-id",
        current_user=_auth_user("contoso"),
    )

    assert result["total_results"] == 0
    assert result["search_metadata"]["knowledge_bases_searched"] == ["Website KB"]


@pytest.mark.asyncio
async def test_multi_kb_search_uses_last_published_index_for_stale_website_kb(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def fake_get_authorized_kb_from_database(_id: str, _current_user, **_kwargs) -> _FakeSearchKB:
        return _FakeSearchKB()

    monkeypatch.setattr(search_endpoint, "get_authorized_kb_from_database", fake_get_authorized_kb_from_database)

    result = await search_endpoint.search_multiple_knowledge_bases(
        _request(),
        MultiKBSearchRequest(query="pricing", kb_ids=["kb-id"]),
        current_user=_auth_user("contoso"),
    )

    assert result["total_results"] == 0
    assert result["search_metadata"]["knowledge_bases_searched"] == ["Website KB"]


@pytest.mark.asyncio
async def test_multi_kb_search_preserves_single_kb_search_error(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fake_get_authorized_kb_from_database(_id: str, _current_user, **_kwargs) -> _StaleEmbeddingKB:
        return _StaleEmbeddingKB()

    async def fail_if_fusion_runs(**_kwargs):
        pytest.fail("single-KB multi search should use the single-KB endpoint path")

    monkeypatch.setattr(search_endpoint, "get_authorized_kb_from_database", fake_get_authorized_kb_from_database)
    monkeypatch.setattr(search_endpoint, "search_multiple_kbs", fail_if_fusion_runs)

    with pytest.raises(HTTPException) as exc_info:
        await search_endpoint.search_multiple_knowledge_bases(
            _request(),
            MultiKBSearchRequest(query="pricing", kb_ids=["kb-id"]),
            current_user=_auth_user("contoso"),
        )

    assert exc_info.value.status_code == 409
    assert "out of date" in str(exc_info.value.detail)
