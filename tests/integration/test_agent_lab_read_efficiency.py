"""Protect Lab catalog visibility, bounded lane reads and fresh availability on PostgreSQL."""

from datetime import datetime, timedelta
from uuid import uuid4

import pytest
from sqlalchemy import delete, event, select, update

from app.endpoints import agent_lab
from framework.database.connection import get_database
from framework.database.migration_models import (
    Agent,
    AgentSubagents,
    AgentTools,
    Conversation,
    ConversationRun,
    ToolModel,
)
from framework.services.agent_lab_reads import get_agent_lab_run_states, list_available_agent_lab_agent_ids
from framework.services.agent_tool_assignment_service import get_active_agent_tool_counts

pytestmark = [pytest.mark.integration, pytest.mark.database]


@pytest.fixture
async def lab_rows(processing_tenant):
    owned = {"agents": [], "tools": [], "conversations": []}
    yield owned
    db = await get_database()
    async with db.async_session_factory() as session:
        for table, model in [("conversations", Conversation), ("agents", Agent), ("tools", ToolModel)]:
            if owned[table]:
                await session.execute(delete(model).where(model.id.in_(owned[table])))
        await session.commit()


@pytest.mark.parametrize("count", [1, 25])
async def test_lab_catalog_keeps_visibility_and_direct_counts_without_payload_fanout(lab_rows, monkeypatch, count):
    db = await get_database()
    ids = [uuid4().hex for _ in range(count)]
    parent, orphan, inactive, internal, text_flag = [uuid4().hex for _ in range(5)]
    adopted = {
        uuid4().hex: {"ui_created": True, "agent_lab_origin": {"session_id": f"conv_{uuid4().hex[:12]}"}},
        uuid4().hex: {"ui_created": True, "evaluation_origin": {"run_id": f"eval_{uuid4().hex[:24]}"}},
    }
    invalid_origins = {
        uuid4().hex: {"ui_created": True, "agent_lab_origin": {"session_id": ""}},
        uuid4().hex: {"ui_created": True, "evaluation_origin": {"run_id": True}},
    }
    tools = [uuid4() for _ in range(3)]
    lab_rows["agents"] = [*ids, parent, orphan, inactive, internal, text_flag, *adopted, *invalid_origins]
    lab_rows["tools"] = tools
    async with db.async_session_factory() as session:
        session.add_all(
            [
                Agent(id=parent, name=parent, is_system_agent=False),
                Agent(id=orphan, name=orphan, is_system_agent=False, extra_metadata={"ui_created": True}),
                Agent(id=inactive, name=inactive, is_system_agent=False, is_active=False),
                Agent(id=internal, name=internal, is_system_agent=True),
                Agent(id=text_flag, name=text_flag, is_system_agent=False, extra_metadata={"ui_created": "true"}),
                *[
                    Agent(id=ident, name=ident, is_system_agent=False, extra_metadata=metadata)
                    for ident, metadata in {**adopted, **invalid_origins}.items()
                ],
                *[
                    Agent(
                        id=ident,
                        name=ident,
                        description="Catalog",
                        is_system_agent=False,
                        llm_config={"temperature": 0.2},
                        extra_metadata={"label": "Lane", "ui_created": True, "unrelated": "x" * 10000},
                        additional_context={"body": "y" * 10000},
                    )
                    for ident in ids
                ],
                *[
                    ToolModel(
                        id=ident,
                        name=str(ident),
                        source="custom",
                        available=index != 2,
                        function_code="x" * 10000,
                        configuration={"body": "y" * 10000},
                    )
                    for index, ident in enumerate(tools)
                ],
            ]
        )
        await session.flush()
        session.add_all([AgentSubagents(parent_id=parent, child_id=ident, is_active=True) for ident in ids])
        session.add(AgentSubagents(parent_id=inactive, child_id=orphan, is_active=True))
        session.add_all(
            [
                AgentTools(agent_id=ident, tool_id=tool, is_active=index != 1)
                for ident in ids
                for index, tool in enumerate(tools)
            ]
        )
        await session.commit()
    monkeypatch.setattr(agent_lab, "_internal_system_sub_agent_names", lambda: {internal})
    statements, leases = [], []

    def query(_conn, _cursor, statement, *_args):
        statements.append(statement)

    def checkout(*_args):
        leases.append(1)

    engine = db.engine.sync_engine
    event.listen(engine, "before_cursor_execute", query)
    event.listen(engine, "checkout", checkout)
    try:
        response = await agent_lab._agent_lab_candidates()
        catalog_io = len(statements), len(leases)
        statements.clear()
        leases.clear()
        available = await list_available_agent_lab_agent_ids({internal})
        availability_io = len(statements), len(leases)
    finally:
        event.remove(engine, "before_cursor_execute", query)
        event.remove(engine, "checkout", checkout)
    assert catalog_io == (3, 1)
    assert availability_io == (1, 1)
    by_id = {candidate.id: candidate for candidate in response}
    assert set(by_id) == {*ids, parent, text_flag, *adopted}
    assert [(by_id[ident].kind, by_id[ident].parent_agent_id) for ident in adopted] == [("agent", None)] * 2
    assert [
        (
            by_id[ident].kind,
            by_id[ident].parent_agent_id,
            by_id[ident].tool_count,
            by_id[ident].display_name,
            by_id[ident].runtime_defaults.temperature,
        )
        for ident in ids
    ] == [("sub_agent", parent, 1, "Lane Agent", 0.2)] * count
    assert available == set(by_id)
    assert await get_active_agent_tool_counts(db, [*ids, orphan, inactive]) == {
        **dict.fromkeys(ids, 1),
        orphan: 0,
    }
    async with db.async_session_factory() as session:
        await session.execute(update(Agent).where(Agent.id == parent).values(is_active=False))
        await session.commit()
    assert await list_available_agent_lab_agent_ids({internal}) == {text_flag, *adopted}


