from fastapi import HTTPException
from httpx import ASGITransport, AsyncClient
import pytest

from app.asgi import app
from app.endpoints import (
    conversation_compression as conversation_compression_endpoints,
    conversations as conversations_endpoints,
)
from app.middleware.auth0_middleware import get_current_principal, get_current_user
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id

pytestmark = [pytest.mark.api, pytest.mark.asyncio]


@pytest.fixture
def _auth_override():
    async def _mock_user():
        return authenticated_principal_fixture(
            user_id=canonical_test_user_id("auth0|test-user"),
            email="test@example.com",
            tenant_name="test-tenant",
            token_scopes=["agentflow:conversations:debug"],
        )

    app.dependency_overrides[get_current_user] = _mock_user
    app.dependency_overrides[get_current_principal] = _mock_user
    try:
        yield
    finally:
        app.dependency_overrides.pop(get_current_user, None)
        app.dependency_overrides.pop(get_current_principal, None)


async def _unexpected_async_call(*_args, **_kwargs):
    raise AssertionError("endpoint touched conversation data before access control")


def _unexpected_sync_call(*_args, **_kwargs):
    raise AssertionError("endpoint started streaming before access control")


def _assert_conversation_not_found(response_json: dict):
    assert response_json["detail"] == "Conversation not found"


@pytest.mark.parametrize(
    ("method", "path", "json_body", "patch_blockers"),
    [
        (
            "GET",
            "/api/v1/conversations/conv-123/llm-format",
            None,
            lambda monkeypatch: (
                monkeypatch.setattr(
                    conversations_endpoints.ConversationService,
                    "get_conversation_parts",
                    _unexpected_async_call,
                ),
                monkeypatch.setattr(
                    conversations_endpoints.Agent,
                    "_rebuild_llm_history_from_parts",
                    _unexpected_async_call,
                ),
            ),
        ),
        (
            "GET",
            "/api/v1/conversations/conv-123/calls/call-123/request-snapshot",
            None,
            lambda monkeypatch: monkeypatch.setattr(
                conversations_endpoints,
                "get_request_snapshot",
                _unexpected_async_call,
            ),
        ),
        (
            "GET",
            "/api/v1/conversations/conv-123/trace",
            None,
            lambda monkeypatch: monkeypatch.setattr(
                conversations_endpoints,
                "get_conversation_trace",
                _unexpected_async_call,
            ),
        ),
        (
            "DELETE",
            "/api/v1/conversations/conv-123",
            None,
            lambda monkeypatch: monkeypatch.setattr(
                conversations_endpoints.ConversationService,
                "delete_conversation",
                _unexpected_async_call,
            ),
        ),
        (
            "PUT",
            "/api/v1/conversations/conv-123",
            {"title": "Renamed"},
            lambda monkeypatch: monkeypatch.setattr(
                conversations_endpoints.ConversationService,
                "update_conversation",
                _unexpected_async_call,
            ),
        ),
    ],
)
async def test_conversations_endpoints_require_conversation_access(
    _auth_override,
    monkeypatch,
    method: str,
    path: str,
    json_body: dict | None,
    patch_blockers,
):
    access_checks: list[tuple[str, str]] = []

    async def _deny_access(conversation_id: str, user_id: str, **_kwargs):
        access_checks.append((conversation_id, user_id))
        raise HTTPException(status_code=404, detail="Conversation not found")

    monkeypatch.setattr(conversations_endpoints, "require_conversation_access", _deny_access)
    patch_blockers(monkeypatch)

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        response = await ac.request(method, path, json=json_body, headers={"Authorization": "Bearer test-token"})

    assert response.status_code == 404
    _assert_conversation_not_found(response.json())
    assert access_checks == [("conv-123", canonical_test_user_id("auth0|test-user"))]


@pytest.mark.parametrize(
    ("method", "path", "json_body", "patch_blockers"),
    [
        (
            "GET",
            "/api/v1/agent/conversations/conv-123/title",
            None,
            lambda monkeypatch: monkeypatch.setattr(
                conversations_endpoints.title_service,
                "get_title",
                _unexpected_async_call,
            ),
        ),
        (
            "GET",
            "/api/v1/agent/conversations/conv-123",
            None,
            lambda monkeypatch: (
                monkeypatch.setattr(
                    conversations_endpoints.ConversationService,
                    "get_conversation",
                    _unexpected_async_call,
                ),
                monkeypatch.setattr(
                    conversations_endpoints.ConversationService,
                    "get_conversation_parts",
                    _unexpected_async_call,
                ),
            ),
        ),
        (
            "PUT",
            "/api/v1/agent/conversations/conv-123/title",
            {"title": "Renamed"},
            lambda monkeypatch: (
                monkeypatch.setattr(
                    conversations_endpoints.ConversationService,
                    "update_conversation",
                    _unexpected_async_call,
                ),
                monkeypatch.setattr(
                    conversations_endpoints.title_service,
                    "set_title",
                    _unexpected_async_call,
                ),
            ),
        ),
        (
            "POST",
            "/api/v1/agent/conversations/conv-123/title/generate",
            {"seed_message": "Hello"},
            lambda monkeypatch: (
                monkeypatch.setattr(
                    conversations_endpoints.title_service,
                    "get_title",
                    _unexpected_async_call,
                ),
                monkeypatch.setattr(
                    conversations_endpoints.title_service,
                    "generate_title",
                    _unexpected_async_call,
                ),
            ),
        ),
    ],
)
async def test_agent_conversation_endpoints_require_conversation_access(
    _auth_override,
    monkeypatch,
    method: str,
    path: str,
    json_body: dict | None,
    patch_blockers,
):
    """Conversation CRUD routes mounted under /agent/conversations/* live in
    ``conversations.py``; patch the access-control helper there."""
    access_checks: list[tuple[str, str]] = []

    async def _deny_access(conversation_id: str, user_id: str, **_kwargs):
        access_checks.append((conversation_id, user_id))
        raise HTTPException(status_code=404, detail="Conversation not found")

    monkeypatch.setattr(conversations_endpoints, "require_conversation_access", _deny_access)
    patch_blockers(monkeypatch)

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        response = await ac.request(method, path, json=json_body, headers={"Authorization": "Bearer test-token"})

    assert response.status_code == 404
    _assert_conversation_not_found(response.json())
    assert access_checks == [("conv-123", canonical_test_user_id("auth0|test-user"))]


async def test_agent_compress_endpoint_requires_conversation_access(_auth_override, monkeypatch):
    """The agent-scoped compress endpoint is a streaming execution action that
    lives in ``conversation_compression.py``; patch the access-control helper there."""
    access_checks: list[tuple[str, str, str]] = []

    async def _deny_access(conversation_id: str, user_id: str, **kwargs):
        access_checks.append((conversation_id, user_id, kwargs.get("required_access_level", "viewer")))
        raise HTTPException(status_code=404, detail="Conversation not found")

    monkeypatch.setattr(conversation_compression_endpoints, "require_conversation_access", _deny_access)
    monkeypatch.setattr(conversation_compression_endpoints, "create_sse_response", _unexpected_sync_call)

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        response = await ac.post(
            "/api/v1/agents/test-agent/conversations/conv-123/compress",
            headers={"Authorization": "Bearer test-token"},
        )

    assert response.status_code == 404
    _assert_conversation_not_found(response.json())
    assert access_checks == [("conv-123", canonical_test_user_id("auth0|test-user"), "editor")]
