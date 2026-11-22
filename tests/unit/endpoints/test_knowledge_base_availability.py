"""``PATCH /knowledge-bases/{knowledge_base_id}`` with ``available``: admin-gated catalog availability."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import UUID

import pytest

from app.api_errors import ApiError
from app.endpoints.knowledge_bases import update
from app.endpoints.knowledge_bases.api_errors import KnowledgeBaseAccessDenied, KnowledgeBaseNotFound
from framework.knowledge.exceptions import KnowledgeBaseQuarantinedError
from framework.services.agent_tool_requirements import RequiredToolError
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id

pytestmark = pytest.mark.unit

KB_ID = UUID("00000000-0000-4000-8000-000000000001")


@pytest.fixture(autouse=True)
def authorize_kb(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    authorization = AsyncMock(
        return_value=SimpleNamespace(id=str(KB_ID), name="Support", description="", updated_at=None)
    )
    monkeypatch.setattr(update, "get_authorized_kb_from_database", authorization)
    monkeypatch.setattr(update, "build_kb_config_dict", lambda _kb: {})
    monkeypatch.setattr(update, "require_knowledge_base_admin", AsyncMock())
    monkeypatch.setattr(update, "knowledge_base_detail", AsyncMock(return_value="detail"))
    return authorization


def _admin():
    return authenticated_principal_fixture(
        user_id=canonical_test_user_id("dev|local-dev-user"),
        email="admin@example.com",
        tenant_name="test-tenant",
    )


async def _patch_available(available: bool):
    return await update.update_knowledge_base(
        SimpleNamespace(),
        knowledge_base_id=KB_ID,
        body=update.UpdateKnowledgeBaseRequest(available=available),
        current_user=_admin(),
    )


def test_available_must_not_be_null() -> None:
    with pytest.raises(ValueError, match="available must be true or false"):
        update.UpdateKnowledgeBaseRequest.model_validate({"available": None})


@pytest.mark.asyncio
async def test_enablement_reports_conflict_when_required_tool_is_disabled(monkeypatch):
    database = SimpleNamespace(
        set_db_knowledge_base_available=AsyncMock(
            side_effect=RequiredToolError("Required tools are missing or unavailable: read_kb_document")
        )
    )
    monkeypatch.setattr(update, "get_database", AsyncMock(return_value=database))
    with pytest.raises(ApiError) as error:
        await _patch_available(True)
    assert error.value.status_code == 409
    assert error.value.body.code == "knowledge_base_required_tool_conflict"
    assert error.value.body.message == "Required tools are missing or unavailable: read_kb_document"


@pytest.mark.asyncio
async def test_availability_update_preserves_assignments_and_invalidates_runtime(monkeypatch):
    class _Db:
        async def set_db_knowledge_base_available(self, knowledge_base_id: str, available_value: bool):
            assert knowledge_base_id == str(KB_ID)
            assert available_value is False
            return {"id": str(KB_ID), "name": "Support", "available": False, "changed": True}

    monkeypatch.setattr(update, "get_database", AsyncMock(return_value=_Db()))
    evict = AsyncMock()
    monkeypatch.setattr(update.kb_registry, "evict", evict)
    prompt_invalidation = MagicMock()
    monkeypatch.setattr(update, "invalidate_tenant_prompt_block_cache", prompt_invalidation)
    runtime_invalidation = AsyncMock()
    monkeypatch.setattr(update, "invalidate_tenant_runtime_caches", runtime_invalidation)

    response = await _patch_available(False)

    assert response == "detail"
    update.require_knowledge_base_admin.assert_awaited_once()
    evict.assert_awaited_once_with(str(KB_ID), "Support")
    prompt_invalidation.assert_called_once_with("test-tenant")
    runtime_invalidation.assert_awaited_once_with(tools=True, operation="knowledge base availability update")


@pytest.mark.asyncio
async def test_idempotent_availability_retry_repairs_cache_invalidation(monkeypatch):
    class _Db:
        async def set_db_knowledge_base_available(self, knowledge_base_id: str, available_value: bool):
            assert available_value is True
            return {"id": str(KB_ID), "name": "Support", "available": True, "changed": False}

    monkeypatch.setattr(update, "get_database", AsyncMock(return_value=_Db()))
    evict = AsyncMock()
    monkeypatch.setattr(update.kb_registry, "evict", evict)
    prompt_invalidation = MagicMock()
    monkeypatch.setattr(update, "invalidate_tenant_prompt_block_cache", prompt_invalidation)
    runtime_invalidation = AsyncMock()
    monkeypatch.setattr(update, "invalidate_tenant_runtime_caches", runtime_invalidation)

    await _patch_available(True)

    evict.assert_awaited_once_with(str(KB_ID), "Support")
    prompt_invalidation.assert_called_once_with("test-tenant")
    runtime_invalidation.assert_awaited_once_with(tools=True, operation="knowledge base availability update")


@pytest.mark.asyncio
async def test_availability_update_returns_not_found_for_missing_knowledge_base(monkeypatch):
    database = MagicMock()
    database.set_db_knowledge_base_available = AsyncMock(return_value=None)
    monkeypatch.setattr(update, "get_database", AsyncMock(return_value=database))

    with pytest.raises(ApiError) as exc_info:
        await _patch_available(False)

    assert exc_info.value.status_code == 404
    assert exc_info.value.body.code == "knowledge_base_not_found"


@pytest.mark.asyncio
async def test_availability_update_returns_conflict_for_quarantined_knowledge_base(monkeypatch):
    database = MagicMock()
    database.set_db_knowledge_base_available = AsyncMock(
        side_effect=KnowledgeBaseQuarantinedError("reviewed recovery required")
    )
    monkeypatch.setattr(update, "get_database", AsyncMock(return_value=database))

    with pytest.raises(ApiError) as exc_info:
        await _patch_available(True)

    assert exc_info.value.status_code == 409
    assert exc_info.value.body.code == "knowledge_base_quarantined"


@pytest.mark.asyncio
async def test_availability_update_rejects_non_admin_before_loading_the_knowledge_base(monkeypatch, authorize_kb):
    monkeypatch.setattr(
        update,
        "require_knowledge_base_admin",
        AsyncMock(side_effect=KnowledgeBaseAccessDenied("Tenant admin required")),
    )
    get_database = AsyncMock()
    monkeypatch.setattr(update, "get_database", get_database)

    with pytest.raises(ApiError) as exc_info:
        await _patch_available(False)

    assert exc_info.value.status_code == 403
    assert exc_info.value.body.code == "permission_denied"
    authorize_kb.assert_not_awaited()
    get_database.assert_not_awaited()


@pytest.mark.asyncio
async def test_availability_update_rejects_signed_scope_denial_before_database_write(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    get_database = AsyncMock(side_effect=AssertionError("must not access DB after signed KB denial"))
    monkeypatch.setattr(update, "get_database", get_database)
    monkeypatch.setattr(
        update,
        "get_authorized_kb_from_database",
        AsyncMock(side_effect=KnowledgeBaseNotFound("kb-1")),
    )

    with pytest.raises(ApiError) as exc_info:
        await _patch_available(False)

    assert exc_info.value.status_code == 404
    assert exc_info.value.body.code == "knowledge_base_not_found"
    get_database.assert_not_awaited()
