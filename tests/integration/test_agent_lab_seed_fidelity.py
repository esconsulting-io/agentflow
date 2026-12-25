"""A Lab session seeded from a chat replays that chat's exact question.

Each candidate answers with the conversation's earlier turns as history, the observed settings are read from the
answering request's receipt, the observed tool results are replayed to candidates, and only people who can read the
chat can seed from it.
"""

from datetime import datetime, timedelta, timezone
import json
import os
from uuid import uuid4

from fastapi import HTTPException
import pytest
import sqlalchemy as sa

from agentflow_core.agent_lab.tool_behavior import agent_lab_tool_behavior_scope, stored_tool_behavior
from agentflow_core.app.endpoints import agent_lab, agent_lab_evidence, agent_lab_session_state
from agentflow_core.catalog.agent_definition_store import AgentDefinitionStore
from agentflow_core.conversation_management.conversation_service import ConversationService
from agentflow_core.conversations import history_rebuilder
from agentflow_core.database.base import AGENT_TEXT_PART_TYPE
from agentflow_core.database.connection import get_database
from agentflow_core.database.job_control.job_claim import BatchJobOwnership, job_claim_scope
from agentflow_core.database.migration_models import Agent, ConversationPart
from agentflow_core.models.agent_models import AgentConfig
from agentflow_core.models.executable import EventType
from agentflow_core.tools.runtime_context import build_tool_runtime_context
from agentflow_core.tools.tool import Tool
from agentflow_core.utils.invariants import present
from tests.fixtures.principals import authenticated_principal_fixture
from tests.integration.api.canonical_usage_columns import (
    CANONICAL_USAGE_COLUMNS_SQL,
    CANONICAL_USAGE_VALUES_SQL,
    canonical_usage_params,
)

pytestmark = [pytest.mark.integration, pytest.mark.database]

_STARTED_AT = datetime(2026, 12, 1, 9, 0, tzinfo=timezone.utc)
_MODEL = "openai/gpt-5.4"


def _admin(user_id: str, tenant: str):
    return authenticated_principal_fixture(user_id=user_id, tenant_name=tenant, token_scopes=("agentflow:admin",))


async def record_final_request(conversation_id: str, call_id: str, agent: AgentConfig, *, model: str) -> None:
    """The retained receipt of the request that produced the response of ``call_id``."""
    tenant = os.environ["TENANT"]
    db = await get_database()
    async with db.async_session_factory() as session, session.begin():
        await session.execute(
            sa.text(
                "INSERT INTO llm_usage_events (tenant_name, principal_type, provider, model_name, pricing_version, "
                "usage_event_key, call_id, conversation_id, agent_id, success, created_at, "
                + CANONICAL_USAGE_COLUMNS_SQL
                + ") VALUES (:tenant_name, 'human', 'openai', :model, 'test-pricing', "
                ":key, :call_id, :conversation_id, :agent_id, true, now(), " + CANONICAL_USAGE_VALUES_SQL + ")"
            ),
            {
                "tenant_name": tenant,
                "model": model,
                "key": f"usage_{call_id}",
                "call_id": call_id,
                "conversation_id": conversation_id,
                "agent_id": agent.id,
                **canonical_usage_params(tenant_name=tenant, created_at=None),
            },
        )
        await session.execute(
            sa.text(
                "INSERT INTO llm_parameter_receipts (usage_event_key, conversation_id, call_id, model_id, temperature, "
                "max_tokens, saved_agent_id, saved_agent_revision) "
                "VALUES (:key, :conversation_id, :call_id, :model, 0.3, 2048, :agent_id, :revision)"
            ),
            {
                "key": f"usage_{call_id}",
                "conversation_id": conversation_id,
                "call_id": call_id,
                "model": model,
                "agent_id": agent.id,
                "revision": agent.revision,
            },
        )


