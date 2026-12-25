"""Candidate edits either publish a coherent parent/child/seed snapshot or nothing."""

import asyncio
from uuid import uuid4

from fastapi import HTTPException
import pytest
from sqlalchemy import func, select, text
from sqlalchemy.exc import DBAPIError

from agentflow_core.app.endpoints import agent_lab, agent_lab_session_state
from agentflow_core.bootstrap.tenant_tools import tenant_tools
from agentflow_core.catalog.agent_definition_store import AgentDefinitionStore
from agentflow_core.conversation_management.conversation_service import ConversationService
from agentflow_core.conversations.system_events import SystemEventStore
from agentflow_core.database.connection import get_database
from agentflow_core.database.migration_models import Agent, BatchJob, Conversation, ConversationGrant, ConversationPart
from agentflow_core.utils.invariants import present
from tests.fixtures.principals import authenticated_principal_fixture
from tests.integration.test_agent_lab_seed_fidelity import record_final_request

pytestmark = [pytest.mark.integration, pytest.mark.database]


async def experiment(tenant):
    principal = authenticated_principal_fixture(
        user_id="atomic-candidate-owner", tenant_name=tenant, token_scopes=("agentflow:admin",)
    )
    db = await get_database()
    ids = [uuid4().hex, uuid4().hex]
    async with db.async_session_factory() as session, session.begin():
        session.add_all([Agent(id=id, name=id, description="Candidate fixture", is_system_agent=False) for id in ids])
    saved = await agent_lab.create_agent_lab_session(
        agent_lab_session_state.AgentLabCreateSessionRequest(candidate_ids=[ids[0]], title="Candidate transaction"),
        principal,
    )
    return principal, saved, ids


async def child_ids(parent_id):
    db = await get_database()
    async with db.async_session_factory() as session:
        return set(
            await session.scalars(
                select(Conversation.id).where(
                    Conversation.extra_metadata["agent_lab"]["experiment_id"].as_string() == parent_id
                )
            )
        )


async def test_concurrent_candidate_adds_conflict_without_lost_slots_or_orphan_children(processing_tenant, monkeypatch):
    owner, saved, ids = await experiment(processing_tenant)
    original = agent_lab_session_state.commit_candidate_change
    both_read = asyncio.Event()
    readers = 0

    async def same_snapshot(*args, **kwargs):
        # Both requests have read the same session snapshot before either commits its change.
        nonlocal readers
        readers += 1
        if readers == 2:
            both_read.set()
        await asyncio.wait_for(both_read.wait(), 5)
        return await original(*args, **kwargs)

    monkeypatch.setattr(agent_lab_session_state, "commit_candidate_change", same_snapshot)
    results = await asyncio.gather(
        *[
            agent_lab.add_agent_lab_candidate(
                agent_lab_session_state.AgentLabCandidateMutationRequest(candidate_id=id), saved.id, owner
            )
            for id in ids
        ],
        return_exceptions=True,
    )
    successes = [result for result in results if isinstance(result, agent_lab_session_state.AgentLabSession)]
    conflicts = [result for result in results if isinstance(result, HTTPException)]
    assert len(successes) == len(conflicts) == 1
    assert conflicts[0].status_code == 409
    stored = await agent_lab.get_agent_lab_session(saved.id, owner)
    assert len(stored.candidates) == 2
    assert len({item.id for item in stored.candidates}) == 2
    assert await child_ids(saved.id) == {item.conversation_id for item in stored.candidates}


