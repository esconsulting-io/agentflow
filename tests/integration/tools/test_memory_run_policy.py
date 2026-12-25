"""A run's memory switch and memory policy decide what memory the agent sees.

A scoped runtime session or an evaluation turns memory off on the run's own settings copy only
(``RuntimeContext.memory_enabled``); the user's stored setting stays on. Evaluation turns run as the human who
launched them, in a conversation the whole tenant can read, so a run with memory off must not offer the memory tools
or the shorthand guidance that tells the model to use them. Every run resolves one ``MemoryPolicy`` through
``effective_memory_policy``, so a delegated agent is bounded by the same scoped maximum as a direct one.
"""

from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any
import uuid

import pytest
from starlette.requests import Request

from agentflow_core.agents.agent_factory import AgentFactory
from agentflow_core.agents.tool_runners import _apply_delegated_agent_memory
from agentflow_core.app.endpoints.prompt_blocks import PromptBlockPreviewRequest, preview_prompt_block
from agentflow_core.app.endpoints.prompts import preview_agent_prompt
from agentflow_core.app.endpoints.shared import SystemPromptPreviewRequest
from agentflow_core.artifacts import specs as artifact_specs
from agentflow_core.artifacts.action_specs import ArtifactToolActionConfig
from agentflow_core.artifacts.tool_action_execution import ArtifactToolUnavailableError
from agentflow_core.bootstrap.database_registry import DatabaseBackedRegistry
from agentflow_core.context.tool_context import clear_context, memory_policy_scope, set_auth_principal, set_tools
from agentflow_core.database.artifact_read_store import ArtifactReadStore
from agentflow_core.database.connection import get_database, tenant_context
from agentflow_core.database.migration_models import ArtifactInstance, ArtifactModel, Conversation
from agentflow_core.execution.request_preparation import _isolate_evaluation_settings, build_request_context
from agentflow_core.execution.runtime_context import AgentInvocationMode, RuntimeContext
from agentflow_core.memory_policy import MEMORY_TOOL_NAMES, MemoryPolicy
from agentflow_core.models.settings_patch import SettingsPatch
from agentflow_core.prompts.block_registry import prompt_block_registry
import agentflow_core.prompts.blocks  # noqa: F401 - discovers prompts/dynamic, including memory_guidance and user_memory
from agentflow_core.settings.settings_service import SettingsService
from agentflow_core.tools.artifact_actions import execute_artifact_tool
from tests.fixtures.principals import authenticated_principal_fixture, set_full_context_fixture
from tests.integration.tools.memory_wiki_harness import Tenant

pytestmark = [pytest.mark.integration, pytest.mark.database, pytest.mark.asyncio(loop_scope="module")]


async def _active_contents(tenant: Tenant) -> list[str]:
    rows = await tenant.sql("SELECT content FROM memories ORDER BY created_at")
    return [row["content"] for row in rows]


async def _run_context(tenant: Tenant, *, is_evaluation: bool) -> RuntimeContext:
    """The run context the chat endpoint builds for a turn launched by the tenant user."""
    async with tenant_context(tenant.name):
        stored_settings = await SettingsService().get_settings(tenant.user_id)
    assert stored_settings["capabilities"]["memoryEnabled"] is True
    run_settings = _isolate_evaluation_settings(
        SimpleNamespace(session_context=None), stored_settings, is_evaluation=is_evaluation
    )
    launcher = authenticated_principal_fixture(user_id=tenant.user_id, tenant_name=tenant.name)
    return build_request_context(current_user=launcher, user_settings=run_settings, user_timezone=None)


async def _main_agent_tool_names(tenant: Tenant, run_context: RuntimeContext | None) -> set[str]:
    [row] = await tenant.sql("SELECT id::text AS id FROM agents WHERE name = 'MainAgent'")
    async with tenant_context(tenant.name):
        set_full_context_fixture(bearer_token=None, tenant_id=tenant.name, user_id=tenant.user_id)
        try:
            agent = await AgentFactory.create_from_db(row["id"])
            return agent.resolve_selected_tool_names(None, request_context=run_context)
        finally:
            clear_context()


