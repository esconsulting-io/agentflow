"""Protect Lab catalog visibility, bounded lane reads and fresh availability on PostgreSQL."""

from datetime import UTC, datetime, timedelta
from uuid import uuid4

from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
import pytest
import sqlalchemy as sa
from sqlalchemy import delete, select, update

from agentflow_core.app import agent_lab_sessions
from agentflow_core.app.agent_lab.agent_lab_reads import get_agent_lab_run_states, list_available_agent_lab_agent_ids
from agentflow_core.app.endpoints import agent_lab, agent_lab_session_state
from agentflow_core.bootstrap.tenant_tools import tenant_tools
from agentflow_core.catalog.agent_tool_assignment_service import get_active_agent_tool_counts
from agentflow_core.conversations.system_events import SystemEventStore
from agentflow_core.database.connection import get_database
from agentflow_core.database.migration_models import (
    Agent,
    AgentSubagents,
    AgentTools,
    Conversation,
    ConversationPart,
    ConversationRun,
    ToolModel,
)
from tests.fixtures.principals import authenticated_principal_fixture, set_full_context_fixture
from tests.fixtures.query_budget import measure_queries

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
async def test_lab_catalog_keeps_visibility_and_direct_counts_without_payload_fanout(
    lab_rows, monkeypatch, count, processing_tenant
):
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
                Agent(id=inactive, name=inactive, is_system_agent=False, archived_at=datetime.now(UTC)),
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
                        is_public=True,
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
        session.add_all([AgentSubagents(parent_id=parent, child_id=ident) for ident in ids])
        session.add(AgentSubagents(parent_id=inactive, child_id=orphan))
        session.add_all(
            [
                AgentTools(agent_id=ident, tool_id=tool, archived_at=datetime(2026, 1, 1) if index == 1 else None)
                for ident in ids
                for index, tool in enumerate(tools)
            ]
        )
        await session.commit()
    monkeypatch.setattr(agent_lab_sessions, "internal_system_sub_agent_names", lambda: {internal})
    app = FastAPI()
    app.include_router(agent_lab.router)
    owner = authenticated_principal_fixture(user_id="catalog-owner", tenant_name=processing_tenant)
    app.dependency_overrides[agent_lab.get_current_principal] = lambda: owner
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        with measure_queries(db.engine.sync_engine) as catalog:
            response = await client.get("/agent-lab/candidates")
    assert response.status_code == 200, response.text
    candidates = agent_lab_session_state.AgentLabCandidateListResponse.model_validate(response.json()).candidates
    with measure_queries(db.engine.sync_engine) as availability:
        available = await list_available_agent_lab_agent_ids({internal})
    assert (len(catalog.statements), catalog.checkouts) == (3, 1)
    assert (len(availability.statements), availability.checkouts) == (1, 1)
    by_id = {candidate.id: candidate for candidate in candidates}
    assert set(by_id) == {*ids, parent, orphan, text_flag, *adopted, *invalid_origins}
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
        await session.execute(update(Agent).where(Agent.id == parent).values(archived_at=sa.func.now()))
        await session.commit()
    # Agents whose parent is archived stay candidates as top-level agents.
    assert await list_available_agent_lab_agent_ids({internal}) == {*ids, orphan, text_flag, *adopted, *invalid_origins}


@pytest.mark.parametrize("lane_count", [1, 4])
async def test_lab_history_reads_latest_exact_message_state_in_one_lease(lab_rows, lane_count):
    from agentflow_core.agent_lab.conversations import agent_lab_lane_job_id
    from agentflow_core.database.migration_models import BatchJob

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
        session.add_all(
            [
                BatchJob(id=agent_lab_lane_job_id(ident, message), status="queued")
                for ident in lanes
                for message in ("queued_only", "retry")
            ]
        )
        await session.commit()
    with measure_queries(db.engine.sync_engine) as observed:
        states = await get_agent_lab_run_states(
            dict.fromkeys(lanes, ("earlier", "retry", "missing", "queued_only", "retry"))
        )
    assert len(observed.statements) == observed.checkouts == 1
    assert {(ident, message_id): (state.status, state.error_info) for (ident, message_id), state in states.items()} == {
        (ident, message_id): (status, None)
        for ident in lanes
        for message_id, status in (("earlier", "completed"), ("retry", "completed"), ("queued_only", "queued"))
    }
    assert await get_agent_lab_run_states({}) == {}
    async with db.async_session_factory() as session:
        assert len((await session.execute(select(ConversationRun.id))).all()) == lane_count * 4


async def test_lab_powerpoint_prompt_snapshots_survive_database_reload(lab_rows):
    from agentflow_core.app.endpoints.attachments import AttachmentFileMetadataResponse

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
    created = await agent_lab_session_state._persist_agent_lab_message(
        session_id=session_id,
        message_id=f"labmsg_{uuid4().hex}",
        prompt="Inspect both slides",
        stored_responses=[],
        attachments=[attachment],
    )
    reloaded, cursor = await agent_lab_session_state._session_messages(session_id, [])
    assert cursor is None
    assert len(reloaded) == 1
    assert reloaded[0].id == created.id
    assert reloaded[0].created_at == created.created_at
    assert reloaded[0].attachments == [attachment]
    assert reloaded[0].prompt == "Inspect both slides"


