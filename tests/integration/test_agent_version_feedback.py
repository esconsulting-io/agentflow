"""Production feedback references the loaded base version, independently of later edits and diagnostic retention."""

import importlib
from types import SimpleNamespace
from uuid import uuid4

from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from agentflow_core import request_capture as snapshots
from agentflow_core.app.endpoints import conversation_views, conversations
from agentflow_core.app.endpoints.conversation_principal import resolve_conversation_principal
from agentflow_core.catalog.agent_definition_store import AgentDefinitionStore
from agentflow_core.catalog_authoring.agent_catalog_store import AgentCatalogStore
from agentflow_core.conversation_management.conversation_service import ConversationService
from agentflow_core.database.connection import get_current_tenant, get_database
from agentflow_core.llm import llm_parameter_receipts as receipts
from agentflow_core.llm.llm_parameter_receipts import get_final_saved_agent_definition
from agentflow_core.outbox_service import drain_outbox
from tests.fixtures.principals import authenticated_principal_fixture
from tests.integration.test_agent_lab_durable_dispatch import fake_lab_provider  # noqa: F401
from tests.integration.test_chat_turn_admission import OWNER, chat  # noqa: F401

pytestmark = [pytest.mark.integration, pytest.mark.database, pytest.mark.prepared_catalog("OPENAI_API_KEY")]


async def test_feedback_uses_exact_root_version_without_current_or_later_call_fallback(
    chat,  # noqa: F811
    fake_lab_provider,  # noqa: F811
    monkeypatch,
):
    client, agent_id, conversation_id = chat
    db = await get_database()
    before = await AgentDefinitionStore(db).get_agent(agent_id)
    assert before is not None
    # Base-version evidence must not depend on optional message/prompt snapshots.
    monkeypatch.setattr(snapshots, "LLM_REQUEST_SNAPSHOT_ENABLED", False)
    answers = []
    for revision in (before.revision, before.revision + 1):
        if revision != before.revision:
            updated = await AgentCatalogStore(db).update_agent(agent_id, {"description": "Reviewed next definition"})
            assert updated is not None and updated.revision == revision
        response = await client.post(
            f"/api/v1/agents/{agent_id}/chat",
            json={
                "message": "Answer the versioned question.",
                "message_id": str(uuid4()),
                "conversation_id": conversation_id,
                "stream": False,
            },
        )
        assert response.status_code == 200, response.text
        await drain_outbox(limit=100)
        parts = await ConversationService.get_conversation_parts(conversation_id)
        answer = max(
            (part for part in parts if part.part_type == "agent_text" and part.status == "completed" and part.content),
            key=lambda part: part.seq,
        )
        answers.append(answer)
        retained = await get_final_saved_agent_definition(conversation_id, answer.call_id)
        assert retained is not None, "The actual provider call must retain its loaded saved definition"
        assert retained.model_dump() == {
            "agent_id": agent_id,
            "revision": revision,
        }
    assert len(fake_lab_provider) == 2
    assert answers[0].call_id != answers[1].call_id

    principal = authenticated_principal_fixture(user_id=OWNER, tenant_name=get_current_tenant())
    actor = [principal]
    app = FastAPI()
    app.include_router(conversations.router, prefix="/api/v1")
    app.dependency_overrides[conversations.get_conversation_principal] = lambda: actor[0]
    app.dependency_overrides[resolve_conversation_principal] = lambda: actor[0]
    app.dependency_overrides[conversation_views.get_conversation_debug_principal] = lambda: actor[0]
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as api:
        for answer, revision in zip(answers, (before.revision, before.revision + 1), strict=True):
            feedback = await api.patch(
                f"/api/v1/conversations/{conversation_id}/parts/{answer.id}/feedback",
                json={"feedback": "thumbs_up"},
            )
            assert feedback.status_code == 200, feedback.text
            assert feedback.json()["saved_agent_definition"] == {"agent_id": agent_id, "revision": revision}
        trace = await api.get(f"/api/v1/conversations/{conversation_id}/trace")
        assert trace.status_code == 200, trace.text
        actual = {call["call_id"]: call["usage"]["saved_agent_definition"] for call in trace.json()["calls"]}
        assert [actual[answer.call_id]["revision"] for answer in answers] == [before.revision, before.revision + 1]
        assert all(call["request_snapshot_metadata"] is None for call in trace.json()["calls"])

        actor[0] = authenticated_principal_fixture(
            user_id="version-feedback-stranger", tenant_name=get_current_tenant()
        )
        denied = await api.patch(
            f"/api/v1/conversations/{conversation_id}/parts/{answers[0].id}/feedback", json={"feedback": "thumbs_down"}
        )
        assert denied.status_code == 404
    assert len(fake_lab_provider) == 2

    # Missing retained identity cannot be reconstructed from the agent's current revision.
    async with db.async_session_factory() as session, session.begin():
        await session.execute(
            text("DELETE FROM llm_parameter_receipts WHERE conversation_id=:id AND call_id=:call"),
            {"id": conversation_id, "call": answers[0].call_id},
        )
    assert await get_final_saved_agent_definition(conversation_id, answers[0].call_id) is None


