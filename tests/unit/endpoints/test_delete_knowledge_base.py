from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID

from fastapi import HTTPException
import pytest
from starlette.requests import Request

from app.api_errors import ApiError
from app.endpoints.knowledge_bases import delete as delete_endpoint, helpers
from app.middleware.auth0_middleware import RUNTIME_SESSION_TOKEN_USE
from framework.knowledge.knowledge_base import KnowledgeBase

pytestmark = pytest.mark.unit


@pytest.mark.asyncio
async def test_delete_failed_website_kb_does_not_initialize_its_source(monkeypatch: pytest.MonkeyPatch) -> None:
    kb = SimpleNamespace(
        id="11111111-1111-1111-1111-111111111111",
        name="Failed website KB",
        created_by_user_id="auth0|owner",
        is_public=False,
        initialize=AsyncMock(side_effect=AssertionError("delete must not initialize the KB source")),
    )
    metadata_loader = AsyncMock(return_value=kb)
    delete_resources = AsyncMock()
    invalidate_caches = AsyncMock()

    monkeypatch.setattr(KnowledgeBase, "load_from_database", metadata_loader)
    monkeypatch.setattr(delete_endpoint, "delete_kb_resources", delete_resources)
    monkeypatch.setattr(delete_endpoint, "invalidate_tenant_runtime_caches", invalidate_caches)

    response = await delete_endpoint.delete_knowledge_base(
        request=Request(
            {"type": "http", "method": "DELETE", "path": f"/api/v1/knowledge-bases/{kb.id}", "headers": []}
        ),
        knowledge_base_id=UUID(kb.id),
        current_user=SimpleNamespace(user_id="auth0|owner"),
    )

    assert response.status_code == 204
    metadata_loader.assert_awaited_once_with(kb.id, include_unavailable=True, include_empty=True, metadata_only=True)
    kb.initialize.assert_not_awaited()
    delete_resources.assert_awaited_once_with(kb)
    invalidate_caches.assert_awaited_once_with(tools=True, operation="knowledge base deletion")


@pytest.mark.asyncio
async def test_delete_kb_rejects_signed_runtime_scope_denial(monkeypatch: pytest.MonkeyPatch) -> None:
    kb = SimpleNamespace(
        id="11111111-1111-1111-1111-111111111111",
        name="Scoped off KB",
        created_by_user_id="auth0|owner",
    )
    monkeypatch.setattr(helpers, "load_knowledge_base_without_initialization", AsyncMock(return_value=kb))
    monkeypatch.setattr(helpers, "runtime_resource_is_enabled", lambda *_args, **_kwargs: False)

    with pytest.raises(HTTPException) as exc_info:
        await helpers.get_authorized_kb_for_deletion(
            kb.id,
            SimpleNamespace(user_id="auth0|owner"),
            request=None,
        )

    assert exc_info.value.status_code == 404


@pytest.mark.asyncio
async def test_delete_kb_rejects_signed_empty_kb_projection(monkeypatch: pytest.MonkeyPatch) -> None:
    kb = SimpleNamespace(
        id="11111111-1111-1111-1111-111111111111",
        name="Stale scoped KB",
        created_by_user_id="auth0|owner",
    )
    principal = SimpleNamespace(
        user_id="auth0|owner",
        token_use=RUNTIME_SESSION_TOKEN_USE,
        runtime_provider="external",
        runtime_scope_path=[{"provider": "external", "scopeType": "account", "scopeId": "account-1"}],
        runtime_effective_config={},
        runtime_context={
            "effectiveConfigDetail": {
                "effectiveResourceBindings": [],
                "governedResourceTypes": ["knowledge_base"],
                "resourceDecisions": [],
            }
        },
    )
    monkeypatch.setattr(helpers, "load_knowledge_base_without_initialization", AsyncMock(return_value=kb))
    delete_resources = AsyncMock(side_effect=AssertionError("must not delete outside signed KB scope"))
    invalidate_caches = AsyncMock(side_effect=AssertionError("must not invalidate after denied delete"))
    monkeypatch.setattr(delete_endpoint, "delete_kb_resources", delete_resources)
    monkeypatch.setattr(delete_endpoint, "invalidate_tenant_runtime_caches", invalidate_caches)

    with pytest.raises(ApiError) as exc_info:
        await delete_endpoint.delete_knowledge_base(
            request=Request(
                {"type": "http", "method": "DELETE", "path": f"/api/v1/knowledge-bases/{kb.id}", "headers": []}
            ),
            knowledge_base_id=UUID(kb.id),
            current_user=principal,
        )

    assert exc_info.value.status_code == 404
    assert exc_info.value.body.code == "knowledge_base_not_found"
    delete_resources.assert_not_awaited()
    invalidate_caches.assert_not_awaited()
