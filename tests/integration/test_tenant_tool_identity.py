"""Tenants served by one process keep their own catalog identity for the code tools they share.

Every tenant database gives a tool its own row ID, and scoped rules, tool selections and approvals use that ID.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import aclosing
import contextvars
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import pytest
import pytest_asyncio
import sqlalchemy as sa

from agentflow_core.agent_catalog import shared_registry
from agentflow_core.agents.agent import Agent
from agentflow_core.agents.agent_factory import AgentFactory
from agentflow_core.app.api_errors import ApiError
from agentflow_core.app.endpoints.direct_runs import run_tool_directly
from agentflow_core.app.endpoints.shared import ToolCallRequest
from agentflow_core.approval_config import ApprovalConfig
from agentflow_core.artifacts.artifact_service import ArtifactService
from agentflow_core.bootstrap.database_registry import DatabaseBackedRegistry
from agentflow_core.bootstrap.tenant_tools import tenant_tools
from agentflow_core.catalog.agent_definition_store import AgentDefinitionStore
from agentflow_core.context.tool_context import clear_context, set_auth_principal
from agentflow_core.conversation_management.conversation_service import ConversationService
from agentflow_core.database.connection import get_database, tenant_context
from agentflow_core.execution.runtime_context import RuntimeContext
from agentflow_core.execution.tool_runtime import build_tool_runtime_context
from agentflow_core.extensions.runtime_session_service import runtime_effective_config_payload
from agentflow_core.identity.principal import AuthenticatedPrincipal
from agentflow_core.models.executable import EventType
from agentflow_core.plugins.contracts import ScopeRef
from agentflow_core.scoping.scoped_config_effective_service import ScopedConfigEffectiveService
from agentflow_core.scoping.scoped_resource_binding_service import ScopedResourceBindingService
from agentflow_core.tools.tool_service import ToolService
from tests.fixtures.guardrail_chat import ChatHarness, GuardrailModel, provision_tenant
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id, set_full_context_fixture
from tests.utils.mock_services import MockLLMService

pytestmark = [pytest.mark.integration, pytest.mark.database]

_TOOL = "search_attachments"
_OTHER_TOOL = "list_models"
_SCOPE = ScopeRef(provider="directory", scope_type="account", scope_id="account-1")


@pytest_asyncio.fixture
async def tenants(catalog_tenant, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[tuple[str, str]]:
    """Two tenants whose tools have different catalog IDs, served by this process."""
    monkeypatch.setattr(shared_registry.agent_registry_slot, "value", DatabaseBackedRegistry(cache_enabled=True))
    async with (
        catalog_tenant("OPENAI_API_KEY", prepare=provision_tenant) as first,
        catalog_tenant("OPENAI_API_KEY", prepare=provision_tenant) as second,
    ):
        # Both are copies of one prepared database. New rows give the second tenant its own IDs.
        async with (await get_database()).async_session_factory() as session, session.begin():
            await session.execute(sa.text("TRUNCATE tools CASCADE"))
        await provision_tenant(await get_database())
        yield first, second


async def _sync(tenant: str) -> None:
    """Sync the tenant's system tools as its own request would, whoever the calling test is bound to."""

    async def sync() -> None:
        async with tenant_context(tenant):
            await tenant_tools.sync_system_tools_to_db(await get_database())

    await asyncio.create_task(sync(), context=contextvars.Context())


async def _catalog_id(name: str = _TOOL) -> str:
    row = await ToolService.get_tool_by_name(name)
    assert row is not None
    return str(row.id)


async def _main_agent_id() -> str:
    agent = await AgentDefinitionStore(await get_database()).get_agent_by_name("MainAgent")
    assert agent is not None
    return agent.id


async def _scoped_principal(tenant: str, *, action: str, document: dict[str, Any], tool: str) -> AuthenticatedPrincipal:
    """A caller whose scope has one saved rule about ``tool``, referenced by its catalog ID as the web app does."""
    await ScopedResourceBindingService().upsert_binding(
        provider=_SCOPE.provider,
        scope_type=_SCOPE.scope_type,
        scope_id=_SCOPE.scope_id,
        resource_type="tool",
        resource_id=await _catalog_id(tool),
        binding_action=action,
        binding_document=document,
    )
    effective = await ScopedConfigEffectiveService().get_effective_config(provider=_SCOPE.provider, path=[_SCOPE])
    detail = runtime_effective_config_payload(effective)
    assert detail is not None
    return authenticated_principal_fixture(
        user_id=canonical_test_user_id(f"tool-identity-{uuid4().hex}"),
        tenant_name=tenant,
        runtime_provider=_SCOPE.provider,
        runtime_scope_path=({"provider": _SCOPE.provider, "scopeType": _SCOPE.scope_type, "scopeId": _SCOPE.scope_id},),
        runtime_effective_config=detail["config"],
        runtime_context={"provider": _SCOPE.provider, "effectiveConfigDetail": detail},
    )