async def test_populated_version_receipt_upgrade_and_indexed_root_selection_keep_unknown_history(
    monkeypatch, processing_tenant
):
    from alembic.migration import MigrationContext
    from alembic.operations import Operations

    previous = importlib.import_module("agentflow_core.migrations.versions.0402_llm_parameter_receipts")
    migration = importlib.import_module("agentflow_core.migrations.versions.0427_saved_agent_definition_receipts")
    schema = "saved_definition_" + uuid4().hex
    db = await get_database()

    def upgrade(connection):
        connection.execute(text(f'CREATE SCHEMA "{schema}"'))
        connection.execute(text(f'SET search_path TO "{schema}",public'))
        connection.execute(text("CREATE TABLE conversations(id varchar(255) PRIMARY KEY)"))
        connection.execute(text("INSERT INTO conversations VALUES('retained')"))
        connection.execute(
            text("""
            CREATE TABLE llm_usage_events(
                conversation_id text,call_id text,created_at timestamptz,
                usage_event_key text,agent_id text,success boolean
            )
        """)
        )
        with Operations.context(MigrationContext.configure(connection)):
            previous.upgrade()
        connection.execute(
            text("""
            INSERT INTO llm_parameter_receipts(usage_event_key,conversation_id,call_id,model_id,max_tokens)
            VALUES('old','retained','old-root','fixture-model',1234)
        """)
        )
        before = connection.scalar(text("SELECT row_to_json(p) FROM llm_parameter_receipts p"))
        connection.commit()
        context = MigrationContext.configure(connection)
        with Operations.context(context), context.begin_transaction():
            migration.upgrade()
        after = connection.scalar(text("SELECT row_to_json(p) FROM llm_parameter_receipts p"))
        assert after.pop("saved_agent_id") is None and after.pop("saved_agent_revision") is None
        assert after == before
        connection.commit()
        for agent_id, revision in (("source", None), (None, 1), ("source", 0)):
            with pytest.raises(IntegrityError), connection.begin_nested():
                connection.execute(
                    text("""
                        INSERT INTO llm_parameter_receipts(
                            usage_event_key,conversation_id,call_id,model_id,saved_agent_id,saved_agent_revision
                        ) VALUES('invalid','retained','root','fixture-model',:agent,:revision)
                    """),
                    {"agent": agent_id, "revision": revision},
                )
        connection.commit()

    async with db.engine.connect() as connection:
        try:
            await connection.run_sync(upgrade)
            await connection.execute(
                text("""
                INSERT INTO llm_usage_events
                SELECT 'retained','unrelated-'||i,now(),'unrelated-'||i,'source',true
                FROM generate_series(1,5000) i
            """)
            )
            await connection.execute(
                text("""
                INSERT INTO llm_usage_events VALUES
                  ('retained','old-root',now()-interval '3 seconds','old','source',true),
                  ('retained','root',now()-interval '2 seconds','earlier','source',true),
                  ('retained','root',now(),'final','source',true),
                  ('retained','child',now()+interval '1 second','child','child-agent',true)
            """)
            )
            await connection.execute(
                text("""
                INSERT INTO llm_parameter_receipts(
                    usage_event_key,conversation_id,call_id,model_id,saved_agent_id,saved_agent_revision
                ) VALUES
                  ('earlier','retained','root','fixture-model','source',1),
                  ('final','retained','root','fixture-model','source',2),
                  ('child','retained','child','fixture-model','child-agent',99)
            """)
            )
            await connection.execute(text("ANALYZE llm_usage_events"))
            await connection.commit()
            monkeypatch.setattr(receipts, "get_database", lambda: _database_with_connection(connection))
            final = await get_final_saved_agent_definition("retained", "root")
            assert final is not None and final.model_dump() == {"agent_id": "source", "revision": 2}
            assert await get_final_saved_agent_definition("retained", "old-root") is None

            # Record the actual bound query's plan; child/unrelated calls must not be scanned or selected.
            from sqlalchemy import event

            plans = []

            def explain(_conn, cursor, statement, parameters, _context, _many):
                if "SELECT u.created_at,u.agent_id,p.model_id" in statement:
                    cursor.execute("EXPLAIN (ANALYZE,FORMAT JSON) " + statement, parameters)
                    plans.append(cursor.fetchone()[0][0]["Plan"])

            event.listen(connection.sync_connection, "before_cursor_execute", explain)
            try:
                assert await get_final_saved_agent_definition("retained", "root") == final
            finally:
                event.remove(connection.sync_connection, "before_cursor_execute", explain)

            def nodes(plan):
                yield plan
                for child in plan.get("Plans", []):
                    yield from nodes(child)

            index = next(node for node in nodes(plans[0]) if node.get("Index Name") == migration._INDEX)
            assert index["Actual Rows"] == 2
            assert index.get("Rows Removed by Filter", 0) == 0

            await connection.execute(
                text("""
                INSERT INTO llm_usage_events
                SELECT conversation_id,call_id,created_at,'tie',agent_id,success
                FROM llm_usage_events WHERE usage_event_key='final'
            """)
            )
            await connection.commit()
            assert await get_final_saved_agent_definition("retained", "root") is None
            await connection.execute(text("DELETE FROM llm_usage_events WHERE usage_event_key='tie'"))
            await connection.execute(text("DELETE FROM llm_parameter_receipts WHERE usage_event_key='final'"))
            await connection.commit()
            assert await get_final_saved_agent_definition("retained", "root") is None

            await connection.rollback()

            def refused_downgrade(sync_connection):
                context = MigrationContext.configure(sync_connection)
                with (
                    pytest.raises(RuntimeError, match="must be retained"),
                    Operations.context(context),
                    context.begin_transaction(),
                ):
                    migration.downgrade()

            await connection.run_sync(refused_downgrade)
            assert await connection.scalar(text("SELECT count(*) FROM llm_parameter_receipts")) == 3
        finally:
            await connection.rollback()
            await connection.execute(text("SET search_path TO DEFAULT"))
            await connection.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
            await connection.commit()


async def _database_with_connection(connection):
    return SimpleNamespace(async_session_factory=lambda: AsyncSession(bind=connection))
