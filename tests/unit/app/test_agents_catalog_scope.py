from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from agentflow_core.app.endpoints import agents


@pytest.mark.parametrize("partition_enabled", [False, True])
async def test_tenant_only_catalog_and_execution_need_no_scope_provider(monkeypatch, partition_enabled):
    from agentflow_core.app import agent_start_service as execution
    from agentflow_core.config import settings
    from agentflow_core.execution_contract import ExecutionType
    from tests.fixtures.principals import authenticated_principal_fixture

    monkeypatch.setattr(settings.settings, "RUNTIME_SCOPE_PARTITIONING_ENABLED", partition_enabled)
    monkeypatch.setattr(settings.settings, "AGENTFLOW_SCOPE_RESOLVER_PROVIDER", "default")
    principal = authenticated_principal_fixture(
        user_id="auth0|tenant-user", tenant_name="contoso", principal_type="user"
    )
    agent_id = "19b1e090-434a-432c-85cd-0234ad246fef"
    agent = SimpleNamespace(
        id=agent_id,
        _db_agent_id=agent_id,
        name="MainAgent",
        label="Main Agent",
        role=ExecutionType.AGENT,
        config=SimpleNamespace(available=True),
        to_dict=lambda: {"name": "MainAgent"},
    )
    agent.with_runtime_tool_catalog = AsyncMock(return_value=agent)
    monkeypatch.setattr(agents, "get_agent_registry", lambda: object())
    monkeypatch.setattr(
        agents,
        "list_agent_catalog",
        AsyncMock(return_value=[(agent, {"id": agent_id, "name": "MainAgent", "parent_ids": []})]),
    )

    async def listed(current_user, *, include_unavailable=False):
        catalog, _parents = await agents._catalog(current_user, include_unavailable=include_unavailable)
        return list(catalog)

    monkeypatch.setattr(execution, "get_agent_by_id", AsyncMock(return_value=agent))
    monkeypatch.setattr(execution, "load_user_settings", AsyncMock(return_value={}))
    monkeypatch.setattr(
        "agentflow_core.app.endpoints.request_context.is_tenant_admin_principal", AsyncMock(return_value=False)
    )
    assert await listed(principal) == [agent_id]
    _settings, admitted = await execution.init_authenticated_request(
        current_user=principal,
        credentials=None,
        agent_id=agent_id,
    )
    assert admitted is agent

    # The same catalog remains inspectable by an explicitly authorized admin,
    # but an admin's scoped runtime execution is still subject to its deny.
    scoped = principal.model_copy(
        update={
            "token_scopes": ("agentflow:admin",),
            "runtime_provider": "external",
            "runtime_scope_path": ({"provider": "external", "scopeType": "account", "scopeId": "one"},),
            "runtime_context": {
                "effectiveConfigDetail": {
                    "resourceDecisions": [
                        {
                            "version": "v1",
                            "registered": True,
                            "strategy": "enablement",
                            "resource_type": "agent",
                            "resource_id": agent_id,
                            "binding_action": "remove",
                            "enabled": False,
                            "scope_type": "account",
                            "scope_id": "one",
                        }
                    ]
                }
            },
        }
    )
    assert await listed(scoped) == []
    assert await listed(scoped, include_unavailable=True) == [agent_id]
    from fastapi import HTTPException

    with pytest.raises(HTTPException) as denied:
        await execution.init_authenticated_request(current_user=scoped, credentials=None, agent_id=agent_id)
    assert denied.value.status_code == 404