async def test_seed_failure_rolls_back_child_grant_then_add_replace_remove_preserve_original_response(
    processing_tenant,
):
    owner, saved, ids = await experiment(processing_tenant)
    seed_id = f"seed_{uuid4().hex}"
    parent = await ConversationService.get_conversation(saved.id)
    payload = parent.metadata["agent_lab"]
    await ConversationService.update_conversation(
        saved.id,
        metadata={
            "agent_lab": {
                **payload,
                "source_seed": {
                    "source_conversation_id": saved.id,
                    "source_user_part_id": seed_id,
                    "source_assistant_part_id": seed_id,
                    "source_agent_id": ids[0],
                },
            }
        },
    )
    original_response = {
        "candidate_id": ids[0],
        "message_id": f"{seed_id}_0",
        "observed": True,
        "content": "Original observed answer",
    }
    await SystemEventStore.add_system_event_part(
        conversation_id=saved.id,
        part_id=seed_id,
        content="Original prompt",
        extra_metadata={"agent_lab_event": "message", "message_id": seed_id, "responses": [original_response]},
    )
    db = await get_database()
    async with db.async_session_factory() as session, session.begin():
        before_grants = await session.scalar(select(func.count()).select_from(ConversationGrant))
        await session.execute(
            text(
                "CREATE FUNCTION reject_candidate_seed() RETURNS trigger LANGUAGE plpgsql AS $$ "
                "BEGIN RAISE EXCEPTION 'candidate seed fixture failure'; END $$"
            )
        )
        await session.execute(
            text(
                f"CREATE TRIGGER reject_candidate_seed BEFORE UPDATE ON conversation_parts "
                f"FOR EACH ROW WHEN (OLD.id = '{seed_id}') EXECUTE FUNCTION reject_candidate_seed()"
            )
        )
    try:
        with pytest.raises(DBAPIError, match="candidate seed fixture failure"):
            await agent_lab.add_agent_lab_candidate(
                agent_lab_session_state.AgentLabCandidateMutationRequest(candidate_id=ids[0]), saved.id, owner
            )
        assert await child_ids(saved.id) == {saved.candidates[0].conversation_id}
        async with db.async_session_factory() as session:
            assert await session.scalar(select(func.count()).select_from(ConversationGrant)) == before_grants
        stored = await agent_lab.get_agent_lab_session(saved.id, owner)
        assert len(stored.candidates) == len(stored.messages[0].responses) == 1
        assert stored.messages[0].responses[0].content == "Original observed answer"
    finally:
        async with db.async_session_factory() as session, session.begin():
            await session.execute(text("DROP TRIGGER reject_candidate_seed ON conversation_parts"))
            await session.execute(text("DROP FUNCTION reject_candidate_seed()"))
    added = await agent_lab.add_agent_lab_candidate(
        agent_lab_session_state.AgentLabCandidateMutationRequest(candidate_id=ids[0]), saved.id, owner
    )
    slot = added.candidates[1]
    assert slot.id == f"{ids[0]}__agent_lab_slot_2"
    assert [item.candidate_id for item in added.messages[0].responses] == [ids[0], slot.id]
    await agent_lab.update_agent_lab_candidate_overrides(
        agent_lab.AgentLabUpdateCandidateOverridesRequest(runtime_overrides={"temperature": 1.0}),
        None,
        saved.id,
        slot.id,
        owner,
    )
    replaced = await agent_lab.replace_agent_lab_candidate(
        agent_lab_session_state.AgentLabCandidateMutationRequest(candidate_id=ids[1]), saved.id, slot.id, owner
    )
    assert replaced.candidates[1].id == slot.id
    assert replaced.candidates[1].conversation_id == slot.conversation_id
    assert replaced.candidates[1].runtime_overrides is None
    assert replaced.messages[0].responses[1].runtime_overrides is None
    child = await ConversationService.get_conversation(slot.conversation_id)
    assert child.agent_id == ids[1]
    removed = await agent_lab.remove_agent_lab_candidate(saved.id, slot.id, owner)
    assert [item.id for item in removed.candidates] == [ids[0]]
    assert [item.candidate_id for item in removed.messages[0].responses] == [ids[0]]
    assert removed.messages[0].responses[0].content == "Original observed answer"
    assert await ConversationService.get_conversation(slot.conversation_id) is None


async def test_prompt_committed_after_candidate_read_prevents_structural_edit(processing_tenant, monkeypatch):
    owner, saved, ids = await experiment(processing_tenant)
    original = agent_lab_session_state.commit_candidate_change

    async def prompt_wins(*args, **kwargs):
        # A comparison prompt commits after the candidate edit read the session, before the edit commits.
        await SystemEventStore.add_system_event_part(
            conversation_id=saved.id,
            part_id=f"prompt_{uuid4().hex}",
            content="Now compare",
            extra_metadata={"agent_lab_event": "message", "responses": []},
        )
        return await original(*args, **kwargs)

    monkeypatch.setattr(agent_lab_session_state, "commit_candidate_change", prompt_wins)
    with pytest.raises(HTTPException) as error:
        await agent_lab.add_agent_lab_candidate(
            agent_lab_session_state.AgentLabCandidateMutationRequest(candidate_id=ids[1]), saved.id, owner
        )
    assert error.value.status_code == 409
    assert await child_ids(saved.id) == {saved.candidates[0].conversation_id}


