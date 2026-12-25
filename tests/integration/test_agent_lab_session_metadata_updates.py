"""Agent Lab session writes against a real tenant database keep the conversation's title state."""

from uuid import uuid4

from fastapi import HTTPException
import pytest

from agentflow_core.app.endpoints import agent_lab
from agentflow_core.conversation_management.conversation_service import ConversationService
from agentflow_core.database.base import AGENT_LAB_ORIGIN_TYPE
from agentflow_core.database.connection import get_database
from agentflow_core.database.conversation_title_store import TITLE_STATE_KEY
from agentflow_core.database.migration_models import Agent
from agentflow_core.workers.agent_lab_recommendations import AgentLabAutoState, update_agent_lab_auto_state
from tests.fixtures.principals import authenticated_principal_fixture

pytestmark = [pytest.mark.integration, pytest.mark.database]

_OWNER_SUBJECT = "agent-lab-metadata-owner"


async def _lab_session(owner_user_id: str):
    agent_id = uuid4().hex
    db = await get_database()
    async with db.async_session_factory() as session:
        session.add(Agent(id=agent_id, name=agent_id, is_system_agent=False, llm_config={"model": "openai/gpt-5.4"}))
        await session.commit()
    child = await ConversationService.create_conversation(
        owner_user_id=owner_user_id, agent_id=agent_id, origin_type=AGENT_LAB_ORIGIN_TYPE
    )
    candidate = {
        "id": f"{agent_id}__agent_lab_slot_1",
        "kind": "agent",
        "agent_id": agent_id,
        "name": agent_id,
        "display_name": "Fixture agent",
        "conversation_id": child.id,
        "runtime_overrides": {"temperature": 0.2},
    }
    conversation = await ConversationService.create_conversation(
        owner_user_id=owner_user_id,
        agent_id=agent_id,
        origin_type=AGENT_LAB_ORIGIN_TYPE,
        metadata={
            agent_lab.AGENT_LAB_METADATA_KEY: {
                agent_lab.AGENT_LAB_CANDIDATES_KEY: [candidate],
                "title_mode": "auto",
                "auto": {"mode": "manual"},
            },
            "unrelated_metadata": {"must_survive": True},
        },
    )
    assert TITLE_STATE_KEY in conversation.metadata
    return conversation, candidate["id"]


async def test_owner_delete_erases_lab_children_and_keeps_unrelated_conversations(processing_tenant):
    owner = authenticated_principal_fixture(user_id=_OWNER_SUBJECT, tenant_name=processing_tenant)
    stranger = authenticated_principal_fixture(user_id="lab-delete-stranger", tenant_name=processing_tenant)
    parent, _ = await _lab_session(owner.user_id)
    [candidate] = parent.metadata[agent_lab.AGENT_LAB_METADATA_KEY][agent_lab.AGENT_LAB_CANDIDATES_KEY]
    child_id = candidate["conversation_id"]
    await ConversationService.update_conversation(
        child_id,
        metadata={agent_lab.AGENT_LAB_METADATA_KEY: {"experiment_id": parent.id, "candidate_id": candidate["id"]}},
    )
    unrelated = await ConversationService.create_conversation(
        owner_user_id=owner.user_id, agent_id=candidate["agent_id"], origin_type=AGENT_LAB_ORIGIN_TYPE
    )
    await ConversationService.upsert_grant(
        conversation_id=parent.id, grantee_type="user", grantee_id=stranger.user_id, access_level="editor"
    )
    with pytest.raises(HTTPException) as refusal:
        await agent_lab.delete_agent_lab_session(parent.id, stranger)
    assert refusal.value.status_code == 404
    assert await ConversationService.get_conversation(parent.id) is not None
    assert await ConversationService.get_conversation(child_id) is not None

    assert await agent_lab.delete_agent_lab_session(parent.id, owner) is None
    assert await ConversationService.get_conversation(parent.id) is None
    assert await ConversationService.get_conversation(child_id) is None
    assert await ConversationService.get_conversation(unrelated.id) is not None


async def test_clearing_candidate_overrides_keeps_title_state_and_other_metadata(processing_tenant):
    owner = authenticated_principal_fixture(
        user_id=_OWNER_SUBJECT, tenant_name=processing_tenant, token_scopes=("agentflow:admin",)
    )
    conversation, candidate_id = await _lab_session(owner.user_id)
    title_state = conversation.metadata[TITLE_STATE_KEY]
    response_format = {
        "type": "json_schema",
        "json_schema": {
            "name": "lab_result",
            "strict": True,
            "schema": {
                "type": "object",
                "properties": {"answer": {"type": "string"}},
                "required": ["answer"],
                "additionalProperties": False,
            },
        },
    }
    await agent_lab.update_agent_lab_candidate_overrides(
        agent_lab.AgentLabUpdateCandidateOverridesRequest(runtime_overrides={"response_format": response_format}),
        None,
        session_id=conversation.id,
        candidate_id=candidate_id,
        current_user=owner,
    )
    configured = await agent_lab.get_agent_lab_session(conversation.id, owner)
    [configured_candidate] = configured.candidates
    assert configured_candidate.runtime_overrides.response_format == response_format
    stored = await ConversationService.get_conversation(conversation.id)
    assert stored.metadata[TITLE_STATE_KEY] == title_state
    assert stored.metadata["unrelated_metadata"] == {"must_survive": True}

    response = await agent_lab.update_agent_lab_candidate_overrides(
        agent_lab.AgentLabUpdateCandidateOverridesRequest(runtime_overrides=None),
        None,
        session_id=conversation.id,
        candidate_id=candidate_id,
        current_user=owner,
    )

    [candidate] = [item for item in response.candidates if item.id == candidate_id]
    assert candidate.runtime_overrides is None
    stored = await ConversationService.get_conversation(conversation.id)
    assert stored is not None
    assert stored.metadata[TITLE_STATE_KEY] == title_state
    assert stored.metadata["unrelated_metadata"] == {"must_survive": True}
    [stored_candidate] = stored.metadata[agent_lab.AGENT_LAB_METADATA_KEY][agent_lab.AGENT_LAB_CANDIDATES_KEY]
    assert stored_candidate.get("runtime_overrides") is None
    # A fresh session read must inherit too; an optimistic PATCH response alone is not persistence proof.
    reloaded = await agent_lab.get_agent_lab_session(conversation.id, owner)
    reloaded_wire = reloaded.model_dump(mode="json")
    assert next(item for item in reloaded_wire["candidates"] if item["id"] == candidate_id)["runtime_overrides"] is None


async def test_auto_state_update_keeps_title_state_and_other_metadata(processing_tenant):
    owner = authenticated_principal_fixture(user_id=_OWNER_SUBJECT, tenant_name=processing_tenant)
    conversation, _ = await _lab_session(owner.user_id)
    title_state = conversation.metadata[TITLE_STATE_KEY]

    updated = await update_agent_lab_auto_state(conversation, AgentLabAutoState(mode="auto"))

    assert updated.metadata[agent_lab.AGENT_LAB_METADATA_KEY]["auto"]["mode"] == "auto"
    assert updated.metadata[TITLE_STATE_KEY] == title_state
    assert updated.metadata["unrelated_metadata"] == {"must_survive": True}
