"""Lab promotion follows the agent owner rule and saves only the configuration a response actually ran."""

from uuid import uuid4

from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
import pytest
from sqlalchemy import text

from agentflow_core.agents.configuration_service import AgentConfigurationService
from agentflow_core.app import agent_lab_sessions
from agentflow_core.app.api_errors import ApiError, api_error_handler
from agentflow_core.app.endpoints import agent_lab as lab, agent_lab_evidence, agent_lab_session_state
from agentflow_core.catalog.agent_definition_store import AgentDefinitionStore
from agentflow_core.database.connection import get_database
from agentflow_core.database.migration_models import ConversationRun
from agentflow_core.database.prompt_store import PromptStore
from agentflow_core.models.candidate_config_overrides import CandidateConfigOverrides
from agentflow_core.tenant_models.tenant_llm_service import get_tenant_llm_service
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id
from tests.fixtures.tenant_model_policy import use_platform_provider_keys

pytestmark = [pytest.mark.integration, pytest.mark.database, pytest.mark.prepared_catalog("OPENAI_API_KEY")]


@pytest.fixture
async def lab_tenant(processing_tenant, monkeypatch):
    """A bootstrapped tenant with a tool-calling chat model enabled for Lab candidates."""
    use_platform_provider_keys(monkeypatch, "OPENAI_API_KEY")
    models = get_tenant_llm_service()
    policy = await models.get_model_policy(processing_tenant)
    await models.set_model_availability(
        processing_tenant,
        disabled_providers=[],
        enabled_models=sorted(policy.enabled_models | {"openai/gpt-5.4"}),
        updated_by="lab-promotion-test",
    )
    return processing_tenant


async def _member_agent(owner) -> str:
    created = await AgentConfigurationService.create_agent(
        user_id=owner.user_id,
        audit_principal=owner,
        # A saved evaluation origin makes this root agent selectable as a Lab candidate.
        creation_metadata={"evaluation_origin": {"run_id": "prior-reviewed-adoption"}},
        name="LabOwned" + uuid4().hex,
        description="Owned by a member",
        parent_ids=[],
        tool_ids=[],
        kb_ids=[],
        skill_ids=[],
        artifact_ids=[],
        guardrail_ids=[],
    )
    return created.id


async def _completed_response(principal, agent_id: str, effective_config: CandidateConfigOverrides | None = None):
    """A Lab session whose one lane completed under the agent configuration it was dispatched with."""
    session = await lab.start_agent_lab_session(
        agent_lab_session_state.AgentLabCreateSessionRequest(candidate_ids=[agent_id], title="Promotion"), principal
    )
    candidate = session.candidates[0]
    conversation = await lab.ConversationService.get_conversation(session.id)
    fingerprints = await agent_lab_sessions.dispatched_source_fingerprints(conversation, [agent_id])
    response = agent_lab_sessions.AgentLabStoredMessageResponse(
        candidate_id=candidate.id,
        message_id="lane_" + uuid4().hex,
        effective_config=effective_config,
        source_config_fingerprint=fingerprints[agent_id],
    )
    message_id = "msg_" + uuid4().hex
    await agent_lab_session_state._persist_agent_lab_message(
        session_id=session.id,
        message_id=message_id,
        prompt="Question",
        stored_responses=[response],
        tool_behavior=session.tool_behavior,
    )
    db = await get_database()
    async with db.async_session_factory() as sql, sql.begin():
        sql.add(
            ConversationRun(
                id=str(uuid4()),
                conversation_id=candidate.conversation_id,
                message_id=response.message_id,
                status="completed",
            )
        )
    return f"/api/v1/agent-lab/sessions/{session.id}/messages/{message_id}/responses/{candidate.id}/promote", session


def _client(actor: list) -> AsyncClient:
    app = FastAPI()
    app.add_exception_handler(ApiError, api_error_handler)
    app.include_router(lab.router, prefix="/api/v1")
    app.dependency_overrides[lab.get_current_principal] = lambda: actor[0]
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