async def _seeded_chat(owner_user_id: str) -> tuple[AgentConfig, agent_lab.AgentLabSeedRequest, str]:
    """A follow-up question whose answer used one tool, after an earlier exchange, with its request retained."""
    db = await get_database()
    agent_id = f"seed_source_{uuid4().hex}"
    async with db.async_session_factory() as session, session.begin():
        session.add(
            Agent(
                id=agent_id,
                name=f"SeedSource{uuid4().hex}",
                description="Seed source",
                is_system_agent=False,
                llm_config={"model": _MODEL, "max_tokens": 4096},
            )
        )
    agent = present(await AgentDefinitionStore(db).get_agent(agent_id), "the fixture agent was just written")
    conversation = await ConversationService.create_conversation(
        owner_user_id=owner_user_id, agent_id=agent.id, title="Account risk"
    )
    root = f"call_root_{uuid4().hex[:12]}"
    tool_call = f"call_tool_{uuid4().hex[:12]}"
    ids = {name: f"{name}_{uuid4().hex[:12]}" for name in ("q1", "a1", "q2", "request", "response", "a2")}
    rows = [
        ("q1", "user", None, None, None, "Which accounts are at risk?", {}),
        ("a1", AGENT_TEXT_PART_TYPE, root + "_earlier", None, None, "Acme and Globex.", {}),
        ("q2", "user", None, None, None, "And the second one?", {}),
        ("request", "tool_request", tool_call, root, root, None, {}),
        ("response", "tool_response", tool_call, root, root, None, {}),
        ("a2", AGENT_TEXT_PART_TYPE, root, None, root, "Globex is high risk.", {}),
    ]
    async with db.async_session_factory() as session, session.begin():
        session.add_all(
            ConversationPart(
                id=ids[name],
                conversation_id=conversation.id,
                part_type=kind,
                seq=seq,
                call_id=call_id,
                parent_call_id=parent,
                root_call_id=root_id,
                status="completed",
                content=content,
                tool_name="lookup_account_risk" if kind.startswith("tool_") else None,
                input_data={"account": "Globex"} if kind == "tool_request" else None,
                output_data={"account": "Globex", "risk": "high"} if kind == "tool_response" else None,
                extra_metadata=metadata,
                started_at=_STARTED_AT + timedelta(seconds=seq),
            )
            for seq, (name, kind, call_id, parent, root_id, content, metadata) in enumerate(rows, start=1)
        )
    await record_final_request(conversation.id, root, agent, model=_MODEL)
    request = agent_lab.AgentLabSeedRequest(
        source_conversation_id=conversation.id,
        source_assistant_part_id=ids["a2"],
        source_user_part_id=ids["q2"],
        source_agent_id=agent.id,
    )
    return agent, request, f"usage_{root}"


async def _seed_audit_rows(source_conversation_id: str) -> list[dict]:
    db = await get_database()
    async with db.async_session_factory() as session:
        rows = await session.execute(
            sa.text("SELECT \"after\" FROM admin_audit_events WHERE action='agent_lab.seed' AND resource_id=:source"),
            {"source": source_conversation_id},
        )
        return [row[0] for row in rows]


async def _preview(request: agent_lab.AgentLabSeedRequest, principal) -> agent_lab.AgentLabSeed:
    return await agent_lab.get_agent_lab_seed(
        source_conversation_id=request.source_conversation_id,
        source_assistant_part_id=request.source_assistant_part_id,
        source_user_part_id=request.source_user_part_id,
        source_agent_id=request.source_agent_id,
        current_user=principal,
    )


async def _run_recorded_tool(arguments: dict, live_calls: list) -> list:
    async def lookup_account_risk(account: str) -> dict:
        live_calls.append(account)
        return {"account": account, "risk": "live"}

    tool = Tool(name="lookup_account_risk", description="Look up an account's risk", func=lookup_account_risk)
    runtime = build_tool_runtime_context(call_id=f"call_{uuid4().hex}", tenant_id=os.environ["TENANT"])
    return [event async for event in tool.run(json.dumps(arguments), runtime=runtime, verbose=False)]


