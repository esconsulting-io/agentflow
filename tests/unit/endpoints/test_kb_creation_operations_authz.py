"""Creator-or-admin authorization contract for the KB creation control plane."""

from __future__ import annotations

from unittest.mock import AsyncMock

from fastapi import BackgroundTasks, HTTPException, Request, Response
import pytest

from app.endpoints import kb_creation_operations as ops
from app.endpoints.knowledge_bases import create_from_url as create_from_url_module
from app.endpoints.knowledge_bases.response_models import KnowledgeBaseCreationActionRequest
from framework.budget.providers import tenant_budget_context
from framework.knowledge.creation import CreationNotFoundError
from framework.plugins.contracts import ScopeRef
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]

_NOT_FOUND_DETAIL = "Knowledge-base creation operation was not found"


def _request() -> Request:
    return Request({"type": "http", "headers": []})


def _principal(subject: str, *, admin: bool = False):
    return authenticated_principal_fixture(
        user_id=canonical_test_user_id(subject),
        email=f"{subject.split('|')[-1]}@example.com",
        tenant_name="test",
        token_scopes=("agentflow:admin",) if admin else (),
        runtime_budget_context=tenant_budget_context("test"),
    )


async def test_operations_dependency_requires_enabled_flag_for_all_users(monkeypatch: pytest.MonkeyPatch) -> None:
    member = _principal("auth0|member")

    monkeypatch.setattr(ops, "creation_operations_enabled", lambda: False)
    with pytest.raises(HTTPException) as exc_info:
        await ops._require_operations_principal(member)
    assert exc_info.value.status_code == 404

    monkeypatch.setattr(ops, "creation_operations_enabled", lambda: True)
    assert await ops._require_operations_principal(member) is member


async def test_non_admin_list_is_scoped_to_own_operations(monkeypatch: pytest.MonkeyPatch) -> None:
    member = _principal("auth0|member")
    list_mock = AsyncMock(return_value=([], None))
    monkeypatch.setattr(ops, "list_operations", list_mock)

    result = await ops.list_creation_operations(http_request=_request(), current_user=member, cursor=None, limit=50)

    list_mock.assert_awaited_once_with(
        "test",
        cursor=None,
        limit=50,
        created_by_user_id=member.user_id,
        owner_scope=None,
        enforce_owner_scope=True,
    )
    assert result == {"items": [], "next_cursor": None}


async def test_admin_list_sees_all_tenant_operations(monkeypatch: pytest.MonkeyPatch) -> None:
    admin = _principal("auth0|admin", admin=True)
    list_mock = AsyncMock(return_value=([], None))
    monkeypatch.setattr(ops, "list_operations", list_mock)

    await ops.list_creation_operations(http_request=_request(), current_user=admin, cursor=None, limit=50)

    list_mock.assert_awaited_once_with(
        "test",
        cursor=None,
        limit=50,
        created_by_user_id=None,
        owner_scope=None,
        enforce_owner_scope=True,
    )


