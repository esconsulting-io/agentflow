"""Reloaded cards use owned durable action status and one bounded batch, including unassigned entries."""

from uuid import uuid4

from fastapi import FastAPI
import httpx
import pytest
import sqlalchemy as sa

from agentflow_core.app.api_errors import ApiError, api_error_handler
from agentflow_core.app.endpoints.integration_action_completion import router as completion_router
from agentflow_core.app.endpoints.integration_actions import router
from agentflow_core.app.middleware.auth import get_current_user
from agentflow_core.catalog_authoring.agent_catalog_store import AgentCatalogStore
from agentflow_core.database.base import ConversationGrantData
from agentflow_core.database.conversation_grant_store import ConversationGrantStore
from agentflow_core.integrations.action_completion import complete_integration_action, integration_follow_up_call_id
from agentflow_core.integrations.action_requests import parse_action_request_id
from agentflow_core.mcp.service import McpService
from agentflow_core.models.agent_models import AgentConfig
from tests.fixtures.principals import authenticated_principal_fixture
from tests.integration.test_integration_action_completion import card as card

pytestmark = [pytest.mark.integration, pytest.mark.database]


def app_for(card):
    app = FastAPI()
    app.include_router(router, prefix="/api/v1")
    app.include_router(completion_router, prefix="/api/v1")
    app.add_exception_handler(ApiError, api_error_handler)
    app.dependency_overrides[get_current_user] = lambda: card.principal
    return app


async def test_reload_batch_keeps_unassigned_cards_and_dismissal_without_per_card_reads(card):
    async with card.db.async_session_factory() as session, session.begin():
        await session.execute(sa.text("DELETE FROM agent_mcp_servers WHERE agent_id=:id"), {"id": card.agent_id})
    app = app_for(card)
    path = f"/api/v1/agents/{card.agent_id}/integration-actions/states"
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:

        async def read(ids):
            statements = []

            def capture(_conn, _cursor, statement, _params, _context, _many):
                statements.append(statement)

            sa.event.listen(card.db.engine.sync_engine, "before_cursor_execute", capture)
            try:
                response = await client.post(path, json={"conversation_id": card.conversation_id, "request_ids": ids})
            finally:
                sa.event.remove(card.db.engine.sync_engine, "before_cursor_execute", capture)
            assert response.status_code == 200, response.text
            assert sum("integration_action_requests" in sql for sql in statements) == 1
            return response.json(), len(statements)

        one, cost_one = await read([card.request_id])
        assert one["requests"] == [{"id": card.request_id, "status": "pending", "root_call_id": None}]
        [entry] = one["entries"]
        assert entry["entry_id"] == card.entry_id and entry["state"] == "not_on_agent"
        async with card.db.async_session_factory() as session, session.begin():
            ids = (
                (
                    await session.execute(
                        sa.text("""
                INSERT INTO integration_action_requests(id,conversation_id,agent_id,user_id,call_id,root_call_id,
                    original_user_seq,topic,trigger,origin,entries,action_context)
                SELECT gen_random_uuid(),conversation_id,agent_id,user_id,call_id||i::text,root_call_id||i::text,
                    original_user_seq,topic,trigger,origin,entries,action_context
                FROM integration_action_requests CROSS JOIN generate_series(1,19) AS i WHERE id=:id RETURNING id
            """),
                        {"id": parse_action_request_id(card.request_id)},
                    )
                )
                .scalars()
                .all()
            )
        many, cost_many = await read([card.request_id, *[f"ia_{value}" for value in ids]])
        assert len(many["requests"]) == 20 and cost_one == cost_many
        assert many["entries"] == one["entries"]
        dismissed = await client.post(f"/api/v1/integration-actions/{card.request_id}/dismiss", json={})
        assert dismissed.status_code == 200, dismissed.text
        after, _ = await read([card.request_id])
        assert after["requests"] == [{"id": card.request_id, "status": "dismissed", "root_call_id": None}]
        await McpService.delete_server(card.entry_id.removeprefix("mcp:"))
        deleted, _ = await read([card.request_id])
        assert deleted["entries"] == [] and deleted["requests"] == after["requests"]