async def test_evaluation_run_is_not_offered_the_memory_tools(tenant: Tenant) -> None:
    """Fails when a run whose memory is off (an evaluation, with the launcher's stored setting on) is offered
    save_memory, recall_memory or forget_memory, or when a run with memory on loses them."""
    memory_on = await _main_agent_tool_names(tenant, await _run_context(tenant, is_evaluation=False))
    memory_off = await _main_agent_tool_names(tenant, await _run_context(tenant, is_evaluation=True))

    assert memory_on >= MEMORY_TOOL_NAMES
    assert memory_off == memory_on - MEMORY_TOOL_NAMES - {"search_past_conversations"}


async def test_tool_catalog_read_without_a_request_context_omits_the_memory_tools(tenant: Tenant) -> None:
    """Fails when resolving an agent's tools with no request context, which has no resolved memory consent, offers
    save_memory, recall_memory or forget_memory, as a run with no request context does not."""
    memory_on = await _main_agent_tool_names(tenant, RuntimeContext(memory_enabled=True))
    no_context = await _main_agent_tool_names(tenant, None)

    assert memory_on >= MEMORY_TOOL_NAMES
    assert no_context == memory_on - MEMORY_TOOL_NAMES


async def _render(tenant: Tenant, names: list[str], *, memory_enabled: bool) -> dict[str, str]:
    async with tenant_context(tenant.name):
        set_full_context_fixture(bearer_token=None, tenant_id=tenant.name, user_id=tenant.user_id)
        try:
            set_tools(frozenset({"save_memory"}))
            with memory_policy_scope(MemoryPolicy(), memory_enabled=memory_enabled):
                return await prompt_block_registry.build_blocks("MainAgent", names=names, raise_on_error=True)
        finally:
            clear_context()


async def test_memory_guidance_renders_only_when_memory_is_on(tenant: Tenant) -> None:
    """Fails when the shorthand guidance, which tells the model to call save_memory, renders for a run whose memory
    is off while save_memory is still bound (a catalog bound before the run filtered it)."""
    assert "save_memory" in (await _render(tenant, ["memory_guidance"], memory_enabled=True))["memory_guidance"]
    assert "memory_guidance" not in await _render(tenant, ["memory_guidance"], memory_enabled=False)


async def test_user_memory_block_fails_without_a_resolved_policy(tenant: Tenant) -> None:
    """Fails when the core-memory block injects the user's memories without the run's resolved policy."""
    await tenant.seed_memory("Private codename is BLUEHERON.", kind="core")

    async with tenant_context(tenant.name):
        set_full_context_fixture(bearer_token=None, tenant_id=tenant.name, user_id=tenant.user_id)
        try:
            with pytest.raises(Exception, match="user_memory requires the run's resolved memory policy"):
                await prompt_block_registry.build_blocks("MainAgent", names=["user_memory"], raise_on_error=True)
        finally:
            clear_context()

    rendered = await _render(tenant, ["user_memory"], memory_enabled=True)
    assert "BLUEHERON" in rendered["user_memory"]


@pytest.fixture
def preview_registry(monkeypatch):
    """Install the ordinary startup registry for direct HTTP-handler calls."""
    from agentflow_core.agent_catalog import shared_registry

    monkeypatch.setattr(shared_registry.agent_registry_slot, "value", DatabaseBackedRegistry())


async def _preview_user_memory(tenant: Tenant) -> str:
    admin = authenticated_principal_fixture(
        user_id=tenant.user_id, tenant_name=tenant.name, token_scopes=["agentflow:admin"]
    )
    async with tenant_context(tenant.name):
        try:
            preview = await preview_prompt_block(
                "user_memory", PromptBlockPreviewRequest(agent_name="MainAgent"), current_user=admin, credentials=None
            )
        finally:
            clear_context()
    assert preview.status in {"ok", "empty"}, preview
    return preview.wrapped