@pytest.mark.parametrize("lane_count", [1, 4])
async def test_lab_history_reads_latest_exact_message_state_in_one_lease(lab_rows, lane_count):
    db = await get_database()
    lanes = [uuid4().hex for _ in range(lane_count)]
    lab_rows["conversations"] = lanes
    now = datetime(2026, 1, 1)
    async with db.async_session_factory() as session:
        session.add_all(
            [Conversation(id=ident, origin_type="user_chat", owner_user_id="auth0|lab-projection") for ident in lanes]
        )
        await session.flush()
        session.add_all(
            [
                ConversationRun(
                    id=uuid4().hex,
                    conversation_id=ident,
                    message_id=message_id,
                    status=status,
                    started_at=now,
                    updated_at=now + timedelta(seconds=offset),
                    error_info={"error_message": "Failed"} if status == "failed" else None,
                    extra_metadata={"trace": "x" * 10000},
                )
                for ident in lanes
                for message_id, status, offset in [
                    ("earlier", "completed", 0),
                    ("retry", "failed", 1),
                    ("retry", "completed", 2),
                    ("other", "failed", 3),
                ]
            ]
        )
        await session.commit()
    statements, leases = [], []

    def query(*_args):
        statements.append(1)

    def checkout(*_args):
        leases.append(1)

    engine = db.engine.sync_engine
    event.listen(engine, "before_cursor_execute", query)
    event.listen(engine, "checkout", checkout)
    try:
        states = await get_agent_lab_run_states(dict.fromkeys(lanes, ("earlier", "retry", "missing", "retry")))
    finally:
        event.remove(engine, "before_cursor_execute", query)
        event.remove(engine, "checkout", checkout)
    assert len(statements) == len(leases) == 1
    assert {(ident, message_id): (state.status, state.error_info) for (ident, message_id), state in states.items()} == {
        (ident, message_id): ("completed", None) for ident in lanes for message_id in ("earlier", "retry")
    }
    assert await get_agent_lab_run_states({}) == {}
    async with db.async_session_factory() as session:
        assert len((await session.execute(select(ConversationRun.id))).all()) == lane_count * 4


async def test_lab_powerpoint_prompt_snapshots_survive_database_reload(lab_rows):
    from app.endpoints.attachments import AttachmentFileMetadataResponse

    db = await get_database()
    session_id = f"lab_attachments_{uuid4().hex}"
    lab_rows["conversations"].append(session_id)
    async with db.async_session_factory() as session:
        session.add(
            Conversation(
                id=session_id,
                owner_user_id="lab-attachment-owner",
                origin_type="agent_lab",
                title="Attachment comparison",
            )
        )
        await session.commit()
    attachment = AttachmentFileMetadataResponse(
        file_id=str(uuid4()),
        original_name="comparison.pptx",
        file_type=".pptx",
        file_size=1200,
        content_type=None,
    )
    created = await agent_lab._persist_agent_lab_message(
        session_id=session_id,
        message_id=f"labmsg_{uuid4().hex}",
        prompt="Inspect both slides",
        stored_responses=[],
        attachments=[attachment],
    )
    reloaded, has_more = await agent_lab._session_messages(session_id, [])
    assert has_more is False
    assert len(reloaded) == 1
    assert reloaded[0].id == created.id
    assert reloaded[0].attachments == [attachment]
    assert reloaded[0].prompt == "Inspect both slides"