def _offered(agent: Agent, principal: AuthenticatedPrincipal) -> set[str]:
    set_auth_principal(principal)
    try:
        return set(agent.resolve_selected_tool_names(None))
    finally:
        set_auth_principal(None)


@pytest.mark.parametrize(
    ("action", "document"), [("remove", {}), ("override", {"enabled": False})], ids=["removed", "disabled"]
)
@pytest.mark.parametrize("syncs", ["first-last", "second-last", "first-never"])
async def test_each_tenant_keeps_its_rules_and_selections_by_id(
    tenants: tuple[str, str], syncs: str, action: str, document: dict[str, Any]
) -> None:
    """Fails when a sync in one tenant stops another tenant's rule or selection by tool ID from matching, or when a
    tenant whose catalog this process never synced has no rule by ID at all."""
    first, second = tenants
    loaded: dict[str, Agent] = {}
    for tenant in tenants:
        async with tenant_context(tenant):
            loaded[tenant] = await AgentFactory.create_from_db(await _main_agent_id())
    for tenant in {"first-last": (second, first), "second-last": (first, second), "first-never": (second,)}[syncs]:
        await _sync(tenant)

    for tenant in tenants:
        async with tenant_context(tenant):
            catalog_id = await _catalog_id()
            principal = await _scoped_principal(tenant, action=action, document=document, tool=_TOOL)
            assert _offered(loaded[tenant], principal) & {_TOOL, _OTHER_TOOL} == {_OTHER_TOOL}
            assert loaded[tenant].resolve_selected_tool_names([catalog_id]) == {_TOOL}
            # A build reads the tenant's catalog again, so the agent loaded before the syncs is checked first.
            rebuilt = await AgentFactory.create_from_db(await _main_agent_id())
            assert _offered(rebuilt, principal) & {_TOOL, _OTHER_TOOL} == {_OTHER_TOOL}
            assert rebuilt.resolve_selected_tool_names([catalog_id]) == {_TOOL}


async def test_listed_tools_have_their_tenants_ids_when_no_sync_runs(tenants: tuple[str, str]) -> None:
    """Fails when a tenant whose managed catalog is never synced here lists a code tool under any other ID."""
    for tenant in (*tenants, *tenants):
        async with tenant_context(tenant):
            [tool] = [tool for tool in await tenant_tools.list_tenant_tools() if tool.name == _TOOL]
            assert (tool.id, tool.catalog_id) == (await _catalog_id(),) * 2


async def test_a_tool_removed_by_id_cannot_be_run_directly_after_another_tenant_syncs(
    tenants: tuple[str, str],
) -> None:
    first, second = tenants
    async with tenant_context(first):
        agent_id, catalog_id = await _main_agent_id(), await _catalog_id()
        await _sync(first)
        blocked = await _scoped_principal(first, action="remove", document={}, tool=_TOOL)
        unrelated = authenticated_principal_fixture(
            user_id=canonical_test_user_id(f"tool-identity-{uuid4().hex}"), tenant_name=first
        )

        async def run(principal: AuthenticatedPrincipal) -> Any:
            set_auth_principal(principal)
            try:
                return await run_tool_directly(
                    agent_id=agent_id,
                    tool_id=catalog_id,
                    request=ToolCallRequest(arguments={}, stream=False),
                    current_user=principal,
                    idempotency_key_header=None,
                    credentials=None,
                )
            finally:
                set_auth_principal(None)

        await run(unrelated)  # Loads and caches the agent, and shows the tool can be run by this ID.
        await _sync(second)
        with pytest.raises(ApiError) as refused:
            await run(blocked)
        assert (refused.value.status_code, refused.value.code) == (404, "tool_not_found")
        await run(unrelated)