@pytest.mark.usefixtures("preview_registry")
async def test_prompt_block_preview_renders_user_memory_under_the_users_memory_switch(tenant: Tenant) -> None:
    """Fails when the admin block preview cannot render user_memory (no run policy bound) or renders the previewing
    user's core memories after that user turned memory off."""
    await tenant.seed_memory("Private codename is BLUEHERON.", kind="core")

    assert "BLUEHERON" in await _preview_user_memory(tenant)

    async with tenant_context(tenant.name):
        await SettingsService().update_settings(
            tenant.user_id, SettingsPatch.model_validate({"capabilities": {"memoryEnabled": False}})
        )
    assert "BLUEHERON" not in await _preview_user_memory(tenant)


async def _delegated_recall(tenant: Tenant, principal: Any, *, user_id: str | None) -> RuntimeContext:
    child_context = RuntimeContext(agent_invocation_mode=AgentInvocationMode.DELEGATED, memory_enabled=True)
    sub_agent = SimpleNamespace(
        name="RecallingChild",
        _db_agent_id=None,
        config=SimpleNamespace(memory_policy=MemoryPolicy(archival_auto_recall=True, min_score=0.0)),
    )
    async with tenant_context(tenant.name):
        set_full_context_fixture(bearer_token=None, tenant_id=tenant.name, user_id=tenant.user_id)
        set_auth_principal(principal)
        try:
            await _apply_delegated_agent_memory(
                child_context,
                sub_agent=sub_agent,
                query="Northwind renewal",
                user_id=user_id,
                conversation_id=None,
            )
        finally:
            clear_context()
    return child_context


async def test_delegated_agent_is_bounded_by_the_scoped_memory_policy(tenant: Tenant) -> None:
    """Fails when a delegated agent whose own policy turns archival auto-recall on recalls memories although the
    scoped runtime session turned archival auto-recall off, as it may not for a direct run."""
    await tenant.seed_memory("Northwind renewal closes in March.", kind="archival")
    unscoped = authenticated_principal_fixture(user_id=tenant.user_id, tenant_name=tenant.name)
    scoped = authenticated_principal_fixture(
        user_id=tenant.user_id,
        tenant_name=tenant.name,
        runtime_provider="external",
        runtime_scope_path=({"provider": "external", "scopeType": "hq", "scopeId": "hq-1"},),
        runtime_effective_config={"memoryPolicy": {"archival_auto_recall": False}},
    )

    recalled = await _delegated_recall(tenant, unscoped, user_id=tenant.user_id)
    assert [item["content"] for item in recalled.archival_recall_items] == ["Northwind renewal closes in March."]

    tenant.provider.requests.clear()
    bounded = await _delegated_recall(tenant, scoped, user_id=tenant.user_id)
    assert bounded.memory_policy is not None
    assert bounded.memory_policy.archival_auto_recall is False
    assert bounded.archival_recall_items == []
    assert tenant.provider.requests == []


async def test_delegated_recall_returns_only_the_acting_users_memories(tenant: Tenant) -> None:
    """Fails when a delegated run recalls another user's memory, or when a delegated run with no acting user recalls
    anything at all. ``memories.owner_user_id`` is NOT NULL, so no row is unowned; a run without a user must refuse
    the recall rather than look rows up by a NULL owner."""
    await tenant.seed_memory("Northwind renewal closes in March.", kind="archival")
    await tenant.seed_memory("Northwind renewal: the other user's private note.", owner=tenant.other_user_id)
    principal = authenticated_principal_fixture(user_id=tenant.user_id, tenant_name=tenant.name)

    as_user = await _delegated_recall(tenant, principal, user_id=tenant.user_id)
    assert [item["content"] for item in as_user.archival_recall_items] == ["Northwind renewal closes in March."]

    as_other = await _delegated_recall(tenant, principal, user_id=tenant.other_user_id)
    assert [item["content"] for item in as_other.archival_recall_items] == [
        "Northwind renewal: the other user's private note."
    ]

    tenant.provider.requests.clear()
    without_user = await _delegated_recall(tenant, principal, user_id=None)
    assert without_user.archival_recall_items == []
    # Recall stopped before embedding the query, so it never reached the store.
    assert tenant.provider.requests == []


