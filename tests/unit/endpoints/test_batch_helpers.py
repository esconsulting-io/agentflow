from __future__ import annotations

from unittest.mock import AsyncMock

from fastapi import HTTPException
import pytest
import sqlalchemy.exc as sa_exc

from app.endpoints import batch_helpers
from app.middleware.auth0_middleware import AuthenticatedPrincipal
from framework.batch.models import CompletionRequest
from framework.budget.providers import tenant_budget_context
from framework.identity.principal import PrincipalRef
from tests.fixtures.tenant_model_policy import platform_model_policy, use_tenant_model_policy

pytestmark = [pytest.mark.asyncio]


@pytest.fixture(autouse=True)
def _tenant_model_policy(monkeypatch: pytest.MonkeyPatch) -> None:
    use_tenant_model_policy(monkeypatch, platform_model_policy(enabled={"openai/gpt-5.4-mini"}))


@pytest.mark.parametrize("concurrent_insert", [False, True])
async def test_idempotent_batch_reuse_rejects_different_budget_context(monkeypatch, concurrent_insert: bool) -> None:
    current_context = tenant_budget_context("selected-funder")
    original_context = tenant_budget_context("original-funder")
    existing = {
        "id": "batch-original",
        "status": "queued",
        "total_items": 1,
        "metadata": {
            "budget_context": original_context.model_dump(mode="json", by_alias=True),
            "model_policy_overlay": None,
            "runtime_scope_snapshot": {
                "runtime_provider": None,
                "runtime_scope_path": [],
                "runtime_effective_config": {},
                "runtime_context": {},
            },
        },
    }
    lookup = AsyncMock(side_effect=[None, existing] if concurrent_insert else [existing])
    monkeypatch.setattr(batch_helpers, "find_job_by_idempotency_key", lookup)
    if concurrent_insert:
        monkeypatch.setattr(
            batch_helpers,
            "create_job",
            AsyncMock(side_effect=sa_exc.IntegrityError("INSERT", {}, RuntimeError("duplicate key"))),
        )
    principal = AuthenticatedPrincipal(
        identity=PrincipalRef(provider="test", issuer="test://issuer", subject="user-1", kind="human"),
        tenant_name="tenant-1",
        runtime_budget_context=current_context,
    )

    with pytest.raises(HTTPException) as exc_info:
        await batch_helpers.submit_async_operation(
            CompletionRequest(items=[{"content": "classify this"}]),
            principal,
            idempotency_key="stable-request",
        )

    assert exc_info.value.status_code == 409
    assert exc_info.value.detail == "An existing batch job was created under a different runtime budget context."
    assert lookup.await_count == (2 if concurrent_insert else 1)


async def test_idempotent_insert_race_rejects_different_runtime_scope(monkeypatch) -> None:
    current_context = tenant_budget_context("selected-funder")
    existing = {
        "id": "batch-original",
        "status": "queued",
        "total_items": 1,
        "metadata": {
            "budget_context": current_context.model_dump(mode="json", by_alias=True),
            "model_policy_overlay": None,
            "runtime_scope_snapshot": {
                "runtime_provider": "fabrikam",
                "runtime_scope_path": [{"provider": "fabrikam", "scopeType": "account", "scopeId": "account-a"}],
                "runtime_effective_config": {},
                "runtime_context": {},
            },
        },
    }
    lookup = AsyncMock(side_effect=[None, existing])
    monkeypatch.setattr(batch_helpers, "find_job_by_idempotency_key", lookup)
    monkeypatch.setattr(
        batch_helpers,
        "create_job",
        AsyncMock(side_effect=sa_exc.IntegrityError("INSERT", {}, RuntimeError("duplicate key"))),
    )
    principal = AuthenticatedPrincipal(
        identity=PrincipalRef(provider="test", issuer="test://issuer", subject="user-1", kind="human"),
        tenant_name="tenant-1",
        runtime_budget_context=current_context,
    )

    with pytest.raises(HTTPException) as exc_info:
        await batch_helpers.submit_async_operation(
            CompletionRequest(items=[{"content": "classify this"}]),
            principal,
            idempotency_key="stable-request",
        )

    assert exc_info.value.status_code == 409
    assert exc_info.value.detail == "An existing batch job was created under a different runtime scope."
    assert lookup.await_count == 2


async def test_new_batch_rejects_out_of_range_temperature_before_creating_a_job(monkeypatch):
    create_job = AsyncMock()
    monkeypatch.setattr(batch_helpers, "create_job", create_job)
    principal = AuthenticatedPrincipal(
        identity=PrincipalRef(provider="test", issuer="test://issuer", subject="user-1", kind="human"),
        tenant_name="tenant-1",
        runtime_budget_context=tenant_budget_context("selected-funder"),
    )
    request = CompletionRequest(items=[{"content": "label this"}], model="anthropic/claude-sonnet-4-6", temperature=1.9)
    with pytest.raises(HTTPException, match="temperature must be between") as error:
        await batch_helpers.submit_async_operation(request, principal)
    assert error.value.status_code == 422
    create_job.assert_not_awaited()
