"""Editor feedback persists independently of the released generated-response writer."""

from uuid import uuid4

from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
import pytest
import sqlalchemy as sa

from agentflow_core.agents.response_write_fences import standalone_conversation_writer
from agentflow_core.app.conversations.timeline_service import is_visible_feedback_assistant_part
from agentflow_core.app.endpoints import conversations
from agentflow_core.chat_runs.agent_chat_runtime import settle_conversation_run
from agentflow_core.conversation_management.conversation_service import ConversationService
from agentflow_core.conversation_part_store import ConversationPartStore
from agentflow_core.database.connection import get_current_tenant, get_database
from agentflow_core.database.job_control.root_turn_authority import current_root_turn
from agentflow_core.database.migration_models import Conversation, ConversationPart
from agentflow_core.execution.recording import ExecutionService
from agentflow_core.execution_contract import RootTurnAuthorityLost
from tests.fixtures.principals import canonical_test_user_id, set_full_context_fixture

pytestmark = [pytest.mark.integration, pytest.mark.database, pytest.mark.usefixtures("processing_tenant")]


async def test_feedback_save_reload_and_clear_do_not_grant_generated_write_authority():
    owner = canonical_test_user_id("feedback-owner")
    principal = set_full_context_fixture(None, get_current_tenant(), owner)
    conversation = await ConversationService.create_conversation(owner_user_id=owner, title="Feedback persistence")
    root_call_id = f"feedback-root-{uuid4().hex}"
    async with standalone_conversation_writer(
        conversation_id=conversation.id,
        call_id=root_call_id,
        parent_call_id=None,
        user_id=owner,
        message_id=None,
        agent_id=None,
    ) as run:
        part = await ExecutionService.record_agent_text_segment(
            conversation_id=conversation.id,
            call_id=root_call_id,
            parent_call_id=None,
            root_call_id=root_call_id,
            content="Persisted assistant answer",
            seq=1,
            status="completed",
        )
        assert run is not None
        await settle_conversation_run(run_id=run.id, status="completed")
    assert current_root_turn() is None
    db = await get_database()
    async with db.async_session_factory() as session:
        saved_conversation = await session.get(Conversation, conversation.id)
        assert saved_conversation is not None
        replay_version = saved_conversation.replay_version
        last_message_at = saved_conversation.last_message_at

    app = FastAPI()
    app.include_router(conversations.router)
    acting = {"principal": principal}
    app.dependency_overrides[conversations.get_current_principal] = lambda: acting["principal"]
    path = f"/conversations/{conversation.id}/parts/{part.id}/feedback"
    async with AsyncClient(
        transport=ASGITransport(app=app, raise_app_exceptions=False), base_url="http://test"
    ) as client:
        response = await client.patch(path, json={"feedback": "thumbs_up"})
        assert response.status_code == 200, response.text
        assert response.json()["feedback"] == "thumbs_up"
        timestamp = response.json()["feedback_updated_at"]
        assert timestamp is not None
        reloaded = await client.get(f"/conversations/{conversation.id}/timeline")
        assert reloaded.status_code == 200, reloaded.text
        [message] = [item for item in reloaded.json()["messages"] if item["role"] == "assistant"]
        assert message["feedback"] == "thumbs_up" and message["feedback_updated_at"] == timestamp

        acting["principal"] = set_full_context_fixture(
            None, get_current_tenant(), canonical_test_user_id("feedback-foreign")
        )
        refused = await client.patch(path, json={"feedback": "thumbs_down"})
        assert refused.status_code == 404, refused.text
        assert refused.json() == {"detail": "Conversation not found"}
        acting["principal"] = set_full_context_fixture(None, get_current_tenant(), owner)
        async with db.async_session_factory() as session:
            unchanged = await session.get(ConversationPart, part.id)
            assert unchanged is not None and unchanged.feedback == "thumbs_up"
        cleared = await client.patch(path, json={"feedback": None})
        assert cleared.status_code == 200, cleared.text
        assert cleared.json()["feedback"] is None and cleared.json()["feedback_updated_at"] is None
        reloaded = await client.get(f"/conversations/{conversation.id}/timeline")
        assert reloaded.status_code == 200, reloaded.text
        [message] = [item for item in reloaded.json()["messages"] if item["role"] == "assistant"]
        assert message["feedback"] is None and message["feedback_updated_at"] is None

    for updates in [{"content": "forged"}, {"content": "forged", "feedback": "thumbs_down"}, {}]:
        with pytest.raises(RootTurnAuthorityLost, match="Generated conversation persistence has no actual writer"):
            await ConversationPartStore(db).update_conversation_part(part.id, updates)
    async with db.async_session_factory() as session:
        saved = await session.get(ConversationPart, part.id)
        assert saved is not None
        assert saved.content == part.content
        assert (saved.call_id, saved.root_call_id, saved.parent_call_id) == (root_call_id, root_call_id, None)
        assert saved.feedback is None and saved.feedback_updated_at is None
        saved_conversation = await session.get(Conversation, conversation.id)
        assert saved_conversation is not None
        assert saved_conversation.last_message_at == last_message_at
        assert saved_conversation.replay_version == replay_version + 2
        assert (
            await session.scalar(
                sa.text("SELECT count(*) FROM conversation_runs WHERE conversation_id=:id"), {"id": conversation.id}
            )
            == 1
        )