async def test_initial_session_child_failure_rolls_back_parent_grants_then_preserves_requested_order(processing_tenant):
    owner, _, ids = await experiment(processing_tenant)
    db = await get_database()
    async with db.async_session_factory() as session, session.begin():
        before_conversations = await session.scalar(select(func.count()).select_from(Conversation))
        before_grants = await session.scalar(select(func.count()).select_from(ConversationGrant))
        await session.execute(
            text(
                "CREATE FUNCTION reject_initial_lane() RETURNS trigger LANGUAGE plpgsql AS $$ "
                "BEGIN RAISE EXCEPTION 'initial lane fixture failure'; END $$"
            )
        )
        await session.execute(
            text(
                "CREATE TRIGGER reject_initial_lane BEFORE INSERT ON conversations "
                "FOR EACH ROW WHEN (NEW.origin_type = 'agent_lab' AND NEW.origin_id IS NOT NULL) "
                "EXECUTE FUNCTION reject_initial_lane()"
            )
        )
    requested_agents = [ids[1], ids[1], ids[0]]
    request = agent_lab_session_state.AgentLabCreateSessionRequest(
        candidate_ids=requested_agents, title="Ordered comparison"
    )
    try:
        with pytest.raises(DBAPIError, match="initial lane fixture failure"):
            await agent_lab.create_agent_lab_session(request, owner)
        async with db.async_session_factory() as session:
            assert await session.scalar(select(func.count()).select_from(Conversation)) == before_conversations
            assert await session.scalar(select(func.count()).select_from(ConversationGrant)) == before_grants
    finally:
        async with db.async_session_factory() as session, session.begin():
            await session.execute(text("DROP TRIGGER reject_initial_lane ON conversations"))
            await session.execute(text("DROP FUNCTION reject_initial_lane()"))
    created = await agent_lab.create_agent_lab_session(request, owner)
    assert created.title == "Ordered comparison"
    assert [item.agent_id for item in created.candidates] == requested_agents
    expected_slots = [ids[1], f"{ids[1]}__agent_lab_slot_2", ids[0]]
    assert [item.id for item in created.candidates] == expected_slots
    assert len({item.conversation_id for item in created.candidates}) == 3
    reloaded = await agent_lab.get_agent_lab_session(created.id, owner)
    assert [(item.id, item.agent_id, item.conversation_id) for item in reloaded.candidates] == [
        (item.id, item.agent_id, item.conversation_id) for item in created.candidates
    ]
    assert await child_ids(created.id) == {item.conversation_id for item in created.candidates}
    for candidate in created.candidates:
        child = await ConversationService.get_conversation(candidate.conversation_id)
        assert child.title == f"Ordered comparison - {candidate.display_name}"
        assert child.owner_user_id == owner.user_id


