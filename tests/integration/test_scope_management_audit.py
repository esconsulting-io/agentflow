"""The scope owner sees durable intent and may commit before Core learns the outcome."""

import asyncio
from types import SimpleNamespace
from uuid import UUID

import pytest
from sqlalchemy import event

from agentflow_core.app.api_errors import ApiError
from agentflow_core.app.endpoints.scope_management import create_scope
from agentflow_core.config.settings import settings
from agentflow_core.database.admin_audit_store import list_audit_events
from agentflow_core.database.connection import get_database
from agentflow_core.extensions import ManagedScope, ScopeCreate, ScopeLevel, ScopeManagement, ScopeRef
from agentflow_core.plugins.registry import plugin_registry
from tests.fixtures.principals import authenticated_principal_fixture

pytestmark = [pytest.mark.integration, pytest.mark.database]


async def test_scope_intent_survives_interruption_and_failed_outcome(processing_tenant, monkeypatch):
    principal = authenticated_principal_fixture(
        user_id="operator", tenant_name=processing_tenant, token_scopes=("agentflow:admin",)
    )
    request = ScopeCreate(provider_id="places", level="region", name="North", parent_path=())
    result = ManagedScope(
        tenant_name=processing_tenant,
        name=request.name,
        revision=1,
        path=(ScopeRef(provider="places", scope_type="region", scope_id="north"),),
    )
    started = []
    phase = "intent"

    async def create(actor, command):
        intent = (await list_audit_events(resource_type="scope"))[0]
        started.append(intent)
        if phase == "cancel":
            raise asyncio.CancelledError
        return result

    directory = SimpleNamespace(
        scope_levels=(ScopeLevel("region", "Region", can_create=True),), scope_management=ScopeManagement(create=create)
    )
    monkeypatch.setattr(settings, "AGENTFLOW_SCOPE_DIRECTORY_PROVIDER", "places")
    monkeypatch.setattr(plugin_registry, "get_scope_directory_provider", lambda _provider_id: directory)
    db = await get_database()

    def interrupt(_conn, _cursor, sql, parameters, *_):
        if "INSERT INTO admin_audit_events" in sql and f"scope.create.{phase}" in str(parameters):
            raise RuntimeError("Audit unavailable")

    event.listen(db.engine.sync_engine, "before_cursor_execute", interrupt)
    try:
        with pytest.raises(ApiError) as unavailable:
            await create_scope(request, principal)
        assert (unavailable.value.status_code, unavailable.value.code) == (503, "scope_write_not_started")
        assert started == []
        assert await list_audit_events(resource_type="scope") == []
        phase = "outcome"
        with pytest.raises(ApiError) as uncertain:
            await create_scope(request, principal)
        assert (uncertain.value.status_code, uncertain.value.code) == (502, "scope_write_unconfirmed")
        assert uncertain.value.details == {"stage": "audit", "operation_id": started[0].after["operation_id"]}
        phase = "cancel"
        with pytest.raises(asyncio.CancelledError):
            await create_scope(request, principal)
        phase = "success"
        assert await create_scope(request, principal) == result
        outcome, *intents = await list_audit_events(resource_type="scope")
        assert intents == started[::-1]
        assert len({UUID(row.after["operation_id"]) for row in intents}) == 3
        for row in intents:
            assert (row.actor_user_id, row.tenant_name, row.action) == (
                principal.user_id,
                processing_tenant,
                "scope.create.intent",
            )
            assert row.after == {
                "operation_id": row.after["operation_id"],
                "status": "started",
                "target": request.model_dump(mode="json"),
            }
        assert (outcome.action, outcome.actor_user_id, outcome.resource_id) == (
            "scope.create.outcome",
            principal.user_id,
            "north",
        )
        assert outcome.after == {
            "operation_id": intents[0].after["operation_id"],
            "status": "completed",
            "changed": True,
            "result": result.model_dump(mode="json"),
        }
    finally:
        event.remove(db.engine.sync_engine, "before_cursor_execute", interrupt)
