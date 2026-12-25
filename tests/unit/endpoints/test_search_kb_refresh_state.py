import pytest
from starlette.requests import Request

from agentflow_core.app.endpoints.knowledge_bases import search as search_endpoint
from agentflow_core.app.schemas.knowledge_bases import KBSearchRequest
from agentflow_core.identity.principal import AuthenticatedPrincipal
from agentflow_core.knowledge.multi_kb_search import KnowledgeSearch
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


class _FakeProcessingWebsiteKB(_FakeSearchKB):
    source_config = {"processing_status": "queued", "website": {}}


async def _search_published_index(knowledge_bases, _params, *, limit):
    return KnowledgeSearch(documents=[], searched=knowledge_bases, errors=[], truncated=False, list_depth=limit * 2)


@pytest.mark.asyncio
async def test_website_search_uses_last_published_index_when_refresh_is_needed(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fake_get_authorized_kb_from_database(_id: str, _current_user, **_kwargs) -> _FakeSearchKB:
        return _FakeSearchKB()

    monkeypatch.setattr(search_endpoint, "get_authorized_kb_from_database", fake_get_authorized_kb_from_database)
    monkeypatch.setattr(search_endpoint, "search_knowledge_bases", _search_published_index)

    result = await search_endpoint.search_knowledge_base(
        _request(),
        KBSearchRequest(query="pricing"),
        knowledge_base_id="kb-id",
        current_user=_auth_user("contoso"),
    )

    assert result.total_results == 0
    assert result.search_metadata.knowledge_bases_searched == ["Website KB"]


@pytest.mark.asyncio
async def test_search_endpoint_does_not_reinterpret_source_processing_state(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fake_get_authorized_kb_from_database(_id: str, _current_user, **_kwargs) -> _FakeProcessingWebsiteKB:
        return _FakeProcessingWebsiteKB()

    monkeypatch.setattr(search_endpoint, "get_authorized_kb_from_database", fake_get_authorized_kb_from_database)
    monkeypatch.setattr(search_endpoint, "search_knowledge_bases", _search_published_index)

    result = await search_endpoint.search_knowledge_base(
        _request(),
        KBSearchRequest(query="pricing"),
        knowledge_base_id="kb-id",
        current_user=_auth_user("contoso"),
    )

    assert result.total_results == 0
    assert result.search_metadata.knowledge_bases_searched == ["Website KB"]
