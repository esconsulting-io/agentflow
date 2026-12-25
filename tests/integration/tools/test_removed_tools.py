"""A tool deleted from code leaves stored conversations and tenant rows working.

``convert_text_to_structured_data``, ``get_current_weather``, ``get_weather_forecast``, ``create_artifact_for_review``,
``validate_artifact``, ``get_user_location``, ``create_html_canvas`` and ``create_motion_html_canvas`` were removed
outright.
Conversations that called them must still rebuild into LLM history and render as a timeline, and boot tool sync
must retire each catalog row: archive it as removed from code, delete seed-owned assignments, and keep user-owned
rows inert.
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any
from uuid import uuid4

import pytest
from sqlalchemy import text

from agentflow_core.app.endpoints.conversation_views import _build_timeline_from_parts
from agentflow_core.bootstrap.tenant_tools import tenant_tools
from agentflow_core.catalog.agent_tool_assignment_service import get_active_agent_tool_assignments
from agentflow_core.conversation_management.conversation_service import ConversationService
from agentflow_core.conversations import history_rebuilder
from agentflow_core.database.base import ConversationPartData
from agentflow_core.database.connection import get_database
from agentflow_core.database.migration_models import Agent, ToolModel
from agentflow_core.tools.assignment import SYSTEM_DEFAULT_ASSIGNMENT_SOURCE, USER_ASSIGNMENT_SOURCE
from agentflow_core.tools.registry import tool_registry
from agentflow_core.utils.datetime_utils import utc_now_aware
from tests.fixtures.conversation_history import insert_historical_conversation_parts

pytestmark = [pytest.mark.integration, pytest.mark.database]

REMOVED_TOOLS = (
    "convert_text_to_structured_data",
    "get_current_weather",
    "get_weather_forecast",
    "create_artifact",
    "create_artifact_for_review",
    "validate_artifact",
    "get_user_location",
    "create_html_canvas",
    "create_motion_html_canvas",
)


def _call_events(node: Any, call_id: str) -> Iterator[dict[str, Any]]:
    if isinstance(node, dict):
        if node.get("call_id") == call_id and "call_name" in node:
            yield node
        for value in node.values():
            yield from _call_events(value, call_id)
    elif isinstance(node, list):
        for item in node:
            yield from _call_events(item, call_id)


@pytest.mark.parametrize("removed_tool", REMOVED_TOOLS)
async def test_removed_tool_history_replays_and_sync_retires_tenant_rows(
    processing_tenant: str,
    removed_tool: str,
) -> None:
    assert tool_registry.get_tool(removed_tool) is None
    db = await get_database()
    suffix = uuid4().hex
    seeded_agent_id = f"removed-tool-seeded-{suffix}"
    user_agent_id = f"removed-tool-user-{suffix}"
    user_agent_name = f"RemovedToolUser{suffix}"
    tool_id = uuid4()

    async with db.async_session_factory() as session:
        session.add_all(
            [
                Agent(id=seeded_agent_id, name=f"RemovedToolSeeded{suffix}", is_system_agent=True),
                Agent(id=user_agent_id, name=user_agent_name, is_system_agent=False),
                ToolModel(
                    is_public=True,
                    id=tool_id,
                    name=removed_tool,
                    description="Converts text into a JSON object with the fields you specify.",
                    source="system",
                ),
            ]
        )
        await session.flush()
        for agent_id, source in (
            (seeded_agent_id, SYSTEM_DEFAULT_ASSIGNMENT_SOURCE),
            (user_agent_id, USER_ASSIGNMENT_SOURCE),
        ):
            await session.execute(
                text("""
                    INSERT INTO agent_tools (agent_id, tool_id, config, archived_at, assignment_source)
                    VALUES (:agent_id, :tool_id, '{}'::jsonb, NULL, :source)
                """),
                {"agent_id": agent_id, "tool_id": tool_id, "source": source},
            )
        await session.commit()

    await tenant_tools.sync_system_tools_to_db(db)

    async with db.async_session_factory() as session:
        tool_row = (
            await session.execute(
                text("SELECT archived_at IS NOT NULL AS archived FROM tools WHERE id = :id"),
                {"id": tool_id},
            )
        ).one()
        assignment_rows = (
            await session.execute(
                text(
                    "SELECT agent_id, (archived_at IS NULL) AS is_active, assignment_source FROM "
                    "agent_tools WHERE tool_id = :id"
                ),
                {"id": tool_id},
            )
        ).all()
    assert tool_row.archived is True
    assert [(row.agent_id, row.is_active, row.assignment_source) for row in assignment_rows] == [
        (user_agent_id, True, USER_ASSIGNMENT_SOURCE)
    ]

    snapshot = (await get_active_agent_tool_assignments(db, [user_agent_id]))[user_agent_id]
    assert removed_tool not in snapshot.tool_names
    assert snapshot.tool_count == len(snapshot.tool_names)
    tool_registry.invalidate_tenant_state()
    effective = await tenant_tools.get_effective_tools_for_agent(user_agent_name)
    assert removed_tool not in {tool.name for tool in effective}

    started_at = utc_now_aware()
    stored_input = {
        "input_text": "Forecast: rainy, 75F, wind 12 mph.",
        "description_of_fields_and_attributes": "conditions (string), temperature_f (integer), wind_mph (integer)",
    }
    stored_output = {"conditions": "rainy", "temperature_f": 75, "wind_mph": 12}
    conversation = await ConversationService.create_conversation(title="removed tool replay")
    call_id = f"call_{suffix}"
    parts = [
        ConversationPartData(
            id=f"{suffix}-user",
            conversation_id=conversation.id,
            part_type="user",
            seq=1,
            content="Structure this forecast as JSON.",
            started_at=started_at,
        ),
        ConversationPartData(
            id=f"{suffix}-request",
            conversation_id=conversation.id,
            part_type="tool_request",
            seq=2,
            call_id=call_id,
            parent_call_id="root_1",
            root_call_id="root_1",
            tool_name=removed_tool,
            input_data=stored_input,
            status="running",
            started_at=started_at,
        ),
        ConversationPartData(
            id=f"{suffix}-response",
            conversation_id=conversation.id,
            part_type="tool_response",
            seq=3,
            call_id=call_id,
            parent_call_id="root_1",
            root_call_id="root_1",
            tool_name=removed_tool,
            output_data=stored_output,
            status="completed",
            started_at=started_at,
            completed_at=started_at,
        ),
        ConversationPartData(
            id=f"{suffix}-agent",
            conversation_id=conversation.id,
            part_type="agent_text",
            seq=4,
            call_id="root_1",
            content="Here is the forecast as JSON.",
            started_at=started_at,
        ),
    ]
    await insert_historical_conversation_parts(*parts)

    history = await history_rebuilder.rebuild(conversation.id)

    replayed_calls = [
        call for message in history for call in message.get("tool_calls") or [] if call.get("id") == call_id
    ]
    assert [call["function"]["name"] for call in replayed_calls] == [removed_tool]
    tool_messages = [message for message in history if message.get("tool_call_id") == call_id]
    assert len(tool_messages) == 1
    assert '"temperature_f": 75' in tool_messages[0]["content"]

    timeline = _build_timeline_from_parts(
        parts=await ConversationService.get_conversation_parts(conversation.id, limit=None),
        metrics=[],
    )
    events = list(_call_events(timeline, call_id))
    assert {event["call_name"] for event in events} == {removed_tool}
    assert {event["type"] for event in events} >= {"start", "end"}