async def test_lab_message_cursor_survives_new_turn_on_sparse_history(lab_rows, processing_tenant):
    owner = authenticated_principal_fixture(user_id="history-owner", tenant_name=processing_tenant)
    set_full_context_fixture(None, processing_tenant, owner.user_id, auth_principal=owner)
    parent = await agent_lab.ConversationService.create_conversation(
        owner_user_id=owner.user_id, origin_type="agent_lab", metadata={"agent_lab": {"candidates": []}}
    )
    lab_rows["conversations"].append(parent.id)
    db = await get_database()

    def part(seq):
        return ConversationPart(
            id=f"{parent.id}_{seq}",
            conversation_id=parent.id,
            part_type="system_event",
            seq=seq,
            content=f"Prompt {seq}",
            extra_metadata={"agent_lab_event": "message", "responses": []},
        )

    async with db.async_session_factory() as session:
        session.add_all(part(seq) for seq in range(2, 211, 2))
        await session.commit()
    app = FastAPI()
    app.include_router(agent_lab.router)
    app.dependency_overrides[agent_lab.get_current_principal] = lambda: owner
    url = f"/agent-lab/sessions/{parent.id}"
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get(url)
        assert response.status_code == 200, response.text
        latest = response.json()
        assert latest["messages_has_more"] and latest["messages_before_seq"] == 12
        assert [m["prompt"] for m in latest["messages"]] == [f"Prompt {n}" for n in range(12, 211, 2)]
        async with db.async_session_factory() as session:
            session.add(part(212))
            await session.commit()
        page_url = f"{url}/messages?before_seq={latest['messages_before_seq']}"
        response = await client.get(page_url)
        assert response.status_code == 200, response.text
        older = response.json()
        assert older["next_before_seq"] is None
        assert [m["prompt"] for m in older["messages"]] == [f"Prompt {n}" for n in range(2, 12, 2)]
        outsider = authenticated_principal_fixture(user_id="history-outsider", tenant_name=processing_tenant)
        app.dependency_overrides[agent_lab.get_current_principal] = lambda: outsider
        assert (await client.get(page_url)).status_code == 404


async def test_lab_session_list_pages_owned_parents_and_preserves_titles_and_deleted_candidates(
    lab_rows, processing_tenant
):
    owner = authenticated_principal_fixture(user_id="lab-list-owner", tenant_name=processing_tenant)
    outsider = authenticated_principal_fixture(user_id="lab-list-outsider", tenant_name=processing_tenant)
    service = agent_lab.ConversationService
    deleted_id = uuid4().hex
    deleted = agent_lab.AgentLabExperimentCandidate(
        id=deleted_id,
        kind="agent",
        agent_id=deleted_id,
        conversation_id=f"historical_lane_{uuid4().hex}",
        name="DeletedAgent",
        display_name="Deleted Agent",
    ).model_dump(mode="json")
    records = []
    for user, origin, payload, title in [
        (owner, "agent_lab", {"candidates": [deleted]}, "Historical comparison"),
        (owner, "agent_lab", {"candidates": [], "title_mode": "manual"}, "Compare agents"),
        (owner, "agent_lab", {"candidates": [], "title_mode": "auto"}, "New Conversation"),
        (owner, "agent_lab", {"experiment_id": "unrelated-parent", "candidate_id": "child"}, "Child lane"),
        (owner, "user_chat", {}, "Regular chat"),
        (outsider, "agent_lab", {"candidates": []}, "Private outsider comparison"),
    ]:
        record = await service.create_conversation(
            owner_user_id=user.user_id, origin_type=origin, title=title, metadata={"agent_lab": payload}
        )
        lab_rows["conversations"].append(record.id)
        records.append(record)
    for record, prompt in [
        (records[1], "Do not replace manual title"),
        (records[2], "  Compare renewal risk\nfor accounts. "),
    ]:
        await SystemEventStore.add_system_event_part(
            record.id,
            prompt,
            part_id=f"lab_prompt_{uuid4().hex}",
            extra_metadata={"agent_lab_event": "message", "responses": []},
        )
    # Part writes update conversation recency; restore the fixture's explicit page order.
    db = await get_database()
    async with db.async_session_factory() as session:
        for index, record in enumerate(records):
            await session.execute(
                update(Conversation)
                .where(Conversation.id == record.id)
                .values(updated_at=datetime(2026, 1, 1) + timedelta(minutes=index))
            )
        await session.commit()
    app = FastAPI()
    app.include_router(agent_lab.router)
    app.dependency_overrides[agent_lab.get_current_principal] = lambda: owner
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/agent-lab/sessions/page?limit=2")
        assert response.status_code == 200, response.text
        first = response.json()
        assert first["total"] == 3
        assert [(row["id"], row["title"]) for row in first["items"]] == [
            (records[2].id, "Compare renewal risk for accounts."),
            (records[1].id, "Compare agents"),
        ]
        newer = await service.create_conversation(
            owner_user_id=owner.user_id,
            origin_type="agent_lab",
            title="Newest experiment",
            metadata={"agent_lab": {"candidates": []}},
        )
        lab_rows["conversations"].append(newer.id)
        await service.delete_conversation(records[1].id)
        response = await client.get("/agent-lab/sessions/page", params={"limit": 2, "cursor": first["next_cursor"]})
        assert response.status_code == 200, response.text
        last = response.json()
        assert last["total"] == 3
        assert last["next_cursor"] is None
        assert [row["id"] for row in last["items"]] == [records[0].id]
        [historical] = last["items"]
        assert historical["id"] == records[0].id and historical["read_only"] is True
        [candidate] = historical["candidates"]
        assert (candidate["agent_id"], candidate["tool_count"], candidate["is_available"]) == (deleted_id, 0, False)
        app.dependency_overrides[agent_lab.get_current_principal] = lambda: outsider
        assert (
            await client.get("/agent-lab/sessions/page", params={"cursor": first["next_cursor"]})
        ).status_code == 400
        response = await client.get("/agent-lab/sessions/page")
        assert response.status_code == 200, response.text
        assert response.json()["total"] == 1
        assert [row["id"] for row in response.json()["items"]] == [records[5].id]