async def test_request_reload_hides_foreign_conversation_and_revoked_access(card):
    app = app_for(card)
    path = f"/api/v1/agents/{card.agent_id}/integration-actions/states"
    params = {"request_ids": [card.request_id], "conversation_id": card.conversation_id}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        other = authenticated_principal_fixture(user_id="foreign-action-member", tenant_name=card.tenant)
        await ConversationGrantStore(card.db).upsert_conversation_grant(
            ConversationGrantData(
                conversation_id=card.conversation_id,
                grantee_type="user",
                grantee_id=other.user_id,
                access_level="viewer",
                granted_by_user_id=card.user_id,
            )
        )
        app.dependency_overrides[get_current_user] = lambda: other
        foreign = await client.post(path, json=params)
        assert foreign.status_code == 200, foreign.text
        assert foreign.json() == {"entries": [], "requests": []}
        app.dependency_overrides[get_current_user] = lambda: card.principal
        other_agent = f"other_status_agent_{uuid4().hex[:10]}"
        await AgentCatalogStore(card.db).create_agent(
            AgentConfig(
                id=other_agent,
                name=other_agent,
                is_system_agent=False,
                created_by_user_id=card.user_id,
                llm_config={"model": "openai/gpt-5.4-mini"},
            )
        )
        mismatch = await client.post(f"/api/v1/agents/{other_agent}/integration-actions/states", json=params)
        assert mismatch.status_code == 200 and mismatch.json() == {"entries": [], "requests": []}
        await AgentCatalogStore(card.db).delete_agent(other_agent)
        wrong = await client.post(
            path, json={"request_ids": [card.request_id], "conversation_id": "another-conversation"}
        )
        assert wrong.status_code == 200 and wrong.json() == {"entries": [], "requests": []}
        unknown = await client.post(
            path, json={"request_ids": [f"ia_{uuid4()}"], "conversation_id": card.conversation_id}
        )
        assert unknown.status_code == 200 and unknown.json() == {"entries": [], "requests": []}
        async with card.db.async_session_factory() as session, session.begin():
            await session.execute(
                sa.text("UPDATE conversation_grants SET revoked_at=now() WHERE conversation_id=:id"),
                {"id": card.conversation_id},
            )
        revoked = await client.post(path, json=params)
        assert revoked.status_code == 200 and revoked.json() == {"entries": [], "requests": []}


@pytest.mark.parametrize("terminal", ["completed", "stop"])
async def test_request_reload_projects_queued_continuation_then_terminal_state(card, terminal):
    await complete_integration_action(request_id=card.request_id, entry_id=card.entry_id, principal=card.principal)
    root = integration_follow_up_call_id(card.request_id)
    app = app_for(card)
    path = f"/api/v1/agents/{card.agent_id}/integration-actions/states"
    params = {"request_ids": [card.request_id], "conversation_id": card.conversation_id}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        before = await client.post(path, json=params)
        assert before.status_code == 200, before.text
        assert before.json()["requests"] == [{"id": card.request_id, "status": "continuing", "root_call_id": root}]
        if terminal == "stop":
            stopped = await client.post(f"/api/v1/integration-actions/{card.request_id}/stop", json={})
            assert stopped.status_code == 200, stopped.text
        else:
            async with card.db.async_session_factory() as session, session.begin():
                await session.execute(
                    sa.text("UPDATE conversation_runs SET status='completed' WHERE root_call_id=:id"), {"id": root}
                )
        after = await client.post(path, json=params)
        assert after.status_code == 200, after.text
        assert after.json()["requests"] == [
            {"id": card.request_id, "status": "dismissed" if terminal == "stop" else "resolved", "root_call_id": None}
        ]


