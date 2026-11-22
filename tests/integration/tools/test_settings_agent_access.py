"""Integration contract: ``read_settings`` and ``edit_settings`` apply the code-owned admin-only agent gate.

A principal without AgentFlow admin access gets the tool's agent-not-found result for an admin-only agent, exactly as
for an unknown agent, so the tools neither reveal nor expose that agent's configuration. Every case runs through
``Tool.run`` with an explicit ``ToolRuntimeContext`` on its own freshly provisioned, migrated and bootstrapped tenant
database.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from dataclasses import dataclass
import os
from typing import Any
import uuid

import pytest
import pytest_asyncio

from framework.bootstrap.tenant_bootstrap import bootstrap_tenant
from framework.budget.providers import tenant_budget_context
from framework.context.tool_context import clear_context
from framework.database.connection import _tenant_database_registry, get_database, tenant_context
from framework.database.tenant_provisioning import TenantProvisioner
from framework.execution.runtime_context import RuntimeContext
from framework.models.approval_models import ApprovalDecisionOutcome, ApprovalStatus
from framework.models.executable import Event, EventType
from framework.services.approval_manager import get_approval_manager
from framework.services.conversation_service import ConversationService
from framework.tools.runtime_context import ToolRuntimeContext, build_tool_runtime_context
from framework.utils.serialization import safe_json_serialize
from tests.fixtures.principals import (
    authenticated_principal_fixture,
    canonical_test_user_id,
    set_full_context_fixture,
)
from tests.fixtures.session_database import clone_migrated_tenant
from tests.utils.real_data_factory import RealTestDataFactory
from tools.settings.edit_settings import edit_settings
from tools.settings.read_settings import read_settings

pytestmark = [
    pytest.mark.integration,
    pytest.mark.database,
    pytest.mark.asyncio(loop_scope="module"),
]

_TENANT_PREFIX = "processing-test-settings-agent-access-"
_ADMIN_ONLY_AGENT = "ArtifactAuthorAgent"
_READ_RESPONSE = {"scope": "agent", "paths": ["response.verbosity"]}


@dataclass(frozen=True)
class Tenant:
    name: str
    user_id: str
    main_agent_id: str
    admin_only_agent_id: str

    def runtime(self, conversation_id: str | None = None) -> ToolRuntimeContext:
        return build_tool_runtime_context(
            call_id=RealTestDataFactory.create_unique_id("settings-access-call"),
            message_id=RealTestDataFactory.create_unique_id("settings-access-message"),
            tenant_id=self.name,
            user_id=self.user_id,
            agent_id=self.main_agent_id,
            conversation_id=conversation_id,
            request_context=RuntimeContext(
                memory_enabled=True, interactive_client=True, budget_context=tenant_budget_context(self.name)
            ),
        )

    async def run(
        self,
        tool: Any,
        arguments: dict[str, Any],
        runtime: ToolRuntimeContext,
        *,
        agentflow_admin: bool,
        is_tenant_admin: bool = False,
    ) -> list[Event]:
        async with tenant_context(self.name):
            set_full_context_fixture(
                bearer_token=None,
                tenant_id=self.name,
                user_id=self.user_id,
                agent_id=self.main_agent_id,
                is_tenant_admin=is_tenant_admin,
                auth_principal=authenticated_principal_fixture(
                    user_id=self.user_id,
                    tenant_name=self.name,
                    token_scopes=["agentflow:admin"] if agentflow_admin else [],
                ),
            )
            try:
                events: list[Event] = []
                async for event in tool.get().run(arguments, runtime=runtime):
                    events.append(event)
                    if event.type == EventType.APPROVAL_REQUIRED:
                        outcome = await get_approval_manager().respond_to_approval(
                            request_id=event.content["id"], status=ApprovalStatus.APPROVED, approver_id=self.user_id
                        )
                        assert outcome == ApprovalDecisionOutcome.APPLIED
                return events
            finally:
                clear_context()

    async def agent_reflection(self, agent_id: str) -> bool:
        async with tenant_context(self.name):
            agent = await (await get_database()).get_agent(agent_id)
        assert agent is not None
        return agent.enable_reflection

    async def create_conversation(self) -> str:
        async with tenant_context(self.name):
            set_full_context_fixture(bearer_token=None, tenant_id=self.name, user_id=self.user_id)
            try:
                conversation = await ConversationService.create_conversation(
                    owner_user_id=self.user_id, agent_id=self.main_agent_id, title="Settings agent access"
                )
                return conversation.id
            finally:
                clear_context()


def _result(events: list[Event]) -> Any:
    errors = [safe_json_serialize(event.content) for event in events if event.type == EventType.ERROR]
    assert errors == []
    [end] = [event for event in events if event.type == EventType.END]
    result = safe_json_serialize(end.content)
    return result["result"] if isinstance(result, dict) and "result" in result else result


def _error(events: list[Event]) -> dict[str, Any]:
    assert [event for event in events if event.type == EventType.END] == []
    [error] = [event.content for event in events if event.type == EventType.ERROR]
    return safe_json_serialize(error)


@pytest_asyncio.fixture(loop_scope="module")
async def tenant() -> AsyncIterator[Tenant]:
    """A disposable tenant database for one test: provisioned, migrated, bootstrapped, then dropped."""
    if not os.getenv("DATABASE_URL"):
        pytest.fail("settings agent-access integration tests require DATABASE_URL for a disposable tenant database")
    provisioner = TenantProvisioner()
    name = f"{_TENANT_PREFIX}{uuid.uuid4().hex[:12]}"
    await clone_migrated_tenant(name)
    try:
        async with tenant_context(name):
            db = await get_database()
            await bootstrap_tenant(db)
            main_agent = await db.get_agent_by_name("MainAgent")
            admin_only_agent = await db.get_agent_by_name(_ADMIN_ONLY_AGENT)
            assert main_agent is not None
            assert admin_only_agent is not None and admin_only_agent.is_active
        yield Tenant(
            name=name,
            user_id=canonical_test_user_id(RealTestDataFactory.create_unique_id("settings-access-user")),
            main_agent_id=main_agent.id,
            admin_only_agent_id=admin_only_agent.id,
        )
    finally:
        clear_context()
        entry = _tenant_database_registry.detach_for_testing(name)
        if entry is not None:
            await entry.close()
        await provisioner.deprovision_tenant(name, force=True, deprovision_s3_bucket=False)


async def test_read_settings_hides_admin_only_agent_from_non_admin(tenant: Tenant) -> None:
    """Fails when a non-admin principal can read an admin-only agent's configuration by naming its id."""
    unknown = await tenant.run(
        read_settings, {**_READ_RESPONSE, "agent_id": str(uuid.uuid4())}, tenant.runtime(), agentflow_admin=False
    )
    hidden = await tenant.run(
        read_settings,
        {**_READ_RESPONSE, "agent_id": tenant.admin_only_agent_id},
        tenant.runtime(),
        agentflow_admin=False,
    )

    hidden_error = {key: value for key, value in _error(hidden).items() if key != "request_id"}
    unknown_error = {key: value for key, value in _error(unknown).items() if key != "request_id"}
    assert hidden_error["error_message"] == "Agent not found or unavailable."
    assert hidden_error == unknown_error