async def test_evaluation_source_and_seed_overrides_publish_together_or_rollback(processing_tenant):
    from agentflow_core.bundled.tools.basic.calculator import calculator
    from agentflow_core.evals.evaluation_lab import EvaluationLabSource
    from agentflow_core.evals.tool_behavior import EvaluationToolMock, tool_contract_hash
    from agentflow_core.llm.reasoning import ReasoningConfig
    from agentflow_core.tools.tool_service import ToolService

    owner, _, ids = await experiment(processing_tenant)
    calculator_tool = calculator.get()

    await tenant_tools.sync_system_tools_to_db(await get_database())
    calculator_row = await ToolService.get_tool_by_name(calculator_tool.name)
    assert calculator_row is not None
    source_mock = EvaluationToolMock(
        tool_id=calculator_row.id,
        tool_name=calculator_tool.name,
        contract_hash=tool_contract_hash(calculator_tool),
        response="Explicit saved calculation",
    )
    # The seed is read from a real source conversation: the observed exchange plus tool failures from its own
    # turn, a concurrent turn and a later turn.
    source_conversation = await ConversationService.create_conversation(
        owner_user_id=owner.user_id, agent_id=ids[0], title="Observed source"
    )
    part_ids = {name: f"{name}-{uuid4().hex[:12]}" for name in ("prompt", "own", "other", "answer", "later")}
    db = await get_database()
    async with db.async_session_factory() as session, session.begin():
        session.add_all(
            ConversationPart(
                id=part_ids[name],
                conversation_id=source_conversation.id,
                part_type=kind,
                seq=seq,
                root_call_id=root,
                status="completed",
                content=content,
                tool_name="read" if error else None,
                output_data={"error": error} if error else None,
            )
            for seq, (name, kind, root, content, error) in enumerate(
                [
                    ("prompt", "user", "focus", "Observed prompt", None),
                    ("own", "tool_response", "focus", None, "customer-visible failure"),
                    ("other", "tool_response", "concurrent", None, "other concurrent failure"),
                    ("answer", "agent_text", "focus", "Observed answer", None),
                    ("later", "tool_response", "later", None, "later failure"),
                ],
                start=100,
            )
        )
    source = EvaluationLabSource(
        run_id="eval-source",
        attempt_id="eval-attempt",
        question_id="eval-question",
        turns=[{"question": "Observed prompt", "expected_answer": "Observed answer"}],
        eval_environment=None,
        judge_model_id="openai/gpt-5.4-mini",
        judge_reasoning=ReasoningConfig(mode="effort", effort="low"),
        judge_max_tokens=4096,
        runtime_overrides={"temperature": 1.0},
        verdict={"verdict": "fail"},
        tool_mocks=[source_mock.model_dump(mode="json")],
    )
    request = agent_lab_session_state.AgentLabCreateSessionRequest(
        candidate_ids=[ids[0]],
        title="Evaluation fixture",
        seed=agent_lab.AgentLabSeedRequest(
            source_conversation_id=source_conversation.id,
            source_assistant_part_id=part_ids["answer"],
            source_user_part_id=part_ids["prompt"],
            source_agent_id=ids[0],
        ),
    )
    async with db.async_session_factory() as session, session.begin():
        before_count = await session.scalar(select(func.count()).select_from(Conversation))
        await session.execute(
            text(
                "CREATE FUNCTION reject_initial_seed() RETURNS trigger LANGUAGE plpgsql AS $$ "
                "BEGIN RAISE EXCEPTION 'initial seed fixture failure'; END $$"
            )
        )
        await session.execute(
            text(
                "CREATE TRIGGER reject_initial_seed BEFORE INSERT ON conversation_parts "
                "FOR EACH ROW WHEN (NEW.part_type = 'system_event') "
                "EXECUTE FUNCTION reject_initial_seed()"
            )
        )
    try:
        with pytest.raises(DBAPIError, match="initial seed fixture failure"):
            await agent_lab.start_agent_lab_session(request, owner, evaluation_source=source)
        async with db.async_session_factory() as session:
            assert await session.scalar(select(func.count()).select_from(Conversation)) == before_count
    finally:
        async with db.async_session_factory() as session, session.begin():
            await session.execute(text("DROP TRIGGER reject_initial_seed ON conversation_parts"))
            await session.execute(text("DROP FUNCTION reject_initial_seed()"))
    created = await agent_lab.start_agent_lab_session(request, owner, evaluation_source=source)
    assert "read: customer-visible failure" in created.execution_issues
    assert not any(
        "other concurrent failure" in issue or "later failure" in issue for issue in created.execution_issues
    )
    async with db.async_session_factory() as session, session.begin():
        original = await session.get(ConversationPart, part_ids["own"])
        original.output_data = {"error": "source changed after seeding"}
    reloaded = await agent_lab.get_agent_lab_session(created.id, owner)
    assert reloaded.execution_issues == created.execution_issues
    assert reloaded.evaluation_source == source
    assert reloaded.tool_behavior.mode == "isolated"
    assert [mock.model_dump(mode="json") for mock in reloaded.tool_behavior.tool_mocks] == source.tool_mocks
    assert reloaded.messages[0].tool_behavior == reloaded.tool_behavior
    assert reloaded.source_seed.source_runtime_defaults.temperature == 1.0
    assert reloaded.candidates[0].runtime_overrides.temperature == 1.0
    assert reloaded.messages[0].responses[0].runtime_overrides.temperature == 1.0
    assert reloaded.messages[0].responses[0].content == "Observed answer"


