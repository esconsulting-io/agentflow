from __future__ import annotations

from datetime import datetime, timezone
from typing import Any
from unittest.mock import AsyncMock

import pytest

from app.endpoints import admin
from app.middleware.auth0_middleware import AuthenticatedPrincipal
from framework.services.admin_audit_log_service import AdminAuditEvent
from tests.fixtures.principals import authenticated_principal_fixture

pytestmark = [pytest.mark.unit, pytest.mark.fast]


@pytest.mark.asyncio
async def test_queue_depths_report_only_live_queue_subsystems(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(admin, "require_tenant_admin_principal", AsyncMock())
    monkeypatch.setattr(
        admin,
        "get_outbox_queue_depth",
        AsyncMock(return_value={"pending": 2, "oldest_pending_at": None, "terminal": 1}),
    )
    monkeypatch.setattr(
        admin,
        "get_batch_queue_depth",
        AsyncMock(return_value={"pending": 3, "oldest_pending_at": None}),
    )

    response = await admin.get_queue_depths(
        current_user=authenticated_principal_fixture(user_id="user-1", tenant_name="tenant_a")
    )

    assert response.model_dump() == {
        "outbox": {"pending": 2, "oldest_pending_at": None, "terminal": 1},
        "batch_jobs": {"pending": 3, "oldest_pending_at": None, "terminal": 0},
    }


@pytest.mark.asyncio
async def test_list_admin_audit_events_threads_offset_to_service(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: dict[str, dict[str, Any]] = {}
    since = datetime(2026, 6, 1, tzinfo=timezone.utc)

    async def _allow_admin(_current_user: AuthenticatedPrincipal, *, detail: str) -> None:
        calls["guard"] = {"detail": detail}

    async def _list_audit_events(**kwargs: Any) -> list[AdminAuditEvent]:
        calls["list"] = kwargs
        return [
            AdminAuditEvent(
                id="event-1",
                created_at=since,
                tenant_name="tenant_a",
                actor_user_id="user-1",
                actor_principal_type="user",
                action="update",
                resource_type="skill",
                resource_id="skill-1",
                before={"name": "Old"},
                after={"name": "New"},
            )
        ]

    async def _count_audit_events(**kwargs: Any) -> int:
        calls["count"] = kwargs
        return 17

    monkeypatch.setattr(admin, "require_tenant_admin_principal", _allow_admin)
    monkeypatch.setattr(admin, "list_audit_events", _list_audit_events)
    monkeypatch.setattr(admin, "count_audit_events", _count_audit_events)

    response = await admin.list_admin_audit_events(
        resource_type="skill",
        action="update",
        since=since,
        limit=5,
        offset=10,
        current_user=authenticated_principal_fixture(user_id="user-1", tenant_name="tenant_a"),
    )

    assert calls["list"] == {
        "resource_type": "skill",
        "action": "update",
        "since": since,
        "limit": 5,
        "offset": 10,
    }
    assert calls["count"] == {
        "resource_type": "skill",
        "action": "update",
        "since": since,
    }
    assert response.total == 17
    assert response.limit == 5
    assert response.offset == 10
    assert response.events[0].id == "event-1"


def test_admin_router_does_not_expose_provider_cost_reconciliation() -> None:
    paths = {route.path for route in admin.router.routes}

    assert not any(path.startswith("/admin/provider-cost-reconciliations") for path in paths)


@pytest.mark.asyncio
async def test_list_provider_batch_recoveries_is_tenant_scoped(monkeypatch: pytest.MonkeyPatch) -> None:
    principal = authenticated_principal_fixture(user_id="user-1", tenant_name="tenant_a")
    monkeypatch.setattr(admin, "require_tenant_admin_principal", AsyncMock())
    listed = AsyncMock(
        return_value=(
            [
                {
                    "job_id": "job-1",
                    "created_at": datetime(2026, 8, 22, tzinfo=timezone.utc),
                    "submission_started_at": datetime(2026, 8, 22, tzinfo=timezone.utc),
                    "provider": "openai",
                    "model": "openai/gpt-5",
                    "correlation_id": "job-1",
                    "total_items": 2,
                }
            ],
            1,
        )
    )
    monkeypatch.setattr(admin, "list_ambiguous_provider_batch_submissions", listed)

    response = await admin.list_admin_provider_batch_recoveries(limit=25, offset=5, current_user=principal)

    listed.assert_awaited_once_with(tenant_id="tenant_a", limit=25, offset=5)
    assert response.total == 1
    assert response.recoveries[0].correlation_id == "job-1"


@pytest.mark.asyncio
async def test_attach_provider_batch_recovery_passes_provider_evidence_and_actor(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    principal = authenticated_principal_fixture(user_id="user-1", tenant_name="tenant_a")
    monkeypatch.setattr(admin, "require_tenant_admin_principal", AsyncMock())
    attach = AsyncMock(return_value={"job_id": "job-1", "status": "submitted"})
    monkeypatch.setattr(admin, "attach_provider_batch_submission", attach)

    response = await admin.attach_admin_provider_batch_recovery(
        job_id="job-1",
        request=admin.AttachProviderBatchRequest(
            provider_batch_id="batch-123",
            evidence_reference="provider-dashboard/batches/batch-123",
        ),
        current_user=principal,
    )

    attach.assert_awaited_once_with(
        tenant_id="tenant_a",
        job_id="job-1",
        provider_batch_id="batch-123",
        evidence_reference="provider-dashboard/batches/batch-123",
        actor_user_id=principal.user_id,
        actor_principal_kind="human",
    )
    assert response.status == "submitted"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("error", "expected_status"),
    [
        (admin.ProviderBatchRecoveryConflictError, 409),
        (admin.ProviderBatchRecoveryVerificationError, 502),
        (ValueError, 400),
    ],
)
async def test_attach_provider_batch_recovery_redacts_exception_secrets(
    monkeypatch: pytest.MonkeyPatch,
    error: type[Exception],
    expected_status: int,
) -> None:
    secret = "sk-batch-secret-1234567890"  # pragma: allowlist secret
    principal = authenticated_principal_fixture(user_id="user-1", tenant_name="tenant_a")
    monkeypatch.setattr(admin, "require_tenant_admin_principal", AsyncMock())
    monkeypatch.setattr(
        admin,
        "attach_provider_batch_submission",
        AsyncMock(side_effect=error(f"provider rejected api_key={secret}")),
    )

    with pytest.raises(admin.HTTPException) as exc:
        await admin.attach_admin_provider_batch_recovery(
            job_id="job-1",
            request=admin.AttachProviderBatchRequest(
                provider_batch_id="batch-123",
                evidence_reference="provider-dashboard/batches/batch-123",
            ),
            current_user=principal,
        )

    assert exc.value.status_code == expected_status
    assert secret not in exc.value.detail
    assert exc.value.detail == "provider rejected api_key=[REDACTED]"
