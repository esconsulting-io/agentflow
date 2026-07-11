from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

import pytest

from app.endpoints import admin
from app.middleware.auth0_middleware import AuthenticatedPrincipal
from framework.services.admin_audit_log_service import AdminAuditEvent
from tests.fixtures.principals import authenticated_principal_fixture

pytestmark = [pytest.mark.unit, pytest.mark.fast]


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
