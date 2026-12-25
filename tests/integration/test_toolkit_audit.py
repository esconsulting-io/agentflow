"""Toolkit imports and removals require a durable signed-actor audit event."""

from types import SimpleNamespace
from unittest.mock import AsyncMock
import uuid

import pytest
from sqlalchemy import text

from agentflow_core.database.connection import get_async_session
from agentflow_core.tools import customer_toolkit_service as service
from tests.fixtures.principals import authenticated_principal_fixture, set_full_context_fixture

pytestmark = [pytest.mark.integration, pytest.mark.database]


async def test_toolkit_audit_failure_preserves_previous_catalog(processing_tenant, monkeypatch):
    suffix = uuid.uuid4().hex[:12]
    name = f"echo_{suffix}"
    module = f"test-{suffix}"
    principal = authenticated_principal_fixture(user_id="toolkit-admin", tenant_name=processing_tenant)
    set_full_context_fixture(None, processing_tenant, principal.user_id, auth_principal=principal)
    archive = AsyncMock(return_value=f"test/{module}")
    monkeypatch.setattr(service, "get_s3_service", lambda _tenant: SimpleNamespace(upload_bytes=archive))
    source = f"""/**
 * @tool
 * @name {name}
 * @description Echo a value.
 * @param value - Input value
 */
export async function {name}(value) {{ return value; }}
"""
    args = {
        "principal": principal,
        "agent_id": "unused",
        "assign_to_agent": False,
        "module_name": module,
        "source": source,
    }
    foreign = principal.model_copy(update={"tenant_name": "another-tenant"})
    with pytest.raises(RuntimeError, match="active database tenant"):
        await service.import_customer_toolkit(**{**args, "principal": foreign})
    archive.assert_not_awaited()

    async def state():
        async with get_async_session() as session:
            installed = await session.scalar(
                text("SELECT count(*) FROM tools WHERE name=:name AND archived_at IS NULL"), {"name": name}
            )
            events = (
                await session.execute(
                    text(
                        'SELECT action, actor_user_id, tenant_name, "after" FROM admin_audit_events '
                        "WHERE resource_id=:module ORDER BY created_at, id"
                    ),
                    {"module": module},
                )
            ).all()
        return installed, events

    audit = service.record_audit_event_in_session
    unavailable = AsyncMock(side_effect=RuntimeError("audit unavailable"))
    monkeypatch.setattr(service, "record_audit_event_in_session", unavailable)
    with pytest.raises(RuntimeError, match="audit unavailable"):
        await service.import_customer_toolkit(**args)
    assert await state() == (0, [])
    monkeypatch.setattr(service, "record_audit_event_in_session", audit)
    imported = await service.import_customer_toolkit(**args)
    monkeypatch.setattr(service, "record_audit_event_in_session", unavailable)
    with pytest.raises(RuntimeError, match="audit unavailable"):
        await service.uninstall_customer_toolkit(module, principal=principal)
    installed, events = await state()
    assert installed == 1
    assert [tuple(event) for event in events] == [
        (
            "toolkit.import",
            principal.user_id,
            processing_tenant,
            {"source_sha256": imported.sha256, "tool_ids": [imported.tools[0].tool_id], "assigned_agent_id": None},
        )
    ]
    monkeypatch.setattr(service, "record_audit_event_in_session", audit)
    await service.uninstall_customer_toolkit(module, principal=principal)
    installed, events = await state()
    assert installed == 0
    assert [event.action for event in events] == ["toolkit.import", "toolkit.uninstall"]
