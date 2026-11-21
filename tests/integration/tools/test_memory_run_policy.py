"""Memory tools obey the run's memory switch, not the stored user setting.

A scoped runtime session or an evaluation turns memory off on the run's own settings copy only
(``RuntimeContext.memory_enabled``); the user's stored setting stays on. Evaluation turns run as the human who
launched them, in a conversation the whole tenant can read, so a memory tool that ignored the run's switch would
copy, change or delete the launcher's private memories.
"""

from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any
import uuid

import pytest

from app.endpoints.execution import _isolate_evaluation_settings
from framework.artifacts import specs as artifact_specs
from framework.artifacts.action_specs import ArtifactToolActionConfig
from framework.artifacts.tool_action_execution import ArtifactToolExecutionError, execute_artifact_tool
from framework.context.tool_context import clear_context
from framework.database.connection import get_database, tenant_context
from framework.database.migration_models import ArtifactInstance, ArtifactModel, Conversation
from framework.execution.request_preparation import _build_request_context
from framework.execution.runtime_context import RuntimeContext
from framework.models.executable import Event
from framework.services.settings_service import SettingsPatch, SettingsService
from framework.tools.runtime_context import build_tool_runtime_context
from tests.fixtures.principals import authenticated_principal_fixture, set_full_context_fixture
from tests.integration.tools.memory_wiki_harness import Tenant, error_summary, tool_error
from tests.utils.real_data_factory import RealTestDataFactory
from tools.memory.memory_tools import forget_memory, recall_memory, save_memory

pytestmark = [pytest.mark.integration, pytest.mark.database, pytest.mark.asyncio(loop_scope="module")]

MEMORY_OFF = ("MEMORY_DISABLED", "Memory is turned off for this conversation.", False)


async def _active_contents(tenant: Tenant) -> list[str]:
    rows = await tenant.sql("SELECT content FROM memories WHERE deleted_at IS NULL ORDER BY created_at")
    return [row["content"] for row in rows]


async def _evaluation_run_context(tenant: Tenant) -> RuntimeContext:
    """The run context the chat endpoint builds for an evaluation turn launched by the tenant user."""
    async with tenant_context(tenant.name):
        stored_settings = await SettingsService().get_settings(tenant.user_id)
    assert stored_settings["capabilities"]["memoryEnabled"] is True
    run_settings = _isolate_evaluation_settings(
        SimpleNamespace(session_context=None), stored_settings, is_evaluation=True
    )
    launcher = authenticated_principal_fixture(user_id=tenant.user_id, tenant_name=tenant.name)
    return _build_request_context(current_user=launcher, user_settings=run_settings, user_timezone=None)


async def _run(tenant: Tenant, run_context: RuntimeContext, tool: Any, arguments: dict[str, Any]) -> list[Event]:
    async with tenant_context(tenant.name):
        set_full_context_fixture(bearer_token=None, tenant_id=tenant.name, user_id=tenant.user_id)
        try:
            runtime = build_tool_runtime_context(
                call_id=RealTestDataFactory.create_unique_id("memory-run-policy"),
                tenant_id=tenant.name,
                user_id=tenant.user_id,
                conversation_id="conv-memory-run-policy",
                request_context=run_context,
            )
            return [event async for event in tool.get().run(arguments, runtime=runtime)]
        finally:
            clear_context()


async def test_save_memory_refuses_when_the_run_turned_memory_off(tenant: Tenant) -> None:
    """Fails when save_memory writes a row in a run whose memory is off while the stored setting is on."""
    error = tool_error(await tenant.run(save_memory, {"content": "User prefers tea."}, memory_enabled=False))

    assert error_summary(error) == MEMORY_OFF
    assert await _active_contents(tenant) == []


async def test_recall_memory_refuses_when_the_run_turned_memory_off(tenant: Tenant) -> None:
    """Fails when recall_memory returns stored memories in a run whose memory is off."""
    await tenant.seed_memory("Private codename is BLUEHERON.", kind="core")

    error = tool_error(await tenant.run(recall_memory, {"query": ""}, memory_enabled=False))

    assert error_summary(error) == MEMORY_OFF
    assert "BLUEHERON" not in repr(error)


async def test_forget_memory_refuses_when_the_run_turned_memory_off(tenant: Tenant) -> None:
    """Fails when forget_memory deletes a row in a run whose memory is off."""
    memory_id = await tenant.seed_memory("Private codename is BLUEHERON.", kind="core")

    error = tool_error(await tenant.run(forget_memory, {"memory_id": memory_id}, memory_enabled=False))

    assert error_summary(error) == MEMORY_OFF
    assert await _active_contents(tenant) == ["Private codename is BLUEHERON."]


async def test_evaluation_run_cannot_save_recall_or_forget_the_launchers_memories(tenant: Tenant) -> None:
    """Fails when an evaluation turn, which acts as the launching user with memory on in storage, can read, add to or
    delete that user's memories through the memory tools."""
    memory_id = await tenant.seed_memory("Private codename is BLUEHERON.", kind="core")
    run_context = await _evaluation_run_context(tenant)

    for tool, arguments in (
        (save_memory, {"content": "Eval-generated fact."}),
        (recall_memory, {"query": "codename"}),
        (forget_memory, {"memory_id": memory_id}),
    ):
        error = tool_error(await _run(tenant, run_context, tool, arguments))
        assert error_summary(error) == MEMORY_OFF, tool.get().name
        assert "BLUEHERON" not in repr(error)

    assert await _active_contents(tenant) == ["Private codename is BLUEHERON."]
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
                artifact = await db.get_artifact(artifact_id)
                assert artifact is not None
                with pytest.raises(ArtifactToolExecutionError) as refused:
                    await execute_artifact_tool(
                        artifact=artifact,
                        action_name="execute",
                        tool_name=tool_name,
                        arguments=arguments,
                        tenant_id=tenant.name,
                        user_id=tenant.user_id,
                    )
                assert (refused.value.error_type, str(refused.value)) == (
                    "MEMORY_DISABLED",
                    "Memory is turned off for this conversation.",
                ), tool_name
        finally:
            clear_context()

    assert await _active_contents(tenant) == ["Private codename is BLUEHERON."]
    assert tenant.provider.requests == []