async def test_candidate_edit_committed_after_prompt_read_refuses_stale_response_lanes(processing_tenant, monkeypatch):
    owner, saved, ids = await experiment(processing_tenant)
    original = agent_lab.gather_authorized_attachment_metadata_by_file_id

    async def edit_wins(attachment_ids, principal):
        metadata = await original(attachment_ids, principal)
        await agent_lab.add_agent_lab_candidate(
            agent_lab_session_state.AgentLabCandidateMutationRequest(candidate_id=ids[1]), saved.id, owner
        )
        return metadata

    monkeypatch.setattr(agent_lab, "gather_authorized_attachment_metadata_by_file_id", edit_wins)
    with pytest.raises(HTTPException) as error:
        await agent_lab.create_agent_lab_message(
            agent_lab_session_state.AgentLabCreateMessageRequest(message="Compare after the edit"), saved.id, owner
        )
    assert error.value.status_code == 409
    stored = await agent_lab.get_agent_lab_session(saved.id, owner)
    assert len(stored.candidates) == 2
    assert stored.messages == []
    assert await child_ids(saved.id) == {item.conversation_id for item in stored.candidates}

    monkeypatch.setattr(agent_lab, "gather_authorized_attachment_metadata_by_file_id", original)
    accepted = await agent_lab.create_agent_lab_message(
        agent_lab_session_state.AgentLabCreateMessageRequest(message="Compare the current configuration"),
        saved.id,
        owner,
    )
    reloaded = await agent_lab.get_agent_lab_session(saved.id, owner)
    assert [message.id for message in reloaded.messages] == [accepted.message.id]
    assert {response.candidate_id for response in reloaded.messages[0].responses} == {
        item.id for item in stored.candidates
    }


async def test_response_retries_use_server_ids_are_idempotent_and_keep_unadmitted_dispatch_bound(processing_tenant):
    from fastapi import FastAPI
    from httpx import ASGITransport, AsyncClient

    from agentflow_core.agent_lab.conversations import agent_lab_lane_job_id
    from agentflow_core.database.migration_models import ConversationRun

    owner, saved, ids = await experiment(processing_tenant)
    saved = await agent_lab.add_agent_lab_candidate(
        agent_lab_session_state.AgentLabCandidateMutationRequest(candidate_id=ids[1]), saved.id, owner
    )
    candidate = saved.candidates[0]
    summary_id = f"summary_{uuid4().hex}"
    initial_id = f"response_{uuid4().hex}"
    await SystemEventStore.add_system_event_part(
        conversation_id=saved.id,
        part_id=summary_id,
        content="Frozen comparison prompt",
        extra_metadata={
            "agent_lab_event": "message",
            "responses": [
                {"candidate_id": candidate.id, "message_id": initial_id, "runtime_overrides": {"temperature": 0.2}},
                {"candidate_id": saved.candidates[1].id, "message_id": f"other_{uuid4().hex}"},
            ],
        },
    )

    application = FastAPI()
    application.include_router(agent_lab.router, prefix="/api/v1")
    current_principal = [owner]
    application.dependency_overrides[agent_lab.get_current_principal] = lambda: current_principal[0]
    retry_url = f"/api/v1/agent-lab/sessions/{saved.id}/messages/{summary_id}/responses/{candidate.id}/retry"

    async def retry(expected):
        result = await agent_lab.retry_agent_lab_message_response(
            agent_lab.AgentLabRetryMessageResponseRequest(expected_message_id=expected),
            saved.id,
            summary_id,
            candidate.id,
            owner,
        )
        return result.response

    # A request can be in flight before its run row exists; preserve its binding.
    assert (await retry(initial_id)).message_id == initial_id
    db = await get_database()
    async with db.async_session_factory() as session, session.begin():
        await session.execute(
            text("UPDATE batch_jobs SET status='failed' WHERE id=:id"),
            {"id": agent_lab_lane_job_id(candidate.conversation_id, initial_id)},
        )
        session.add(
            ConversationRun(
                id=f"run_{uuid4().hex}",
                conversation_id=candidate.conversation_id,
                message_id=initial_id,
                status="failed",
            )
        )
    first, duplicate = await asyncio.gather(retry(initial_id), retry(initial_id))
    assert first.message_id == duplicate.message_id
    assert first.message_id.startswith("labretry_")
    assert first.message_id != initial_id
    assert first.runtime_overrides.temperature == 0.2
    part = await ConversationService.get_conversation_part(summary_id, conversation_id=saved.id)
    assert part.extra_metadata["responses"][0]["message_id"] == first.message_id
    assert part.extra_metadata["retry_receipts"] == {
        candidate.id: {"previous_message_id": initial_id, "message_id": first.message_id}
    }
    # A client cannot bind a run from another prompt, or put back an earlier run.
    with pytest.raises(HTTPException) as error:
        await agent_lab.update_agent_lab_message_response(
            agent_lab.AgentLabUpdateMessageResponseRequest(message_id=initial_id, recommended=True),
            saved.id,
            summary_id,
            candidate.id,
            owner,
        )
    assert error.value.status_code == 409
    marked = await agent_lab.update_agent_lab_message_response(
        agent_lab.AgentLabUpdateMessageResponseRequest(
            message_id=first.message_id, recommended=True, recommended_reason="Human preference"
        ),
        saved.id,
        summary_id,
        candidate.id,
        owner,
    )
    assert marked.response.recommended is True
    # Retrying the same completed HTTP operation cannot erase a later human mark.
    assert (await retry(initial_id)).recommended is True
    assert (await retry(initial_id)).message_id == first.message_id
    async with db.async_session_factory() as session:
        assert (
            await session.scalar(
                select(func.count())
                .select_from(ConversationRun)
                .where(ConversationRun.conversation_id == candidate.conversation_id)
            )
            == 1
        )  # This identity-only service call does not start request-owned work.

    other = part.extra_metadata["responses"][1]
    await agent_lab.update_agent_lab_message_response(
        agent_lab.AgentLabUpdateMessageResponseRequest(message_id=other["message_id"], recommended=True),
        saved.id,
        summary_id,
        other["candidate_id"],
        owner,
    )
    part = await ConversationService.get_conversation_part(summary_id, conversation_id=saved.id)
    assert [r["recommended"] for r in part.extra_metadata["responses"]] == [False, True]

    current_principal[0] = authenticated_principal_fixture(
        user_id="no-experiment-access", tenant_name=processing_tenant
    )
    async with AsyncClient(transport=ASGITransport(app=application), base_url="http://test") as client:
        denied = await client.post(retry_url, json={"expected_message_id": first.message_id})
    assert denied.status_code == 404
    assert denied.json() == {"detail": "Conversation not found"}