async def test_an_approval_is_saved_with_its_own_tenants_tool_id(tenants: tuple[str, str]) -> None:
    """Fails when the approval a tool asks for is saved under the ID another tenant's catalog gives that tool."""
    first, second = tenants
    async with tenant_context(first):
        agent = await AgentFactory.create_from_db(await _main_agent_id())
        await _sync(first)
        await _sync(second)
        user_id = canonical_test_user_id(f"tool-identity-{uuid4().hex}")
        set_full_context_fixture(None, first, user_id, agent._db_agent_id)
        try:
            conversation = await ConversationService.create_conversation(owner_user_id=user_id)
            tool = agent.tool_manager.get_tool(_TOOL)
            async with aclosing(
                tool.run(
                    input={},
                    runtime=build_tool_runtime_context(
                        call_id=f"call_{uuid4().hex}",
                        conversation_id=conversation.id,
                        agent_id=agent._db_agent_id,
                        tenant_id=first,
                        user_id=user_id,
                        request_context=RuntimeContext(memory_enabled=False, interactive_client=True),
                    ),
                    approval_config_override=ApprovalConfig(timeout_seconds=None),
                )
            ) as events:
                required = await anext(event async for event in events if event.type == EventType.APPROVAL_REQUIRED)
                saved = await ArtifactService.get_approval_request(required.content["id"])
            assert saved is not None
            assert saved.tool_id == required.content["tool_id"] == await _catalog_id()
        finally:
            clear_context()


class _TwoTenantLLM(MockLLMService):
    """Asks for the tool in the first step of each tenant's turn, after both turns started and ``between`` ran."""

    def __init__(self, between: Callable[[], Awaitable[None]]) -> None:
        super().__init__()
        self.between = between
        self.started = asyncio.Barrier(2)
        self.synced = asyncio.Event()
        self.offered: dict[str, list[set[str]]] = {"first": [], "second": []}
        self.results: dict[str, str] = {}

    @staticmethod
    def _tenant(messages: list[dict[str, Any]]) -> str | None:
        return next((name for name in ("first", "second") if f"Question of the {name} tenant" in str(messages)), None)

    async def create_stream(self, messages, *args, **kwargs):  # type: ignore[override]
        tools = args[2] if len(args) > 2 else kwargs.get("tools")
        tenant = self._tenant(messages)
        if tools and tenant and not self.offered[tenant]:
            async with asyncio.timeout(60):
                if await self.started.wait() == 0:
                    await self.between()
                    self.synced.set()
                await self.synced.wait()
        async for chunk in super().create_stream(messages, *args, **kwargs):
            yield chunk

    def _get_intelligent_response(self, messages, tools):
        tenant = self._tenant(messages)
        if not tools or tenant is None:
            return "Title", None
        self.offered[tenant].append({tool["function"]["name"] for tool in tools})
        if len(self.offered[tenant]) == 1:
            return None, [
                SimpleNamespace(id=f"call_{uuid4().hex}", function=SimpleNamespace(name=_TOOL, arguments="{}"))
            ]
        self.results[tenant] = str([message["content"] for message in messages if message.get("role") == "tool"][-1])
        return "done", None


async def test_concurrent_turns_keep_their_own_tenants_rule(
    tenants: tuple[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a sync in the middle of two tenants' turns lets one run a tool its scope removed by ID."""
    first, second = tenants
    await _sync(first)
    llm = _TwoTenantLLM(lambda: _sync(second))
    harness = ChatHarness(monkeypatch, llm, GuardrailModel())

    async def turn(tenant: str, label: str, removed: str) -> None:
        async with tenant_context(tenant):
            principal = await _scoped_principal(tenant, action="remove", document={}, tool=removed)
            scoped = ChatHarness.__new__(ChatHarness)
            scoped.__dict__ |= {**harness.__dict__, "tenant": tenant, "user_id": principal.user_id}
            scoped.principal = principal
            set_auth_principal(principal)
            await scoped.chat(await _main_agent_id(), f"Question of the {label} tenant")

    await asyncio.gather(
        asyncio.create_task(turn(first, "first", _TOOL)), asyncio.create_task(turn(second, "second", _OTHER_TOOL))
    )

    assert [(_TOOL in names, _OTHER_TOOL in names) for names in llm.offered["first"]] == [(False, True)] * 2
    assert [(_TOOL in names, _OTHER_TOOL in names) for names in llm.offered["second"]] == [(True, False)] * 2
    assert "not available in this execution scope" in llm.results["first"]
    assert "not available" not in llm.results["second"]
