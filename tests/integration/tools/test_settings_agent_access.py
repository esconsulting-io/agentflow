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

from agentflow_core.bootstrap.tenant_bootstrap import bootstrap_tenant
from agentflow_core.budget.providers import tenant_budget_context
from agentflow_core.bundled.agents.eval_improver_agent import EvalImproverAgent
from agentflow_core.bundled.tools.settings.edit_settings import edit_settings
from agentflow_core.bundled.tools.settings.read_settings import read_settings
from agentflow_core.catalog.agent_definition_store import AgentDefinitionStore
from agentflow_core.context.tool_context import clear_context
from agentflow_core.conversation_management.conversation_service import ConversationService
from agentflow_core.database.connection import _tenant_database_registry, get_database, tenant_context
from agentflow_core.database.tenant_provisioning import TenantProvisioner
from agentflow_core.execution.runtime_context import RuntimeContext
from agentflow_core.models.approval_models import ApprovalDecisionOutcome, ApprovalStatus
from agentflow_core.models.executable import Event, EventType
from agentflow_core.tools.approval_manager import get_approval_manager
from agentflow_core.tools.runtime_context import ToolRuntimeContext, build_tool_runtime_context
from agentflow_core.utils.serialization import safe_json_serialize
from tests.fixtures.admin_only_agent import declare_admin_only
from tests.fixtures.principals import (
    authenticated_principal_fixture,
    canonical_test_user_id,
    set_full_context_fixture,
)
from tests.fixtures.session_database import clone_migrated_tenant
from tests.utils.real_data_factory import RealTestDataFactory

pytestmark = [
    pytest.mark.integration,
    pytest.mark.database,
    pytest.mark.asyncio(loop_scope="module"),
]

_TENANT_PREFIX = "processing-test-settings-agent-access-"
_ADMIN_ONLY_AGENT = EvalImproverAgent.__name__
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

    async def agent_max_turns(self, agent_id: str) -> int:
        async with tenant_context(self.name):
            agent = await AgentDefinitionStore(await get_database()).get_agent(agent_id)
        assert agent is not None
        return agent.max_turns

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


@pytest.fixture(autouse=True)
def _admin_only_agent(monkeypatch: pytest.MonkeyPatch) -> None:
    declare_admin_only(monkeypatch, EvalImproverAgent)


@pytest_asyncio.fixture(loop_scope="module")
async def settings_tenant() -> AsyncIterator[Tenant]:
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
            main_agent = await AgentDefinitionStore(db).get_agent_by_name("MainAgent")
            admin_only_agent = await AgentDefinitionStore(db).get_agent_by_name(_ADMIN_ONLY_AGENT)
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


async def test_read_settings_hides_admin_only_agent_from_non_admin(settings_tenant: Tenant) -> None:
    """Fails when a non-admin principal can read an admin-only agent's configuration by naming its id."""
    unknown = await settings_tenant.run(
        read_settings,
        {**_READ_RESPONSE, "agent_id": str(uuid.uuid4())},
        settings_tenant.runtime(),
        agentflow_admin=False,
    )
    hidden = await settings_tenant.run(
        read_settings,
        {**_READ_RESPONSE, "agent_id": settings_tenant.admin_only_agent_id},
        settings_tenant.runtime(),
        agentflow_admin=False,
    )

    hidden_error = {key: value for key, value in _error(hidden).items() if key != "request_id"}
    unknown_error = {key: value for key, value in _error(unknown).items() if key != "request_id"}
    assert hidden_error["error_message"] == "Agent not found or unavailable."
    assert hidden_error == unknown_error


async def test_read_settings_returns_admin_only_agent_to_admin(settings_tenant: Tenant) -> None:
    """Fails when the admin-only gate also refuses principals with AgentFlow admin access."""
    events = await settings_tenant.run(
        read_settings,
        {**_READ_RESPONSE, "agent_id": settings_tenant.admin_only_agent_id},
        settings_tenant.runtime(),
        agentflow_admin=True,
    )

    result = _result(events)
    assert result["agent_id"] == settings_tenant.admin_only_agent_id
    assert result["agent_name"] == _ADMIN_ONLY_AGENT
    assert result["values"] == [{"path": "response.verbosity", "value": "low"}]


async def test_read_settings_returns_executing_agent_to_non_admin(settings_tenant: Tenant) -> None:
    """Fails when the gate refuses a non-admin principal its own executing agent's configuration."""
    events = await settings_tenant.run(read_settings, _READ_RESPONSE, settings_tenant.runtime(), agentflow_admin=False)

    result = _result(events)
    assert result["agent_id"] == settings_tenant.main_agent_id
    assert result["agent_name"] == "MainAgent"


async def test_edit_settings_hides_admin_only_agent_before_approval(settings_tenant: Tenant) -> None:
    """Fails when a tenant admin without AgentFlow admin access can target an admin-only agent for an edit."""
    conversation_id = await settings_tenant.create_conversation()
    before = await settings_tenant.agent_max_turns(settings_tenant.admin_only_agent_id)

    events = await settings_tenant.run(
        edit_settings,
        {
            "scope": "agent",
            "agent_id": settings_tenant.admin_only_agent_id,
            "changes": [{"path": "model.maxTurns", "value": before + 1}],
        },
        settings_tenant.runtime(conversation_id),
        agentflow_admin=False,
        is_tenant_admin=True,
    )

    assert [event for event in events if event.type == EventType.APPROVAL_REQUIRED] == []
    error = _error(events)
    assert error["error_type"] == "AGENT_NOT_FOUND"
    assert error["error_message"] == "Agent not found or unavailable."
    assert await settings_tenant.agent_max_turns(settings_tenant.admin_only_agent_id) == before


async def test_edit_settings_lets_admin_reach_the_admin_only_agent(settings_tenant: Tenant) -> None:
    """Fails when the admin-only gate also hides the agent from a principal with AgentFlow admin access, or when the
    edit of a locked system agent setting is applied."""
    conversation_id = await settings_tenant.create_conversation()
    before = await settings_tenant.agent_max_turns(settings_tenant.admin_only_agent_id)

    events = await settings_tenant.run(
        edit_settings,
        {
            "scope": "agent",
            "agent_id": settings_tenant.admin_only_agent_id,
            "changes": [{"path": "model.maxTurns", "value": before + 1}],
        },
        settings_tenant.runtime(conversation_id),
        agentflow_admin=True,
        is_tenant_admin=True,
    )

    assert _error(events)["error_type"] == "SYSTEM_AGENT_SETTING_LOCKED"
    assert await settings_tenant.agent_max_turns(settings_tenant.admin_only_agent_id) == before