async def test_request_reload_reports_first_discovery_as_connecting_and_bounds_json_batch(card, monkeypatch):
    from agentflow_core.utils.encryption import get_encryption_service

    monkeypatch.setenv("ENCRYPTION_KEY", "0" * 64)
    get_encryption_service.cache_clear()
    try:
        server_id = card.entry_id.removeprefix("mcp:")
        oauth_server = await McpService.update_server(server_id, auth_type="oauth")
        await McpService.upsert_credential(
            server_id=server_id,
            credential_scope="user",
            user_id=card.user_id,
            auth_type="oauth",
            status="pending_projection",
            payload={
                "resource": oauth_server.oauth_resource_indicator,
                "tokens": {"access_token": "pending-token", "token_type": "Bearer"},
            },
        )
        async with card.db.async_session_factory() as session, session.begin():
            await session.execute(
                sa.text(
                    "UPDATE integration_action_requests SET action_flow_id='pending-flow',"
                    "action_entry_id=:entry WHERE id=:id"
                ),
                {"id": parse_action_request_id(card.request_id), "entry": card.entry_id},
            )
        app = app_for(card)
        path = f"/api/v1/agents/{card.agent_id}/integration-actions/states"
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            response = await client.post(
                path, json={"conversation_id": card.conversation_id, "request_ids": [card.request_id]}
            )
            assert response.status_code == 200, response.text
            assert response.json()["requests"] == [
                {"id": card.request_id, "status": "connecting", "root_call_id": None}
            ]
            for request_ids in [[], [f"ia_{uuid4()}" for _ in range(501)]]:
                invalid = await client.post(
                    path, json={"conversation_id": card.conversation_id, "request_ids": request_ids}
                )
                assert invalid.status_code == 422, invalid.text
    finally:
        get_encryption_service.cache_clear()


async def test_bulk_status_scans_pending_outbox_once_and_ignores_parked_intents(card):
    await complete_integration_action(request_id=card.request_id, entry_id=card.entry_id, principal=card.principal)
    root = integration_follow_up_call_id(card.request_id)
    async with card.db.async_session_factory() as session, session.begin():
        await session.execute(sa.text("DELETE FROM conversation_runs WHERE root_call_id=:root"), {"root": root})
        await session.execute(
            sa.text("""
            INSERT INTO persistence_outbox(handler,payload,next_retry_at,state)
            SELECT 'integration_connected_follow_up', jsonb_build_object('request_id','unrelated_'||i),
                   CASE WHEN i%2=0 THEN 'infinity'::timestamptz ELSE now() END,
                   CASE WHEN i%2=0 THEN 'terminal' ELSE 'pending' END
            FROM generate_series(1,1000) AS i
        """)
        )
    captured = []

    def capture(_conn, _cursor, statement, params, _context, _many):
        if statement.startswith("WITH integration_request_source"):
            captured.append((statement, params))

    from agentflow_core.integrations.request_status import load_integration_request_snapshots

    sa.event.listen(card.db.engine.sync_engine, "before_cursor_execute", capture)
    try:
        async with card.db.async_session_factory() as session:
            [snapshot] = await load_integration_request_snapshots(
                session,
                principal=card.principal,
                agent_id=card.agent_id,
                request_ids=[card.request_id],
                conversation_id=card.conversation_id,
            )
            assert snapshot.follow_up_pending
    finally:
        sa.event.remove(card.db.engine.sync_engine, "before_cursor_execute", capture)
    [statement] = captured
    async with card.db.engine.connect() as connection:
        plan = (
            await connection.exec_driver_sql("EXPLAIN (ANALYZE, FORMAT JSON) " + statement[0], statement[1])
        ).scalar_one()

    def scans(node):
        result = [node] if node.get("Relation Name") == "persistence_outbox" else []
        return result + [item for child in node.get("Plans", []) for item in scans(child)]

    [outbox_scan] = scans(plan[0]["Plan"])
    assert outbox_scan["Actual Loops"] == 1, plan
    async with card.db.async_session_factory() as session, session.begin():
        await session.execute(
            sa.text("""
            UPDATE persistence_outbox SET next_retry_at='infinity'::timestamptz, state='terminal'
            WHERE handler='integration_connected_follow_up' AND payload->>'request_id'=:id
        """),
            {"id": card.request_id},
        )
        [parked] = await load_integration_request_snapshots(
            session,
            principal=card.principal,
            agent_id=card.agent_id,
            request_ids=[card.request_id],
            conversation_id=card.conversation_id,
        )
        assert not parked.follow_up_pending
