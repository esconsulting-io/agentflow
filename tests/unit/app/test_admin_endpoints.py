from __future__ import annotations

from datetime import datetime, timezone
from typing import Any
from unittest.mock import AsyncMock

from fastapi import HTTPException
import pytest

from agentflow_core.app.api_errors import ApiError
from agentflow_core.app.endpoints import admin
from agentflow_core.database.admin_audit_store import AdminAuditEvent
from tests.fixtures.principals import authenticated_principal_fixture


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


def _audit_event(event_id: str, created_at: datetime) -> AdminAuditEvent:
    return AdminAuditEvent(
        id=event_id,
        created_at=created_at,
        tenant_name="tenant_a",
        actor_user_id="user-1",
        actor_principal_type="user",
        action="update",
        resource_type="skill",
        resource_id="skill-1",
        before={"name": "Old"},
        after={"name": "New"},
    )


async def test_list_admin_audit_events_pages_by_keyset_cursor(monkeypatch: pytest.MonkeyPatch) -> None:
    """The next page resumes after the last event's (created_at, id), and a cursor is bound to its filters."""
    since = datetime(2026, 6, 1, tzinfo=timezone.utc)
    stored = [_audit_event(f"event-{index}", since) for index in range(3)]
    calls: list[dict[str, Any]] = []

    async def _list_audit_events(**kwargs: Any) -> list[AdminAuditEvent]:
        calls.append(kwargs)
        start = (
            0 if kwargs["after"] is None else next(i for i, e in enumerate(stored) if e.id == kwargs["after"][1]) + 1
        )
        return stored[start : start + kwargs["limit"]]

    monkeypatch.setattr(admin, "require_tenant_admin_principal", AsyncMock())
    monkeypatch.setattr(admin, "list_audit_events", _list_audit_events)
    monkeypatch.setattr(admin, "count_audit_events", AsyncMock(return_value=3))
    principal = authenticated_principal_fixture(user_id="user-1", tenant_name="tenant_a")

    async def page(cursor: str | None, *, action: str = "update") -> admin.AdminAuditEventListResponse:
        return await admin.list_admin_audit_events(
            resource_type="skill", action=action, since=since, limit=2, offset=0, cursor=cursor, current_user=principal
        )

    first = await page(None)
    assert [event.id for event in first.events] == ["event-0", "event-1"]
    assert first.total == 3
    assert first.next_cursor is not None
    second = await page(first.next_cursor)
    assert [event.id for event in second.events] == ["event-2"]
    assert second.next_cursor is None
    assert calls[0] == {
        "resource_type": "skill",
        "action": "update",
        "since": since,
        "limit": 3,
        "after": None,
        "legacy_offset": 0,
    }
    assert calls[1]["after"] == (since, "event-1")

    with pytest.raises(ApiError) as mismatched:
        await page(first.next_cursor, action="delete")
    assert mismatched.value.status_code == 400


def test_admin_router_does_not_expose_provider_cost_reconciliation() -> None:
    paths = {route.path for route in admin.router.routes}

    assert not any(path.startswith("/admin/provider-cost-reconciliations") for path in paths)


async def test_list_provider_batch_recoveries_pages_by_keyset_cursor(monkeypatch: pytest.MonkeyPatch) -> None:
    """Oldest first; the next page resumes after the last row's (created_at, id) for the same tenant only."""
    created_at = datetime(2026, 8, 22, tzinfo=timezone.utc)
    stored = [
        {
            "job_id": f"job-{index}",
            "created_at": created_at,
            "submission_started_at": created_at,
            "provider": "openai",
            "model": "openai/gpt-5",
            "correlation_id": f"job-{index}",
            "total_items": 2,
        }
        for index in range(3)
    ]
    calls: list[dict[str, Any]] = []

    async def _listed(**kwargs: Any) -> tuple[list[dict[str, Any]], int]:
        calls.append(kwargs)
        after = kwargs["after"]
        start = 0 if after is None else next(i for i, r in enumerate(stored) if r["job_id"] == after[1]) + 1
        return stored[start : start + kwargs["limit"]], len(stored)

    monkeypatch.setattr(admin, "require_tenant_admin_principal", AsyncMock())
    monkeypatch.setattr(admin, "list_ambiguous_provider_batch_submissions", _listed)
    principal = authenticated_principal_fixture(user_id="user-1", tenant_name="tenant_a")

    first = await admin.list_admin_provider_batch_recoveries(limit=2, offset=0, cursor=None, current_user=principal)
    assert [item.job_id for item in first.recoveries] == ["job-0", "job-1"]
    assert first.next_cursor is not None
    second = await admin.list_admin_provider_batch_recoveries(
        limit=2, offset=0, cursor=first.next_cursor, current_user=principal
    )
    assert [item.job_id for item in second.recoveries] == ["job-2"]
    assert second.next_cursor is None
    assert calls[0] == {"limit": 3, "after": None, "legacy_offset": 0}
    assert calls[1] == {"limit": 3, "after": (created_at, "job-1"), "legacy_offset": 0}

    other_tenant = authenticated_principal_fixture(user_id="user-1", tenant_name="tenant_b")
    with pytest.raises(ApiError) as mismatched:
        await admin.list_admin_provider_batch_recoveries(
            limit=2, offset=0, cursor=first.next_cursor, current_user=other_tenant
        )
    assert mismatched.value.status_code == 400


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


_REDACTED_REASON = "provider rejected api_key=[REDACTED]"
_UNVERIFIED_BATCH = "The provider batch could not be retrieved with the tenant's credential, so it was not attached."


@pytest.mark.parametrize(
    ("error", "expected_status", "expected_detail", "expected_details"),
    [
        (admin.ProviderBatchRecoveryConflictError, 409, _REDACTED_REASON, None),
        (admin.ProviderBatchRecoveryVerificationError, 502, _UNVERIFIED_BATCH, {"error": _REDACTED_REASON}),
        (ValueError, 400, _REDACTED_REASON, None),
    ],
)
async def test_attach_provider_batch_recovery_redacts_exception_secrets(
    monkeypatch: pytest.MonkeyPatch,
    error: type[Exception],
    expected_status: int,
    expected_detail: str,
    expected_details: dict[str, str] | None,
) -> None:
    secret = "sk-batch-secret-1234567890"  # pragma: allowlist secret
    principal = authenticated_principal_fixture(user_id="user-1", tenant_name="tenant_a")
    monkeypatch.setattr(admin, "require_tenant_admin_principal", AsyncMock())
    monkeypatch.setattr(
        admin,
        "attach_provider_batch_submission",
        AsyncMock(side_effect=error(f"provider rejected api_key={secret}")),
    )

    with pytest.raises(HTTPException) as exc:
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
    assert exc.value.detail == expected_detail
    assert exc.value.details == expected_details
