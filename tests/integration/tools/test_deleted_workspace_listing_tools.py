"""Deleting ``list_directory`` and ``list_knowledge_bases`` leaves stored conversations and tenant rows working.

Both tools were removed outright, with no retired stub. Conversations that called them must still rebuild into LLM
history and render as a timeline, and boot tool sync must retire their catalog rows: deactivate them as removed from
code, delete seed-owned assignments, and keep user-owned rows inert.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Iterator
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from sqlalchemy import text

from app.endpoints.conversations import _build_timeline_from_parts
from framework.agents import history_rebuilder
from framework.database.base import ConversationPartData
from framework.database.connection import get_database
from framework.database.migration_models import Agent, ToolModel
from framework.registry import tool_registry
from framework.services.agent_tool_assignment_service import get_active_agent_tool_assignments
from framework.services.conversation_service import ConversationService
from framework.tools.assignment import SYSTEM_DEFAULT_ASSIGNMENT_SOURCE, USER_ASSIGNMENT_SOURCE
from framework.utils.datetime_utils import utc_now_naive
from framework.utils.shared_cache import SharedCache
from tests.fixtures.conversation_history import insert_historical_conversation_parts

pytestmark = [pytest.mark.integration, pytest.mark.database]

# Calls and results exactly as the pre-split runtime persisted them.
DELETED_TOOLS: dict[str, tuple[dict[str, Any], dict[str, Any], str]] = {
    "list_directory": (
        {"directory": "."},
        {"result": "No files found matching ./*", "type": "string"},
        "No files found matching ./*",
    ),
    "list_knowledge_bases": (
        {},
        {"knowledge_bases": [{"id": "kb-sales-001", "name": "Sales Playbooks"}], "total_count": 1},
        '"total_count": 1',
    ),
}


@pytest.fixture
def _isolated_history_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        history_rebuilder,
        "_history_cache",
        SharedCache(cache_name="deleted_listing_tools_replay_test", ttl_sec=60),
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


@pytest_asyncio.fixture
async def _seeded_rows_cleanup(processing_tenant: str) -> AsyncIterator[None]:
    """The processing tenant is shared for the session: an unregistered active system agent left behind would
    make every later ``_sync_prompt_defaults`` on it fail."""
    yield
    db = await get_database()
    async with db.async_session_factory() as session, session.begin():
        await session.execute(text("DELETE FROM agents WHERE name LIKE 'DeletedTool%'"))
        await session.execute(text("DELETE FROM tools WHERE name = ANY(:names)"), {"names": list(DELETED_TOOLS)})


async def test_deleted_listing_tools_replay_and_sync_retires_tenant_rows(
    processing_tenant: str,
    _isolated_history_cache: None,
    _seeded_rows_cleanup: None,
) -> None:
    assert [tool_registry.get_tool(name) for name in DELETED_TOOLS] == [None, None]
    db = await get_database()
    suffix = uuid4().hex
    seeded_agent_id = f"deleted-tool-seeded-{suffix}"
    user_agent_id = f"deleted-tool-user-{suffix}"
    user_agent_name = f"DeletedToolUser{suffix}"
    tool_ids: dict[str, UUID] = {name: uuid4() for name in DELETED_TOOLS}

    async with db.async_session_factory() as session:
        session.add_all(
            [
                Agent(id=seeded_agent_id, name=f"DeletedToolSeeded{suffix}", is_system_agent=True),
                Agent(id=user_agent_id, name=user_agent_name, is_system_agent=False),
                *(
                    ToolModel(id=tool_id, name=name, description=f"{name} catalog row", source="system", is_active=True)
                    for name, tool_id in tool_ids.items()
                ),
            ]
        )
        await session.flush()
        for tool_id in tool_ids.values():
            for agent_id, source in (
                (seeded_agent_id, SYSTEM_DEFAULT_ASSIGNMENT_SOURCE),
                (user_agent_id, USER_ASSIGNMENT_SOURCE),
            ):
                await session.execute(
                    text("""
                        INSERT INTO agent_tools (agent_id, tool_id, config, is_active, assignment_source)
                        VALUES (:agent_id, :tool_id, '{}'::jsonb, true, :source)
                    """),
                    {"agent_id": agent_id, "tool_id": tool_id, "source": source},
                )
        await session.commit()

    await tool_registry.sync_system_tools_to_db(db)

    async with db.async_session_factory() as session:
        tool_rows = (
            await session.execute(
                text("""
                    SELECT name, is_active, configuration->>'disabled_reason' AS reason
                    FROM tools WHERE id = ANY(:ids) ORDER BY name
                """),
                {"ids": list(tool_ids.values())},
            )
        ).all()
        assignment_rows = (
            await session.execute(
                text("""
                    SELECT tools.name, agent_tools.agent_id, agent_tools.is_active, agent_tools.assignment_source
                    FROM agent_tools JOIN tools ON tools.id = agent_tools.tool_id
                    WHERE agent_tools.tool_id = ANY(:ids) ORDER BY tools.name
                """),
                {"ids": list(tool_ids.values())},
            )
        ).all()
    assert [(row.name, row.is_active, row.reason) for row in tool_rows] == [
        ("list_directory", False, "removed_from_code"),
        ("list_knowledge_bases", False, "removed_from_code"),
    ]
    assert [(row.name, row.agent_id, row.is_active, row.assignment_source) for row in assignment_rows] == [
        ("list_directory", user_agent_id, True, USER_ASSIGNMENT_SOURCE),
        ("list_knowledge_bases", user_agent_id, True, USER_ASSIGNMENT_SOURCE),
    ]

    snapshot = (await get_active_agent_tool_assignments(db, [user_agent_id]))[user_agent_id]
    assert not set(DELETED_TOOLS) & set(snapshot.tool_names)
    assert snapshot.tool_count == len(snapshot.tool_names)
    tool_registry.invalidate_tenant_state()
    effective = await tool_registry.get_effective_tools_for_agent(user_agent_name)
    assert not set(DELETED_TOOLS) & {tool.name for tool in effective}

    started_at = utc_now_naive()
    conversation = await ConversationService.create_conversation(title="deleted listing tools replay")
    call_ids = {name: f"call_{name}_{suffix}" for name in DELETED_TOOLS}
    parts = [
        ConversationPartData(
            id=f"{suffix}-user",
            conversation_id=conversation.id,
            part_type="user",
            seq=1,
            content="What files and knowledge bases do I have?",
            started_at=started_at,
        )
    ]
    for name, (stored_input, stored_output, _replayed) in DELETED_TOOLS.items():
        for part_type in ("tool_request", "tool_response"):
            is_request = part_type == "tool_request"
            parts.append(
                ConversationPartData(
                    id=f"{suffix}-{name}-{part_type}",
                    conversation_id=conversation.id,
                    part_type=part_type,
                    seq=len(parts) + 1,
                    call_id=call_ids[name],
                    parent_call_id="root_1",
                    root_call_id="root_1",
                    tool_name=name,
                    input_data=stored_input if is_request else None,
                    output_data=None if is_request else stored_output,
                    status="running" if is_request else "completed",
                    started_at=started_at,
                    completed_at=None if is_request else started_at,
                )
            )
    parts.append(
        ConversationPartData(
            id=f"{suffix}-agent",
            conversation_id=conversation.id,
            part_type="agent_text",
            seq=len(parts) + 1,
            call_id="root_1",
            content="You have no files yet and one knowledge base, Sales Playbooks.",
            started_at=started_at,
        )
    )
    await insert_historical_conversation_parts(*parts)

    history = await history_rebuilder.rebuild(conversation.id)
    timeline = _build_timeline_from_parts(
        parts=await ConversationService.get_conversation_parts(conversation.id, limit=None),
        metrics=[],
    )

    for name, (_stored_input, _stored_output, replayed) in DELETED_TOOLS.items():
        call_id = call_ids[name]
        replayed_calls = [
            call for message in history for call in message.get("tool_calls") or [] if call.get("id") == call_id
        ]
        assert [call["function"]["name"] for call in replayed_calls] == [name]
        tool_messages = [message for message in history if message.get("tool_call_id") == call_id]
        assert len(tool_messages) == 1
        assert replayed in tool_messages[0]["content"]

        events = list(_call_events(timeline, call_id))
        assert {event["call_name"] for event in events} == {name}
        assert {event["type"] for event in events} >= {"start", "end"}