async def test_mock_catalog_seek_survives_availability_change_without_borrowing_admin_authority(
    processing_tenant, monkeypatch, isolate_tool_registry
):
    from fastapi import FastAPI
    from httpx import ASGITransport, AsyncClient

    from agentflow_core.database.migration_models import ToolModel
    from agentflow_core.tools.discovery import import_tool_modules
    from agentflow_core.tools.registry import tool_registry
    from agentflow_core.tools.tool import Tool

    async def harmless() -> str:
        raise AssertionError("A catalog read executed a tool")

    import_tool_modules()
    isolate_tool_registry()
    tools = [
        Tool(name=name, description="Owned pagination contract", func=harmless, auth=None, supports_async=False)
        for name in ["cursor_a", "cursor_b", "cursor_c"]
    ]
    for tool in tools:
        tool_registry.register_tool(tool)
    db = await get_database()
    await tenant_tools.sync_system_tools_to_db(db)
    async with db.async_session_factory() as session, session.begin():
        await session.execute(
            update(ToolModel).where(ToolModel.name.not_in([tool.name for tool in tools])).values(available=False)
        )
    actor = authenticated_principal_fixture(
        user_id="mock-page-admin", tenant_name=processing_tenant, token_scopes=("agentflow:admin",)
    )
    app = FastAPI()
    app.include_router(agent_lab.router)
    app.dependency_overrides[agent_lab.get_current_principal] = lambda: actor
    path = "/agent-lab/tool-mock-catalog/page"
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        first = await client.get(path, params={"limit": 2})
        assert first.status_code == 200, first.text
        assert [item["tool_name"] for item in first.json()["items"]] == ["cursor_a", "cursor_b"]
        earlier = Tool(name="cursor_0", description="Inserted ahead", func=harmless, auth=None, supports_async=False)
        tool_registry.register_tool(earlier)
        await tenant_tools.sync_system_tools_to_db(db)
        async with db.async_session_factory() as session, session.begin():
            await session.execute(
                update(ToolModel)
                .where(ToolModel.name.not_in(["cursor_a", "cursor_c", "cursor_0"]))
                .values(available=False)
            )
        second = await client.get(path, params={"limit": 2, "cursor": first.json()["next_cursor"]})
        assert second.status_code == 200, second.text
        assert [item["tool_name"] for item in second.json()["items"]] == ["cursor_c"]
        assert second.json()["next_cursor"] is None
        # The legacy catalog route pages by the same cursor; a nonzero offset is refused, not silently ignored.
        legacy = await client.get("/agent-lab/tool-mock-catalog", params={"limit": 1})
        assert legacy.status_code == 200, legacy.text
        assert [item["tool_name"] for item in legacy.json()["tools"]] == ["cursor_0"]
        assert legacy.json()["next_offset"] is None
        legacy_next = await client.get(
            "/agent-lab/tool-mock-catalog", params={"limit": 2, "cursor": legacy.json()["next_cursor"]}
        )
        assert [item["tool_name"] for item in legacy_next.json()["tools"]] == ["cursor_a", "cursor_c"]
        assert legacy_next.json()["next_cursor"] is None
        assert (await client.get("/agent-lab/tool-mock-catalog", params={"offset": 1})).status_code == 422
        app.dependency_overrides[agent_lab.get_current_principal] = lambda: authenticated_principal_fixture(
            user_id="mock-page-user", tenant_name=processing_tenant
        )
        denied = await client.get(path, params={"cursor": first.json()["next_cursor"]})
        assert denied.status_code == 403, denied.text