async def test_artifact_tool_action_cannot_use_memory_tools_when_the_users_memory_is_off(
    tenant: Tenant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when an artifact tool action, which builds its own run context outside chat, can read, add to or delete
    the memories of a user who turned memory off."""
    memory_id = await tenant.seed_memory("Private codename is BLUEHERON.", kind="core")
    suffix = uuid.uuid4().hex[:12]
    type_name, artifact_id = f"memory_action_{suffix}", f"art_{suffix}"
    monkeypatch.setitem(
        artifact_specs._TOOL_ACTIONS,
        (type_name, "execute"),
        ArtifactToolActionConfig(
            artifact_type=type_name,
            action_name="execute",
            tool_names=("save_memory", "recall_memory", "forget_memory"),
            completed_state="completed",
            in_progress_state="executing",
        ),
    )

    async with tenant_context(tenant.name):
        await SettingsService().update_settings(
            tenant.user_id, SettingsPatch.model_validate({"capabilities": {"memoryEnabled": False}})
        )
        db = await get_database()
        async with db.async_session_factory() as session:
            session.add(ArtifactModel(id=uuid.uuid4(), name=type_name, description="Memory action", label="Memory"))
            session.add(Conversation(id=f"conv_{suffix}", origin_type="user_chat", title="Memory action"))
            await session.flush()
            session.add(
                ArtifactInstance(
                    id=artifact_id,
                    conversation_id=f"conv_{suffix}",
                    artifact_type=type_name,
                    content={"value": 1},
                    state={"executing": True, "executing_at": datetime.now(timezone.utc).isoformat()},
                )
            )
            await session.commit()

        set_full_context_fixture(bearer_token=None, tenant_id=tenant.name, user_id=tenant.user_id)
        try:
            for tool_name, arguments in (
                ("save_memory", {"content": "Artifact-generated fact."}),
                ("recall_memory", {"query": "codename"}),
                ("forget_memory", {"memory_id": memory_id}),
            ):
                artifact = await ArtifactReadStore(db).get_artifact(artifact_id)
                assert artifact is not None
                with pytest.raises(ArtifactToolUnavailableError, match="unavailable while memory is off"):
                    await execute_artifact_tool(
                        artifact=artifact,
                        action_name="execute",
                        tool_name=tool_name,
                        arguments=arguments,
                        tenant_id=tenant.name,
                        user_id=tenant.user_id,
                    )
        finally:
            clear_context()

    assert await _active_contents(tenant) == ["Private codename is BLUEHERON."]
    assert tenant.provider.requests == []


async def _preview_main_agent_prompt(tenant: Tenant, **principal_fields: Any) -> str:
    [row] = await tenant.sql("SELECT id::text AS id FROM agents WHERE name = 'MainAgent'")
    admin = authenticated_principal_fixture(
        user_id=tenant.user_id, tenant_name=tenant.name, token_scopes=["agentflow:admin"], **principal_fields
    )
    async with tenant_context(tenant.name):
        try:
            preview = await preview_agent_prompt(
                row["id"],
                SystemPromptPreviewRequest(message=None),
                http_request=Request({"type": "http", "method": "POST", "path": "/", "headers": []}),
                current_user=admin,
                credentials=None,
            )
        finally:
            clear_context()
    return preview.model_dump_json()


@pytest.mark.usefixtures("preview_registry")
async def test_agent_prompt_preview_uses_the_scoped_session_memory_switch(tenant: Tenant) -> None:
    """Fails when the agent prompt preview reads the user's stored memory switch (on) instead of the switch with the
    principal's scoped runtime settings merged over it (off), and so renders the user's core memories that a chat
    turn in the same scoped session does not see."""
    await tenant.seed_memory("Private codename is BLUEHERON.", kind="core")

    assert "BLUEHERON" in await _preview_main_agent_prompt(tenant)
    assert "BLUEHERON" not in await _preview_main_agent_prompt(
        tenant,
        runtime_provider="external",
        runtime_scope_path=({"provider": "external", "scopeType": "hq", "scopeId": "hq-1"},),
        runtime_effective_config={"settings": {"capabilities": {"memoryEnabled": False}}},
    )
