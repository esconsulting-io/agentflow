from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

from fastapi import HTTPException
import pytest

from app.endpoints.knowledge_bases import availability
from framework.knowledge.exceptions import KnowledgeBaseQuarantinedError
from framework.services.agent_tool_requirements import RequiredToolError
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def authorize_kb(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    authorization = AsyncMock(return_value=SimpleNamespace(id="kb-1", name="Support"))
    monkeypatch.setattr(availability, "get_authorized_kb_from_database", authorization)
    return authorization


def _admin():
    return authenticated_principal_fixture(
        user_id=canonical_test_user_id("dev|local-dev-user"),
        email="admin@example.com",
        tenant_name="test-tenant",
    )


@pytest.mark.asyncio
async def test_enablement_reports_conflict_when_required_tool_is_disabled(monkeypatch):
    database = SimpleNamespace(
        set_db_knowledge_base_available=AsyncMock(
            side_effect=RequiredToolError("Required tools are missing or disabled: read_kb_document")
        )
    )
    monkeypatch.setattr(availability, "get_database", AsyncMock(return_value=database))
    monkeypatch.setattr(availability, "require_tenant_admin_principal", AsyncMock())
    with pytest.raises(HTTPException) as error:
        await availability.update_knowledge_base_availability(
            SimpleNamespace(),
            availability.KnowledgeBaseAvailabilityUpdate(available=True),
            id="kb-1",
            current_user=_admin(),
        )
    assert error.value.status_code == 409
    assert error.value.detail == "Required tools are missing or disabled: read_kb_document"


@pytest.mark.asyncio
async def test_availability_update_preserves_assignments_and_invalidates_runtime(monkeypatch):
    class _Db:
        async def set_db_knowledge_base_available(self, knowledge_base_id: str, available_value: bool):
            assert knowledge_base_id == "kb-1"
            assert available_value is False
            return {"id": "kb-1", "name": "Support", "available": False, "changed": True}

    monkeypatch.setattr(availability, "get_database", AsyncMock(return_value=_Db()))
    admin_guard = AsyncMock()
    monkeypatch.setattr(availability, "require_tenant_admin_principal", admin_guard)
    evict = AsyncMock()
    monkeypatch.setattr(availability.kb_registry, "evict", evict)
    prompt_invalidation = MagicMock()
    monkeypatch.setattr(availability, "invalidate_tenant_prompt_block_cache", prompt_invalidation)
    runtime_invalidation = AsyncMock()
    monkeypatch.setattr(availability, "invalidate_tenant_runtime_caches", runtime_invalidation)

    response = await availability.update_knowledge_base_availability(
        SimpleNamespace(),
        availability.KnowledgeBaseAvailabilityUpdate(available=False),
        id="kb-1",
        current_user=_admin(),
    )

    assert response == {"id": "kb-1", "name": "Support", "available": False}
    admin_guard.assert_awaited_once()
    evict.assert_awaited_once_with("kb-1", "Support")
    prompt_invalidation.assert_called_once_with("test-tenant")
    runtime_invalidation.assert_awaited_once_with(
        tools=True,
        operation="knowledge base availability update",
    )


@pytest.mark.asyncio
async def test_idempotent_availability_retry_repairs_cache_invalidation(monkeypatch):
    class _Db:
        async def set_db_knowledge_base_available(self, knowledge_base_id: str, available_value: bool):
            assert knowledge_base_id == "kb-1"
            assert available_value is True
            return {"id": "kb-1", "name": "Support", "available": True, "changed": False}

    monkeypatch.setattr(availability, "get_database", AsyncMock(return_value=_Db()))
    monkeypatch.setattr(availability, "require_tenant_admin_principal", AsyncMock())
    evict = AsyncMock()
    monkeypatch.setattr(availability.kb_registry, "evict", evict)
    prompt_invalidation = MagicMock()
    monkeypatch.setattr(availability, "invalidate_tenant_prompt_block_cache", prompt_invalidation)
    runtime_invalidation = AsyncMock()
    monkeypatch.setattr(availability, "invalidate_tenant_runtime_caches", runtime_invalidation)

    response = await availability.update_knowledge_base_availability(
        SimpleNamespace(),
        availability.KnowledgeBaseAvailabilityUpdate(available=True),
        id="kb-1",
        current_user=_admin(),
    )

    assert response == {"id": "kb-1", "name": "Support", "available": True}
    evict.assert_awaited_once_with("kb-1", "Support")
    prompt_invalidation.assert_called_once_with("test-tenant")
    runtime_invalidation.assert_awaited_once_with(
        tools=True,
        operation="knowledge base availability update",
    )


@pytest.mark.asyncio
async def test_availability_update_returns_not_found_for_missing_knowledge_base(monkeypatch):
    database = MagicMock()
    database.set_db_knowledge_base_available = AsyncMock(return_value=None)
    monkeypatch.setattr(availability, "get_database", AsyncMock(return_value=database))
    monkeypatch.setattr(availability, "require_tenant_admin_principal", AsyncMock())

    with pytest.raises(HTTPException) as exc_info:
        await availability.update_knowledge_base_availability(
            SimpleNamespace(),
            availability.KnowledgeBaseAvailabilityUpdate(available=False),
            id="missing-kb",
            current_user=_admin(),
        )

    assert exc_info.value.status_code == 404
    assert exc_info.value.detail == "Knowledge base 'missing-kb' not found"


@pytest.mark.asyncio
async def test_availability_update_returns_conflict_for_quarantined_knowledge_base(monkeypatch):
    database = MagicMock()
    database.set_db_knowledge_base_available = AsyncMock(
        side_effect=KnowledgeBaseQuarantinedError("reviewed recovery required")
    )
    monkeypatch.setattr(availability, "get_database", AsyncMock(return_value=database))
    monkeypatch.setattr(availability, "require_tenant_admin_principal", AsyncMock())

    with pytest.raises(HTTPException) as exc_info:
        await availability.update_knowledge_base_availability(
            SimpleNamespace(),
            availability.KnowledgeBaseAvailabilityUpdate(available=True),
            id="kb-1",
            current_user=_admin(),
        )

    assert exc_info.value.status_code == 409
    assert "reviewed ownership recovery" in exc_info.value.detail


@pytest.mark.asyncio
async def test_availability_update_rejects_non_admin_before_database_access(monkeypatch):
    admin_guard = AsyncMock(side_effect=HTTPException(status_code=403, detail="Tenant admin permission required"))
    get_database = AsyncMock()
    monkeypatch.setattr(availability, "require_tenant_admin_principal", admin_guard)
    monkeypatch.setattr(availability, "get_database", get_database)

    with pytest.raises(HTTPException) as exc_info:
        await availability.update_knowledge_base_availability(
            SimpleNamespace(),
            availability.KnowledgeBaseAvailabilityUpdate(available=False),
            id="kb-1",
            current_user=_admin(),
        )

    assert exc_info.value.status_code == 403
    get_database.assert_not_awaited()


@pytest.mark.asyncio
async def test_availability_update_rejects_signed_scope_denial_before_database_write(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    get_database = AsyncMock(side_effect=AssertionError("must not access DB after signed KB denial"))
    monkeypatch.setattr(availability, "get_database", get_database)
    monkeypatch.setattr(availability, "require_tenant_admin_principal", AsyncMock())
    monkeypatch.setattr(
        availability,
        "get_authorized_kb_from_database",
        AsyncMock(side_effect=HTTPException(status_code=404, detail="Knowledge base 'kb-denied' not found")),
    )

    with pytest.raises(HTTPException) as exc_info:
        await availability.update_knowledge_base_availability(
            SimpleNamespace(),
            availability.KnowledgeBaseAvailabilityUpdate(available=False),
            id="kb-denied",
            current_user=_admin(),
        )

    assert exc_info.value.status_code == 404
    get_database.assert_not_awaited()