@pytest.mark.parametrize("historical_turns", [1, 40])
async def test_feedback_visibility_reads_only_turn_metadata_and_preserves_timeline_representatives(historical_turns):
    from sqlalchemy import event

    from agentflow_core.app.conversations.timeline_service import TimelineBuilder
    from agentflow_core.database.base import ConversationPartData

    db = await get_database()
    conversation = await ConversationService.create_conversation(
        owner_user_id=canonical_test_user_id("visibility-owner")
    )
    parts = [
        ConversationPartData(
            id=f"history-{index}", conversation_id=conversation.id, seq=index, part_type="user", content="Earlier turn"
        )
        for index in range(historical_turns)
    ]
    for offset, (ident, kind, root, metadata) in enumerate(
        [
            ("question", "user", None, {}),
            ("intermediate", "agent_text", "different-root", {}),
            ("final", "agent_text", "root", {}),
            ("background", "agent_text", "background-root", {"background": True}),
            ("later", "agent_text", "next-root", {}),
            ("interaction", "agent_text", "next-root", {"interaction_event_type": "approval_required"}),
            ("compare-question", "user", None, {}),
            ("compare-first", "agent_text", "compare", {}),
            ("compare-second", "agent_text", "compare__v1", {}),
        ],
        start=historical_turns,
    ):
        parts.append(
            ConversationPartData(
                id=ident,
                conversation_id=conversation.id,
                seq=offset,
                part_type=kind,
                root_call_id=root,
                content=ident,
                extra_metadata=metadata,
            )
        )
    async with db.async_session_factory() as session:
        session.add_all(
            [
                ConversationPart(
                    id=part.id,
                    conversation_id=part.conversation_id,
                    seq=part.seq,
                    part_type=part.part_type,
                    root_call_id=part.root_call_id,
                    content=part.content,
                    extra_metadata=part.extra_metadata,
                )
                for part in parts
            ]
        )
        await session.commit()
    expected = TimelineBuilder(parts, []).visible_assistant_part_ids()
    assert expected == {"final", "background", "later", "compare-first", "compare-second"}
    statements = []

    def counted(_connection, _cursor, statement, _parameters, _context, _many):
        statements.append(statement)

    event.listen(db.engine.sync_engine, "after_cursor_execute", counted)
    try:
        for ident in ("intermediate", "final", "background", "later", "interaction", "compare-first", "compare-second"):
            assert await is_visible_feedback_assistant_part(conversation.id, ident) == (ident in expected)
        assert len(statements) == 7
    finally:
        event.remove(db.engine.sync_engine, "after_cursor_execute", counted)