async def test_members_fork_any_lab_response_but_configure_only_agents_they_created(lab_tenant):
    owner = authenticated_principal_fixture(user_id=canonical_test_user_id("lab-owner"), tenant_name=lab_tenant)
    other = authenticated_principal_fixture(user_id=canonical_test_user_id("lab-other"), tenant_name=lab_tenant)
    agent_id = await _member_agent(owner)
    owner_path, owner_session = await _completed_response(owner, agent_id)
    other_path, other_session = await _completed_response(other, agent_id)
    source_body = {
        "destination": "source",
        "request_id": str(uuid4()),
        "expected_source_revision": 1,
        "evaluation_run_id": "unvalidated-run",
        "candidate_position": 0,
    }
    actor = [owner]
    async with _client(actor) as client:
        forked = await client.post(owner_path, json={"name": "OwnerFork" + uuid4().hex})
        assert forked.status_code == 201, forked.text
        overrides = (
            f"/api/v1/agent-lab/sessions/{owner_session.id}/candidates/{owner_session.candidates[0].id}/overrides"
        )
        changed = await client.patch(overrides, json={"runtime_overrides": {"max_tokens": 1024}})
        assert changed.status_code == 200, changed.text
        applied = await client.post(owner_path, json=source_body)
        assert applied.status_code not in {401, 403}, applied.text

        actor[0] = other
        other_fork = await client.post(other_path, json={"name": "OtherFork" + uuid4().hex})
        assert other_fork.status_code == 201, other_fork.text
        denied_apply = await client.post(other_path, json=source_body)
        assert denied_apply.status_code == 403, denied_apply.text
        assert denied_apply.json()["code"] == "agent_configuration_forbidden"
        other_overrides = (
            f"/api/v1/agent-lab/sessions/{other_session.id}/candidates/{other_session.candidates[0].id}/overrides"
        )
        denied_change = await client.patch(other_overrides, json={"runtime_overrides": {"max_tokens": 1024}})
        assert denied_change.status_code == 403, denied_change.text
    assert (await AgentDefinitionStore(await get_database()).get_agent(agent_id)).revision == 1


async def test_fork_rejects_an_agent_changed_after_its_response_ran(lab_tenant):
    owner = authenticated_principal_fixture(user_id=canonical_test_user_id("lab-owner"), tenant_name=lab_tenant)
    agent_id = await _member_agent(owner)
    path, _ = await _completed_response(owner, agent_id)
    db = await get_database()
    async with db.async_session_factory() as sql, sql.begin():
        await sql.execute(text("UPDATE agents SET max_turns = max_turns + 1 WHERE id = :id"), {"id": agent_id})
    async with _client([owner]) as client:
        forked = await client.post(path, json={"name": "StaleFork" + uuid4().hex})
    assert forked.status_code == 409, forked.text
    assert forked.json()["code"] == "agent_lab_promotion_config_conflict"


async def test_fork_saves_a_replaced_prompt_block_without_changing_the_source(lab_tenant):
    owner = authenticated_principal_fixture(user_id=canonical_test_user_id("lab-owner"), tenant_name=lab_tenant)
    block = "lab_rules_" + uuid4().hex[:12]

    def rules(body: str) -> dict:
        return {"name": block, "body": body, "message": "system", "mode": "cached", "scope": "conversation"}

    source_id = await _member_agent(owner)
    first_path, _ = await _completed_response(
        owner, source_id, CandidateConfigOverrides(prompt_blocks=[rules("Answer in haiku.")])
    )
    async with _client([owner]) as client:
        first = await client.post(first_path, json={"name": "HaikuFork" + uuid4().hex})
        assert first.status_code == 201, first.text
        haiku_id = first.json()["agent_id"]
        replaced_path, _ = await _completed_response(
            owner,
            haiku_id,
            CandidateConfigOverrides(prompt_blocks=[rules("Answer in limericks.")], prompt_block_removals=[block]),
        )
        replaced = await client.post(replaced_path, json={"name": "LimerickFork" + uuid4().hex})
        assert replaced.status_code == 201, replaced.text
        limerick_id = replaced.json()["agent_id"]

    db = await get_database()

    async def body(agent_id: str) -> str:
        agent = await AgentDefinitionStore(db).get_agent(agent_id)
        prompt = await (await agent_lab_evidence.get_prompt_config_service()).get_effective_prompt_config(
            agent_id=agent_id, user_id=owner.user_id
        )
        assert block in prompt["block_ids"]
        rows = await PromptStore(db).list_prompt_blocks(agent_name=agent.name, owner_agent_id=agent_id)
        [row] = [row for row in rows if row.name == block and row.owner_agent_id == agent_id]
        return row.body

    assert await body(limerick_id) == "Answer in limericks."
    assert await body(haiku_id) == "Answer in haiku."
