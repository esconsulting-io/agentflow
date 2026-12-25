"""Public turn preparation must not hide rejected durable history behind an empty transcript."""

from uuid import uuid4

import pytest
import sqlalchemy as sa

from agentflow_core import conversation_part_store
from agentflow_core.catalog_authoring.agent_catalog_store import AgentCatalogStore
from agentflow_core.conversation_management.conversation_service import ConversationService
from agentflow_core.database.connection import get_async_session
from agentflow_core.database.migration_models import ConversationPart
from tests.integration.test_agent_lab_durable_dispatch import fake_lab_provider  # noqa: F401
from tests.integration.test_chat_turn_admission import _lease_owner, _run_row, chat  # noqa: F401

pytestmark = [pytest.mark.integration, pytest.mark.database]


async def test_chat_and_hidden_follow_up_refuse_unavailable_root_before_input_or_provider(
    chat,  # noqa: F811
    fake_lab_provider,  # noqa: F811
    processing_tenant,
):
    from agentflow_core.agents.root_agent_follow_up_service import trigger_agent_follow_up
    from agentflow_core.database.connection import get_database
    from tests.fixtures.principals import set_full_context_fixture
    from tests.integration.test_chat_turn_admission import OWNER

    client, agent_id, conversation_id = chat
    db = await get_database()
    await AgentCatalogStore(db).update_agent(agent_id, {"available": False})
    response = await client.post(
        f"/api/v1/agents/{agent_id}/chat",
        json={
            "message": "Do not run this.",
            "conversation_id": conversation_id,
            "message_id": "unavailable-http",
            "stream": False,
        },
    )
    assert response.status_code == 409, response.text
    assert await ConversationService.list_runs(conversation_id) == []
    set_full_context_fixture(bearer_token=None, tenant_id=processing_tenant, user_id=OWNER)
    with pytest.raises(ValueError, match="not available in this workspace"):
        await trigger_agent_follow_up(
            conversation_id=conversation_id,
            prompt="Do not run this hidden input.",
            seed_part_id="unavailable-hidden",
            trigger_type="background_follow_up",
            trigger_display="Background completion",
            call_id_prefix="unavailable-follow-up",
            run_user_id=OWNER,
        )
    [run] = await ConversationService.list_runs(conversation_id)
    assert run.status == "failed" and run.error_info["error_type"] == "ValueError"
    assert (
        await ConversationService.get_conversation_part("unavailable-hidden", conversation_id=conversation_id) is None
    )
    assert fake_lab_provider == []
    assert await _lease_owner(conversation_id) is None


async def test_chat_refuses_invalid_persisted_reasoning_without_calling_the_provider(
    chat,  # noqa: F811
    fake_lab_provider,  # noqa: F811
):
    client, agent_id, conversation_id = chat
    part_id = "invalid_reasoning_" + uuid4().hex
    seq = await conversation_part_store.reserve_conversation_part_seq_block(conversation_id)
    async with get_async_session() as session, session.begin():
        session.add(
            ConversationPart(
                id=part_id,
                conversation_id=conversation_id,
                part_type="agent_text",
                seq=seq,
                content="A prior answer whose replay evidence is corrupt.",
                call_id="agent_prior_" + uuid4().hex,
                extra_metadata={"reasoning_artifact": {"items": []}},
            )
        )
    message_id = str(uuid4())
    response = await client.post(
        f"/api/v1/agents/{agent_id}/chat",
        json={
            "message": "Continue from the prior answer.",
            "message_id": message_id,
            "conversation_id": conversation_id,
            "stream": False,
        },
    )
    assert response.status_code == 500, response.text
    assert fake_lab_provider == []
    run = await _run_row(conversation_id, message_id)
    assert run.status == "failed" and run.error_info["error_type"] == "ValueError"
    assert await _lease_owner(conversation_id) is None
    async with get_async_session() as session:
        assert (
            await session.scalar(
                sa.text("SELECT count(*) FROM llm_usage_events WHERE conversation_id=:id"), {"id": conversation_id}
            )
            == 0
        )
        original = await session.get(ConversationPart, part_id)
        assert original.content == "A prior answer whose replay evidence is corrupt."
        assert original.replaced_at is None
