"""Administrative budget mutations reject foreign database context before I/O."""

from contextlib import asynccontextmanager
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock

from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
import pytest
from starlette.requests import Request

from agentflow_core.app.api_errors import ApiError, api_error_handler
from agentflow_core.app.endpoints import admin_scopes, budget
from agentflow_core.app.middleware.auth import get_current_principal
from agentflow_core.budget.active_policy import ActiveBudgetPolicy
from agentflow_core.budget.policy import BudgetPolicyDocument
from tests.fixtures.principals import authenticated_principal_fixture


def test_budget_mutation_metadata_normalizes_reason(monkeypatch):
    principal = authenticated_principal_fixture(user_id="admin", tenant_name="tenant-a")
    monkeypatch.setattr(budget, "get_current_tenant", lambda: "tenant-a")
    request = Request({"type": "http", "headers": [], "state": {"request_id": "request-123"}})
    assert budget.budget_mutation_metadata(principal, request, reason="  Approved QA limit  ") == {
        "request_id": "request-123",
        "reason": "Approved QA limit",
    }


_MUTATIONS = [
    ("POST", "/budget/prepare", None),
    ("PUT", "/budget", {"tenant_cap_usd": 25}),
    ("PUT", "/budget/templates/tenant", {"expected_lock_version": 1, "document": {"monthly_cap_usd": "25"}}),
    ("PUT", "/budget/users", {"user_id": "user", "user_cap_usd": 25}),
    (
        "PUT",
        "/scopes/overrides",
        {"provider_id": "teams", "scope_type": "account", "scope_id": "a", "override_document": {"budget": {}}},
    ),
    (
        "PATCH",
        "/scopes/overrides/budget",
        {"provider_id": "teams", "scope_type": "account", "scope_id": "a", "fields": {}, "expected_lock_version": 0},
    ),
    ("DELETE", "/scopes/overrides?provider_id=teams&scope_type=account&scope_id=a", None),
]


@pytest.mark.parametrize(("method", "path", "body"), _MUTATIONS)
@pytest.mark.parametrize("failure", ["foreign_tenant", "non_admin"])
async def test_mutations_reject_unauthorized_context_before_persistence(monkeypatch, method, path, body, failure):
    principal = authenticated_principal_fixture(
        user_id="admin", tenant_name="tenant-a", token_scopes=["agentflow:admin"] if failure == "foreign_tenant" else []
    )
    app = FastAPI()
    app.add_exception_handler(ApiError, api_error_handler)
    app.include_router(budget.router)
    app.include_router(admin_scopes.router)
    app.dependency_overrides[budget.resolve_scoped_budget_principal] = lambda: principal
    app.dependency_overrides[get_current_principal] = lambda: principal
    app.dependency_overrides[admin_scopes.get_scoped_config_override_service] = lambda: None
    monkeypatch.setattr(budget, "get_current_tenant", lambda: "tenant-b" if failure == "foreign_tenant" else "tenant-a")
    db = AsyncMock(side_effect=AssertionError("unauthorized database access"))
    monkeypatch.setattr(budget, "get_database", db)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.request(method, "/admin" + path, json=body)
    assert response.status_code == 403
    if failure == "foreign_tenant":
        assert response.json()["detail"] == "Budget mutation tenant context does not match the principal."
    else:
        # The TENANT_ADMIN route policy refuses with a coded ApiError (SEC-2).
        assert response.json()["code"] == "permission_denied"
        assert response.json()["message"] == "Tenant admin permission required for " + (
            "scope administration." if path.startswith("/scopes") else "budget settings."
        )
    db.assert_not_awaited()


def _owned_transaction_session() -> SimpleNamespace:
    """A fake session whose ``begin()`` commits on a clean exit and rolls back on a raise, as write_scope's does."""
    session = SimpleNamespace(commit=AsyncMock(), rollback=AsyncMock())

    @asynccontextmanager
    async def begin():
        try:
            yield
        except BaseException:
            await session.rollback()
            raise
        await session.commit()

    session.begin = begin
    return session


async def test_legacy_budget_update_merges_locked_current_policy_and_passes_audit(monkeypatch):
    principal = authenticated_principal_fixture(
        user_id="admin", tenant_name="tenant-a", token_scopes=["agentflow:admin"]
    )
    monkeypatch.setattr(budget, "get_current_tenant", lambda: "tenant-a")
    session = _owned_transaction_session()
    # The mutation runs on the first session; the response read-back opens its own.
    sessions = iter([session, _owned_transaction_session()])

    @asynccontextmanager
    async def session_factory():
        yield next(sessions)

    monkeypatch.setattr(
        budget, "get_database", AsyncMock(return_value=SimpleNamespace(async_session_factory=session_factory))
    )
    captured = {}

    async def active_policy(_session, *, policy_id):
        # The initial read sees the stale user default; the read-back sees the merged document.
        document = captured.get("result", BudgetPolicyDocument(monthly_cap_usd="100", user_monthly_cap_usd="10"))
        return ActiveBudgetPolicy(policy_id=policy_id, version=1, lock_version=1, digest="digest", document=document)

    monkeypatch.setattr(budget, "get_active_budget_policy_in_session", active_policy)

    async def merge(_session, **kwargs):
        captured.update(kwargs)
        # A concurrent administrator has changed the user default since the initial read.
        captured["result"] = kwargs["update"](BudgetPolicyDocument(monthly_cap_usd="100", user_monthly_cap_usd="20"))

    monkeypatch.setattr(budget, "merge_budget_policy_in_session", merge)
    monkeypatch.setattr(
        budget, "load_runtime_fence", AsyncMock(side_effect=lambda *_a, **_k: SimpleNamespace(cap_usd=Decimal(25)))
    )
    finish = AsyncMock()
    authority = SimpleNamespace(
        read=AsyncMock(return_value=SimpleNamespace(settled_usd=Decimal(0), reserved_usd=Decimal(0)))
    )
    monkeypatch.setattr("agentflow_core.budget.funder_runtime.runtime_authority", lambda: authority)
    monkeypatch.setattr("agentflow_core.app.foreground_approval_runtime.runtime_authority", lambda: authority)
    monkeypatch.setattr("agentflow_core.app.endpoints.budget.runtime_authority", lambda: authority)
    monkeypatch.setattr("agentflow_core.budget.funder_policy_changes.finish_context_policy_change", finish)
    monkeypatch.setattr("agentflow_core.app.endpoints.budget.finish_context_policy_change", finish)
    request = Request({"type": "http", "headers": [], "state": {"request_id": "request-123"}})
    response = await budget.update_budget(budget.BudgetUpdateRequest(tenant_cap_usd=25), request, principal)
    # The response is the freshly read, merged policy rather than the pre-update snapshot.
    assert response.policy_id == "default"
    assert response.tenant_cap_usd == Decimal(25)
    assert captured["result"].monthly_cap_usd == 25
    assert captured["result"].user_monthly_cap_usd == 20
    assert captured["updated_by_user_id"] == principal.user_id
    assert captured["request_id"] == "request-123"
    assert captured["reason"] == "Administrative budget update"
    session.commit.assert_awaited_once()
    finish.assert_awaited_once()
    assert finish.await_args.args[1] is authority