async def test_retry_refuses_active_or_observed_responses_without_changing_saved_identity(processing_tenant):
    from agentflow_core.database.migration_models import ConversationRun

    owner, saved, _ = await experiment(processing_tenant)
    candidate = saved.candidates[0]
    summary_id = f"summary_{uuid4().hex}"
    initial_id = f"response_{uuid4().hex}"
    await SystemEventStore.add_system_event_part(
        conversation_id=saved.id,
        part_id=summary_id,
        content="Frozen prompt",
        extra_metadata={
            "agent_lab_event": "message",
            "responses": [{"candidate_id": candidate.id, "message_id": initial_id, "recommended": True}],
        },
    )
    db = await get_database()
    async with db.async_session_factory() as session, session.begin():
        session.add(
            ConversationRun(
                id=f"run_{uuid4().hex}",
                conversation_id=candidate.conversation_id,
                message_id=initial_id,
                status="waiting_for_user",
            )
        )
    with pytest.raises(HTTPException) as error:
        await agent_lab.retry_agent_lab_message_response(
            agent_lab.AgentLabRetryMessageResponseRequest(expected_message_id=initial_id),
            saved.id,
            summary_id,
            candidate.id,
            owner,
        )
    assert error.value.status_code == 409
    part = await ConversationService.get_conversation_part(summary_id, conversation_id=saved.id)
    assert part.extra_metadata["responses"] == [
        {"candidate_id": candidate.id, "message_id": initial_id, "recommended": True}
    ]
    await SystemEventStore.add_system_event_part(
        conversation_id=saved.id,
        part_id=summary_id,
        content="Frozen prompt",
        extra_metadata={
            "agent_lab_event": "message",
            "responses": [
                {"candidate_id": candidate.id, "message_id": initial_id, "observed": True, "content": "Original"}
            ],
        },
    )
    with pytest.raises(HTTPException) as error:
        await agent_lab.retry_agent_lab_message_response(
            agent_lab.AgentLabRetryMessageResponseRequest(expected_message_id=initial_id),
            saved.id,
            summary_id,
            candidate.id,
            owner,
        )
    assert error.value.status_code == 409
    marked = await agent_lab.update_agent_lab_message_response(
        agent_lab.AgentLabUpdateMessageResponseRequest(message_id=initial_id, recommended=True),
        saved.id,
        summary_id,
        candidate.id,
        owner,
    )
    assert marked.response.content == "Original"
    assert marked.response.recommended is True