async def test_non_admin_get_of_another_users_operation_is_denied_as_not_found(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    owner = _principal("auth0|owner")
    other = _principal("auth0|other")
    monkeypatch.setattr(ops, "get_operation_owner_id", AsyncMock(return_value=owner.user_id))
    get_mock = AsyncMock()
    monkeypatch.setattr(ops, "get_operation", get_mock)

    with pytest.raises(HTTPException) as exc_info:
        await ops.get_creation_operation(http_request=_request(), operation_id="operation-1", current_user=other)

    assert exc_info.value.status_code == 404
    assert exc_info.value.detail == _NOT_FOUND_DETAIL
    get_mock.assert_not_awaited()


async def test_non_admin_cancel_of_another_users_operation_is_denied_as_not_found(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    owner = _principal("auth0|owner")
    other = _principal("auth0|other")
    monkeypatch.setattr(ops, "get_operation_owner_id", AsyncMock(return_value=owner.user_id))
    cancel_mock = AsyncMock()
    monkeypatch.setattr(ops, "cancel_operation", cancel_mock)

    with pytest.raises(HTTPException) as exc_info:
        await ops.cancel_creation_operation(
            "operation-1",
            _request(),
            KnowledgeBaseCreationActionRequest(expected_version=2),
            current_user=other,
            idempotency_key="cancel-1",
        )

    assert exc_info.value.status_code == 404
    assert exc_info.value.detail == _NOT_FOUND_DETAIL
    cancel_mock.assert_not_awaited()


async def test_missing_operation_is_denied_as_not_found_for_non_admin(monkeypatch: pytest.MonkeyPatch) -> None:
    member = _principal("auth0|member")
    monkeypatch.setattr(ops, "get_operation_owner_id", AsyncMock(side_effect=CreationNotFoundError(_NOT_FOUND_DETAIL)))
    monkeypatch.setattr(ops, "get_operation", AsyncMock())

    with pytest.raises(HTTPException) as exc_info:
        await ops.get_creation_operation(http_request=_request(), operation_id="operation-missing", current_user=member)

    assert exc_info.value.status_code == 404
    assert exc_info.value.detail == _NOT_FOUND_DETAIL


async def test_creator_can_cancel_their_own_operation(monkeypatch: pytest.MonkeyPatch) -> None:
    owner = _principal("auth0|owner")
    operation = {"id": "operation-1", "status": "cleanup_pending"}
    monkeypatch.setattr(ops, "get_operation_owner_id", AsyncMock(return_value=owner.user_id))
    monkeypatch.setattr(ops, "get_operation_binding_targets", AsyncMock(return_value={"operation-1": None}))
    cancel_mock = AsyncMock(return_value=operation)
    monkeypatch.setattr(ops, "cancel_operation", cancel_mock)

    result = await ops.cancel_creation_operation(
        "operation-1",
        _request(),
        KnowledgeBaseCreationActionRequest(expected_version=2),
        current_user=owner,
        idempotency_key="cancel-1",
    )

    assert result is operation
    cancel_mock.assert_awaited_once_with("operation-1", "test", owner.user_id, 2, "cancel-1")


async def test_admin_can_act_on_other_users_operations(monkeypatch: pytest.MonkeyPatch) -> None:
    admin = _principal("auth0|admin", admin=True)
    operation = {"id": "operation-1", "status": "cleanup_pending"}
    owner_lookup = AsyncMock()
    monkeypatch.setattr(ops, "get_operation_owner_id", owner_lookup)
    monkeypatch.setattr(ops, "get_operation_binding_targets", AsyncMock(return_value={"operation-1": None}))
    cancel_mock = AsyncMock(return_value=operation)
    monkeypatch.setattr(ops, "cancel_operation", cancel_mock)

    result = await ops.cancel_creation_operation(
        "operation-1",
        _request(),
        KnowledgeBaseCreationActionRequest(expected_version=2),
        current_user=admin,
        idempotency_key="cancel-1",
    )

    assert result is operation
    owner_lookup.assert_not_awaited()
    cancel_mock.assert_awaited_once_with("operation-1", "test", admin.user_id, 2, "cancel-1")


async def test_scoped_admin_cannot_read_sibling_creation_operation(monkeypatch: pytest.MonkeyPatch) -> None:
    admin = _principal("auth0|admin", admin=True)
    selected = (ScopeRef(provider="fabrikam", scope_type="hq", scope_id="hq-1"),)
    monkeypatch.setattr(ops, "knowledge_base_owner_scope_path", AsyncMock(return_value=selected))
    monkeypatch.setattr(
        ops,
        "get_operation_binding_targets",
        AsyncMock(return_value={"operation-2": {"provider": "fabrikam", "scope_type": "hq", "scope_id": "hq-2"}}),
    )
    get_mock = AsyncMock()
    monkeypatch.setattr(ops, "get_operation", get_mock)

    with pytest.raises(HTTPException) as exc_info:
        await ops.get_creation_operation(http_request=_request(), operation_id="operation-2", current_user=admin)

    assert exc_info.value.status_code == 404
    get_mock.assert_not_awaited()


async def test_unscoped_admin_cannot_read_scoped_creation_operation(monkeypatch: pytest.MonkeyPatch) -> None:
    admin = _principal("auth0|admin", admin=True)
    monkeypatch.setattr(ops, "knowledge_base_owner_scope_path", AsyncMock(return_value=None))
    monkeypatch.setattr(
        ops,
        "get_operation_binding_targets",
        AsyncMock(return_value={"operation-2": {"provider": "fabrikam", "scope_type": "hq", "scope_id": "hq-2"}}),
    )
    get_mock = AsyncMock()
    monkeypatch.setattr(ops, "get_operation", get_mock)

    with pytest.raises(HTTPException) as exc_info:
        await ops.get_creation_operation(http_request=_request(), operation_id="operation-2", current_user=admin)

    assert exc_info.value.status_code == 404
    get_mock.assert_not_awaited()


async def test_scoped_admin_operation_list_keeps_only_selected_leaf(monkeypatch: pytest.MonkeyPatch) -> None:
    admin = _principal("auth0|admin", admin=True)
    selected = (ScopeRef(provider="fabrikam", scope_type="hq", scope_id="hq-1"),)
    monkeypatch.setattr(ops, "knowledge_base_owner_scope_path", AsyncMock(return_value=selected))
    monkeypatch.setattr(
        ops,
        "list_operations",
        AsyncMock(return_value=([{"id": "operation-1"}], None)),
    )

    result = await ops.list_creation_operations(http_request=_request(), current_user=admin, cursor=None, limit=50)

    assert result == {"items": [{"id": "operation-1"}], "next_cursor": None}
    ops.list_operations.assert_awaited_once_with(
        "test",
        cursor=None,
        limit=50,
        created_by_user_id=None,
        owner_scope=("fabrikam", "hq", "hq-1"),
        enforce_owner_scope=True,
    )


async def test_runtime_operation_list_uses_signed_owner_leaf(monkeypatch: pytest.MonkeyPatch) -> None:
    member = _principal("auth0|member").model_copy(
        update={
            "token_use": "runtime_session",
            "runtime_provider": "fabrikam",
            "runtime_scope_path": ({"provider": "fabrikam", "scopeType": "account", "scopeId": "account-1"},),
        }
    )
    list_mock = AsyncMock(return_value=([], None))
    monkeypatch.setattr(ops, "list_operations", list_mock)

    result = await ops.list_creation_operations(
        http_request=_request(),
        current_user=member,
        cursor=None,
        limit=50,
    )

    assert result == {"items": [], "next_cursor": None}
    list_mock.assert_awaited_once_with(
        "test",
        cursor=None,
        limit=50,
        created_by_user_id=member.user_id,
        owner_scope=("fabrikam", "account", "account-1"),
        enforce_owner_scope=True,
    )


async def test_flag_on_url_create_is_open_to_non_admin_users(monkeypatch: pytest.MonkeyPatch) -> None:
    from framework.knowledge import creation

    member = _principal("auth0|member")
    operation = {"id": "operation-url-1", "status": "queued"}

    async def _noop_async(*_args, **_kwargs) -> None:
        return None

    async def _allow_url(url: str) -> str:
        return url

    monkeypatch.setattr(creation, "creation_operations_enabled", lambda: True)
    monkeypatch.setattr(creation, "submit_operation", AsyncMock(return_value=operation))
    monkeypatch.setattr(create_from_url_module, "assert_url_fetch_allowed", _allow_url)
    monkeypatch.setattr(create_from_url_module, "validate_kb_config", _noop_async)

    response = Response()
    result = await create_from_url_module.create_kb_from_url(
        request=Request({"type": "http", "headers": []}),
        background_tasks=BackgroundTasks(),
        response=response,
        name="url-kb",
        description="URL KB",
        website_url="https://example.com/docs",
        tags="",
        group="Knowledge Bases",
        icon=None,
        icon_color=None,
        animation_type=None,
        chunk_size=1000,
        overlap_percentage=0.125,
        chunk_overlap=None,
        chunking_strategy="html",
        embedding_model=None,
        vector_db_type="pgvector",
        max_crawl_depth=3,
        max_crawl_pages=20,
        crawl_delay=1.0,
        exclude_patterns=None,
        include_patterns=None,
        enable_llm_enrichment=True,
        enrichment_schema=None,
        chunk_context_model=None,
        reranker_model=None,
        multi_vector_fields=None,
        kb_metadata=None,
        default_title_alpha=None,
        default_field_alphas=None,
        current_user=member,
        idempotency_key="url-open",
    )

    assert result is operation
    assert response.status_code == 202
    runtime_context = creation.submit_operation.await_args.kwargs["runtime_context"]
    assert runtime_context["budget_context"] == tenant_budget_context("test").model_dump(
        mode="json",
        by_alias=True,
        exclude_none=True,
    )
