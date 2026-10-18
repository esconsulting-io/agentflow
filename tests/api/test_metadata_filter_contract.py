"""Malformed filters fail HTTP validation before KB loading or provider work."""

from unittest.mock import AsyncMock

from httpx import ASGITransport, AsyncClient
import pytest

from app.asgi import app
from app.endpoints import execution, knowledge_bases_catalog
from app.endpoints.knowledge_bases import filter as document_filter, search
from app.middleware.auth0_middleware import get_current_principal, get_current_user
from tests.fixtures.principals import authenticated_principal_fixture

pytestmark = [pytest.mark.api, pytest.mark.asyncio]
KB_ID = "013e600a-97c5-423b-9b1f-a39b697170ad"


@pytest.mark.parametrize("entry", ["single", "multi", "assigned", "documents", "documents_extra", "chat"])
async def test_malformed_metadata_filter_returns_422_before_resource_work(entry, monkeypatch):
    principal = authenticated_principal_fixture(user_id="auth0|filter-validation", tenant_name="test-tenant")

    async def user():
        return principal

    work = AsyncMock(side_effect=AssertionError("Malformed filters reached resource work"))
    monkeypatch.setattr(search, "get_authorized_kb_from_database", work)
    monkeypatch.setattr(search, "prepare_knowledge_base_scope_access", work)
    monkeypatch.setattr(document_filter, "get_authorized_kb_from_database", work)
    monkeypatch.setattr(knowledge_bases_catalog, "get_agent_by_id", work)
    monkeypatch.setattr(execution, "_init_authenticated_request", work)
    filters = {"value": {"$in": "wrong-type"}}
    payload = {"query": "support", "metadata_filters": filters}
    path = f"/api/v1/knowledge-bases/{KB_ID}/search"
    location = ["body"]
    error_type = "value_error"
    message = "Value error, metadata filter membership expects a list"
    if entry == "multi":
        path = "/api/v1/knowledge-bases/search"
        payload["kb_ids"] = [KB_ID, "dd3cd8c1-1406-4dff-bc02-0fa8549bbf8c"]
    elif entry == "assigned":
        path = f"/api/v1/agents/filter-agent/knowledge-bases/{KB_ID}/search"
    elif entry in ("documents", "documents_extra"):
        path = f"/api/v1/knowledge-bases/{KB_ID}/documents/filter"
        payload = {"metadata_filters": filters}
        location = ["body", "metadata_filters"]
        if entry == "documents_extra":
            payload = {"metadata_filter": filters}
            location = ["body", "metadata_filter"]
            error_type = "extra_forbidden"
            message = "Extra inputs are not permitted"
    elif entry == "chat":
        path = "/api/v1/agent/filter-agent/chat"
        payload = {
            "message": "Find supporting evidence",
            "conversation_id": "conv-filter-validation",
            "message_id": "msg-filter-validation",
            "stream": False,
            "retrieval_options": {"metadata_filters": filters},
        }
        location = ["body", "retrieval_options"]

    previous = app.dependency_overrides.copy()
    app.dependency_overrides[get_current_user] = user
    app.dependency_overrides[get_current_principal] = user
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.post(path, json=payload)
        assert response.status_code == 422, response.text
        assert any(
            error["loc"] == location and error["type"] == error_type and error["msg"] == message
            for error in response.json()["detail"]
        )
        work.assert_not_awaited()
    finally:
        app.dependency_overrides.clear()
        app.dependency_overrides.update(previous)