async def test_read_settings_returns_admin_only_agent_to_admin(tenant: Tenant) -> None:
    """Fails when the admin-only gate also refuses principals with AgentFlow admin access."""
    events = await tenant.run(
        read_settings,
        {**_READ_RESPONSE, "agent_id": tenant.admin_only_agent_id},
        tenant.runtime(),
        agentflow_admin=True,
    )

    result = _result(events)
    assert result["agent_id"] == tenant.admin_only_agent_id
    assert result["agent_name"] == _ADMIN_ONLY_AGENT
    assert result["values"] == [{"path": "response.verbosity", "value": "low"}]


async def test_read_settings_returns_executing_agent_to_non_admin(tenant: Tenant) -> None:
    """Fails when the gate refuses a non-admin principal its own executing agent's configuration."""
    events = await tenant.run(read_settings, _READ_RESPONSE, tenant.runtime(), agentflow_admin=False)

    result = _result(events)
    assert result["agent_id"] == tenant.main_agent_id
    assert result["agent_name"] == "MainAgent"


async def test_edit_settings_hides_admin_only_agent_before_approval(tenant: Tenant) -> None:
    """Fails when a tenant admin without AgentFlow admin access can target an admin-only agent for an edit."""
    conversation_id = await tenant.create_conversation()
    before = await tenant.agent_reflection(tenant.admin_only_agent_id)

    events = await tenant.run(
        edit_settings,
        {
            "scope": "agent",
            "agent_id": tenant.admin_only_agent_id,
            "changes": [{"path": "model.enableReflection", "value": not before}],
        },
        tenant.runtime(conversation_id),
        agentflow_admin=False,
        is_tenant_admin=True,
    )

    assert [event for event in events if event.type == EventType.APPROVAL_REQUIRED] == []
    error = _error(events)
    assert error["error_type"] == "AGENT_NOT_FOUND"
    assert error["error_message"] == "Agent not found or unavailable."
    assert await tenant.agent_reflection(tenant.admin_only_agent_id) is before


async def test_edit_settings_applies_admin_only_agent_edit_for_admin(tenant: Tenant) -> None:
    """Fails when the admin-only gate also refuses an approved edit from a principal with AgentFlow admin access."""
    conversation_id = await tenant.create_conversation()
    before = await tenant.agent_reflection(tenant.admin_only_agent_id)

    events = await tenant.run(
        edit_settings,
        {
            "scope": "agent",
            "agent_id": tenant.admin_only_agent_id,
            "changes": [{"path": "model.enableReflection", "value": not before}],
        },
        tenant.runtime(conversation_id),
        agentflow_admin=True,
        is_tenant_admin=True,
    )

    result = _result(events)
    assert result["agent_id"] == tenant.admin_only_agent_id
    assert result["values"] == [{"path": "model.enableReflection", "value": not before}]
    assert await tenant.agent_reflection(tenant.admin_only_agent_id) is (not before)
