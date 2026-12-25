"""A follow-up turn runs with the memory switch its user set.

The real artifact-action and background-completion follow-ups over real PostgreSQL and Redis; only the provider SDK
is substituted. The observable boundary is the provider request: a turn with memory off is not offered the memory
tools.
"""

from __future__ import annotations

import uuid

import pytest
import sqlalchemy as sa

from agentflow_core.agents import background_delivery
from agentflow_core.agents.artifact_follow_up import trigger_artifact_action_follow_up
from agentflow_core.batch import background_follow_up_jobs, job_store
from agentflow_core.bootstrap.tenant_tools import tenant_tools
from agentflow_core.catalog_authoring.agent_catalog_store import AgentCatalogStore
from agentflow_core.database.base import EXPERIMENT_ORIGIN_TYPE
from agentflow_core.database.connection import get_database
from agentflow_core.database.outbox_contract import HANDLER_TRIGGER_BACKGROUND_FOLLOW_UP
from agentflow_core.models.settings_patch import SettingsPatch
from agentflow_core.outbox_service import enqueue_outbox
from agentflow_core.settings.settings_service import SettingsService
from tests.integration.test_background_completion_follow_up_recovery import (
    poll_then_crash,
    recover_dead_claim,
    run_queued_jobs,
)

pytestmark = [pytest.mark.integration, pytest.mark.database]


async def _assign_recall_memory(agent_id: str) -> None:
    db = await get_database()
    await tenant_tools.sync_system_tools_to_db(db)
    async with db.async_session_factory() as session:
        tool_id = await session.scalar(sa.text("SELECT id FROM tools WHERE name='recall_memory'"))
    if tool_id is None:
        raise RuntimeError("The recall_memory tool must be in the tenant catalog")
    assert await AgentCatalogStore(db).assign_tool_to_agent(agent_id, str(tool_id))


async def _mark_evaluation_conversation(conversation_id: str) -> None:
    db = await get_database()
    async with db.async_session_factory() as session:
        await session.execute(
            sa.text("UPDATE conversations SET origin_type=:origin WHERE id=:id"),
            {"origin": EXPERIMENT_ORIGIN_TYPE, "id": conversation_id},
        )
        await session.commit()


async def _run_artifact_follow_up(conversation_id: str) -> None:
    token = uuid.uuid4().hex
    result = await trigger_artifact_action_follow_up(
        conversation_id=conversation_id,
        artifact_id=f"artifact_{token}",
        artifact_type="choice_card",
        label="Pick a plan",
        action_name="select",
        event_id=f"event_{token}",
        artifact_action_part_id=f"artifact_action_part_{token}",
        summary={"selected": "annual"},
        seed_part_id=f"artifact_follow_up_seed_{token}",
    )
    assert (result.skipped, result.error) == (False, None)


@pytest.mark.parametrize(
    ("stored_memory_enabled", "evaluation_conversation", "memory_tool_offered"),
    [(False, False, False), (True, False, True), (True, True, False)],
    ids=["user-memory-off", "user-memory-on", "evaluation-conversation"],
)
async def test_follow_up_turn_offers_memory_tools_only_when_memory_is_on_for_the_conversation(
    funded_agent_runtime, stored_memory_enabled, evaluation_conversation, memory_tool_offered
):
    """Fails when a follow-up turn treats memory as on although the user's switch is off or the conversation is an
    evaluation, or drops memory although the user's switch is on."""
    state = funded_agent_runtime
    await _assign_recall_memory(state.agent_id)
    await SettingsService().update_settings(
        state.owner, SettingsPatch.model_validate({"capabilities": {"memoryEnabled": stored_memory_enabled}})
    )
    if evaluation_conversation:
        await _mark_evaluation_conversation(state.cid)

    await _run_artifact_follow_up(state.cid)

    assert len(state.provider_calls) == 1
    offered = {tool.get("name") for tool in state.provider_calls[0].get("tools", [])}
    assert ("recall_memory" in offered) is memory_tool_offered


async def _run_background_completion_follow_up(state) -> None:
    """Queue the finished child's completion and let the batch worker run the root follow-up turn."""
    await enqueue_outbox(HANDLER_TRIGGER_BACKGROUND_FOLLOW_UP, state.payload, apply_inline=False)
    assert await poll_then_crash(state) == 1
    job_id = background_follow_up_jobs.background_follow_up_job_id(state.source_id)
    await recover_dead_claim(state, job_id)
    await run_queued_jobs(state)
    assert (await job_store.get_status(job_id))["status"] == "completed"


@pytest.mark.parametrize(
    ("stored_memory_enabled", "evaluation_conversation", "memory_tool_offered"),
    [(False, False, False), (True, False, True), (True, True, False)],
    ids=["user-turned-memory-off-during-the-child-run", "user-memory-on", "evaluation-conversation"],
)
async def test_background_completion_follow_up_uses_the_users_current_memory_switch(
    completion_intent, stored_memory_enabled, evaluation_conversation, memory_tool_offered, monkeypatch
):
    """Fails when the root follow-up for a finished background child keeps the memory switch from the child run's
    snapshot (memory on) after the user turned memory off, treats an evaluation conversation's memory as on, or drops
    memory although the user's switch is on."""
    state = completion_intent
    resolve_goal = background_delivery.load_goal_follow_up_context

    async def resolve_goal_as_actor(**kwargs):
        # A shared conversation's goal creator may differ from this completion's actor. Consent follows the actor.
        assert kwargs["run_user_id"] == state.owner
        return await resolve_goal(**kwargs)

    monkeypatch.setattr(background_delivery, "load_goal_follow_up_context", resolve_goal_as_actor)
    child_config = (await job_store.get_status(state.source_id))["metadata"]["config"]
    assert child_config["request_context"]["memory_enabled"] is True
    await _assign_recall_memory(state.agent_id)
    await SettingsService().update_settings(
        state.owner, SettingsPatch.model_validate({"capabilities": {"memoryEnabled": stored_memory_enabled}})
    )
    if evaluation_conversation:
        await _mark_evaluation_conversation(state.cid)

    await _run_background_completion_follow_up(state)

    assert len(state.provider_calls) == 1
    offered = {tool.get("name") for tool in state.provider_calls[0].get("tools", [])}
    assert ("recall_memory" in offered) is memory_tool_offered
