"""Malformed filters fail HTTP validation before KB loading or provider work."""

from unittest.mock import AsyncMock

from httpx import ASGITransport, AsyncClient
import pytest

from app import agent_start_service as execution
from app.asgi import app
from app.endpoints.knowledge_bases import search
from app.middleware.auth0_middleware import get_current_principal, get_current_user
from tests.fixtures.principals import authenticated_principal_fixture

pytestmark = [pytest.mark.api, pytest.mark.asyncio]
KB_ID = "013e600a-97c5-423b-9b1f-a39b697170ad"


@pytest.mark.parametrize("entry", ["single", "multi", "chat"])
async def test_malformed_metadata_filter_returns_422_before_resource_work(entry, monkeypatch):
    principal = authenticated_principal_fixture(user_id="auth0|filter-validation", tenant_name="test-tenant")

    async def user():
        return principal

    work = AsyncMock(side_effect=AssertionError("Malformed filters reached resource work"))
    monkeypatch.setattr(search, "get_authorized_kb_from_database", work)
    monkeypatch.setattr(search, "knowledge_base_catalog_access", work)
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
    elif entry == "chat":
        path = "/api/v1/agents/filter-agent/chat"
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
            for error in response.json()["details"]["errors"]
        )
        work.assert_not_awaited()
    finally:
        app.dependency_overrides.clear()
        app.dependency_overrides.update(previous)