async def test_seeded_lane_takes_overrides_at_start_and_then_locks_its_slot(processing_tenant):
    from agentflow_core.agent_lab.conversations import agent_lab_lane_job_id
    from agentflow_core.error_codes import ErrorCode

    owner, _, ids = await experiment(processing_tenant)
    source = await ConversationService.create_conversation(
        owner_user_id=owner.user_id, agent_id=ids[0], title="Observed source"
    )
    prompt_id, answer_id = f"prompt-{uuid4().hex[:12]}", f"answer-{uuid4().hex[:12]}"
    root_call_id = f"call-{uuid4().hex[:12]}"
    db = await get_database()
    async with db.async_session_factory() as session, session.begin():
        session.add_all(
            [
                ConversationPart(
                    id=prompt_id,
                    conversation_id=source.id,
                    part_type="user",
                    seq=100,
                    status="completed",
                    content="Observed prompt",
                ),
                ConversationPart(
                    id=answer_id,
                    conversation_id=source.id,
                    part_type="agent_text",
                    seq=101,
                    call_id=root_call_id,
                    root_call_id=root_call_id,
                    status="completed",
                    content="Observed answer",
                ),
            ]
        )
    await record_final_request(
        source.id,
        root_call_id,
        present(await AgentDefinitionStore(db).get_agent(ids[0]), "the fixture agent exists"),
        model="openai/gpt-5.4",
    )
    created = await agent_lab.create_agent_lab_session(
        agent_lab_session_state.AgentLabCreateSessionRequest(
            candidate_ids=[ids[0], ids[1]],
            title="Seeded slot",
            seed=agent_lab.AgentLabSeedRequest(
                source_conversation_id=source.id,
                source_assistant_part_id=answer_id,
                source_user_part_id=prompt_id,
                source_agent_id=ids[0],
            ),
        ),
        owner,
    )
    original, pending = created.messages[0].responses
    assert original.observed and original.runtime_overrides is not None
    assert pending.runtime_overrides is None
    slot = created.candidates[1]
    await agent_lab.update_agent_lab_candidate_overrides(
        agent_lab.AgentLabUpdateCandidateOverridesRequest(runtime_overrides={"max_tokens": 777}),
        None,
        created.id,
        slot.id,
        owner,
    )
    started = await agent_lab.start_agent_lab_message_response(
        agent_lab.AgentLabRetryMessageResponseRequest(expected_message_id=pending.message_id),
        created.id,
        created.messages[0].id,
        slot.id,
        owner,
    )
    assert started.response.runtime_overrides.max_tokens == 777
    stored = await ConversationService.get_conversation_part(created.messages[0].id, conversation_id=created.id)
    assert stored.extra_metadata["responses"][1]["runtime_overrides"] == {"max_tokens": 777}

    # The queued lane owns the slot: neither a replacement agent nor removal may reuse or delete its conversation.
    for change in (
        agent_lab.replace_agent_lab_candidate(
            agent_lab_session_state.AgentLabCandidateMutationRequest(candidate_id=ids[0]), created.id, slot.id, owner
        ),
        agent_lab.remove_agent_lab_candidate(created.id, slot.id, owner),
    ):
        with pytest.raises(HTTPException) as locked:
            await change
        assert locked.value.status_code == 409
        assert locked.value.code == str(ErrorCode.AGENT_LAB_CANDIDATES_LOCKED)
    retained = await agent_lab.get_agent_lab_session(created.id, owner)
    assert [(item.id, item.agent_id) for item in retained.candidates] == [(ids[0], ids[0]), (slot.id, ids[1])]
    child = await ConversationService.get_conversation(slot.conversation_id)
    assert child is not None and child.agent_id == ids[1]
    async with db.async_session_factory() as session:
        assert await session.get(BatchJob, agent_lab_lane_job_id(slot.conversation_id, pending.message_id))
