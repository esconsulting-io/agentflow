"""Reporting must fail visibly, not leave work running after the client gives up."""

import asyncio

from fastapi import HTTPException
import pytest

from agentflow_core.app.endpoints import usage, usage_models
from tests.fixtures.principals import authenticated_principal_fixture


@pytest.mark.parametrize("requested_users", [False, True], ids=["roster", "requested-users"])
async def test_reporting_deadline_cancels_work_and_returns_retryable_failure(monkeypatch, requested_users):
    monkeypatch.setattr(usage, "REPORTING_DEADLINE_SECONDS", 0.01)
    cancelled = asyncio.Event()

    async def stalled_read(*_args, **_kwargs):
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    # The diagnostics read starts with the admin check; stall there so the deadline has live work to cancel.
    monkeypatch.setattr(usage, "require_tenant_admin_principal", stalled_read)
    principal = authenticated_principal_fixture(user_id="reporting-admin", tenant_name="tenant")
    read = (
        usage.query_usage_enforcement_reconciliation(
            usage_models.UsageEnforcementQuery(user_ids=[]), current_user=principal
        )
        if requested_users
        else usage.get_usage_enforcement_reconciliation(current_user=principal)
    )
    with pytest.raises(HTTPException) as failure:
        await asyncio.wait_for(read, timeout=1)
    assert failure.value.status_code == 504
    assert failure.value.headers == {"Retry-After": "30"}
    assert cancelled.is_set()


async def test_reporting_deadline_preserves_success_and_authorization_failures():
    @usage._bounded_reporting_read
    async def read(value):
        if value is None:
            raise HTTPException(status_code=403, detail="Forbidden")
        return value

    assert await read({"cost": "0.000000001"}) == {"cost": "0.000000001"}
    with pytest.raises(HTTPException) as failure:
        await read(None)
    assert failure.value.status_code == 403