async def test_seeded_candidates_answer_in_the_observed_context_with_its_settings_and_tool_results(
    processing_tenant,
):
    owner = _admin(f"seed-owner-{uuid4().hex[:8]}", processing_tenant)
    agent, request, _ = await _seeded_chat(owner.user_id)

    preview = await _preview(request, owner)
    assert [(turn.role, turn.content) for turn in preview.history] == [
        ("user", "Which accounts are at risk?"),
        ("assistant", "Acme and Globex."),
    ]
    assert preview.prompt == "And the second one?"
    assert (preview.source_runtime_defaults.model, preview.source_runtime_defaults.temperature) == (_MODEL, 0.3)
    assert preview.source_runtime_defaults.max_tokens == 2048
    assert [call.output for call in preview.recorded_tool_calls] == [{"account": "Globex", "risk": "high"}]
    # Previewing reads nothing on record; creating the session records the seed exactly once.
    assert await _seed_audit_rows(request.source_conversation_id) == []

    session = await agent_lab.start_agent_lab_session(
        agent_lab_session_state.AgentLabCreateSessionRequest(
            candidate_ids=[agent.id, agent.id], title="Risk follow-up", seed=request
        ),
        owner,
    )
    [audit] = await _seed_audit_rows(request.source_conversation_id)
    assert audit["lab_session_id"] == session.id and audit["history_turn_count"] == 2
    assert session.source_seed.history_turn_count == 2
    assert session.source_seed.source_runtime_defaults.temperature == 0.3
    assert session.source_seed.source_runtime_defaults.max_tokens == 2048
    # The earlier turns are context, not Lab prompts.
    assert [message.prompt for message in session.messages] == ["And the second one?"]
    assert session.tool_behavior.mode == "isolated"

    for candidate in session.candidates:
        history = await history_rebuilder.rebuild(candidate.conversation_id)
        assert [message["role"] for message in history] == ["user", "assistant"]
        assert "Which accounts are at risk?" in history[0]["content"]
        assert history[1]["content"] == "Acme and Globex."

    added = await agent_lab.add_agent_lab_candidate(
        agent_lab_session_state.AgentLabCandidateMutationRequest(candidate_id=agent.id), session.id, owner
    )
    new_lane = next(item for item in added.candidates if item.id not in {c.id for c in session.candidates})
    assert [message["role"] for message in await history_rebuilder.rebuild(new_lane.conversation_id)] == [
        "user",
        "assistant",
    ]

    seed_part = await ConversationService.get_conversation_part(session.messages[0].id, conversation_id=session.id)
    behavior = stored_tool_behavior(seed_part.extra_metadata)
    assert behavior is not None and behavior.mode == "recorded"
    claim = BatchJobOwnership(
        job_id=f"lane_{uuid4().hex}",
        token=uuid4(),
        generation=1,
        owner_id="seed-fidelity-test",
        lease_expires_at=datetime.now(timezone.utc) + timedelta(minutes=5),
    )
    live_calls: list[str] = []
    with job_claim_scope(claim), agent_lab_tool_behavior_scope(behavior):
        replayed = await _run_recorded_tool({"account": "Globex"}, live_calls)
        [end] = [event for event in replayed if event.type == EventType.END]
        assert end.content["result"] == {"account": "Globex", "risk": "high"}
        # The observed turn made this call once; a repeat or a different call is unrecorded, never live.
        for arguments in ({"account": "Globex"}, {"account": "Acme"}):
            refused = await _run_recorded_tool(arguments, live_calls)
            [error] = [event for event in refused if event.type == EventType.ERROR]
            assert error.content["error_type"] == "TOOL_CALL_UNRECORDED"
    assert live_calls == []


async def test_seed_refuses_settings_it_cannot_attribute_to_the_observed_response(processing_tenant):
    owner = _admin(f"seed-owner-{uuid4().hex[:8]}", processing_tenant)
    agent, request, usage_key = await _seeded_chat(owner.user_id)
    db = await get_database()

    async with db.async_session_factory() as session, session.begin():
        await session.execute(sa.text("UPDATE agents SET revision = revision + 1 WHERE id = :id"), {"id": agent.id})
    with pytest.raises(HTTPException) as changed:
        await _preview(request, owner)
    assert changed.value.status_code == 409
    assert changed.value.code == "agent_lab_source_agent_changed"

    async with db.async_session_factory() as session, session.begin():
        await session.execute(
            sa.text("DELETE FROM llm_parameter_receipts WHERE usage_event_key = :key"), {"key": usage_key}
        )
    with pytest.raises(HTTPException) as missing:
        await agent_lab.start_agent_lab_session(
            agent_lab_session_state.AgentLabCreateSessionRequest(candidate_ids=[agent.id], seed=request), owner
        )
    assert missing.value.status_code == 409
    assert missing.value.code == "agent_lab_baseline_snapshot_incomplete"
    assert await _seed_audit_rows(request.source_conversation_id) == []


async def test_seeding_and_its_evidence_require_read_access_to_the_source_chat(processing_tenant):
    owner = _admin(f"seed-owner-{uuid4().hex[:8]}", processing_tenant)
    other_admin = _admin(f"seed-other-{uuid4().hex[:8]}", processing_tenant)
    agent, request, _ = await _seeded_chat(owner.user_id)

    with pytest.raises(HTTPException) as preview_denied:
        await _preview(request, other_admin)
    with pytest.raises(HTTPException) as create_denied:
        await agent_lab.start_agent_lab_session(
            agent_lab_session_state.AgentLabCreateSessionRequest(candidate_ids=[agent.id], seed=request), other_admin
        )
    assert preview_denied.value.status_code == create_denied.value.status_code == 404

    session = await agent_lab.start_agent_lab_session(
        agent_lab_session_state.AgentLabCreateSessionRequest(
            candidate_ids=[agent.id], seed=request, tool_behavior={"mode": "live", "tool_mocks": []}
        ),
        owner,
    )
    # A requested policy governs later prompts; the seeded question still replays the observed results.
    assert session.tool_behavior is not None and session.tool_behavior.mode == "live"
    assert session.messages[0].tool_behavior is not None and session.messages[0].tool_behavior.mode == "recorded"
    with pytest.raises(HTTPException) as evidence_denied:
        await agent_lab_evidence._build_agent_lab_recommendation_evidence(
            conversation=await ConversationService.get_conversation(session.id),
            feedback=agent_lab_evidence.AgentLabFeedback(),
            current_user=other_admin,
        )
    assert evidence_denied.value.status_code == 404
