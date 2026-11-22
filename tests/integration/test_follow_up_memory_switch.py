"""A follow-up turn runs with the memory switch its user set.

The real artifact-action follow-up over real PostgreSQL and Redis; only the provider SDK is substituted. The
observable boundary is the provider request: a turn with memory off is not offered the memory tools.
"""

from __future__ import annotations

import uuid

import pytest
import sqlalchemy as sa

from framework.artifacts.follow_up import trigger_artifact_action_follow_up
from framework.database.base import EXPERIMENT_ORIGIN_TYPE
from framework.database.connection import get_database
from framework.registry import tool_registry
from framework.services.settings_service import SettingsPatch, SettingsService

pytestmark = [pytest.mark.integration, pytest.mark.database]


async def _assign_recall_memory(agent_id: str) -> None:
    db = await get_database()
    await tool_registry.sync_system_tools_to_db(db)
    async with db.async_session_factory() as session:
        tool_id = await session.scalar(sa.text("SELECT id FROM tools WHERE name='recall_memory'"))
    if tool_id is None:
        raise RuntimeError("The recall_memory tool must be in the tenant catalog")
    assert await db.assign_tool_to_agent(agent_id, str(tool_id))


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
